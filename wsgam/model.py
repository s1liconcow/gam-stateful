"""Desired state schema. The same validation runs on export and stored baselines."""
import re
from graphlib import CycleError, TopologicalSorter

from .data import Error, require

KINDS = ("org_units", "users", "groups")
ROLES = ("MEMBER", "MANAGER", "OWNER")
SETTINGS = {
    "allowExternalMembers": bool,
    "whoCanJoin": ("ANYONE_CAN_JOIN", "ALL_IN_DOMAIN_CAN_JOIN", "INVITED_CAN_JOIN",
                   "CAN_REQUEST_TO_JOIN"),
    "whoCanPostMessage": ("NONE_CAN_POST", "ALL_MANAGERS_CAN_POST", "ALL_MEMBERS_CAN_POST",
                          "ALL_OWNERS_CAN_POST", "ALL_IN_DOMAIN_CAN_POST", "ANYONE_CAN_POST"),
    "whoCanViewGroup": ("ANYONE_CAN_VIEW", "ALL_IN_DOMAIN_CAN_VIEW", "ALL_MEMBERS_CAN_VIEW",
                        "ALL_MANAGERS_CAN_VIEW", "ALL_OWNERS_CAN_VIEW"),
    "whoCanViewMembership": ("ALL_IN_DOMAIN_CAN_VIEW", "ALL_MEMBERS_CAN_VIEW",
                             "ALL_MANAGERS_CAN_VIEW", "ALL_OWNERS_CAN_VIEW"),
}
FIELDS = {
    "org_units": {"description"},
    "users": {"given_name", "family_name", "org_unit", "suspended"},
    "groups": {"name", "description", "settings", "members", "membership"},
}
EMAIL = re.compile(r"[a-z0-9_+!#$%&'*=?^{}~-][a-z0-9.!#$%&'*+_=?^{}~-]*@"
                   r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
CUSTOMER = re.compile(r"C[A-Za-z0-9]{3,63}")


def obj(value, where, allowed=None):
    require(isinstance(value, dict), f"{where} must be an object")
    if allowed is not None:
        unknown = set(value) - allowed
        require(not unknown, f"{where}: unknown fields {sorted(unknown)}")
    return value


def address(value, where):
    require(isinstance(value, str) and EMAIL.fullmatch(value) and ".." not in value
            and len(value) <= 254 and ".@" not in value and not value.startswith("-"),
            f"{where}: expected one lowercase email address, got {value!r}")
    return value


def text(value, where, empty=False):
    require(isinstance(value, str) and (empty or value.strip()) and
            not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", value),
            f"{where}: expected a valid string")
    return value


def ou(value, where, root=True):
    text(value, where)
    if root and value == "/":
        return
    require(value.startswith("/") and all(p.strip() == p and p not in ("", ".", "..")
            for p in value[1:].split("/")) and not any(c in value for c in ",\r\n\t"),
            f"{where}: invalid organizational unit path {value!r}")


def parent(path):
    return path.rpartition("/")[0] or "/"


def validate_group(spec, where):
    for name, value in obj(spec.get("settings", {}), where + ".settings", SETTINGS.keys()).items():
        allowed = SETTINGS[name]
        ok = type(value) is bool if allowed is bool else value in allowed
        require(ok, f"{where}.settings.{name}: expected {allowed}, got {value!r}")
    if "membership" in spec:
        require("members" in spec and spec["membership"] in ("additive", "authoritative"),
                f"{where}: membership needs members and must be additive or authoritative")
    for member, role in obj(spec.get("members", {}), where + ".members").items():
        address(member, where)
        require(role in ROLES, f"{where}: invalid role for {member}, expected {ROLES}")


def validate(config):
    obj(config, "config", {"version", "customer_id", *KINDS})
    require(type(config.get("version")) is int and config["version"] == 1, "Expected version 1")
    cid = config.get("customer_id")
    require(isinstance(cid, str) and CUSTOMER.fullmatch(cid),
            "Expected customer_id from 'gam info customerid'")
    for kind in KINDS:
        for key, spec in obj(config.get(kind, {}), kind).items():
            where = f"{kind}[{key!r}]"
            if kind == "org_units":
                ou(key, where, root=False)
            else:
                address(key, where)
            if kind != "users" and spec == {"state": "absent"}:
                continue
            obj(spec, where, FIELDS[kind])
            for field, value in spec.items():
                if field == "suspended":
                    require(type(value) is bool, f"{where}: suspended must be a boolean")
                elif field == "org_unit":
                    ou(value, where)
                elif field not in ("members", "membership", "settings"):
                    text(value, where + "." + field, empty=field == "description")
            if kind == "groups":
                validate_group(spec, where)

    groups, users, ous = (config.get(k, {}) for k in ("groups", "users", "org_units"))
    clashes = groups.keys() & users.keys()
    require(not clashes, f"Address used by both a user and a group: {sorted(clashes)}")
    retiring = {k for k, v in ous.items() if v.get("state") == "absent"}
    for key, spec in {**ous, **users}.items():
        if "state" not in spec:
            target = parent(key) if key.startswith("/") else spec.get("org_unit", "/")
            require(target not in retiring, f"{key}: references retiring OU {target}")

    graph = TopologicalSorter()
    for email, spec in groups.items():
        for member, role in spec.get("members", {}).items():
            if member in groups:
                require("state" not in groups[member], f"{email}: retiring group {member} is a member")
                require(role == "MEMBER", f"Nested group {member} requires MEMBER role")
                graph.add(email, member)
    try:
        graph.prepare()
    except CycleError as exc:
        raise Error("Group membership cycle: " + " -> ".join(exc.args[1])) from None
    return config
