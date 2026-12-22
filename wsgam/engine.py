"""Pure reconciliation over desired state, a committed baseline, and live inventory."""
from .data import digest, require
from .model import KINDS, ROLES, obj, parent, validate


def active(spec):
    return spec is not None and "state" not in spec


def snapshot(desired, inventory, previous):
    tracked = {kind: {key: inventory.ids[kind][key] for key, spec in desired.get(kind, {}).items()
                      if active(spec)} for kind in KINDS}
    result = {"format": 1, "serial": previous["serial"] + 1 if previous else 1,
              "managed": desired, "ids": tracked}
    result["checksum"] = digest(result)
    return result


def validate_state(state):
    fields = {"format", "serial", "managed", "ids", "checksum"}
    obj(state, "state", fields)
    require(set(state) == fields and state["format"] == 1 and
            type(state["serial"]) is int and state["serial"] > 0,
            "Unknown or incomplete state format")
    require(state["checksum"] == digest({k: v for k, v in state.items() if k != "checksum"}),
            "State checksum mismatch. Restore the last good state.")
    managed = validate(state["managed"])
    obj(state["ids"], "state.ids", set(KINDS))
    for kind in KINDS:
        ids = obj(state["ids"].get(kind), "state.ids." + kind)
        expected = {k for k, spec in managed.get(kind, {}).items() if active(spec)}
        require(set(ids) == expected and all(isinstance(uid, str) and uid for uid in ids.values())
                and len(set(ids.values())) == len(ids), f"Inconsistent {kind} identities in state")
    return state


def attributes(spec):
    return {k: v for k, v in spec.items() if k not in ("members", "membership") and v != {}}


def delta(want, have):
    """Compare only declared fields, including individual settings."""
    before, after = {}, {}
    for k, v in attributes(want).items():
        if k == "settings":
            old, new = delta(v, have.get(k, {}))
            if new:
                before[k], after[k] = old, new
        elif have.get(k) != v:
            before[k], after[k] = have.get(k), v
    return before, after


def change(kind, key, action, before, after, destructive=False, **extra):
    return dict(kind=kind, key=key, action=action, before=before, after=after,
                destructive=destructive, **extra)


def ordering(c):
    # Parents first. Complete grants before revocations and suspend users last.
    kind, key = c["kind"], c["key"]
    if c["action"] == "delete":
        return (7 if kind == "groups" else 8, -key.count("/"), key, "")
    if kind == "members":
        return (5 if c["destructive"] else 4, 0, key, c["member"])
    if kind == "users" and c["destructive"]:
        return (6, 0, key, "")
    return (KINDS.index(kind), key.count("/"), key, "")


def compare_members(key, want, have, changes, blockers):
    if "members" not in want:
        return
    old = have.get("members", {})
    new = want["members"]
    exact = want.get("membership") == "authoritative"
    final = new if exact else {**old, **new}
    if "OWNER" in old.values() and "OWNER" not in final.values():
        blockers.append(f"{key}: cannot remove or demote the last owner")
    for email in sorted(set(old) | set(final)):
        a, b = old.get(email), final.get(email)
        if a == b:
            continue
        action = "add" if a is None else "remove" if b is None else "update"
        risky = b is None or (a is not None and ROLES.index(b) < ROLES.index(a))
        changes.append(change("members", key, action, a, b, risky, member=email))


def managed_fields(spec):
    """Expose changes in ownership even when no provider call is needed."""
    fields = set(attributes(spec)) - {"settings"}
    fields.update("settings." + k for k in spec.get("settings", {}))
    if "members" in spec:
        if spec.get("membership") == "authoritative":
            fields.add("members.*")
        else:
            fields.update("members." + k for k in spec["members"])
    return fields


def build_plan(desired, inventory, state):
    live = inventory.config
    cid = desired["customer_id"]
    previous = state["managed"] if state else {}
    require(live["customer_id"] == cid == previous.get("customer_id", cid),
            "Customer mismatch between configuration, state or GAM")
    changes, blockers, release, adopt = [], [], [], []
    available = {"/", *live.get("org_units", {})}
    available.update(k for k, v in desired.get("org_units", {}).items() if active(v))
    for kind in KINDS:
        actual = live.get(kind, {})
        old_ids = state["ids"][kind] if state else {}
        names = {uid: k for k, uid in inventory.ids[kind].items()}
        targets = desired.get(kind, {})
        for key in sorted(old_ids.keys() - targets.keys()):
            release.append(f"{kind}/{key}")
        for key, spec in sorted(targets.items()):
            have = actual.get(key)
            if key in old_ids and active(spec):
                old_fields = managed_fields(previous[kind][key])
                new_fields = managed_fields(spec)
                release.extend(f"{kind}/{key} [{f}]" for f in sorted(old_fields - new_fields))
                adopt.extend(f"{kind}/{key} [{f}]" for f in sorted(new_fields - old_fields))
            prior_id = old_ids.get(key)
            current_id = inventory.ids[kind].get(key)
            if prior_id and current_id != prior_id:
                if current_id or prior_id in names:
                    blockers.append(f"{kind} {key}: identity changed or renamed. "
                                    "Review IDs and explicitly re-import.")
                elif active(spec):
                    blockers.append(f"{kind} {key}: tracked object missing. Confirm deletion "
                                    "before releasing and recreating it.")
            if (kind == "org_units" and have is not None and ("+" in key or "#" in key)
                    and (not active(spec) or delta(spec, have)[1])):
                blockers.append(f"{key}: GAM cannot update or delete an OU containing + or #")
            if not active(spec):
                if have is None:
                    continue
                if not prior_id:
                    blockers.append(f"{kind} {key}: deletion requires a previously tracked ID")
                if kind == "org_units":
                    populated = any(parent(k) == key for k in actual) or any(
                        u.get("org_unit") == key for u in live.get("users", {}).values())
                    if populated:
                        blockers.append(f"{key}: empty this OU in a separate apply first")
                changes.append(change(kind, key, "delete", have, None, True))
                continue
            if kind == "users" and have is None:
                if not {"given_name", "family_name"} <= spec.keys():
                    blockers.append(f"{key}: creating a user requires given_name and family_name")
            if kind in ("org_units", "users"):
                target = parent(key) if kind == "org_units" else spec.get("org_unit", "/")
                if target not in available:
                    blockers.append(f"{key}: missing parent or destination OU {target}")
            if have is None:
                changes.append(change(kind, key, "create", None, attributes(spec)))
            else:
                if not prior_id:
                    adopt.append(f"{kind}/{key}")
                before, after = delta(spec, have)
                if after:
                    changes.append(change(kind, key, "update", before, after,
                                          after.get("suspended") is True))
            if kind == "groups":
                for email, role in spec.get("members", {}).items():
                    if role != "MEMBER" and email in actual and email not in targets:
                        blockers.append(f"{key}: nested group {email} needs the MEMBER role")
                compare_members(key, spec, have or {}, changes, blockers)
    return {"format": 1, "customer_id": cid, "serial": state["serial"] if state else 0,
            "desired_hash": digest(desired), "state_hash": digest(state),
            "live_hash": digest([live, inventory.ids]),
            "changes": sorted(changes, key=ordering), "blocked": blockers,
            "release": release, "adopt": adopt, "state_change": previous != desired}


def drift(state, inventory, include_unmanaged=False):
    """Compare the last committed fields to observations, independently of pending edits."""
    baseline = state["managed"]
    plan = build_plan(baseline, inventory, state)
    events = []
    for c in plan["changes"]:
        action = {"delete": "added", "create": "missing", "add": "missing",
                  "remove": "added", "update": "changed"}[c["action"]]
        event = {k: c[k] for k in ("kind", "key", "member") if k in c}
        events.append(dict(event, action=action, before=c["after"], after=c["before"]))
    for kind in KINDS:
        for key, old in sorted(state["ids"][kind].items()):
            new = inventory.ids[kind].get(key)
            if new and old != new:
                events.append(dict(kind=kind, key=key, action="replaced", before=old, after=new))
        if include_unmanaged and kind in baseline:
            for key in sorted(inventory.config[kind].keys() - baseline[kind].keys()):
                events.append(dict(kind=kind, key=key, action="unmanaged",
                                   before=None, after=inventory.ids[kind][key]))
    return {"customer_id": baseline["customer_id"], "serial": state["serial"], "changes": events}
