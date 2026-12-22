"""Human-edited Workspace resources. Only normalized values enter state and plans."""
import json
import re
from pathlib import Path

import yaml

from .data import Error, read, require, write_bytes
from .model import KINDS, obj, validate

YAML_SUFFIXES = (".yaml", ".yml")
DEFAULTS = tuple(Path("workspace" + suffix) for suffix in (*YAML_SUFFIXES, ".json"))


def discover():
    found = [path for path in DEFAULTS if path.exists() or path.is_symlink()]
    require(len(found) <= 1, "Multiple workspace configurations found. Choose one with --config.")
    return found[0] if found else DEFAULTS[0]


class Loader(yaml.SafeLoader):
    """Keep names like On, No and May intact. Require explicit, unique keys."""

    yaml_implicit_resolvers = {}

    def compose_node(self, parent, index):
        event = self.peek_event()
        if event.anchor is not None or event.tag is not None:
            raise yaml.constructor.ConstructorError(
                None, None, "YAML tags, anchors and aliases are unsupported", event.start_mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key == "<<":
                raise yaml.constructor.ConstructorError(
                    None, None, "Expected a string key. YAML merges are unsupported", key_node.start_mark)
            if key in result:
                raise yaml.constructor.ConstructorError(
                    None, None, f"Duplicate YAML key {key!r}", key_node.start_mark)
            result[key] = self.construct_object(value_node, deep=deep)
        return result


# The resource schema has three scalar types. Treat blanks and nulls as missing
# values so a bare "description:" cannot silently erase an existing description.
for kind, pattern in (("bool", r"true|false"), ("int", r"-?(?:0|[1-9][0-9]*)"),
                      ("null", r"null|Null|NULL|~|")):
    Loader.add_implicit_resolver("tag:yaml.org,2002:" + kind, re.compile(f"^({pattern})\\Z"), None)


def parse_yaml(source, path):
    try:
        return yaml.load(source, Loader=Loader)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = f":{mark.line+1}:{mark.column+1}" if mark else ""
        raise Error(f"{path}{where}: {exc.problem or 'Invalid YAML'}") from exc
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError) as exc:
        raise Error(f"{path}: invalid YAML ({type(exc).__name__})") from exc


def fragment(root, name):
    require(isinstance(name, str) and name and "\0" not in name, "Invalid include path")
    relative = Path(name)
    require(not relative.is_absolute() and ".." not in relative.parts
            and relative.suffix.lower() in YAML_SUFFIXES,
            f"Include {name!r} must be a relative YAML file below {root}")
    path = root
    for part in relative.parts:
        path = path / part
        require(not path.is_symlink(), f"Refusing a symlink in include {name!r}")
    require(path.is_file(), f"Missing included resource file {path}")
    return path


def load_config(path, *, reserved=(), allow_includes=True):
    """Merge disjoint resource maps and validate references across the whole tenant."""
    try:
        if path.suffix.lower() not in YAML_SUFFIXES:
            return validate(read(path))
        root = obj(parse_yaml(path.read_text(encoding="utf-8-sig"), path), str(path))
        includes = root.pop("include", [])
        require(isinstance(includes, list), "include must be a list of relative YAML paths")
        require(allow_includes or not includes, "Cannot re-export over a split configuration. "
                "Export to a separate directory first.")
        seen = {path.resolve(), *(p.resolve() for p in reserved if p is not None)}
        sources = {}
        for name in includes:
            src = fragment(path.parent, name)
            require(src.resolve() not in seen, f"Repeated or reserved include path {src}")
            seen.add(src.resolve())
            resources = obj(parse_yaml(src.read_text(encoding="utf-8-sig"), src),
                            str(src), set(KINDS))
            for kind, entries in resources.items():
                dest = obj(root.setdefault(kind, {}), kind)
                for key, spec in obj(entries, f"{src} {kind}").items():
                    if key in dest:
                        raise Error(f"Duplicate {kind} {key!r} in {sources.get((kind, key), path)} and {src}")
                    dest[key] = spec
                    sources[kind, key] = src
        return validate(root)
    except Error as exc:
        if str(exc).startswith(f"{path}:"):
            raise
        raise Error(f"{path}: {exc}") from exc


class Dumper(yaml.SafeDumper):
    pass


def represent_text(dumper, value):
    style = None
    if any(c in value for c in "\r\x85\u2028\u2029"):
        style = '"'
    elif "\n" in value:
        style = "|"
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


Dumper.add_representer(str, represent_text)


def render(config, path):
    """Write deterministic sections and keep each resource's membership together."""
    if path.suffix.lower() not in YAML_SUFFIXES:
        return (json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    sections = [{"version": config["version"], "customer_id": config["customer_id"]}]
    fields = ("state", "name", "given_name", "family_name", "description", "org_unit",
              "suspended", "settings", "membership", "members")
    for kind in KINDS:
        if kind not in config:
            continue
        entries = {}
        for key, spec in sorted(config[kind].items()):
            ordered = {name: spec[name] for name in fields if name in spec}
            for name in ("settings", "members"):
                if name in ordered:
                    ordered[name] = dict(sorted(ordered[name].items()))
            entries[key] = ordered
        sections.append({kind: entries})
    output = "\n".join(yaml.dump(section, Dumper=Dumper, allow_unicode=True,
                                 sort_keys=False, width=4096) for section in sections)
    require(validate(parse_yaml(output, path)) == config, "YAML round-trip changed a resource")
    return output.encode("utf-8")


def convert(source, target):
    require(target.suffix.lower() in (*YAML_SUFFIXES, ".json"), "Use a .yaml, .yml or .json output")
    require(not target.exists() and not target.is_symlink(), f"Output {target} already exists")
    config = load_config(source)
    write_bytes(target, render(config, target), replace=False)
    return {"config": str(target), "customer_id": config["customer_id"]}
