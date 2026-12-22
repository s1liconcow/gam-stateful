"""Bounded reconciliation checks and boundary regressions, all offline."""
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wsgam.audit import parse_report
from wsgam.data import Error, read, save
from wsgam.engine import build_plan, drift, snapshot
from wsgam.gam import Inventory, command, rows
from wsgam.model import validate

BASE = {"version": 1, "customer_id": "C123abc"}
GROUP = "team@example.org"
IDS = {"users": {}, "org_units": {}, "groups": {GROUP: "abc"}}


def roster(spec):
    return {**BASE, "groups": {GROUP: spec}}


class EngineTests(unittest.TestCase):
    def test_all_three_person_membership_transitions(self):
        people = ("a@x.net", "b@x.net", "c@x.net")
        levels = (None, "MEMBER", "MANAGER", "OWNER")
        rosters = [{p: r for p, r in zip(people, assignment) if r}
                   for assignment in itertools.product(levels, repeat=3)]
        cases = 0
        for old, wanted, mode in itertools.product(rosters, rosters, ("additive", "authoritative")):
            cases += 1
            actual = Inventory(roster({"members": old}), IDS)
            config = roster({"membership": mode, "members": wanted})
            plan = build_plan(config, actual, None)
            expected = dict(wanted)
            if mode == "additive":
                for p in people:
                    if p in old and p not in wanted:
                        expected[p] = old[p]
            had_owner = "OWNER" in old.values()
            self.assertEqual(bool(plan["blocked"]), had_owner and "OWNER" not in expected.values())
            if plan["blocked"]:
                continue
            observed = dict(old)
            touched = set()
            for c in plan["changes"]:
                key = c["member"]
                self.assertNotIn(key, touched)
                touched.add(key)
                self.assertEqual(c["before"], observed.get(key))
                self.assertEqual(c["destructive"],
                                 levels.index(c["before"]) > levels.index(c["after"]))
                if c["action"] == "remove":
                    del observed[key]
                else:
                    observed[key] = c["after"]
                if had_owner:
                    self.assertIn("OWNER", observed.values())
            self.assertEqual(observed, expected)
            after = Inventory(roster({"members": observed}), IDS)
            state = snapshot(config, after, None)
            self.assertFalse(build_plan(config, after, state)["changes"])
            self.assertFalse(drift(state, after)["changes"])
        self.assertEqual(cases, 8192)

    def test_invalid_config(self):
        bad = [
            {"users": {"me@example.org": {"suspended": 1}}},
            {"users": {"me@example.org": {"password": "oops"}}},
            {"users": {"me@example.org": {"state": "absent"}}},
            {"users": {"me@example.org,other@example.org": {}}},
            {"org_units": {"/": {}}}, {"org_units": {"/A/../B": {}}},
            {"org_units": {"/A": {"state": "absent"}, "/A/B": {}}},
            {"groups": {GROUP: {"members": {"foo@example.org": "ADMIN"}}}},
            {"groups": {GROUP: {"membership": "authoritative"}}},
            {"groups": {GROUP: {"settings": {"allowExternalMembers": "false"}}}},
            {"groups": {GROUP: {"settings": {"whoCanJoin": "YES"}}}},
            {"groups": {GROUP: {"members": {"a@x.net": "MEMBER"}},
                        "a@x.net": {"members": {GROUP: "MEMBER"}}}},
            {"users": {GROUP: {}}, "groups": {GROUP: {}}},
            {"groups": {GROUP: {"members": {GROUP: "MEMBER"}}}},
            {"groups": {GROUP: {"state": "absent", "name": "conflict"}}},
            {"groups": {"UPPER@x.net": {}}},
            {"customer_id": "my_customer"}, {"version": True},
        ]
        for case in bad:
            with self.subTest(case=case), self.assertRaises(Error):
                validate({**BASE, **case})

    def test_ou_parent_order_and_destination(self):
        inv = Inventory(BASE, IDS)
        desired = {**BASE, "org_units": {"/A/B": {}, "/A": {}},
                   "users": {"a@x.net": {"given_name": "A", "family_name": "B", "org_unit": "/A/B"}}}
        plan = build_plan(desired, inv, None)
        self.assertEqual([c["key"] for c in plan["changes"]], ["/A", "/A/B", "a@x.net"])
        self.assertFalse(plan["blocked"])
        del desired["org_units"]["/A"]
        self.assertTrue(build_plan(desired, inv, None)["blocked"])

    def test_unmanaged_delete_blocked(self):
        plan = build_plan(roster({"state": "absent"}), Inventory(roster({}), IDS), None)
        self.assertTrue(plan["blocked"])

    def test_command_scope_and_argument_boundaries(self):
        value = 'A & B $(echo hello); "name"'
        inv = Inventory(roster({"name": "old", "description": "keep", "members": {}}), IDS)
        p = build_plan(roster({"name": value}), inv, None)
        self.assertEqual(command(p["changes"][0]), ["update", "group", GROUP, "name", value])
        self.assertEqual(build_plan(roster({}), inv, None)["changes"], [])

    def test_bad_csv(self):
        for raw in ("", "email\n", "group,group\n", "group,email\nx\n",
                    'group,email\n"a,b\n', "group,email\n1,2,3"):
            with self.subTest(raw=raw), self.assertRaises(Error):
                list(rows(raw, "test", ["group", "email"]))

    def test_atomic_save_failure_preserves_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            save(path, BASE)
            with patch("wsgam.data.os.replace", side_effect=OSError("fault")), self.assertRaises(OSError):
                save(path, {"invalid": True})
            self.assertEqual(read(path), BASE)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_audit_errors_and_statuses(self):
        statuses = ["Pass", "Fail", "Warning", "No events found", "N/A", "Omitted",
                    "Error - Test results missing", "Incorrect result"]
        items = [{"Control ID": f"GWS.DEMO.1.{i}v1", "Result": v} for i, v in enumerate(statuses)]
        doc = {"MetaData": {"TenantId": "C123abc"}, "Results": {"demo": [{"Controls": items}]}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ScubaResults.json"
            save(path, doc)
            counts = parse_report(path)["counts"]
            self.assertEqual(counts["error"], 1)
            self.assertEqual(counts["manual"], 2)
            self.assertEqual(counts["disputed"], 1)
            items[0]["Result"] = "Unexpected"
            save(path, doc)
            with self.assertRaises(Error):
                parse_report(path)
