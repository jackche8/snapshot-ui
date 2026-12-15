#!/usr/bin/python3
"""Fake `zfs` CLI backed by a JSON state file (for unit and integration tests)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
from typing import Any


def _state_path() -> str:
    path = os.environ.get("FAKEZFS_STATE")
    if not path:
        print("fakezfs: FAKEZFS_STATE environment variable not set", file=sys.stderr)
        sys.exit(127)
    return path


def _now_int() -> int:
    for var in ("FAKEZFS_NOW", "ZFS_AUTOSNAP_NOW", "CODE_VAULT_NOW"):
        raw = os.environ.get(var)
        if raw:
            return int(float(raw))
    return int(time.time())


def init_state(
    path: str,
    pools: dict[str, dict[str, Any]] | None = None,
    datasets: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "pools": pools if pools is not None else {},
        "datasets": datasets if datasets is not None else {},
        "next_guid": 1000000000000000001,
        "next_txg": 100,
        "fail_rules": [],
        "history": [],
    }
    save_state(path, state)
    return state


def load_state(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_state(path: str, state: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".fakezfs.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def add_dataset(
    state: dict[str, Any],
    name: str,
    mountpoint: str = "none",
    mounted: str = "yes",
    canmount: str = "on",
    readonly: str = "off",
    used: int = 0,
    quota: int = 0,
    allow: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    pool = name.split("/", 1)[0]
    state.setdefault("pools", {}).setdefault(pool, {"capacity": 15})
    ds = {
        "mountpoint": mountpoint,
        "mounted": mounted,
        "canmount": canmount,
        "readonly": readonly,
        "used": int(used),
        "quota": int(quota),
        "allow": allow if allow is not None else {},
        "snapshots": [],
    }
    state.setdefault("datasets", {})[name] = ds
    return ds


def add_snapshot(
    state: dict[str, Any],
    ds_name: str,
    snap_name: str,
    creation: int,
    guid: str | None = None,
    createtxg: int | None = None,
    holds: dict[str, int] | None = None,
    properties: dict[str, str] | None = None,
) -> dict[str, Any]:
    ds = state["datasets"][ds_name]
    if guid is None:
        guid = str(state["next_guid"])
        state["next_guid"] += 1
    if createtxg is None:
        createtxg = int(state.get("next_txg", 100))
        state["next_txg"] = createtxg + 1
    else:
        createtxg = int(createtxg)
        state["next_txg"] = max(int(state.get("next_txg", 100)), createtxg + 1)
    snap = {
        "name": snap_name,
        "guid": str(guid),
        "creation": int(creation),
        "createtxg": createtxg,
        "holds": dict(holds) if holds else {},
        "properties": dict(properties) if properties else {},
    }
    ds["snapshots"].append(snap)
    return snap


def _check_fail_rule(state: dict[str, Any], subcmd: str, args: list[str]) -> tuple[int, str] | None:
    rules = state.get("fail_rules", [])
    joined = " ".join(args)
    for idx, rule in enumerate(rules):
        if rule.get("cmd") != subcmd:
            continue
        target = rule.get("target")
        if target is None or target in args or target in joined:
            if rule.get("once", False):
                rules.pop(idx)
            return int(rule.get("rc", 1)), str(rule.get("stderr", f"injected failure for {subcmd}"))
    return None


def _check_delegation(state: dict[str, Any], ds_name: str, perm: str) -> str | None:
    user = os.environ.get("FAKEZFS_USER")
    if not user or user == "root":
        return None
    ds = state.get("datasets", {}).get(ds_name)
    if ds is None:
        return None
    # Check dataset itself or ancestor dataset delegations (mirrors ZFS inheritance).
    parts = ds_name.split("/")
    for i in range(len(parts), 0, -1):
        anc = "/".join(parts[:i])
        anc_ds = state.get("datasets", {}).get(anc)
        if anc_ds and perm in anc_ds.get("allow", {}).get(user, []):
            return None
    return f"cannot {perm} '{ds_name}': permission denied for user {user}"


def _find_snap(state: dict[str, Any], full_snap: str) -> tuple[str, dict[str, Any] | None, int]:
    if "@" not in full_snap:
        return "", None, -1
    ds_name, snap_name = full_snap.split("@", 1)
    ds = state.get("datasets", {}).get(ds_name)
    if ds is None:
        return ds_name, None, -1
    for idx, snap in enumerate(ds.get("snapshots", [])):
        if snap["name"] == snap_name:
            return ds_name, snap, idx
    return ds_name, None, -1


def _resolve_user_prop(
    state: dict[str, Any],
    ds_name: str,
    prop: str,
    snap: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve a ZFS user property (`namespace:name`) mirroring real ZFS inheritance:
    local snapshot property -> local dataset property -> ancestor dataset property -> unset (`-`, `-`).
    """
    if snap is not None:
        snap_props = snap.get("properties", {})
        if prop in snap_props:
            return str(snap_props[prop]), "local"
    datasets = state.get("datasets", {})
    parts = ds_name.split("/")
    for i in range(len(parts), 0, -1):
        anc = "/".join(parts[:i])
        anc_ds = datasets.get(anc)
        if anc_ds is not None and prop in anc_ds:
            src = "local" if (snap is None and anc == ds_name) else f"inherited from {anc}"
            return str(anc_ds[prop]), src
    return "-", "-"


def _inherit_user_props(
    state: dict[str, Any],
    ds_name: str,
    snap: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build merged user properties (`:` in key) visible on a dataset or snapshot with real ZFS inheritance."""
    merged: dict[str, str] = {}
    datasets = state.get("datasets", {})
    parts = ds_name.split("/")
    for i in range(1, len(parts) + 1):
        anc = "/".join(parts[:i])
        anc_ds = datasets.get(anc)
        if anc_ds is None:
            continue
        for k, v in anc_ds.items():
            if ":" in k:
                merged[k] = str(v)
    if snap is not None:
        for k, v in snap.get("properties", {}).items():
            merged[k] = str(v)
    return merged


def _cmd_list(state: dict[str, Any], args: list[str]) -> int:
    types = {"filesystem"}
    props = ["name"]
    sort_prop: str | None = None
    depth: int | None = None
    targets: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("-H", "-p"):
            i += 1
        elif tok == "-t" and i + 1 < len(args):
            types = set(args[i + 1].split(","))
            i += 2
        elif tok == "-o" and i + 1 < len(args):
            props = args[i + 1].split(",")
            i += 2
        elif tok == "-s" and i + 1 < len(args):
            sort_prop = args[i + 1]
            i += 2
        elif tok == "-d" and i + 1 < len(args):
            depth = int(args[i + 1])
            i += 2
        elif tok == "-r":
            depth = None
            i += 1
        elif tok.startswith("-"):
            print(f"invalid option {tok}", file=sys.stderr)
            return 2
        else:
            targets.append(tok)
            i += 1

    datasets: dict[str, dict[str, Any]] = state.get("datasets", {})
    rows: list[dict[str, Any]] = []

    if targets:
        for tgt in targets:
            if "@" in tgt:
                ds_name, snap, _ = _find_snap(state, tgt)
                if snap is None:
                    print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                    return 1
                if "snapshot" in types or "all" in types:
                    row = {
                        "name": tgt,
                        "guid": str(snap["guid"]),
                        "creation": int(snap["creation"]),
                        "createtxg": int(snap.get("createtxg", 100)),
                        "type": "snapshot",
                    }
                    row.update(_inherit_user_props(state, ds_name, snap))
                    rows.append(row)
                continue

            if tgt not in datasets:
                print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                return 1

            tgt_depth = tgt.count("/")
            for ds_name, ds in sorted(datasets.items()):
                if ds_name != tgt and not ds_name.startswith(tgt + "/"):
                    continue
                rel_depth = ds_name.count("/") - tgt_depth
                if depth is not None and rel_depth > depth:
                    continue
                if "filesystem" in types or "all" in types:
                    ds_row: dict[str, Any] = {
                        "name": ds_name,
                        "mountpoint": ds.get("mountpoint", "none"),
                        "mounted": ds.get("mounted", "yes"),
                        "canmount": ds.get("canmount", "on"),
                        "readonly": ds.get("readonly", "off"),
                        "used": int(ds.get("used", 0)),
                        "quota": int(ds.get("quota", 0)),
                        "type": "filesystem",
                    }
                    ds_row.update(_inherit_user_props(state, ds_name))
                    rows.append(ds_row)
                if ("snapshot" in types or "all" in types) and (
                    depth is None or rel_depth < depth
                ):
                    for snap in ds.get("snapshots", []):
                        row = {
                            "name": f"{ds_name}@{snap['name']}",
                            "guid": str(snap["guid"]),
                            "creation": int(snap["creation"]),
                            "createtxg": int(snap.get("createtxg", 100)),
                            "type": "snapshot",
                        }
                        row.update(_inherit_user_props(state, ds_name, snap))
                        rows.append(row)
    else:
        for ds_name, ds in sorted(datasets.items()):
            if "filesystem" in types or "all" in types:
                ds_row = {
                    "name": ds_name,
                    "mountpoint": ds.get("mountpoint", "none"),
                    "mounted": ds.get("mounted", "yes"),
                    "canmount": ds.get("canmount", "on"),
                    "readonly": ds.get("readonly", "off"),
                    "used": int(ds.get("used", 0)),
                    "quota": int(ds.get("quota", 0)),
                    "type": "filesystem",
                }
                ds_row.update(_inherit_user_props(state, ds_name))
                rows.append(ds_row)
            if "snapshot" in types or "all" in types:
                for snap in ds.get("snapshots", []):
                    row = {
                        "name": f"{ds_name}@{snap['name']}",
                        "guid": str(snap["guid"]),
                        "creation": int(snap["creation"]),
                        "createtxg": int(snap.get("createtxg", 100)),
                        "type": "snapshot",
                    }
                    row.update(_inherit_user_props(state, ds_name, snap))
                    rows.append(row)

    if sort_prop in ("creation", "createtxg", "used", "quota"):
        rows.sort(key=lambda r: (int(r.get(sort_prop, 0)), r["name"]))
    elif sort_prop:
        rows.sort(key=lambda r: str(r.get(sort_prop, "")))

    for row in rows:
        print("\t".join(str(row.get(p, "-")) for p in props))
    return 0


def _cmd_snapshot(state: dict[str, Any], args: list[str]) -> int:
    props: dict[str, str] = {}
    targets: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "-o" and i + 1 < len(args):
            kv = args[i + 1]
            if "=" not in kv:
                print(f"invalid -o property: {kv}", file=sys.stderr)
                return 2
            k, v = kv.split("=", 1)
            props[k] = v
            i += 2
        elif tok.startswith("-"):
            print(f"invalid snapshot option: {tok}", file=sys.stderr)
            return 2
        else:
            targets.append(tok)
            i += 1
    if len(targets) != 1 or "@" not in targets[0]:
        print(f"invalid snapshot arguments: {args}", file=sys.stderr)
        return 2
    full_snap = targets[0]
    ds_name, snap_name = full_snap.split("@", 1)
    ds = state.get("datasets", {}).get(ds_name)
    if ds is None:
        print(f"cannot create snapshot '{full_snap}': dataset does not exist", file=sys.stderr)
        return 1
    for snap in ds.get("snapshots", []):
        if snap["name"] == snap_name:
            print(
                f"cannot create snapshot '{full_snap}': dataset already exists",
                file=sys.stderr,
            )
            return 1
    add_snapshot(state, ds_name, snap_name, creation=_now_int(), properties=props)
    return 0


def _cmd_hold(state: dict[str, Any], args: list[str]) -> int:
    if len(args) != 2:
        print(f"invalid hold arguments: {args}", file=sys.stderr)
        return 2
    tag, full_snap = args
    ds_name, snap, _ = _find_snap(state, full_snap)
    if snap is None:
        print(f"cannot hold snapshot '{full_snap}': dataset does not exist", file=sys.stderr)
        return 1
    perm_err = _check_delegation(state, ds_name, "hold")
    if perm_err:
        print(perm_err, file=sys.stderr)
        return 1
    if tag in snap["holds"]:
        print(
            f"cannot hold snapshot '{full_snap}': tag already exists on this dataset",
            file=sys.stderr,
        )
        return 1
    snap["holds"][tag] = _now_int()
    return 0


def _cmd_holds(state: dict[str, Any], args: list[str]) -> int:
    snaps = [a for a in args if a != "-H"]
    if not snaps:
        print("missing snapshot argument", file=sys.stderr)
        return 2
    out_lines: list[str] = []
    for full_snap in snaps:
        _, snap, _ = _find_snap(state, full_snap)
        if snap is None:
            print(f"cannot open '{full_snap}': dataset does not exist", file=sys.stderr)
            return 1
        for tag, ts in sorted(snap.get("holds", {}).items()):
            out_lines.append(f"{full_snap}\t{tag}\t{ts}")
    for line in out_lines:
        print(line)
    return 0


def _cmd_release(state: dict[str, Any], args: list[str]) -> int:
    if len(args) != 2:
        print(f"invalid release arguments: {args}", file=sys.stderr)
        return 2
    tag, full_snap = args
    ds_name, snap, _ = _find_snap(state, full_snap)
    if snap is None:
        print(f"cannot release snapshot '{full_snap}': dataset does not exist", file=sys.stderr)
        return 1
    perm_err = _check_delegation(state, ds_name, "release")
    if perm_err:
        print(perm_err, file=sys.stderr)
        return 1
    if tag not in snap["holds"]:
        print(
            f"cannot release snapshot '{full_snap}': no such tag on this dataset",
            file=sys.stderr,
        )
        return 1
    del snap["holds"][tag]
    return 0


def _cmd_destroy(state: dict[str, Any], args: list[str]) -> int:
    if len(args) != 1 or args[0].startswith("-"):
        print(f"invalid destroy arguments: {args}", file=sys.stderr)
        return 2
    target = args[0]
    if "@" not in target:
        if target not in state.get("datasets", {}):
            print(f"cannot open '{target}': dataset does not exist", file=sys.stderr)
            return 1
        del state["datasets"][target]
        return 0

    ds_name, snap, idx = _find_snap(state, target)
    if snap is None:
        print(f"could not find any snapshots to destroy; check snapshot names.", file=sys.stderr)
        return 1
    if snap.get("holds"):
        print(f"cannot destroy '{target}': dataset is busy", file=sys.stderr)
        return 1
    state["datasets"][ds_name]["snapshots"].pop(idx)
    return 0


def _cmd_allow(state: dict[str, Any], args: list[str]) -> int:
    if len(args) == 4 and args[0] == "-u":
        user, perms_raw, ds_name = args[1], args[2], args[3]
        ds = state.get("datasets", {}).get(ds_name)
        if ds is None:
            print(f"cannot open '{ds_name}': dataset does not exist", file=sys.stderr)
            return 1
        existing = set(ds.setdefault("allow", {}).get(user, []))
        existing.update(p for p in perms_raw.split(",") if p)
        ds["allow"][user] = sorted(existing)
        return 0
    print(f"unsupported allow args: {args}", file=sys.stderr)
    return 2


def _cmd_send(state: dict[str, Any], args: list[str]) -> int:
    from_arg: str | None = None
    i = 0
    positional: list[str] = []
    while i < len(args):
        tok = args[i]
        if tok == "-i" and i + 1 < len(args):
            from_arg = args[i + 1]
            i += 2
        elif tok.startswith("-"):
            print(f"unsupported send option: {tok}", file=sys.stderr)
            return 2
        else:
            positional.append(tok)
            i += 1

    if len(positional) != 1 or "@" not in positional[0]:
        print(f"invalid send arguments: {args}", file=sys.stderr)
        return 2

    full_snap = positional[0]
    ds_name, snap, snap_idx = _find_snap(state, full_snap)
    if snap is None:
        print(f"cannot send '{full_snap}': dataset does not exist", file=sys.stderr)
        return 1

    perm_err = _check_delegation(state, ds_name, "send")
    if perm_err:
        print(perm_err, file=sys.stderr)
        return 1

    payload: dict[str, Any] = {
        "kind": "fakezfs-stream",
        "incremental": False,
        "dataset": ds_name,
        "name": snap["name"],
        "guid": str(snap["guid"]),
        "creation": int(snap["creation"]),
    }

    if from_arg is not None:
        if from_arg.startswith("@"):
            from_full = f"{ds_name}{from_arg}"
        elif "@" in from_arg:
            from_full = from_arg
        else:
            from_full = f"{ds_name}@{from_arg}"
        from_ds, from_snap, from_idx = _find_snap(state, from_full)
        if from_snap is None or from_ds != ds_name:
            print(f"cannot send '{full_snap}': incremental source '{from_full}' does not exist", file=sys.stderr)
            return 1
        if from_idx >= snap_idx:
            print(f"cannot send '{full_snap}': incremental source is not earlier", file=sys.stderr)
            return 1
        payload["incremental"] = True
        payload["from_name"] = from_snap["name"]
        payload["from_guid"] = str(from_snap["guid"])

    sys.stdout.buffer.write((json.dumps(payload) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


def _cmd_recv(state: dict[str, Any], args: list[str]) -> int:
    props: dict[str, str] = {}
    force = False
    unmounted = False
    positional: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "-u":
            unmounted = True
            i += 1
        elif tok == "-F":
            force = True
            i += 1
        elif tok == "-o" and i + 1 < len(args):
            kv = args[i + 1]
            if "=" not in kv:
                print(f"invalid -o property: {kv}", file=sys.stderr)
                return 2
            k, v = kv.split("=", 1)
            props[k] = v
            i += 2
        elif tok.startswith("-"):
            print(f"unsupported recv option: {tok}", file=sys.stderr)
            return 2
        else:
            positional.append(tok)
            i += 1

    if len(positional) != 1:
        print(f"invalid recv target: {args}", file=sys.stderr)
        return 2

    target_ds = positional[0]
    raw = sys.stdin.buffer.read()
    if not raw:
        print("cannot receive: empty stream", file=sys.stderr)
        return 1
    try:
        stream = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"cannot receive: invalid stream ({exc})", file=sys.stderr)
        return 1

    if not isinstance(stream, dict) or stream.get("kind") != "fakezfs-stream":
        print("cannot receive: unrecognized stream format", file=sys.stderr)
        return 1

    datasets: dict[str, dict[str, Any]] = state.setdefault("datasets", {})
    parent = target_ds.rsplit("/", 1)[0] if "/" in target_ds else ""
    if parent and parent not in datasets:
        print(f"cannot receive: parent dataset '{parent}' does not exist", file=sys.stderr)
        return 1

    is_inc = bool(stream.get("incremental", False))
    if not is_inc:
        if target_ds in datasets and not force:
            print(
                f"cannot receive new filesystem stream: destination '{target_ds}' exists",
                file=sys.stderr,
            )
            return 1
        ds_obj = add_dataset(
            state,
            target_ds,
            mountpoint="none",
            mounted="no" if (unmounted or props.get("canmount") == "off") else "yes",
            canmount=props.get("canmount", "on"),
            readonly=props.get("readonly", "off"),
        )
        add_snapshot(
            state,
            target_ds,
            stream["name"],
            creation=int(stream["creation"]),
            guid=str(stream["guid"]),
        )
        return 0

    # Incremental receive
    if target_ds not in datasets:
        print(
            f"cannot receive incremental stream: destination '{target_ds}' does not exist",
            file=sys.stderr,
        )
        return 1
    ds_obj = datasets[target_ds]
    snaps = ds_obj.get("snapshots", [])
    if not snaps:
        print(
            f"cannot receive incremental stream: destination '{target_ds}' has no snapshots",
            file=sys.stderr,
        )
        return 1

    snaps_sorted = sorted(snaps, key=lambda s: (int(s["creation"]), s["name"]))
    latest = snaps_sorted[-1]
    if not force and (
        latest["name"] != stream.get("from_name")
        or str(latest["guid"]) != str(stream.get("from_guid"))
    ):
        print(
            f"cannot receive incremental stream: most recent snapshot of {target_ds} "
            f"does not match incremental source",
            file=sys.stderr,
        )
        return 1

    for k, v in props.items():
        ds_obj[k] = v
    if unmounted or props.get("canmount") == "off":
        ds_obj["mounted"] = "no"

    add_snapshot(
        state,
        target_ds,
        stream["name"],
        creation=int(stream["creation"]),
        guid=str(stream["guid"]),
    )
    return 0


def _cmd_get(state: dict[str, Any], args: list[str]) -> int:
    cols = ["name", "property", "value", "source"]
    i = 0
    positional: list[str] = []
    while i < len(args):
        tok = args[i]
        if tok in ("-H", "-p"):
            i += 1
        elif tok == "-o" and i + 1 < len(args):
            cols = args[i + 1].split(",")
            i += 2
        elif tok.startswith("-"):
            print(f"invalid option {tok}", file=sys.stderr)
            return 2
        else:
            positional.append(tok)
            i += 1

    if len(positional) < 2:
        print(f"invalid get arguments: {args}", file=sys.stderr)
        return 2

    props = positional[0].split(",")
    targets = positional[1:]
    datasets = state.get("datasets", {})
    for tgt in targets:
        if "@" in tgt:
            ds_name, snap, _ = _find_snap(state, tgt)
            if snap is None:
                print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                return 1
            for prop in props:
                if prop == "creation":
                    val = str(int(snap["creation"]))
                    src = "-"
                elif prop == "createtxg":
                    val = str(int(snap.get("createtxg", 100)))
                    src = "-"
                elif prop == "guid":
                    val = str(snap["guid"])
                    src = "-"
                elif prop == "type":
                    val = "snapshot"
                    src = "-"
                elif ":" in prop:
                    val, src = _resolve_user_prop(state, ds_name, prop, snap)
                elif prop in snap.get("properties", {}):
                    val = str(snap["properties"][prop])
                    src = "local"
                else:
                    val = "-"
                    src = "-"
                row_map = {"name": tgt, "property": prop, "value": val, "source": src}
                print("\t".join(row_map.get(c, "-") for c in cols))
            continue

        if tgt not in datasets:
            print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
            return 1
        ds = datasets[tgt]
        for prop in props:
            if prop == "mounted":
                val, src = ds.get("mounted", "yes"), "-"
            elif prop == "mountpoint":
                val, src = ds.get("mountpoint", "none"), "local"
            elif prop == "quota":
                val, src = str(int(ds.get("quota", 0))), "local"
            elif prop == "used":
                val, src = str(int(ds.get("used", 0))), "-"
            elif prop == "canmount":
                val, src = ds.get("canmount", "on"), "local"
            elif prop == "readonly":
                val, src = ds.get("readonly", "off"), "local"
            elif ":" in prop:
                val, src = _resolve_user_prop(state, tgt, prop)
            else:
                val = str(ds.get(prop, "-"))
                src = "local" if prop in ds else "-"
            row_map = {"name": tgt, "property": prop, "value": val, "source": src}
            print("\t".join(row_map.get(c, "-") for c in cols))
    return 0


def _cmd_set(state: dict[str, Any], args: list[str]) -> int:
    if len(args) < 2 or "=" not in args[0]:
        print("usage: zfs set <prop>=<val> <dataset|snapshot>...", file=sys.stderr)
        return 2
    prop, val = args[0].split("=", 1)
    for tgt in args[1:]:
        if "@" in tgt:
            _ds_name, snap, _ = _find_snap(state, tgt)
            if snap is None:
                print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                return 1
            if ":" not in prop:
                print(f"cannot set property '{prop}' on snapshot '{tgt}': only user properties supported", file=sys.stderr)
                return 1
            snap.setdefault("properties", {})[prop] = val
        else:
            ds = state.get("datasets", {}).get(tgt)
            if ds is None:
                print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                return 1
            ds[prop] = val
    return 0


def _cmd_inherit(state: dict[str, Any], args: list[str]) -> int:
    if len(args) < 2:
        print("usage: zfs inherit <prop> <dataset|snapshot>...", file=sys.stderr)
        return 2
    prop = args[0]
    for tgt in args[1:]:
        if "@" in tgt:
            _ds_name, snap, _ = _find_snap(state, tgt)
            if snap is None:
                print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                return 1
            snap.get("properties", {}).pop(prop, None)
        else:
            ds = state.get("datasets", {}).get(tgt)
            if ds is None:
                print(f"cannot open '{tgt}': dataset does not exist", file=sys.stderr)
                return 1
            ds.pop(prop, None)
    return 0


def _escape_diff_path(path: str, *, escape_non_ascii: bool) -> str:
    """Mirror OpenZFS `zfs diff -H` `\\0ooo` byte escaping (tab, newline, backslash, control, optional non-ASCII)."""
    out: list[str] = []
    for b in path.encode("utf-8", "surrogateescape"):
        if b < 0x20 or b in (0x5C, 0x7F) or (escape_non_ascii and b >= 0x80):
            out.append(f"\\0{b:03o}")
        else:
            out.append(chr(b))
    return "".join(out)


def _walk_snap_tree(root: str) -> dict[str, tuple[str, bytes]]:
    """Map relative path -> (ftype, digest_or_target) for a snapshot directory on disk."""
    out: dict[str, tuple[str, bytes]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir != ".":
            out[rel_dir] = ("/", b"")
        for name in list(dirnames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                rel = os.path.relpath(full, root)
                out[rel] = ("@", os.readlink(full).encode("utf-8", "surrogateescape"))
                dirnames.remove(name)
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("@", os.readlink(full).encode("utf-8", "surrogateescape"))
            elif stat.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                with open(full, "rb") as fh:
                    while chunk := fh.read(65536):
                        h.update(chunk)
                out[rel] = ("F", h.digest())
    return out


def _diff_from_disk(mp: str, snap_a: str, snap_b: str) -> list[dict[str, str]]:
    dir_a = os.path.join(mp, ".zfs", "snapshot", snap_a)
    dir_b = os.path.join(mp, ".zfs", "snapshot", snap_b)
    if not (os.path.isdir(dir_a) and os.path.isdir(dir_b)):
        return []
    tree_a = _walk_snap_tree(dir_a)
    tree_b = _walk_snap_tree(dir_b)
    mp_clean = mp.rstrip("/")
    items: list[dict[str, str]] = []
    touched_dirs: set[str] = set()
    for rel in sorted(set(tree_a) | set(tree_b)):
        a = tree_a.get(rel)
        b = tree_b.get(rel)
        full = f"{mp_clean}/{rel}"
        parent = os.path.dirname(rel)
        if a is None and b is not None:
            items.append({"op": "+", "type": b[0], "path": full})
            if parent:
                touched_dirs.add(parent)
        elif b is None and a is not None:
            items.append({"op": "-", "type": a[0], "path": full})
            if parent:
                touched_dirs.add(parent)
        elif a is not None and b is not None and a != b:
            items.append({"op": "M", "type": b[0], "path": full})
            if parent:
                touched_dirs.add(parent)
    for d in sorted(touched_dirs):
        if d in tree_a and d in tree_b:
            items.append({"op": "M", "type": "/", "path": f"{mp_clean}/{d}"})
    return items


def _cmd_diff(state: dict[str, Any], args: list[str]) -> int:
    show_type = False
    scripted = False
    show_time = False
    no_escape = False
    positional: list[str] = []
    for tok in args:
        if tok.startswith("-") and len(tok) > 1:
            for ch in tok[1:]:
                if ch == "F":
                    show_type = True
                elif ch == "H":
                    scripted = True
                elif ch == "t":
                    show_time = True
                elif ch == "h":
                    no_escape = True
                else:
                    print(f"invalid option -{ch}", file=sys.stderr)
                    return 2
        else:
            positional.append(tok)
    if len(positional) != 2 or "@" not in positional[0] or "@" not in positional[1]:
        print("usage: zfs diff [-FHth] <ds>@<snap1> <ds>@<snap2>", file=sys.stderr)
        return 2
    ds_a, snap_a, idx_a = _find_snap(state, positional[0])
    ds_b, snap_b, idx_b = _find_snap(state, positional[1])
    if snap_a is None:
        print(f"cannot open '{positional[0]}': dataset does not exist", file=sys.stderr)
        return 1
    if snap_b is None:
        print(f"cannot open '{positional[1]}': dataset does not exist", file=sys.stderr)
        return 1
    if ds_a != ds_b:
        print("cannot diff snapshots from different datasets", file=sys.stderr)
        return 1
    perm_err = _check_delegation(state, ds_a, "diff")
    if perm_err:
        print(perm_err, file=sys.stderr)
        return 1
    txg_a, txg_b = int(snap_a.get("createtxg", idx_a)), int(snap_b.get("createtxg", idx_b))
    if (txg_a, idx_a) >= (txg_b, idx_b):
        print(f"cannot diff '{positional[0]}' and '{positional[1]}': not an earlier snapshot", file=sys.stderr)
        return 1
    ds = state["datasets"][ds_a]
    key = f"{snap_a['name']}..{snap_b['name']}"
    raw_items = ds.get("diffs", {}).get(key)
    if raw_items is None:
        mp = ds.get("mountpoint", "none")
        raw_items = _diff_from_disk(mp, snap_a["name"], snap_b["name"]) if mp and mp != "none" else []
    ts = str(int(snap_b["creation"]))
    for entry in raw_items:
        if isinstance(entry, str):
            print(entry)
            continue
        op = entry["op"]
        ftype = entry.get("type", "F")
        p1 = _escape_diff_path(entry["path"], escape_non_ascii=not no_escape)
        cols: list[str] = []
        if show_time:
            cols.append(ts)
        cols.append(op)
        if show_type:
            cols.append(ftype)
        if op == "R":
            p2 = _escape_diff_path(entry["new_path"], escape_non_ascii=not no_escape)
            if scripted:
                cols.extend([p1, p2])
            else:
                cols.append(f"{p1} -> {p2}")
        else:
            cols.append(p1)
        print("\t".join(cols))
    return 0


def _cmd_rename(state: dict[str, Any], args: list[str]) -> int:
    if len(args) != 2 or "@" not in args[0] or "@" not in args[1]:
        print("usage: zfs rename <ds>@<old> <ds>@<new>", file=sys.stderr)
        return 2
    old_ds, old_snap = args[0].split("@", 1)
    new_ds, new_snap = args[1].split("@", 1)
    if old_ds != new_ds or not old_snap or not new_snap:
        print("cannot rename snapshot across datasets", file=sys.stderr)
        return 1
    ds_obj = state["datasets"].get(old_ds)
    if ds_obj is None:
        print(f"cannot open '{args[0]}': dataset does not exist", file=sys.stderr)
        return 1
    snaps = ds_obj.get("snapshots", [])
    if any(s["name"] == new_snap for s in snaps):
        print(f"cannot rename to '{args[1]}': snapshot already exists", file=sys.stderr)
        return 1
    for s in snaps:
        if s["name"] == old_snap:
            s["name"] = new_snap
            return 0
    print(f"cannot open '{args[0]}': snapshot does not exist", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("missing zfs subcommand", file=sys.stderr)
        return 2

    state_file = _state_path()
    lock_file = f"{state_file}.lock"
    os.makedirs(os.path.dirname(os.path.abspath(state_file)), exist_ok=True)

    with open(lock_file, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        state = load_state(state_file)
        state.setdefault("history", []).append(list(args))

        subcmd = args[0]
        rest = args[1:]

        injected = _check_fail_rule(state, subcmd, rest)
        if injected is not None:
            rc, msg = injected
            save_state(state_file, state)
            print(msg, file=sys.stderr)
            return rc

        handlers = {
            "list": _cmd_list,
            "get": _cmd_get,
            "set": _cmd_set,
            "inherit": _cmd_inherit,
            "snapshot": _cmd_snapshot,
            "hold": _cmd_hold,
            "holds": _cmd_holds,
            "release": _cmd_release,
            "destroy": _cmd_destroy,
            "diff": _cmd_diff,
            "rename": _cmd_rename,
            "allow": _cmd_allow,
            "send": _cmd_send,
            "recv": _cmd_recv,
            "receive": _cmd_recv,
        }
        handler = handlers.get(subcmd)
        if handler is None:
            save_state(state_file, state)
            print(f"unrecognized command '{subcmd}'", file=sys.stderr)
            return 2

        rc = handler(state, rest)
        save_state(state_file, state)
        return rc


if __name__ == "__main__":
    sys.exit(main())
