#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
assert args[0:2] == ["gws", "--quiet"]
assert args[args.index("--outjsonfilename") + 1] == "ScubaResults"
target = Path(args[args.index("--outputpath") + 1]) / "ScubaReports_test"
target.mkdir()
here = Path(__file__).resolve().parents[1]
sample = (here / "examples/ScubaResults_demo.json").read_text()
(target / "BaselineReports.html").write_text("<h1>Fixture</h1>")
(target / "argv.json").write_text(json.dumps(args))
if not os.getenv("NO_REPORT"):
    (target / "ScubaResults_abcd.json").write_text(sample)
if os.getenv("SCUBA_ERROR"):
    sys.exit(3)
