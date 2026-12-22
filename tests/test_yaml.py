"""Configuration equivalence, strict parsing and cross-file plan checks."""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from tests.test_workflow import BIN, CLIFixture, OPS, ROOT
from wsgam.config import load_config, parse_yaml, render
from wsgam.data import Error

EXAMPLES = ROOT / "examples"
BASE = "version: 1\ncustomer_id: C01fixture\n"


class YAMLTests(unittest.TestCase):
    def test_examples_equivalent(self):
        legacy = load_config(EXAMPLES / "workspace.json")
        single = load_config(EXAMPLES / "workspace.yaml")
        split = load_config(EXAMPLES / "teams/workspace.yaml")
        self.assertEqual(single, legacy)
        self.assertEqual(split, legacy)
        self.assertEqual(render(split, Path("all.yaml")), (EXAMPLES / "workspace.yaml").read_bytes())

    def test_text_values_and_safe_booleans(self):
        for value in ("No", "Off", "yes", "2026-01-01", "00123", "2:45"):
            self.assertEqual(parse_yaml(f"name: {value}", "config")["name"], value)
        for value in ('', "Null", "true", "false", "0", "123", "No", "# important",
                      "Line one\nLine two\n", "déjà vu", "Hi\tteam!", "a: team", "\r\n", "\u2028"):
            with self.subTest(value=value):
                config = dict(version=1, customer_id="C01fixture",
                              groups={OPS: {"description": value, "members": {}}})
                self.assertEqual(config, parse_yaml(render(config, Path("demo.yaml")), "demo.yaml"))

    def test_unsafe_constructs_and_duplicate_keys(self):
        for data in ["a: 1\na: 2", "a: &ref [1]\nb: *ref", "a: *missing", "a: !include file",
                     "a: !!python/object:unknown {}", "a: {<<: {name: x}}", "a: !!bool yes",
                     "a: 1\n---\nb: 2", "users: {[1]: 2}", "a: {name: first, name: second}"]:
            with self.subTest(data=data), self.assertRaisesRegex(Error, "bad.yaml:"):
                parse_yaml(data, "bad.yaml")


class YAMLWorkflow(CLIFixture):
    def setUp(self):
        super().setUp()
        self.yaml = self.dir / "workspace.yaml"

    def test_export_apply_drift_audit(self):
        self.assertEqual(self.cmd("export")["config"], "workspace.yaml")
        self.assertFalse(self.config.exists())
        self.assertEqual(self.yaml.stat().st_mode & 0o777, 0o600)
        raw = self.yaml.read_text()
        self.assertIn("description: |-", raw)
        self.assertEqual(load_config(self.yaml), self.read(self.state)["managed"])
        self.assertEqual(self.cmd("plan")["changes"], [])
        self.yaml.write_text(raw.replace("name: Ops", "name: Operations  # on-call roster"))
        self.cmd("validate", GAM="/no-gam")
        review = self.cmd("plan", "-o", "p")
        self.assertEqual(review["changes"][0]["after"], {"name": "Operations"})
        self.yaml.write_text("# Harmless comment\n" + self.yaml.read_text())
        self.assertEqual(self.apply("p")["applied"], 1)
        self.assertEqual(self.cmd("drift")["changes"], [])
        self.assertEqual(self.apply()["applied"], 0)
        self.cmd("audit", "--from-report", self.report, code=2)
        self.assertEqual(len(self.read(self.tenant)["writes"]), 1)

    def test_legacy_plan_and_state_survive_conversion(self):
        self.cmd("export", "--config", "workspace.json")
        self.edit(self.config, lambda c: c["groups"][OPS].update(name="On-call"))
        state = self.state.read_bytes()
        plan = self.cmd("plan", "-o", "legacy.wsplan")
        self.cmd("convert", "-o", "workspace.yaml", GAM="/missing")
        self.assertEqual(self.state.read_bytes(), state)
        self.assertEqual(self.read(self.config), load_config(self.yaml))
        self.assertIn("Multiple", self.cmd("plan", code=1)["error"])
        self.assertEqual(self.cmd("drift")["changes"], [])
        self.assertEqual(plan, self.cmd("plan", "--config", "workspace.yaml"))
        self.cmd("convert", "--config", self.config, "-o", self.yaml, code=1)
        self.cmd("convert", "--config", self.yaml, "-o", "test.json")
        self.assertEqual(self.read(self.dir / "test.json"), self.read(self.config))
        self.config.rename(self.dir / "old.json")
        self.assertEqual(self.apply("legacy.wsplan")["applied"], 1)
        self.assertEqual(self.read(self.tenant)["group"][OPS]["name"], "On-call")

    def test_yml_discovery_and_backup(self):
        dest = self.dir / "workspace.yml"
        self.cmd("export", "--config", dest)
        dest.write_bytes(b"# Preserve this comment\r\n" + dest.read_bytes())
        original = dest.read_bytes()
        self.cmd("validate")
        self.cmd("export", "--force")
        self.assertEqual((self.dir / "workspace.yml.bak").read_bytes(), original)
        self.assertEqual(self.cmd("plan")["changes"], [])

    def test_team_files_and_saved_plan(self):
        shutil.copytree(EXAMPLES / "teams", self.dir, dirs_exist_ok=True)
        self.cmd("validate", GAM="/no-gam")
        self.cmd("plan", "-o", "approved")
        team = self.dir / "groups/security.yaml"
        self.cmd("plan", "--out", team, code=1)
        self.cmd("export", "--force", code=1)
        team.write_text(team.read_text().replace("Team announcements", "News"))
        self.assertIn("stale", self.apply("approved", code=1)["error"])
        self.assertEqual(self.read(self.tenant)["writes"], [])
        self.apply()
        self.assertEqual(self.read(self.tenant)["group"]["security@example.org"]["description"], "News")
        self.assertFalse(self.cmd("plan")["changes"])
        self.assertFalse(self.cmd("drift")["changes"])

    def test_scope_and_shape_errors(self):
        bad = [
            "groups:\n  ops@example.org:\n    description:\n",
            "users:\n  bob@example.org:\n    suspended: yes",
            "users:\n  bob@example.org:\n    suspended: 'false'",
            "users:\n  bob@example.org:\n    suspended: true\n    suspended: false",
            "groups:\n  ops@example.org:\n    members:\n      lee@example.org: OWNER\n      lee@example.org: MEMBER",
            "include: groups.yaml", "include: [../out.yaml]", "include: [/tmp/absolute.yaml]",
            "include: [workspace.yaml]", "include: [missing.yaml]",
            "include: [linked.yaml]", "include: [bad.yaml]", "include: [one.yaml, one.yaml]",
            "include: [one.yaml, two.yaml]", "include: [one.yaml]\ngroups: {ops@example.org: {}}",
        ]
        (self.dir / "one.yaml").write_text("groups: {ops@example.org: {}}\n")
        (self.dir / "two.yaml").write_text("groups: {ops@example.org: {name: Team}}\n")
        (self.dir / "linked.yaml").symlink_to(self.dir / "one.yaml")
        (self.dir / "bad.yaml").write_text("customer_id: C99fixture\n")
        for entry in bad:
            with self.subTest(entry=entry):
                self.yaml.write_text(BASE + entry + "\n")
                with self.assertRaises(Error):
                    load_config(self.yaml)
        self.assertIn("one.yaml", self.cmd("plan", code=1)["error"])
        self.assertFalse(self.tenant.exists())

    def test_cross_file_cycle(self):
        self.yaml.write_text(BASE + "include: [one.yaml, two.yaml]")
        (self.dir / "one.yaml").write_text("groups: {a@example.org: {members: {b@example.org: MEMBER}}}")
        (self.dir / "two.yaml").write_text("groups: {b@example.org: {members: {a@example.org: MEMBER}}}")
        self.assertIn("cycle", self.cmd("validate", code=1)["error"])

    def test_uninstalled_zipapp_and_human_diff(self):
        if BIN.suffix == ".pyz":
            p = subprocess.run([sys.executable, "-IS", BIN, "validate", "--json",
                                "--config", EXAMPLES / "teams/workspace.yaml"],
                               text=True, check=True, capture_output=True)
            self.assertTrue(json.loads(p.stdout)["valid"])
        self.yaml.write_text(BASE + """groups:
  ops@example.org:
    settings:
      allowExternalMembers: true
""")
        p = subprocess.run([sys.executable, BIN, "plan"], text=True, capture_output=True,
                           cwd=self.dir, env=self.env, check=True)
        self.assertIn("settings.allowExternalMembers = false -> true", p.stdout)
        self.assertNotIn('{"settings"', p.stdout)
