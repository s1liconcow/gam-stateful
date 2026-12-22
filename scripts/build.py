#!/usr/bin/env python3
"""Build a deterministic executable zipapp without installing a build backend."""
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

root = Path(__file__).resolve().parents[1]
dest = root / "dist/workspace.pyz"
dest.parent.mkdir(exist_ok=True)

with dest.open("wb") as output:
    output.write(b"#!/usr/bin/env python3\n")
    with ZipFile(output, "w") as app:
        files = {"__main__.py": b"from wsgam.cli import main\nraise SystemExit(main())\n"}
        for source in sorted((root / "wsgam").glob("*.py")):
            files["wsgam/" + source.name] = source.read_bytes()
        # Bundle only PyYAML's portable Python package and its license. Site
        # packages and compiled extension modules are unnecessary at runtime.
        yaml = distribution("PyYAML")
        for entry in sorted(yaml.files or (), key=str):
            if entry.parts[0] == "yaml" and entry.suffix == ".py":
                files[str(entry)] = entry.locate().read_bytes()
            if entry.name == "LICENSE":
                files["yaml/LICENSE"] = entry.locate().read_bytes()
        if not {"yaml/LICENSE", "yaml/__init__.py"} <= files.keys():
            raise SystemExit("Build requires an installed PyYAML distribution with its LICENSE")
        for name, contents in files.items():
            entry = ZipInfo(name)
            entry.external_attr = 0o100644 << 16
            app.writestr(entry, contents, compress_type=ZIP_DEFLATED, compresslevel=9)
dest.chmod(0o755)
print(dest)
