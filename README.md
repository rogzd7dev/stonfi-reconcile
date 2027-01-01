# stonfi-reconcile

Read-only pool snapshot and reconciliation tooling for STON.fi. It fetches
the public pool list from the STON.fi API, validates it, stores it as a
JSON snapshot, and diffs two snapshots so changes between runs stay
visible and auditable.

The tool only ever compares API snapshots against each other. It does
not read or verify anything on-chain, so a diff proves that the API
responses changed, not that the underlying chain state did.

Pure Python standard library. No third-party dependencies, no accounts,
no keys, no signing, and no trading endpoints. It never places, signs, or
submits an order, and it runs as a short-lived command, not a resident
process.

## Features

- Read-only pool fetch: reads the public pool list and, on request, a
  single pool detail record. Only GET requests are used.
- Fail-closed validation: a response that is not JSON, has an empty pool
  list, repeats a pool address, carries a missing or invalid address, or
  contains a pool whose required field is missing, null or not a
  non-negative integer string raises an error instead of producing
  partial data. A failed request is not retried; run the command again.
- Optional value fields: USD-denominated, APY and volume fields may be
  absent from a pool record; they are then stored as null, and the
  snapshot records how many pools are missing each such field.
- Atomic snapshot writes: parent directories are created as needed, and
  a snapshot is written to a temporary file, flushed and synced to disk,
  then renamed over the target path, so a failed run never leaves a
  half-written snapshot behind.
- Fail-closed snapshot loading: a snapshot that is corrupted, has an
  unsupported schema version, or holds a different number of pools than
  it states raises an error on load, and the previous good snapshot is
  left untouched.
- Checked diffing: two snapshots can only be diffed when their schema
  version and limit agree, and when the older snapshot was not fetched
  after the newer one; otherwise an error naming both fetch timestamps
  is raised. A fetch time that cannot be read is an error too. The source pool count may differ between the two
  snapshots: pools present in only one snapshot are reported as added
  or removed, and the diff output records both snapshots' fetch
  timestamps and source pool counts. When the snapshots were taken
  with a limit, the diff command prints a warning on stderr that pools
  near the truncation boundary may appear added or removed.
- Two-snapshot diff: reports pools added, pools removed, and every
  changed tracked field with its old and new values.
- Hardened CLI: results are printed to stdout as complete JSON, one-line
  summaries go to stderr, and failures exit non-zero with a single
  stderr line and no stack trace.
- Errors are logged to the log file and to stderr, and are raised to the
  caller. Nothing is silently swallowed; a failure to write the log file
  itself never raises and never hides the original error.

## Tracked fields

For each pool the snapshot keeps these fields:

- reserve0, reserve1 (required)
- lp_total_supply (required), lp_total_supply_usd, lp_price_usd
- volume_24h_usd
- apy_1d, apy_7d, apy_30d
- deprecated, is_locked
- token0_address, token1_address, router_address

Numeric values are passed through exactly as the API returns them
(integers and decimals encoded as strings); the tool does not rescale or
reinterpret them.

## Snapshot format

A snapshot is a JSON object with these top-level fields:

- schema_version: snapshot format version (currently 1)
- fetched_at: fetch timestamp (UTC, ISO 8601)
- pool_count: number of pools stored in this snapshot
- source_pool_count: number of pools in the full API response before
  any limit was applied
- limit: the limit applied to this snapshot (0 means no limit)
- missing_counts: for each optional USD, APY and volume field, how many
  stored pools have no value for it
- pools: pool records keyed by pool address

In a full snapshot of 52,088 pools, 51,436 pools had no volume_24h_usd
value; those pools are recorded with a null value for that field, not 0.

## Usage

Take a snapshot of the pool list:

```bash
python3 stonfi_reconcile.py snapshot --out snapshots/snap1.json --limit 200
```

The `--limit` option keeps only the first N pools after sorting by pool
address. It is an address-order cut, handy for a quick trial run; it is
not a liquidity ranking and does not select the largest pools. Omit it
(or pass 0) to snapshot the full list. A negative limit is rejected.

Take a second snapshot later, then diff the two:

```bash
python3 stonfi_reconcile.py snapshot --out snapshots/snap2.json --limit 200
python3 stonfi_reconcile.py diff --old snapshots/snap1.json --new snapshots/snap2.json
```

Both commands print their full result as JSON on stdout and a one-line
summary on stderr. The diff command can also write its JSON result to a
file with `--out`:

```bash
python3 stonfi_reconcile.py diff --old snapshots/snap1.json --new snapshots/snap2.json --out diffs/diff1.json
```

The diff command refuses an `--out` path that is one of its two input
snapshots.

Errors are appended to the log file given by `--log` (default
`logs/reconcile.log`) and also printed to stderr. On failure the command
exits with status 1 and prints a single error line to stderr.

## Development and testing

Requirements: Python 3.11 or newer. There are no third-party
dependencies; everything runs on the standard library alone.

Run the full unit test suite with ResourceWarning promoted to an error:

```bash
python3 -W error::ResourceWarning -m unittest test_stonfi_reconcile -v
```

The suite currently contains 41 tests. The tests fake
only the transport layer (the `http_get` callable); all parsing,
snapshot, and diff logic under test is real. Coverage includes fetch
plus snapshot readback with real values, diff of added, removed and
changed pools, diffs where the pool count grows, shrinks, or changes
on both sides at once, the stderr warning for limited snapshots, pool detail parsing, malformed non-JSON responses, a
missing required field, a network failure that must be logged, a
corrupted snapshot that must fail closed while the previous snapshot
stays byte-identical, directory creation before writes, a log write
failure that must not raise, empty, duplicate, non-string, empty-string
and missing pool addresses, optional fields stored as null with
per-field missing counts, snapshot metadata checks (schema version,
source pool count, limit, fetch-time ordering), and CLI behaviour
(required arguments, negative limit rejection, complete untruncated JSON
on stdout, diff written to an output file, and single-line stderr with
no stack trace on failure). Further tests feed the tool hostile or
damaged input: null, negative and NaN reserves, truncated, non-UTF-8 and
deeply nested snapshot files, unreadable fetch times, an output path that
would overwrite an input, and a stdout reader that closes early.

Continuous integration runs the same command on Python 3.11 and
Python 3.12.

## Disclaimer

This project is a read-only data tool. It does not place orders, hold
funds, sign transactions, or provide execution of any kind, and nothing
in this project constitutes trading advice, financial advice, or a
recommendation to buy or sell anything. Market data may be incomplete,
delayed, or wrong; verify independently before relying on it.

## License

MIT. See `LICENSE`.
