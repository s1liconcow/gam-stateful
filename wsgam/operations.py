"""State transitions and revalidation. There is never an optimistic state commit."""
import sys
import time
from pathlib import Path

from .config import DEFAULTS, load_config, render
from .data import Error, digest, read, require, save, write_bytes
from .engine import build_plan, snapshot, validate_state
from .gam import IncompleteMembership


def load_state(path):
    return validate_state(read(path)) if path.exists() else None


def check_paths(args):
    state = args.state
    args.lock = Path(str(state) + ".lock")
    args.journal = Path(str(state) + ".journal")
    paths = [args.config, state, args.lock, args.journal,
             Path(str(state) + ".bak"), Path(str(args.config) + ".bak")]
    for key in ("out", "plan_file"):
        if getattr(args, key, None):
            paths.append(getattr(args, key))
    if getattr(args, "out", None):
        defaults = {args.config.parent.resolve() / name for name in DEFAULTS}
        require(args.out.resolve() not in defaults, "Plan output cannot replace a configuration file")
    args.reserved = paths[1:]
    require(len({p.resolve() for p in paths}) == len(paths),
            "Config, plan, state, journal, backups and lock must use separate files")
    for p in paths:
        require(not p.is_symlink(), f"Refusing a symlink at {p}")


def export(args, gam):
    for path in (args.config, args.state):
        require(args.force or not path.exists(), f"{path} already exists. Use --force to re-import.")
    old = load_state(args.state)
    previous = load_config(args.config, allow_includes=False) if args.config.exists() else None
    inventory = gam.read(kinds=args.resources, skip_members=args.skip_members,
                         skip_settings=args.skip_settings)
    cfg = inventory.config
    if old:
        require(old["managed"]["customer_id"] == cfg["customer_id"],
                "Refusing to replace another customer's state")
    if previous:
        require(previous["customer_id"] == cfg["customer_id"],
                "Refusing to replace another customer's configuration")
    state = snapshot(cfg, inventory, old)
    output = render(cfg, args.config)
    for path in (args.config, args.state):
        if path.exists():
            write_bytes(Path(str(path) + ".bak"), path.read_bytes())
    write_bytes(args.config, output, replace=args.force)
    save(args.state, state)
    return {"customer_id": cfg["customer_id"], "config": str(args.config),
            "state": str(args.state), "serial": state["serial"],
            "counts": {k: len(cfg[k]) for k in args.resources}}


def prepare(args, gam):
    config = load_config(args.config, reserved=args.reserved)
    state = load_state(args.state)
    if state:
        require(state["managed"]["customer_id"] == config["customer_id"],
                "Customer mismatch between configuration and state")
    live = gam.read(config)
    plan = build_plan(config, live, state)
    return config, state, live, plan


def confirm_remaining(gam, config, state, expected, retries):
    """Re-read with bounded backoff. Never re-issue writes on timeouts."""
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(min(2 ** (attempt - 1), 8))
        try:
            current = gam.read(config)
        except IncompleteMembership:
            if attempt < retries:
                continue
            raise
        check = build_plan(config, current, state)
        if not check["blocked"] and check["changes"] == expected:
            return current
    raise Error("Read-back diverged from the approved plan. " +
                ("; ".join(check["blocked"]) if check["blocked"] else
                 f"Observed {len(check['changes'])} pending changes, expected {len(expected)}."))


def apply(args, gam, prepared, show):
    config, state, live, plan = prepared
    if args.plan_file:
        require(digest(read(args.plan_file)) == digest(plan),
                "Saved plan is stale or modified. Run workspace plan again.")
    show(plan)
    require(not plan["blocked"], "Blocked: " + " / ".join(plan["blocked"]))
    changes = plan["changes"]
    if not changes and not plan["state_change"]:
        # An interrupted run may already have converged. The live comparison above
        # confirms that the current baseline and requested fields agree.
        args.journal.unlink(missing_ok=True)
        return {"customer_id": plan["customer_id"], "applied": 0, "serial": plan["serial"],
                "state_changed": False}
    require(args.allow_destructive or not any(c["destructive"] for c in changes),
            "Review destructive changes and pass --allow-destructive to approve them")
    if not args.yes:
        require(sys.stdin.isatty() and not args.json, "Use --yes for noninteractive apply")
        require(input("Apply these changes? Enter yes to continue: ").strip() == "yes",
                "Apply cancelled")
        # A human may have spent minutes reviewing this plan.
        config, state, live, refreshed = prepare(args, gam)
        require(digest(refreshed) == digest(plan), "Plan changed during review. Re-plan.")

    record = {"customer_id": plan["customer_id"], "plan_hash": digest(plan),
              "serial_before": plan["serial"], "total": len(changes), "completed": 0,
              "status": "running"}
    save(args.journal, record)
    checked_grants = False
    try:
        for i, c in enumerate(changes):
            if i and c["destructive"] and not checked_grants and not changes[0]["destructive"]:
                # Even a zero exit from GAM doesn't establish that a new owner was added.
                confirm_remaining(gam, config, state, changes[i:], args.verify_retries)
                checked_grants = True
            record.update(completed=i, current={k: v for k, v in c.items()
                                               if k in ("kind", "action", "key", "member")})
            save(args.journal, record)
            gam.write(c, config["customer_id"])
        if changes:
            record.update(status="verifying", completed=len(changes))
            record.pop("current", None)
            save(args.journal, record)
            live = confirm_remaining(gam, config, state, [], args.verify_retries)
        require(digest(load_config(args.config, reserved=args.reserved)) == plan["desired_hash"]
                and digest(load_state(args.state)) == plan["state_hash"],
                "Config or state changed during apply.")
        new_state = snapshot(config, live, state)
        if state:
            save(Path(str(args.state) + ".bak"), state)
        save(args.state, new_state)
    except (Error, OSError, UnicodeError) as exc:
        raise Error(f"{exc} A partial apply is possible. Inspect {args.journal} and re-plan.") from exc
    args.journal.unlink(missing_ok=True)
    return {"customer_id": plan["customer_id"], "applied": len(changes),
            "serial": new_state["serial"], "state_changed": True}
