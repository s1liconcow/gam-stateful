#!/usr/bin/env python3
"""Strict subprocess fixture and offline demo tenant. No network or credentials."""
import csv
import json
import os
import sys
from pathlib import Path

DB = Path(os.environ["FAKE_TENANT"])
args = sys.argv[1:]
alice = "alice@example.org"
bob = "bob@example.org"
ops = "ops@example.org"
settings = dict(allowExternalMembers=False, whoCanJoin="INVITED_CAN_JOIN",
                whoCanViewGroup="ALL_MEMBERS_CAN_VIEW", whoCanViewMembership="ALL_MANAGERS_CAN_VIEW",
                whoCanPostMessage="ALL_MEMBERS_CAN_POST")


def initial():
    return {
        "customer": "C01fixture",
        "org": {"/Engineering": {"orgUnitId": "id:1", "description": 'Build, test\nand ship "apps"'}},
        "user": {
            alice: {"id": "101", "firstname": "Alïce", "lastname": "Rivera",
                    "suspended": False, "ou": "/Engineering"},
            bob: {"id": "102", "firstname": "Bob", "lastname": "Jones",
                  "suspended": False, "ou": "/"},
        },
        "group": {ops: {"id": "201", "name": "Ops", "description": "On-call",
                        **settings, "members": {alice: "OWNER", bob: "MEMBER"}}},
        "writes": [],
    }


def save():
    DB.write_text(json.dumps(d, indent=2) + "\n")


if not DB.exists():
    d = initial()
    save()
d = json.loads(DB.read_text())
if args == ["info", "customerid"]:
    print(d["customer"])
    sys.exit(0)

if args[0] == "print":
    problem = os.getenv("FAKE_PROBLEM", "")
    if problem == "warning":
        print("WARNING: Access denied", file=sys.stderr)
    out = csv.writer(sys.stdout)
    if args[1] == "orgs":
        assert args[2:] == ["fields", "orgUnitPath,orgUnitId,description"]
        out.writerow(["orgUnitId", "orgUnitPath", "description"])
        for key, row in d["org"].items():
            out.writerow([row["orgUnitId"], key, row["description"]])
    elif args[1] == "users":
        assert args[2:] == ["fields", "primaryEmail,id,givenName,familyName,orgUnitPath,suspended"]
        out.writerow(["primaryEmail", "id", "name.givenName", "name.familyName",
                      "orgUnitPath", "suspended"])
        for key, row in d["user"].items():
            out.writerow([key, row["id"], row["firstname"], row["lastname"],
                          row["ou"], str(row["suspended"]).upper()])
    elif args[1] == "groups":
        assert args[2] == "fields" and len(args) == 4
        fields = args[3].split(",")
        assert fields[:5] == ["email", "id", "name", "description", "directMembersCount"]
        out.writerow(fields)
        for key, row in d["group"].items():
            out.writerow([key, row["id"], row["name"], row["description"], len(row["members"])]
                         + [row[k] for k in fields[5:]])
    elif args[1] == "group-members":
        assert len(args) == 2
        out.writerow(["group", "id", "role", "email", "type", "status"])
        for key, row in d["group"].items():
            for email, role in row["members"].items():
                if problem == "partial" and email == alice:
                    continue
                kind = "GROUP" if email in d["group"] else "USER"
                if problem == "customer":
                    email, kind = "", "CUSTOMER"
                out.writerow([key, "123", role, email, kind, "ACTIVE"])
    else:
        raise ValueError(args)
    sys.exit(0)

action, kind, key, *tail = args
step = str(len(d["writes"]) + 1)
if os.getenv("FAIL_BEFORE") == step:
    sys.exit("Synthetic denial")
d["writes"].append(args)
if os.getenv("SILENT_DROP") == step:
    save()
    sys.exit(0)
table = d[kind]
if action == "delete":
    assert kind in ("org", "group")
    assert tail == (["noactionifalias"] if kind == "group" else [])
    del table[key]
elif kind == "group" and action == "update" and tail[0] in ("add", "remove", "update"):
    members = table[key]["members"]
    email = tail[-1]
    if tail[0] == "remove":
        assert len(tail) == 2
        del members[email]
    else:
        assert (email in members) == (tail[0] == "update")
        assert len(tail) == 3 and tail[1] in ("owner", "manager", "member")
        members[email] = tail[1].upper()
else:
    assert len(tail) % 2 == 0
    fields = dict(zip(tail[::2], tail[1::2]))
    for flag in ("suspended", "allowExternalMembers"):
        if flag in fields:
            assert fields[flag] in ("true", "false")
            fields[flag] = fields[flag] == "true"
    if action == "create":
        assert key not in table
        if kind == "org":
            assert (key.rpartition("/")[0] or "/") in ("/", *d["org"])
            table[key] = dict(orgUnitId="id:new" + step, description="")
        elif kind == "user":
            assert fields.pop("password") == "random"
            assert fields.pop("changepassword") == "on"
            print("generated-password-do-not-echo")
            table[key] = dict(id="user" + step, suspended=False, ou="/")
        elif kind == "group":
            assert fields.pop("verifycreationretries") == "10"
            table[key] = dict(id="group" + step, name=key, description="", members={}, **settings)
    else:
        assert action == "update"
    if "ou" in fields:
        assert fields["ou"] in ("/", *d["org"])
    table[key].update(fields)
save()
if os.getenv("FAIL_AFTER") == step:
    sys.exit("Synthetic lost response")
