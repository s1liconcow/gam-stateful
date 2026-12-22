"""Command-line interface and stable machine-readable exit conventions."""
import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, audit, operations
from .config import DEFAULTS, convert, discover, load_config
from .data import Error, lock, require, save
from .engine import drift
from .gam import GAM
from .model import KINDS


def options(parser):
    parser.add_argument("--config", type=Path, default=argparse.SUPPRESS,
                        help="desired YAML or JSON file (default workspace.yaml)")
    parser.add_argument("--state", type=Path, default=argparse.SUPPRESS,
                        help="state file (.workspace/state.json beside the config)")
    parser.add_argument("--gam", default=argparse.SUPPRESS, help="GAM executable or path ($GAM)")
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="write structured JSON to stdout")


def parser():
    p = argparse.ArgumentParser(prog="workspace", allow_abbrev=False,
                                description="Manage a Google Workspace directory through GAM.")
    p.add_argument("--version", action="version", version=f"workspace {__version__}")
    options(p)
    sub = p.add_subparsers(dest="cmd", required=True)

    def command(name, purpose):
        q = sub.add_parser(name, help=purpose, description=purpose, allow_abbrev=False)
        options(q)
        return q

    ex = command("export", "Import live directory objects into config and state")
    ex.add_argument("--force", action="store_true", help="back up and replace existing files")
    ex.add_argument("--resources", nargs="+", choices=KINDS, default=KINDS)
    ex.add_argument("--skip-members", action="store_true", help="omit group membership")
    ex.add_argument("--skip-settings", action="store_true", help="omit Groups Settings API fields")
    command("validate", "Check configuration offline")
    conversion = command("convert", "Convert the local configuration to YAML or JSON offline")
    conversion.add_argument("-o", "--out", type=Path, required=True,
                            help="new .yaml, .yml or .json file (never overwritten)")
    plan = command("plan", "Compare desired fields with a fresh GAM inventory")
    plan.add_argument("-o", "--out", type=Path, help="save a reviewed JSON plan")
    plan.add_argument("--detailed-exitcode", action="store_true", help="exit 2 for pending changes")
    apply = command("apply", "Recheck, execute and verify a plan")
    apply.add_argument("plan_file", type=Path, nargs="?", help="optional plan saved by plan --out")
    apply.add_argument("--yes", "-y", action="store_true", help="approve without a prompt")
    apply.add_argument("--allow-destructive", action="store_true",
                       help="allow deletion, suspension, member removal and role demotion")
    apply.add_argument("--verify-retries", default=4, type=int, choices=range(9), metavar="0..8",
                       help="read-back retries for eventual consistency (default 4)")
    dr = command("drift", "Compare the saved baseline with GAM, ignoring pending config edits")
    dr.add_argument("--include-unmanaged", action="store_true",
                    help="include untracked objects in managed resource classes")
    au = command("audit", "Run ScubaGoggles or evaluate an existing ScubaResults report")
    au.add_argument("--from-report", type=Path, help="read final ScubaResults JSON offline")
    au.add_argument("--output-dir", type=Path, default=Path(".workspace/audits"))
    au.add_argument("--scuba", default=os.environ.get("SCUBAGOGGLES", "scubagoggles"))
    au.add_argument("--scuba-config", type=Path, help="native ScubaGoggles YAML config")
    au.add_argument("--credentials", type=Path, help="OAuth or service account file path")
    au.add_argument("--subject-email", help="delegated user for service accounts")
    au.add_argument("--opa-path", type=Path, help="folder containing OPA")
    au.add_argument("--baselines", nargs="+", help="ScubaGoggles product abbreviations")
    au.add_argument("--fail-on", choices=("never", "fail", "warning", "review"), default="fail",
                    help="exit 2 on matching results or worse. Assessment errors always exit 1")
    return p


def print_fields(before, after, path=""):
    """Keep one changed field per line, even for nested group settings."""
    if isinstance(before, dict) or isinstance(after, dict):
        old, new = before or {}, after or {}
        for key in sorted(old.keys() | new.keys()):
            print_fields(old.get(key), new.get(key), f"{path}.{key}" if path else key)
        return
    label = path or "value"
    if before is None:
        print(f"    + {label} = {json.dumps(after)}")
    elif after is None:
        print(f"    - {label} = {json.dumps(before)}")
    else:
        print(f"    {label} = {json.dumps(before)} -> {json.dumps(after)}")


def print_diff(data, title):
    print(f"{title}   {data['customer_id']}   state #{data['serial']}")
    for c in data["changes"]:
        kind = c["kind"]
        target = c["key"]
        if "member" in c:
            target += " / " + c["member"]
        risk = " [destructive]" if c.get("destructive") else ""
        print(f"  {c['action']:10} {kind:10} {target}{risk}")
        print_fields(c["before"], c["after"], "role" if "member" in c else "")
    for k in ("adopt", "release"):
        for resource in data.get(k, []):
            print(f"  State - {k} " + resource.replace("org_units//", "org_units/", 1))
    for reason in data.get("blocked", []):
        print(f"  BLOCKED   {reason}")
    count = len(data["changes"])
    note = " + update managed state" if data.get("state_change") else ""
    print(f"{count} remote change{'s' if count != 1 else ''}{note}")


def display(cmd, data):
    if cmd in ("plan", "drift"):
        print_diff(data, cmd.capitalize())
    elif cmd == "audit":
        print(f"ScubaGoggles   {data['customer_id']}   {data['source']}")
        print("   ".join(f"{n} {k}" for k, n in data["counts"].items()))
        for row in data["controls"]:
            if row["category"] != "pass":
                title = row["requirement"].encode("unicode_escape").decode("ascii")
                print(f"  {row['category']:10} {row['id']}  {title}")
    elif cmd == "apply":
        n = data["applied"]
        print(f"Verified {n} remote change{'s' if n != 1 else ''}. State #{data['serial']}.")
    elif cmd == "validate":
        print(f"Valid config for {data['customer_id']}.")
    elif cmd == "convert":
        print(f"Wrote {data['config']} for {data['customer_id']}.")
    elif cmd == "export":
        print(f"Imported {data['customer_id']} into {data['config']} and {data['state']}")
        print("   ".join(f"{n} {k}" for k, n in data["counts"].items()))


def execute(args):
    cmd = args.cmd
    if cmd == "convert":
        require(args.out.resolve() != args.state.resolve(), "Config output cannot be the state file")
        return convert(args.config, args.out), 0
    if cmd == "validate":
        cfg = load_config(args.config)
        return {"valid": True, "customer_id": cfg["customer_id"]}, 0
    if cmd == "audit":
        customer = None
        if args.config.exists() or args.explicit_config:
            customer = load_config(args.config)["customer_id"]
        if args.state.exists() or args.explicit_state:
            state = operations.load_state(args.state)
            require(state, f"Missing state file {args.state}")
            tenant = state["managed"]["customer_id"]
            require(not customer or customer == tenant, "Config and state customers disagree")
            customer = tenant
        return audit.run(args, customer)

    operations.check_paths(args)
    gam = GAM(args.gam)
    with lock(args.lock):
        if cmd == "export":
            return operations.export(args, gam), 0
        if cmd == "drift":
            state = operations.load_state(args.state)
            require(state, "Drift requires a baseline. Run export or apply first.")
            result = drift(state, gam.read(state["managed"]), args.include_unmanaged)
            return result, 2 if result["changes"] else 0
        prepared = operations.prepare(args, gam)
        if cmd == "plan":
            result = prepared[-1]
            if args.out:
                save(args.out, result)
            pending = result["changes"] or result["state_change"]
            status = 1 if result["blocked"] else 2 if args.detailed_exitcode and pending else 0
            return result, status

        def review(plan):
            if not args.json:
                print_diff(plan, "Apply")

        return operations.apply(args, gam, prepared, review), 0


def main(argv=None):
    args = parser().parse_args(argv)
    args.explicit_config = hasattr(args, "config")
    args.explicit_state = hasattr(args, "state")
    args.gam = getattr(args, "gam", os.environ.get("GAM", "gam"))
    args.json = getattr(args, "json", False)
    mask = os.umask(0o077)
    try:
        if not args.explicit_config:
            args.config = DEFAULTS[0] if args.cmd == "drift" else discover()
        args.state = getattr(args, "state", args.config.parent / ".workspace/state.json")
        data, code = execute(args)
        if args.json:
            print(json.dumps(data, sort_keys=True))
        else:
            display(args.cmd, data)
        return code
    except (Error, OSError, UnicodeError, EOFError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"workspace: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Re-plan before retrying an apply.", file=sys.stderr)
        return 130
    finally:
        os.umask(mask)
