#!/usr/bin/env python3
"""Exercise all six commands locally without Google credentials or a network."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
binary = Path(os.environ.get("WORKSPACE_BIN", root / "bin/workspace")).resolve()
with tempfile.TemporaryDirectory(prefix="workspace-demo-") as tmp:
    directory = Path(tmp)
    db = directory / "tenant.json"
    env = dict(os.environ, GAM=str(root / "tests/fake_gam.py"), FAKE_TENANT=str(db))

    def run(*args, expect=0):
        print("\n$ workspace", *args, flush=True)
        p = subprocess.run([sys.executable, binary, *args], cwd=tmp, env=env)
        if p.returncode != expect:
            raise SystemExit(f"Expected exit {expect}, saw {p.returncode}")

    print("Offline demo using a temporary simulated directory")
    run("export")
    run("plan")
    print("\nReplacing the imported config with examples/workspace.yaml")
    shutil.copy(root / "examples/workspace.yaml", directory / "workspace.yaml")
    run("validate")
    run("plan", "--out", "review.wsplan")
    run("apply", "review.wsplan", "--yes")
    run("plan")
    print("\nSimulating an administrator enabling external members")
    live = json.loads(db.read_text())
    live["group"]["ops@example.org"]["allowExternalMembers"] = True
    db.write_text(json.dumps(live))
    run("drift", expect=2)
    run("apply", "--yes")
    run("drift")
    shutil.copy(root / "examples/ScubaResults_demo.json", directory)
    run("audit", "--from-report", "ScubaResults_demo.json", expect=2)
    print("\nDemo complete. The synthetic failing control exercised the audit gate.")
