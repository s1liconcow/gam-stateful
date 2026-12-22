"""Production executable, real subprocesses and disk, synthetic GAM/SCuBA providers."""
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = Path(os.environ.get("WORKSPACE_BIN", ROOT / "bin/workspace")).resolve()
ALICE, BOB, OPS = ("alice@example.org", "bob@example.org", "ops@example.org")


class CLIFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.tenant = self.dir / "tenant.json"
        self.config = self.dir / "workspace.json"
        self.state = self.dir / ".workspace/state.json"
        self.report = ROOT / "examples/ScubaResults_demo.json"
        self.env = dict(os.environ, GAM=str(ROOT / "tests/fake_gam.py"),
                        SCUBAGOGGLES=str(ROOT / "tests/fake_scuba.py"),
                        FAKE_TENANT=str(self.tenant))

    @staticmethod
    def read(path):
        return json.loads(path.read_text())

    def edit(self, path, mutate):
        data = self.read(path)
        mutate(data)
        path.write_text(json.dumps(data))

    def cmd(self, *argv, code=0, **env):
        result = subprocess.run([sys.executable, BIN, "--json", *argv], cwd=self.dir,
                                env={**self.env, **env}, stdin=subprocess.DEVNULL, timeout=25,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, code, (argv, result.stdout, result.stderr))
        self.assertNotIn("generated-password", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return json.loads(result.stdout)

    def apply(self, *argv, **opts):
        return self.cmd("apply", "--yes", "--verify-retries", "0", *argv, **opts)


class Workflow(CLIFixture):
    def cmd(self, *argv, **options):
        # Keep the original suite exercising legacy JSON imports and auto-discovery.
        if argv[0] == "export" and "--config" not in argv:
            argv = (*argv, "--config", "workspace.json")
        return super().cmd(*argv, **options)

    def roster(self, data):
        return data["groups"][OPS]["members"]

    def test_full_example_round_trip(self):
        self.cmd("export")
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.read(self.config)["org_units"]["/Engineering"]["description"],
                         'Build, test\nand ship "apps"')
        self.assertEqual(self.cmd("plan")["changes"], [])
        self.config.write_bytes((ROOT / "examples/workspace.json").read_bytes())
        self.cmd("validate", GAM="/missing")
        plan = self.cmd("plan", "--out", "review.wsplan", "--detailed-exitcode", code=2)
        self.assertEqual(len(plan["changes"]), 8)
        self.assertEqual(self.read(self.tenant)["writes"], [])
        self.assertEqual(self.apply("review.wsplan")["applied"], 8)
        self.assertEqual(self.cmd("drift")["changes"], [])
        self.assertEqual(self.cmd("plan")["changes"], [])
        self.assertEqual(self.apply()["serial"], 2)
        self.assertEqual(len(self.read(self.tenant)["writes"]), 8)
        self.assertNotIn("password", self.state.read_text().lower())
        self.assertEqual(self.read(self.state.with_suffix(".json.bak"))["serial"], 1)

    def test_offline_validation_and_bad_input(self):
        for contents in ['{"version":1,"version":1}', '[]', 'null', '{"customer_id":NaN}',
                         '{"version":1, "customer_id":"C123", "users":{"a@b.org":{"admin":true}}}']:
            self.config.write_text(contents)
            self.cmd("validate", code=1)
        self.assertFalse(self.tenant.exists())
        self.assertFalse(self.state.exists())
        self.cmd("drift", code=1)

    def test_export_guard_and_tenant_pin(self):
        self.cmd("export", "--resources", "groups", "--skip-settings", "--skip-members")
        original = self.read(self.config)
        self.assertNotIn("members", original["groups"][OPS])
        self.assertNotIn("users", original)
        self.cmd("export", code=1)
        self.cmd("export", "--force")
        self.assertEqual(self.read(self.dir / "workspace.json.bak"), original)
        self.edit(self.tenant, lambda db: db.update(customer="C02other"))
        for args in [("export", "--force"), ("plan",), ("apply", "--yes"), ("drift",)]:
            self.cmd(*args, code=1)
        self.assertEqual(self.read(self.tenant)["writes"], [])

    def test_partial_results_do_not_import(self):
        for problem in ("customer", "warning", "partial"):
            self.cmd("export", code=1, FAKE_PROBLEM=problem)
            self.assertFalse(self.state.exists())
            self.assertFalse(self.config.exists())
        self.cmd("export", "--skip-members", FAKE_PROBLEM="customer")

    def test_pending_change_independent_from_drift(self):
        self.cmd("export")
        state = self.state.read_bytes()
        self.edit(self.config, lambda c: c["users"][ALICE].update(given_name="Jamie"))
        self.assertEqual(self.cmd("drift")["changes"], [])
        self.edit(self.tenant, lambda d: d["group"][OPS].update(allowExternalMembers=True))
        self.edit(self.tenant, lambda d: d["group"][OPS]["members"].update({"bad@example.net": "MEMBER"}))
        self.config.write_text("bad config")
        changes = self.cmd("drift", code=2)["changes"]
        self.assertEqual(changes[0]["after"]["settings"], {"allowExternalMembers": True})
        self.assertEqual(changes[1]["action"], "added")
        self.assertEqual(self.state.read_bytes(), state)

    def test_missing_object_cannot_be_recreated_implicitly(self):
        self.cmd("export")
        self.edit(self.tenant, lambda d: d["user"].pop(BOB))
        self.assertEqual(self.cmd("drift", code=2)["changes"][0]["action"], "missing")
        self.assertTrue(self.cmd("plan", code=1)["blocked"])
        self.apply("--allow-destructive", code=1)
        self.assertEqual(self.read(self.tenant)["writes"], [])

    def test_replacement_cannot_be_deleted(self):
        self.cmd("export")
        self.edit(self.tenant, lambda d: d["group"][OPS].update(id="new-uid"))
        self.assertEqual(self.cmd("drift", code=2)["changes"][0]["action"], "replaced")
        self.edit(self.config, lambda c: c["groups"].update({OPS: {"state": "absent"}}))
        self.apply("--allow-destructive", code=1)
        self.assertEqual(self.read(self.tenant)["writes"], [])

    def test_stale_modified_and_replayed_plan(self):
        self.cmd("export")
        self.edit(self.config, lambda c: c["users"][BOB].update(given_name="Robert"))
        self.cmd("plan", "--out", "p")
        self.edit(self.config, lambda c: c["users"][BOB].update(given_name="Rob"))
        self.apply("p", code=1)
        self.cmd("plan", "--out", "p")
        self.edit(self.tenant, lambda d: d["user"][BOB].update(lastname="Smith"))
        self.apply("p", code=1)
        self.cmd("plan", "--out", "p")
        self.edit(self.dir / "p", lambda p: p["changes"][0].update(action="delete"))
        self.apply("p", code=1)
        self.assertEqual(self.read(self.tenant)["writes"], [])
        self.cmd("plan", "--out", "p")
        self.apply("p")
        self.apply("p", code=1)

    def test_revoke_guard_and_fail_closed_handoff(self):
        self.cmd("export")
        self.edit(self.config, lambda c: self.roster(c).pop(ALICE))
        self.cmd("plan", code=1)
        self.edit(self.config, lambda c: self.roster(c).update({BOB: "OWNER"}))
        self.apply(code=1)
        self.assertEqual(self.read(self.tenant)["writes"], [])
        self.apply("--allow-destructive", SILENT_DROP="1", code=1)
        self.assertEqual(len(self.read(self.tenant)["writes"]), 1)
        self.assertEqual(self.read(self.tenant)["group"][OPS]["members"][ALICE], "OWNER")
        self.assertEqual(self.read(self.state)["serial"], 1)
        self.assertEqual(self.apply("--allow-destructive")["applied"], 2)
        self.assertEqual(self.read(self.tenant)["group"][OPS]["members"], {BOB: "OWNER"})

    def test_deletion_and_release_require_explicit_intent(self):
        self.cmd("export")
        self.edit(self.config, lambda c: c["users"].pop(BOB))
        self.assertEqual(self.apply()["applied"], 0)
        self.assertIn(BOB, self.read(self.tenant)["user"])
        self.assertEqual(self.cmd("drift", "--include-unmanaged", code=2)["changes"][0]["key"], BOB)
        self.edit(self.config, lambda c: c["groups"].update({OPS: {"state": "absent"}}))
        self.apply(code=1)
        self.apply("--allow-destructive")
        self.assertNotIn(OPS, self.read(self.tenant)["group"])
        self.assertEqual(self.apply()["applied"], 0)

    def test_partial_failure_and_lost_reply_resume(self):
        self.cmd("export")
        self.config.write_bytes((ROOT / "examples/workspace.json").read_bytes())
        baseline = self.state.read_bytes()
        self.apply(FAIL_BEFORE="3", code=1)
        self.assertEqual(self.state.read_bytes(), baseline)
        self.assertEqual(len(self.read(self.tenant)["writes"]), 2)
        self.apply(FAIL_AFTER="4", code=1)
        self.assertEqual(self.state.read_bytes(), baseline)
        self.assertEqual(len(self.read(self.tenant)["writes"]), 4)
        journal = self.dir / ".workspace/state.json.journal"
        self.assertTrue(journal.exists())
        self.assertEqual(self.apply()["applied"], 4)
        self.assertFalse(journal.exists())
        self.assertEqual(len(self.read(self.tenant)["writes"]), 8)
        self.assertEqual(self.cmd("drift")["changes"], [])

    def test_first_apply_additive_and_suspension(self):
        self.config.write_text(json.dumps({"customer_id": "C01fixture", "version": 1,
            "groups": {OPS: {"members": {BOB: "MANAGER"}}}, "users": {BOB: {"suspended": True}}}))
        self.cmd("apply", "--allow-destructive", code=1)
        self.apply(code=1)
        self.apply("--allow-destructive")
        db = self.read(self.tenant)
        self.assertEqual(db["group"][OPS]["members"], {ALICE: "OWNER", BOB: "MANAGER"})
        self.assertTrue(db["user"][BOB]["suspended"])
        self.assertEqual(self.cmd("drift")["changes"], [])

    def test_collisions_lock_and_corrupt_state(self):
        self.cmd("export")
        with self.state.with_suffix(".json.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertIn("locked", self.apply(code=1)["error"])
        self.cmd("plan", "--out", "workspace.json", code=1)
        self.cmd("plan", "--out", self.state, code=1)
        self.edit(self.state, lambda s: s.update(serial=100))
        self.assertIn("checksum", self.apply(code=1)["error"])
        self.assertEqual(self.read(self.tenant)["writes"], [])

    def test_audit_offline_and_live(self):
        self.cmd("audit", "--from-report", self.report, code=2, SCUBAGOGGLES="/missing")
        self.assertFalse(self.tenant.exists())
        self.cmd("export")
        out = self.cmd("audit", "--baselines", "groups", "--fail-on", "never",
                       "--scuba-config", "demo.yaml")
        self.assertEqual(out["counts"]["fail"], 1)
        directory = Path(out["source"]).parent
        argv = self.read(directory / "argv.json")
        self.assertEqual(argv[argv.index("--customerid") + 1], "C01fixture")
        self.assertIn("demo.yaml", argv)
        self.assertTrue((directory / "BaselineReports.html").exists())
        self.cmd("audit", code=1, NO_REPORT="1")
        self.cmd("audit", code=1, SCUBA_ERROR="1")
        self.cmd("audit", "--from-report", self.report, "--baselines", "gmail", code=1)
        self.assertEqual(self.read(self.tenant)["writes"], [])

    def test_audit_rejects_invalid_and_other_tenant(self):
        self.cmd("export")
        broken = self.dir / "result.json"
        doc = self.read(self.report)
        doc["MetaData"]["TenantId"] = "C999different"
        for payload in [doc, {"Results": {}}, [], {"MetaData": {"TenantId": "C01fixture"},
                                                   "Results": {"drive": []}}]:
            broken.write_text(json.dumps(payload))
            self.cmd("audit", "--from-report", broken, code=1)

    def test_settings_only_scope_and_logical_release(self):
        self.cmd("export")
        def shrink(c):
            del c["groups"][OPS]["settings"]["whoCanViewGroup"]
            c["groups"][OPS]["membership"] = "additive"
            c["groups"][OPS]["settings"]["whoCanPostMessage"] = "ALL_OWNERS_CAN_POST"
        self.edit(self.config, shrink)
        plan = self.cmd("plan")
        self.assertIn("groups/" + OPS + " [settings.whoCanViewGroup]", plan["release"])
        self.assertIn("groups/" + OPS + " [members.*]", plan["release"])
        self.assertEqual(len(plan["changes"]), 1)
        self.apply()
        self.assertEqual(self.read(self.tenant)["writes"],
                         [["update", "group", OPS, "whoCanPostMessage", "ALL_OWNERS_CAN_POST"]])
        self.edit(self.tenant, lambda db: db["group"][OPS].update(whoCanViewGroup="ANYONE_CAN_VIEW"))
        self.assertEqual(self.cmd("drift")["changes"], [])

    def test_empty_ou_and_guarded_retirement(self):
        self.cmd("export")
        self.edit(self.config, lambda c: c["org_units"].update({"/Empty": {"description": "Sandbox"}}))
        self.apply()
        self.edit(self.config, lambda c: c["org_units"].update({"/Empty": {"state": "absent"}}))
        self.apply(code=1)
        self.apply("--allow-destructive")
        self.assertNotIn("/Empty", self.read(self.tenant)["org"])
        def unsafe(c):
            del c["users"]
            c["org_units"]["/Engineering"] = {"state": "absent"}
        self.edit(self.config, unsafe)
        self.assertIn("empty this OU", self.apply("--allow-destructive", code=1)["error"])

    def test_readback_required_and_lost_final_reply(self):
        self.cmd("export")
        self.edit(self.config, lambda c: c["groups"][OPS].update(description="new"))
        self.apply(code=1, SILENT_DROP="1")
        self.assertEqual(self.read(self.state)["serial"], 1)
        self.apply(code=1, FAIL_AFTER="2")
        self.assertEqual(self.read(self.state)["serial"], 1)
        self.assertEqual(self.apply()["applied"], 0)
        self.assertEqual(self.read(self.state)["serial"], 2)
        self.assertEqual(self.cmd("drift")["changes"], [])
