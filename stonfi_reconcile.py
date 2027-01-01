"""STON.fi read-only pool snapshot and reconcile tool. Pure stdlib.

Fetches the public pool list from the STON.fi API, validates it, stores
it as a JSON snapshot, and diffs two snapshots. It only ever compares
API snapshots against each other; nothing is verified on-chain.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://api.ston.fi"
SCHEMA_VERSION = 1
TRACKED = ["reserve0", "reserve1", "lp_total_supply", "lp_total_supply_usd",
           "lp_price_usd", "volume_24h_usd", "apy_1d", "apy_7d", "apy_30d",
           "deprecated", "is_locked", "token0_address", "token1_address",
           "router_address"]
REQUIRED_FIELDS = ("reserve0", "reserve1", "lp_total_supply")
OPTIONAL_NUMERIC_FIELDS = ("lp_total_supply_usd", "lp_price_usd",
                           "volume_24h_usd", "apy_1d", "apy_7d", "apy_30d")


_UINT = re.compile(r"[0-9]+")


class ReconcileError(Exception):
    pass


def _reject_constant(name):
    raise ValueError("invalid JSON number " + name)


def _loads(raw):
    """Strict JSON: UTF-8 only, and no NaN or Infinity literals."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw, parse_constant=_reject_constant)


def _ensure_parent(path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def log_error(log_path, msg):
    """Append msg to the log file and echo it to stderr.

    Never raises: if the log file cannot be written, the message is
    still written to stderr so the failure stays visible.
    """
    line = (datetime.now(timezone.utc).isoformat() + " ERROR "
            + " ".join(str(msg).split()) + "\n")
    if log_path:
        try:
            _ensure_parent(log_path)
            with open(log_path, "a", encoding="utf-8",
                      errors="backslashreplace") as f:
                f.write(line)
        except OSError:
            pass
    sys.stderr.write(line)


def _logged(err):
    """Mark an exception as already reported through log_error."""
    err.logged = True
    return err


def default_http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "stonfi-reconcile/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def parse_pools(raw):
    try:
        data = _loads(raw)
    except Exception as e:
        raise ReconcileError("non-json response: " + str(e))
    if not isinstance(data, dict) or "pool_list" not in data:
        raise ReconcileError("missing pool_list field")
    if not isinstance(data["pool_list"], list):
        raise ReconcileError("pool_list is not a list")
    if not data["pool_list"]:
        raise ReconcileError("pool_list is empty")
    out = {}
    for i, p in enumerate(data["pool_list"]):
        if not isinstance(p, dict):
            raise ReconcileError("pool entry is not an object at index " + str(i))
        addr = p.get("address")
        if not isinstance(addr, str) or not addr:
            raise ReconcileError("pool address missing or invalid at index " + str(i))
        if addr in out:
            raise ReconcileError("duplicate pool address: " + addr)
        for f in REQUIRED_FIELDS:
            if f not in p:
                raise ReconcileError("pool missing field " + f + " at index " + str(i))
            if not isinstance(p[f], str) or not _UINT.fullmatch(p[f]):
                raise ReconcileError(
                    "pool field " + f + " is not a non-negative integer string"
                    + " at index " + str(i))
        out[addr] = {k: p.get(k) for k in TRACKED}
    return out


def fetch_pools(http_get=None, log_path=None):
    getter = http_get or default_http_get
    try:
        raw = getter(BASE + "/v1/pools")
    except Exception as e:
        err = ReconcileError("network failure: " + str(e))
        log_error(log_path, str(err))
        raise _logged(err)
    try:
        return parse_pools(raw)
    except ReconcileError as e:
        log_error(log_path, str(e))
        raise _logged(e)


def fetch_pool_detail(address, http_get=None, log_path=None):
    getter = http_get or default_http_get
    try:
        data = _loads(getter(
            BASE + "/v1/pools/" + urllib.parse.quote(address, safe="")))
    except Exception as e:
        err = ReconcileError("pool detail failure: " + str(e))
        log_error(log_path, str(err))
        raise _logged(err)
    if not isinstance(data, dict) or "pool" not in data or not isinstance(data["pool"], dict):
        err = ReconcileError("pool detail missing pool field")
        log_error(log_path, str(err))
        raise _logged(err)
    return data["pool"]


def make_snapshot(pools, fetched_at=None, source_pool_count=None, limit=0):
    missing_counts = {
        f: sum(1 for p in pools.values() if p.get(f) is None)
        for f in OPTIONAL_NUMERIC_FIELDS
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
        "pool_count": len(pools),
        "source_pool_count": len(pools) if source_pool_count is None else source_pool_count,
        "limit": limit,
        "missing_counts": missing_counts,
        "pools": pools,
    }


def save_snapshot(snap, path):
    _ensure_parent(path)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, sort_keys=True,
                      allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def load_snapshot(path):
    # fail-closed: anything that is not a complete snapshot written by this
    # version raises, and the caller must not overwrite the old snapshot
    with open(path, "rb") as f:
        raw = f.read()
    try:
        data = _loads(raw)
    except (ValueError, RecursionError) as e:
        raise ReconcileError("snapshot is not valid JSON: " + path + ": " + str(e))
    if not isinstance(data, dict) or "pools" not in data or not isinstance(data["pools"], dict):
        raise ReconcileError("snapshot missing pools field: " + path)
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ReconcileError(
            "unsupported snapshot schema_version "
            + repr(data.get("schema_version")) + ": " + path)
    if data.get("pool_count") != len(data["pools"]):
        raise ReconcileError(
            "snapshot pool_count " + repr(data.get("pool_count"))
            + " does not match its " + str(len(data["pools"])) + " pools: " + path)
    for addr, pool in data["pools"].items():
        if not isinstance(pool, dict):
            raise ReconcileError("snapshot pool " + addr + " is not an object: " + path)
    return data


def _parse_time(snap, which):
    """A fetch time that cannot be compared is an error, never a skipped check."""
    value = snap.get("fetched_at")
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise ReconcileError(
            which + " snapshot fetched_at is not an ISO 8601 time with a"
            + " UTC offset: " + repr(value))
    return parsed


def _check_diff_compatible(old, new):
    for key in ("schema_version", "limit"):
        if old.get(key) != new.get(key):
            raise ReconcileError(
                "snapshot " + key + " mismatch: old=" + repr(old.get(key))
                + " new=" + repr(new.get(key))
                + " (old fetched_at=" + str(old.get("fetched_at"))
                + ", new fetched_at=" + str(new.get("fetched_at")) + ")")
    if _parse_time(old, "old") > _parse_time(new, "new"):
        raise ReconcileError(
            "old snapshot is newer than new snapshot"
            + " (old fetched_at=" + str(old.get("fetched_at"))
            + ", new fetched_at=" + str(new.get("fetched_at")) + ")")


def diff_snapshots(old, new):
    _check_diff_compatible(old, new)
    oldp, newp = old["pools"], new["pools"]
    added = sorted(set(newp) - set(oldp))
    removed = sorted(set(oldp) - set(newp))
    changed = []
    for addr in sorted(set(oldp) & set(newp)):
        for field in TRACKED:
            if oldp[addr].get(field) != newp[addr].get(field):
                changed.append({"address": addr, "field": field,
                                "old": oldp[addr].get(field),
                                "new": newp[addr].get(field)})
    return {"added": added, "removed": removed, "changed": changed,
            "added_count": len(added), "removed_count": len(removed),
            "changed_count": len(changed),
            "old_fetched_at": old.get("fetched_at"),
            "new_fetched_at": new.get("fetched_at"),
            "old_source_pool_count": old.get("source_pool_count"),
            "new_source_pool_count": new.get("source_pool_count")}


def _same_file(a, b):
    if os.path.realpath(a) == os.path.realpath(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _print_json(obj):
    """Print obj to stdout; a reader that closes early (head) is not an error."""
    try:
        print(json.dumps(obj, sort_keys=True, allow_nan=False), flush=True)
    except BrokenPipeError:
        # keep the interpreter from failing again when it flushes at exit
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    ap = argparse.ArgumentParser(
        prog="stonfi_reconcile",
        description="Read-only STON.fi pool snapshot and reconcile tool.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_snap = sub.add_parser("snapshot", help="fetch the pool list and write a snapshot")
    p_snap.add_argument("--out", required=True, help="path of the snapshot file to write")
    p_snap.add_argument("--log", default="logs/reconcile.log")
    p_snap.add_argument("--limit", type=int, default=0,
                        help="keep only the first N pools sorted by address; 0 means no limit")
    p_diff = sub.add_parser("diff", help="diff two snapshots")
    p_diff.add_argument("--old", required=True, help="path of the older snapshot")
    p_diff.add_argument("--new", required=True, help="path of the newer snapshot")
    p_diff.add_argument("--out", default=None,
                        help="optional path to also write the diff JSON to")
    p_diff.add_argument("--log", default="logs/reconcile.log")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "snapshot":
            if a.limit < 0:
                raise ReconcileError("--limit must be >= 0, got " + str(a.limit))
            pools = fetch_pools(log_path=a.log)
            source_pool_count = len(pools)
            if a.limit:
                pools = dict(sorted(pools.items())[:a.limit])
            snap = make_snapshot(pools, source_pool_count=source_pool_count,
                                 limit=a.limit)
            save_snapshot(snap, a.out)
            sys.stderr.write(
                "snapshot pools=" + str(snap["pool_count"])
                + " source_pools=" + str(snap["source_pool_count"])
                + " fetched_at=" + snap["fetched_at"]
                + " out=" + a.out + "\n")
            _print_json(snap)
            return 0
        if a.out and (_same_file(a.out, a.old) or _same_file(a.out, a.new)):
            raise ReconcileError("--out would overwrite an input snapshot: " + a.out)
        old_snap = load_snapshot(a.old)
        new_snap = load_snapshot(a.new)
        d = diff_snapshots(old_snap, new_snap)
        if old_snap.get("limit") or new_snap.get("limit"):
            sys.stderr.write(
                "warning: snapshots were taken with a limit; pools near "
                "the truncation boundary may appear added or removed\n")
        if a.out:
            save_snapshot(d, a.out)
        sys.stderr.write(
            "diff added=" + str(d["added_count"])
            + " removed=" + str(d["removed_count"])
            + " changed=" + str(d["changed_count"]) + "\n")
        _print_json(d)
        return 0
    except (ReconcileError, OSError, ValueError) as e:
        if not getattr(e, "logged", False):
            log_error(a.log, str(e))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
