"""Delegate compliance decisions to CISA and consume the final ScubaResults JSON."""
import re
import subprocess
import sys
import tempfile
from collections import Counter
from html import unescape
from pathlib import Path

from .data import Error, read, require
from .model import obj

CATEGORIES = {"Pass": "pass", "Fail": "fail", "Warning": "warning", "N/A": "manual",
              "No events found": "manual", "Omitted": "omitted",
              "Incorrect result": "disputed", "Error": "error"}
SUMMARY_KEYS = {"Passes": "pass", "Failures": "fail", "Warnings": "warning",
                "Manual": "manual", "Omit": "omitted", "Errors": "error",
                "IncorrectResults": "disputed"}


def parse_report(path, expected=None, baselines=None):
    report = obj(read(path), "ScubaResults")
    meta = obj(report.get("MetaData"), "ScubaResults.MetaData")
    require(meta.get("Tool", "ScubaGoggles") == "ScubaGoggles", "Unexpected assessment tool")
    tenant = meta.get("TenantId")
    require(isinstance(tenant, str) and tenant, "Report is missing TenantId")
    require(expected is None or tenant == expected,
            f"Report customer mismatch: expected {expected}, got {tenant!r}")
    results = obj(report.get("Results"), "ScubaResults.Results")
    require(results, "Empty ScubaResults.Results")
    if baselines:
        missing = set(baselines) - set(results)
        require(not missing, f"Missing requested baselines: {sorted(missing)}")
    summary = report.get("Summary")
    if summary is not None:
        require(set(obj(summary, "Summary")) == set(results), "Summary and Results disagree")
    controls = []
    counts = Counter({v: 0 for v in CATEGORIES.values()})
    for product, groups in sorted(results.items()):
        require(isinstance(groups, list) and groups, f"Missing control groups for {product!r}")
        product_counts = Counter()
        for section in groups:
            rows = obj(section, "control group").get("Controls")
            require(isinstance(rows, list), f"Invalid controls for {product!r}")
            for control in rows:
                obj(control, "control")
                code = control.get("Control ID")
                status = control.get("Result")
                require(isinstance(code, str) and re.fullmatch(r"GWS\.[\w.-]+", code)
                        and isinstance(status, str), f"Malformed control in {product!r}")
                category = "error" if status.startswith("Error") else CATEGORIES.get(status)
                require(category, f"{code}: unknown ScubaGoggles result {status!r}")
                requirement = control.get("Requirement", "")
                require(isinstance(requirement, str), f"{code}: invalid requirement")
                title = unescape(re.sub(r"<[^>]*>", "", requirement.split("<div", 1)[0]))
                controls.append({"product": product, "id": code, "result": status,
                                 "category": category, "criticality": control.get("Criticality"),
                                 "requirement": " ".join(title.split())})
                product_counts[category] += 1
        require(product_counts, f"No controls assessed for {product!r}")
        if summary is not None:
            for name, amount in obj(summary[product], "product summary").items():
                if name in SUMMARY_KEYS:
                    require(product_counts[SUMMARY_KEYS[name]] == amount,
                            f"Inconsistent {product} summary for {name}")
        counts.update(product_counts)
    return {"source": str(path), "customer_id": tenant, "tool_version": meta.get("ToolVersion"),
            "timestamp": meta.get("TimestampZulu"), "counts": dict(counts), "controls": controls}


def run(args, customer):
    if args.from_report:
        require(not any((args.scuba_config, args.credentials, args.subject_email, args.opa_path)),
                "Offline report mode cannot use live assessment options")
        report = args.from_report
    else:
        args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A unique directory prevents a failed run from reusing old evidence.
        root = Path(tempfile.mkdtemp(prefix="run-", dir=args.output_dir)).resolve()
        cmd = [args.scuba, "gws", "--quiet", "--outputpath", str(root),
               "--outjsonfilename", "ScubaResults"]
        for name, value in (("--config", args.scuba_config), ("--credentials", args.credentials),
                            ("--customerid", customer), ("--subjectemail", args.subject_email),
                            ("--opapath", args.opa_path)):
            if value:
                cmd.extend([name, str(value)])
        if args.baselines:
            cmd.extend(["--baselines", *args.baselines])
        try:
            result = subprocess.run(cmd, stdout=sys.stderr, check=False)
        except FileNotFoundError:
            raise Error("Install ScubaGoggles and OPA, or supply --from-report PATH") from None
        require(result.returncode == 0, f"ScubaGoggles exited {result.returncode}. See {root}")
        reports = [p for p in root.rglob("ScubaResults*.json") if p.is_file()]
        require(len(reports) == 1, f"Expected one new ScubaResults JSON under {root}")
        report = reports[0]

    parsed = parse_report(report, customer, args.baselines)
    counts = parsed["counts"]
    gates = {"never": (), "fail": ("fail",), "warning": ("fail", "warning"),
             "review": ("fail", "warning", "manual", "omitted", "disputed")}
    if counts["error"]:
        return parsed, 1
    return parsed, 2 if any(counts[k] for k in gates[args.fail_on]) else 0
