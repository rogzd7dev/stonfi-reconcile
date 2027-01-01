import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

import stonfi_reconcile as m


def sample_pool(addr, reserve0="100"):
    return {"address": addr, "reserve0": reserve0, "reserve1": "200",
            "lp_total_supply": "1000",
            "lp_total_supply_usd": "123.45", "lp_price_usd": "1.5",
            "volume_24h_usd": "10.0",
            "apy_1d": "0.1", "apy_7d": "0.1", "apy_30d": "0.1",
            "deprecated": False, "is_locked": False,
            "token0_address": "T0", "token1_address": "T1",
            "router_address": "R1",
            "lp_fee": "7", "protocol_fee": "3", "tags": []}


def payload(pools):
    return json.dumps({"pool_list": pools}).encode()


class Tests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = self.td.name
        self.log = os.path.join(self.dir, "err.log")

    def tearDown(self):
        self.td.cleanup()

    # ---- baseline behaviour ----

    def test_fetch_and_snapshot_readback(self):
        getter = lambda url: payload([sample_pool("A1"), sample_pool("A2")])
        pools = m.fetch_pools(http_get=getter, log_path=self.log)
        snap = m.make_snapshot(pools, fetched_at="2026-12-31T00:00:00+00:00")
        path = os.path.join(self.dir, "s.json")
        m.save_snapshot(snap, path)
        back = m.load_snapshot(path)
        self.assertEqual(back["pool_count"], 2)
        self.assertEqual(back["pools"]["A1"]["lp_total_supply_usd"], "123.45")
        self.assertEqual(back["pools"]["A2"]["reserve0"], "100")
        self.assertEqual(back["schema_version"], 1)
        self.assertEqual(back["source_pool_count"], 2)
        self.assertEqual(back["limit"], 0)
        self.assertEqual(back["missing_counts"]["lp_total_supply_usd"], 0)

    def test_diff_real_values(self):
        old = m.make_snapshot({"A1": m.parse_pools(payload([sample_pool("A1")]))["A1"],
                               "A2": m.parse_pools(payload([sample_pool("A2")]))["A2"]})
        new_pools = m.parse_pools(payload([sample_pool("A1", reserve0="999"),
                                           sample_pool("A3")]))
        new = m.make_snapshot(new_pools)
        d = m.diff_snapshots(old, new)
        self.assertEqual(d["added"], ["A3"])
        self.assertEqual(d["removed"], ["A2"])
        self.assertEqual(d["changed_count"], 1)
        self.assertEqual(d["changed"][0]["field"], "reserve0")
        self.assertEqual(d["changed"][0]["old"], "100")
        self.assertEqual(d["changed"][0]["new"], "999")

    def test_detail_parse(self):
        getter = lambda url: json.dumps({"pool": sample_pool("A9")}).encode()
        p = m.fetch_pool_detail("A9", http_get=getter, log_path=self.log)
        self.assertEqual(p["address"], "A9")

    def test_malformed_non_json(self):
        with self.assertRaises(m.ReconcileError):
            m.fetch_pools(http_get=lambda url: b"not-json{{{", log_path=self.log)
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("non-json", f.read())

    def test_missing_required_field(self):
        bad = sample_pool("B1")
        del bad["lp_total_supply"]
        with self.assertRaises(m.ReconcileError):
            m.fetch_pools(http_get=lambda url: payload([bad]), log_path=self.log)

    def test_network_failure_logged_not_silent(self):
        def boom(url):
            raise OSError("conn refused")
        with self.assertRaises(m.ReconcileError):
            m.fetch_pools(http_get=boom, log_path=self.log)
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("network failure", f.read())

    def test_corrupt_snapshot_fail_closed(self):
        good = os.path.join(self.dir, "good.json")
        m.save_snapshot(m.make_snapshot(
            {"A1": m.parse_pools(payload([sample_pool("A1")]))["A1"]}), good)
        with open(good, "rb") as f:
            before = f.read()
        bad = os.path.join(self.dir, "bad.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("{corrupt")
        with self.assertRaises(Exception):
            m.load_snapshot(bad)
        with open(good, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(m.load_snapshot(good)["pools"]["A1"]["reserve1"], "200")

    # ---- S1: makedirs before write; log_error never raises ----

    def test_s1_save_snapshot_creates_parent_dirs(self):
        path = os.path.join(self.dir, "deep", "deeper", "snap.json")
        snap = m.make_snapshot(m.parse_pools(payload([sample_pool("A1")])))
        m.save_snapshot(snap, path)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(m.load_snapshot(path)["pool_count"], 1)

    def test_s1_log_error_write_failure_never_raises(self):
        # log_path is an existing directory: opening it for append fails.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            m.log_error(self.dir, "disk gone")
        self.assertIn("disk gone", err.getvalue())
        # parent path blocked by a regular file: makedirs fails, still no raise.
        blocker = os.path.join(self.dir, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            m.log_error(os.path.join(blocker, "sub", "err.log"), "blocked parent")
        self.assertIn("blocked parent", err2.getvalue())

    # ---- S2: fail-closed pool list validation ----

    def test_s2_empty_pool_list_raises(self):
        with self.assertRaises(m.ReconcileError):
            m.parse_pools(payload([]))

    def test_s2_duplicate_address_raises(self):
        with self.assertRaises(m.ReconcileError):
            m.parse_pools(payload([sample_pool("A1"), sample_pool("A1")]))

    def test_s2_nonstring_address_raises(self):
        bad = sample_pool("A1")
        bad["address"] = 123
        with self.assertRaises(m.ReconcileError):
            m.parse_pools(payload([bad]))

    def test_s2_empty_address_raises(self):
        bad = sample_pool("A1")
        bad["address"] = ""
        with self.assertRaises(m.ReconcileError):
            m.parse_pools(payload([bad]))

    def test_s2_missing_address_raises(self):
        bad = sample_pool("A1")
        del bad["address"]
        with self.assertRaises(m.ReconcileError):
            m.parse_pools(payload([bad]))

    # ---- S3: required vs optional fields, missing counts ----

    def test_s3_optional_missing_becomes_none_and_counted(self):
        p1 = sample_pool("A1")
        del p1["lp_total_supply_usd"]
        del p1["apy_1d"]
        p2 = sample_pool("A2")
        del p2["lp_total_supply_usd"]
        pools = m.parse_pools(payload([p1, p2]))
        self.assertIsNone(pools["A1"]["lp_total_supply_usd"])
        self.assertIsNone(pools["A1"]["apy_1d"])
        self.assertEqual(pools["A1"]["volume_24h_usd"], "10.0")
        snap = m.make_snapshot(pools)
        self.assertEqual(snap["missing_counts"]["lp_total_supply_usd"], 2)
        self.assertEqual(snap["missing_counts"]["apy_1d"], 1)
        self.assertEqual(snap["missing_counts"]["lp_price_usd"], 0)
        self.assertEqual(snap["missing_counts"]["volume_24h_usd"], 0)

    def test_s3_missing_reserve_raises(self):
        bad = sample_pool("B2")
        del bad["reserve1"]
        with self.assertRaises(m.ReconcileError):
            m.parse_pools(payload([bad]))

    # ---- S4: snapshot metadata and diff compatibility ----

    def _snap(self, fetched_at, **kw):
        pools = m.parse_pools(payload([sample_pool("A1")]))
        return m.make_snapshot(pools, fetched_at=fetched_at, **kw)

    def test_s4_snapshot_metadata_fields(self):
        snap = self._snap("2026-12-31T00:00:00+00:00", source_pool_count=9, limit=5)
        self.assertEqual(snap["schema_version"], 1)
        self.assertEqual(snap["source_pool_count"], 9)
        self.assertEqual(snap["limit"], 5)
        self.assertEqual(snap["pool_count"], 1)

    def test_s4_diff_schema_version_mismatch_raises_with_times(self):
        old = self._snap("2026-12-30T00:00:00+00:00")
        new = self._snap("2026-12-31T00:00:00+00:00")
        new["schema_version"] = 999
        with self.assertRaises(m.ReconcileError) as ctx:
            m.diff_snapshots(old, new)
        self.assertIn("2026-12-30T00:00:00+00:00", str(ctx.exception))
        self.assertIn("2026-12-31T00:00:00+00:00", str(ctx.exception))

    # ---- R1: pool count changes must not block diff ----

    def _snap_addrs(self, addrs, fetched_at, source_pool_count=None, limit=0):
        pools = m.parse_pools(payload([sample_pool(a) for a in addrs]))
        return m.make_snapshot(pools, fetched_at=fetched_at,
                               source_pool_count=source_pool_count, limit=limit)

    def test_r1_diff_pool_added_when_source_count_grows(self):
        old = self._snap_addrs(["A1", "A2", "A3"], "2026-12-30T00:00:00+00:00",
                               source_pool_count=3)
        new = self._snap_addrs(["A1", "A2", "A3", "A4"],
                               "2026-12-31T00:00:00+00:00", source_pool_count=4)
        d = m.diff_snapshots(old, new)
        self.assertEqual(d["added"], ["A4"])
        self.assertEqual(d["removed"], [])
        self.assertEqual(d["added_count"], 1)
        self.assertEqual(d["removed_count"], 0)
        self.assertEqual(d["old_fetched_at"], "2026-12-30T00:00:00+00:00")
        self.assertEqual(d["new_fetched_at"], "2026-12-31T00:00:00+00:00")
        self.assertEqual(d["old_source_pool_count"], 3)
        self.assertEqual(d["new_source_pool_count"], 4)

    def test_r1_diff_pool_removed_when_source_count_shrinks(self):
        old = self._snap_addrs(["A1", "A2", "A3"], "2026-12-30T00:00:00+00:00",
                               source_pool_count=3)
        new = self._snap_addrs(["A1", "A2"], "2026-12-31T00:00:00+00:00",
                               source_pool_count=2)
        d = m.diff_snapshots(old, new)
        self.assertEqual(d["added"], [])
        self.assertEqual(d["removed"], ["A3"])
        self.assertEqual(d["added_count"], 0)
        self.assertEqual(d["removed_count"], 1)
        self.assertEqual(d["old_fetched_at"], "2026-12-30T00:00:00+00:00")
        self.assertEqual(d["new_fetched_at"], "2026-12-31T00:00:00+00:00")
        self.assertEqual(d["old_source_pool_count"], 3)
        self.assertEqual(d["new_source_pool_count"], 2)

    def test_r1_diff_pool_added_and_removed_together(self):
        old = self._snap_addrs(["A1", "A2", "A3"], "2026-12-30T00:00:00+00:00",
                               source_pool_count=3)
        new = self._snap_addrs(["A1", "A2", "A4"], "2026-12-31T00:00:00+00:00",
                               source_pool_count=3)
        d = m.diff_snapshots(old, new)
        self.assertEqual(d["added"], ["A4"])
        self.assertEqual(d["removed"], ["A3"])
        self.assertEqual(d["added_count"], 1)
        self.assertEqual(d["removed_count"], 1)
        self.assertEqual(d["old_fetched_at"], "2026-12-30T00:00:00+00:00")
        self.assertEqual(d["new_fetched_at"], "2026-12-31T00:00:00+00:00")
        self.assertEqual(d["old_source_pool_count"], 3)
        self.assertEqual(d["new_source_pool_count"], 3)

    def test_r1_cli_diff_limited_snapshots_warns_on_stderr(self):
        old = self._snap_addrs(["A1", "A2"], "2026-12-30T00:00:00+00:00",
                               source_pool_count=2, limit=2)
        new = self._snap_addrs(["A1", "A2", "A3"], "2026-12-31T00:00:00+00:00",
                               source_pool_count=3, limit=2)
        oldp = os.path.join(self.dir, "old.json")
        newp = os.path.join(self.dir, "new.json")
        m.save_snapshot(old, oldp)
        m.save_snapshot(new, newp)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(["diff", "--old", oldp, "--new", newp, "--log", self.log])
        self.assertEqual(rc, 0)
        d = json.loads(out.getvalue())
        self.assertEqual(d["added"], ["A3"])
        self.assertEqual(d["removed"], [])
        self.assertIn("warning", err.getvalue())
        self.assertIn("limit", err.getvalue())

    def test_s4_diff_limit_mismatch_raises(self):
        old = self._snap("2026-12-30T00:00:00+00:00", limit=100)
        new = self._snap("2026-12-31T00:00:00+00:00", limit=200)
        with self.assertRaises(m.ReconcileError):
            m.diff_snapshots(old, new)

    def test_s4_diff_old_newer_than_new_raises_with_times(self):
        old = self._snap("2027-01-02T00:00:00+00:00")
        new = self._snap("2027-01-01T00:00:00+00:00")
        with self.assertRaises(m.ReconcileError) as ctx:
            m.diff_snapshots(old, new)
        self.assertIn("2027-01-02T00:00:00+00:00", str(ctx.exception))
        self.assertIn("2027-01-01T00:00:00+00:00", str(ctx.exception))

    # ---- S5: CLI hardening ----

    def test_s5_cli_snapshot_requires_out(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                m.main(["snapshot"])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_s5_cli_negative_limit_single_line_stderr(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = m.main(["snapshot", "--out", os.path.join(self.dir, "s.json"),
                         "--limit", "-5", "--log", self.log])
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertNotIn("Traceback", err.getvalue())

    def test_s5_cli_snapshot_full_json_on_stdout(self):
        pools = [sample_pool("EQ%04d" % i) for i in range(300)]
        orig = m.default_http_get
        m.default_http_get = lambda url: payload(pools)
        try:
            out, err = io.StringIO(), io.StringIO()
            target = os.path.join(self.dir, "snap.json")
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = m.main(["snapshot", "--out", target, "--log", self.log])
        finally:
            m.default_http_get = orig
        self.assertEqual(rc, 0)
        self.assertGreater(len(out.getvalue()), 4000)
        snap = json.loads(out.getvalue())
        self.assertEqual(snap["pool_count"], 300)
        self.assertEqual(snap["source_pool_count"], 300)
        self.assertEqual(len(snap["pools"]), 300)
        self.assertIn("snapshot pools=300", err.getvalue())
        self.assertEqual(m.load_snapshot(target)["pool_count"], 300)

    def test_s5_cli_diff_out_file_and_full_stdout(self):
        old = self._snap("2026-12-30T00:00:00+00:00", source_pool_count=2)
        new_pools = m.parse_pools(payload([sample_pool("A1", reserve0="999"),
                                           sample_pool("A3")]))
        new = m.make_snapshot(new_pools, fetched_at="2026-12-31T00:00:00+00:00",
                              source_pool_count=2)
        oldp = os.path.join(self.dir, "old.json")
        newp = os.path.join(self.dir, "new.json")
        diffp = os.path.join(self.dir, "diff.json")
        m.save_snapshot(old, oldp)
        m.save_snapshot(new, newp)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(["diff", "--old", oldp, "--new", newp,
                         "--out", diffp, "--log", self.log])
        self.assertEqual(rc, 0)
        d = json.loads(out.getvalue())
        self.assertEqual(d["added"], ["A3"])
        self.assertEqual(d["changed_count"], 1)
        self.assertIn("diff added=1", err.getvalue())
        with open(diffp, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["added"], ["A3"])

    def test_s5_cli_diff_corrupt_file_single_line_no_traceback(self):
        bad = os.path.join(self.dir, "bad.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("{corrupt")
        good = os.path.join(self.dir, "good.json")
        m.save_snapshot(self._snap("2026-12-31T00:00:00+00:00"), good)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = m.main(["diff", "--old", bad, "--new", good, "--log", self.log])
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertNotIn("Traceback", err.getvalue())

    def test_s5_cli_network_failure_single_line_stderr(self):
        def boom(url):
            raise OSError("conn refused")
        orig = m.default_http_get
        m.default_http_get = boom
        try:
            err = io.StringIO()
            target = os.path.join(self.dir, "never.json")
            with contextlib.redirect_stderr(err):
                rc = m.main(["snapshot", "--out", target, "--log", self.log])
        finally:
            m.default_http_get = orig
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertNotIn("Traceback", err.getvalue())
        self.assertFalse(os.path.exists(target))

    # ---- H: hostile or damaged input ----

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main([*argv, "--log", self.log])
        return rc, out.getvalue(), err.getvalue()

    def _write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else json.dumps(data).encode())
        return path

    def _good(self, name="good.json", fetched_at="2026-12-31T00:00:00+00:00"):
        return self._write(name, self._snap(fetched_at))

    def _assert_one_logged_error(self, rc, out, err, expected):
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertEqual(err.count("\n"), 1, err)
        self.assertIn(expected, err)
        with open(self.log, encoding="utf-8") as f:
            self.assertEqual(f.read(), err)
        os.remove(self.log)

    def test_h_required_fields_must_be_unsigned_integer_strings(self):
        for field in m.REQUIRED_FIELDS:
            for value in (None, "", "NaN", "-5", "1.5", " 1", "1\n", 100, [], "\u0661"):
                bad = sample_pool("A1")
                bad[field] = value
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(m.ReconcileError, field):
                        m.parse_pools(payload([bad]))
        for value in ("0", "9" * 60):
            pools = m.parse_pools(payload([sample_pool("A1", reserve0=value)]))
            self.assertEqual(pools["A1"]["reserve0"], value)

    def test_h_nan_literal_in_response_rejected(self):
        bad = sample_pool("A1")
        bad["apy_1d"] = float("nan")
        with self.assertRaisesRegex(m.ReconcileError, "NaN"):
            m.parse_pools(payload([bad]))

    def test_h_damaged_snapshots_give_one_logged_line(self):
        snap = self._snap("2026-12-30T00:00:00+00:00")
        cases = {
            "not valid JSON": [b"\xff\xfe{}", b"[" * 200000, b"",
                               json.dumps(snap).replace('"100"', "NaN").encode()],
            "missing pools": [b"[]", b"{}", {**snap, "pools": []}],
            "schema_version": [{**snap, "schema_version": 7},
                               {k: v for k, v in snap.items() if k != "schema_version"}],
            "pool_count": [{**snap, "pool_count": 9}],
            "not an object": [{**snap, "pools": {"A1": ["x"]}}],
            "fetched_at": [{**snap, "fetched_at": t}
                           for t in (None, "soon", "2026-12-30T00:00:00", 5)],
        }
        good = self._good()
        for expected, bodies in cases.items():
            for i, body in enumerate(bodies):
                with self.subTest(expected=expected, i=i):
                    bad = self._write("bad.json", body)
                    self._assert_one_logged_error(
                        *self._cli("diff", "--old", bad, "--new", good), expected)

    def test_h_two_unsupported_snapshots_do_not_diff(self):
        snap = {**self._snap("2026-12-30T00:00:00+00:00"), "schema_version": 7}
        a, b = self._write("a.json", snap), self._write("b.json", snap)
        self._assert_one_logged_error(
            *self._cli("diff", "--old", a, "--new", b), "schema_version")

    def test_h_diff_out_never_overwrites_an_input(self):
        old = self._good("old.json", "2026-12-30T00:00:00+00:00")
        new = self._good("new.json")
        link = os.path.join(self.dir, "hard.json")
        os.link(old, link)
        for target in (old, new, link, os.path.join(self.dir, ".", "old.json")):
            with self.subTest(target=target):
                self._assert_one_logged_error(
                    *self._cli("diff", "--old", old, "--new", new, "--out", target),
                    "overwrite")
        self.assertEqual(m.load_snapshot(old)["pool_count"], 1)
        self.assertEqual(m.load_snapshot(new)["pool_count"], 1)

    def test_h_failed_save_keeps_old_file_and_leaves_no_temp(self):
        path = self._good()
        with open(path, "rb") as f:
            before = f.read()
        for bad in (chr(0xD800), float("nan"), object()):
            with self.assertRaises((ValueError, TypeError)):
                m.save_snapshot({"x": bad}, path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(os.listdir(self.dir), ["good.json"])

    def test_h_unencodable_address_is_a_logged_error(self):
        orig = m.default_http_get
        m.default_http_get = lambda url: payload([sample_pool(chr(0xD800))])
        try:
            result = self._cli("snapshot", "--out", os.path.join(self.dir, "s.json"))
        finally:
            m.default_http_get = orig
        self._assert_one_logged_error(*result, "surrogates")
        self.assertEqual(os.listdir(self.dir), [])

    def test_h_all_cli_failures_reach_the_log(self):
        good = self._good()
        self._assert_one_logged_error(
            *self._cli("snapshot", "--out", "unused", "--limit", "-1"), "--limit")
        self._assert_one_logged_error(
            *self._cli("diff", "--old", os.path.join(self.dir, "absent"),
                       "--new", good), "No such file")

    def test_h_log_entry_is_one_line(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            m.log_error(self.log, "first\nsecond " + chr(0xD800))
        with open(self.log, encoding="utf-8") as f:
            self.assertEqual(f.read().count("\n"), 1)

    def test_h_pool_detail_quotes_address_and_logs_bad_shape(self):
        seen = []

        def getter(url):
            seen.append(url)
            return b'{"pool": []}'
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(m.ReconcileError):
                m.fetch_pool_detail("../x?y#z", http_get=getter, log_path=self.log)
        self.assertEqual(seen, [m.BASE + "/v1/pools/..%2Fx%3Fy%23z"])
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("pool detail missing pool field", f.read())

    def test_h_closed_stdout_reader_is_not_an_error(self):
        pools = m.parse_pools(payload([sample_pool("EQ%05d" % i) for i in range(3000)]))
        empty = m.make_snapshot({}, fetched_at="2026-12-30T00:00:00+00:00")
        full = m.make_snapshot(pools, fetched_at="2026-12-31T00:00:00+00:00")
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(m.__file__), "diff",
             "--old", self._write("full.json", {**full, "fetched_at": empty["fetched_at"]}),
             "--new", self._write("empty.json", {**empty, "fetched_at": full["fetched_at"]}),
             "--log", self.log],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        proc.stdout.close()
        err = proc.stderr.read().decode()
        proc.stderr.close()
        self.assertEqual(proc.wait(), 0, err)
        self.assertEqual(err, "diff added=0 removed=3000 changed=0\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
