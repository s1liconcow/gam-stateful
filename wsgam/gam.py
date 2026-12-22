"""GAM 7 boundary. Only this module constructs directory commands."""
import csv
import io
import re
import subprocess
from dataclasses import dataclass

from .data import Error, require
from .model import CUSTOMER, KINDS, ROLES, SETTINGS, address, validate

USER_FIELDS = "primaryEmail,id,givenName,familyName,orgUnitPath,suspended"
GROUP_FIELDS = "email,id,name,description,directMembersCount"
OU_FIELDS = "orgUnitPath,orgUnitId,description"
FLAGS = {"given_name": "firstname", "family_name": "lastname", "org_unit": "ou",
         "suspended": "suspended", "description": "description", "name": "name"}
NOUN = {"org_units": "org", "users": "user", "groups": "group"}


@dataclass
class Inventory:
    config: dict
    ids: dict


def rows(data, label, required):
    reader = csv.reader(io.StringIO(data.lstrip("\ufeff"), newline=""), strict=True)
    try:
        header = [k.strip().lower() for k in next(reader, [])]
        require(header and all(header) and len(set(header)) == len(header),
                f"GAM {label}: missing or duplicate CSV headers")
        for field in required:
            require(field in header, f"GAM {label}: missing CSV column {field}")
        for values in reader:
            if values == []:
                continue
            require(len(values) == len(header), f"GAM {label}: incomplete CSV row {reader.line_num}")
            yield dict(zip(header, values))
    except csv.Error as exc:
        raise Error(f"GAM {label}: invalid CSV: {exc}") from exc


def boolean(value, label):
    require(value.lower() in ("true", "false"), f"GAM {label}: expected true or false")
    return value.lower() == "true"


def arg(value):
    return str(value).lower() if isinstance(value, bool) else value


def command(change):
    """Translate only validated, freshly computed changes. No free-form commands."""
    action, kind, key = (change[x] for x in ("action", "kind", "key"))
    after = change["after"]
    if kind == "members":
        args = ["update", "group", key, action]
        if action != "remove":
            args.append(after.lower())
        return args + [change["member"]]
    args = [action, NOUN[kind], key]
    if action == "delete":
        return args + (["noactionifalias"] if kind == "groups" else [])
    for field, value in sorted(after.items()):
        if field == "settings":
            for name, setting in sorted(value.items()):
                args.extend([name, arg(setting)])
        else:
            args.extend([FLAGS[field], arg(value)])
    if action == "create":
        if kind == "users":
            args += ["password", "random", "changepassword", "on"]
        if kind == "groups":
            args += ["verifycreationretries", "10"]
    return args


class IncompleteMembership(Error):
    """A directory count and the membership listing were observed at different times."""


class GAM:
    def __init__(self, binary="gam", timeout=300):
        self.binary = binary
        self.timeout = timeout

    def run(self, *args):
        try:
            result = subprocess.run([self.binary, *args], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired:
            raise Error(f"GAM timed out during {' '.join(args[:2])}. Refresh before retrying.") from None
        # Provider output can contain generated passwords, member data and local paths.
        # Never echo raw command output in exceptions, logs, or saved plans.
        error = re.search(rb"(?im)^\s*(?:ERROR|WARNING|FATAL|Traceback)\b", result.stderr)
        require(result.returncode == 0 and not error,
                f"GAM {' '.join(args[:2])} returned an error or warning (exit {result.returncode}). "
                "Check GAM permissions, configuration and output directly.")
        return result.stdout.decode("utf-8-sig") if args[0] in ("info", "print") else ""

    def customer(self, expected=None):
        actual = self.run("info", "customerid").strip()
        require(CUSTOMER.fullmatch(actual), "GAM did not return a valid customer ID")
        require(expected is None or actual == expected,
                f"Customer mismatch: GAM returned {actual}, expected {expected}")
        return actual

    def read(self, config=None, *, kinds=KINDS, skip_members=False, skip_settings=False):
        """Read each required collection once. Limit settings/membership checks to managed groups."""
        export = config is None
        requested = {} if export else config.get("groups", {})
        if not export:
            kinds = set(KINDS).intersection(config)
            if any("org_unit" in spec for spec in config.get("users", {}).values()):
                kinds.add("org_units")
            if any("state" in spec for spec in config.get("org_units", {}).values()):
                kinds.add("users")
        cid = self.customer(None if export else config["customer_id"])
        data = {"version": 1, "customer_id": cid}
        ids = {kind: {} for kind in KINDS}
        seen = {kind: set() for kind in KINDS}

        def add(kind, key, uid, fields):
            require(key and uid.strip() and key not in ids[kind] and uid not in seen[kind],
                    f"GAM {kind}: missing or duplicate identity for {key!r}")
            ids[kind][key] = uid
            seen[kind].add(uid)
            data[kind][key] = fields

        if "org_units" in kinds:
            data["org_units"] = {}
            raw = self.run("print", "orgs", "fields", OU_FIELDS)
            for r in rows(raw, "orgs", ["orgunitpath", "orgunitid", "description"]):
                if r["orgunitpath"] != "/":
                    add("org_units", r["orgunitpath"], r["orgunitid"],
                        {"description": r["description"]})
        if "users" in kinds:
            data["users"] = {}
            raw = self.run("print", "users", "fields", USER_FIELDS)
            for r in rows(raw, "users", ["primaryemail", "id", "orgunitpath", "suspended"]):
                add("users", r["primaryemail"].lower(), r["id"], {
                    "given_name": r.get("name.givenname", r.get("givenname")),
                    "family_name": r.get("name.familyname", r.get("familyname")),
                    "suspended": boolean(r["suspended"], "suspended"),
                    "org_unit": r["orgunitpath"],
                })
        if "groups" in kinds:
            groups = data["groups"] = {}
            counts = {}
            settings = set(SETTINGS) if export and not skip_settings else {
                field for spec in requested.values() for field in spec.get("settings", {})
            }
            fields = ",".join([GROUP_FIELDS, *sorted(settings)])
            raw = self.run("print", "groups", "fields", fields)
            for r in rows(raw, "groups", GROUP_FIELDS.lower().split(",")):
                key = r["email"].lower()
                spec = requested.get(key, {})
                fields = {"name": r["name"], "description": r["description"]}
                add("groups", key, r["id"], fields)
                selected = settings if export else spec.get("settings", {})
                for field in sorted(selected):
                    value = r.get(field.lower(), r.get("settings." + field.lower()))
                    require(value, f"Missing {key} {field}. Check Groups Settings API or "
                                   "export with --skip-settings.")
                    fields.setdefault("settings", {})[field] = (
                        boolean(value, field) if SETTINGS[field] is bool else value.upper())
                if (export and not skip_members) or "members" in spec or "state" in spec:
                    require(r["directmemberscount"].isdigit(), f"Invalid member count for {key}")
                    counts[key] = int(r["directmemberscount"])
                    fields.update(membership="authoritative", members={})
            if counts:
                self.members(groups, counts)
        return Inventory(validate(data), ids)

    def members(self, groups, counts):
        raw = self.run("print", "group-members")
        for row in rows(raw, "group-members", ["group", "email", "role", "type"]):
            key = row["group"].lower()
            if key not in counts:
                continue
            require(row["type"].upper() in ("USER", "GROUP") and row["email"],
                    f"{key}: unsupported member type or missing email. Export with --skip-members "
                    "and manage members only for groups with named users and groups.")
            email = address(row["email"].lower(), key)
            role = row["role"].upper()
            members = groups[key]["members"]
            require(role in ROLES and email not in members,
                    f"{key}: invalid or duplicate membership for {email}")
            members[email] = role
        for key, count in counts.items():
            seen = len(groups[key]["members"])
            if seen != count:
                raise IncompleteMembership(f"{key}: incomplete membership data or recent change. "
                                           f"Expected {count}, saw {seen}. Retry after propagation.")

    def write(self, change, customer_id):
        self.customer(customer_id)
        self.run(*command(change))
