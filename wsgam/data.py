"""Strict parsing and crash-safe, private local files."""
import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path


class Error(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Error(message)


def _unique(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, f"Duplicate JSON key {key!r}")
        out[key] = value
    return out


def _invalid(token):
    raise Error(f"Invalid JSON number {token}")


def read(path):
    try:
        with path.open(encoding="utf-8-sig") as f:
            return json.load(f, object_pairs_hook=_unique, parse_constant=_invalid)
    except (ValueError, RecursionError, Error) as exc:
        raise Error(f"{path}: {exc}") from exc


def digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def save(path, value):
    encoded = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    write_bytes(path, (encoded + "\n").encode("utf-8"))


def write_bytes(path, data, *, replace=True):
    """Install a whole private file, including syncing its directory."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".workspace-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            # link(2) refuses an existing destination even if created concurrently.
            os.link(tmp, path)
            os.unlink(tmp)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path):
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Error(f"State locked by another workspace process ({path})") from None
        yield
