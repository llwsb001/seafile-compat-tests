"""负载判定必须能拒绝样本变化、实例复用、文件丢失和不完整的测量。"""

from copy import deepcopy
from hashlib import sha256, shake_256
import json
import unittest

if __package__:
    from . import release_load_fixture as fixture
else:
    import release_load_fixture as fixture


def row(label="C1"):
    profile = fixture.SMOKE
    load = dict(system=dict(cpu=4, arch="aarch64", total_bytes=4000), before="before", head="last",
                files={}, virtual={}, samples=[], wall_seconds=2, process=dict(container="core-" + label),
                observations=[dict(seconds=0.1, rss_mib=dict(core=10, reader=8), lock_ms=0.5, busy=False)], locks={})
    load["hwm_mib"] = dict(core=20, reader=12)
    for i in (-1, 0):
        data = shake_256(f"sqlite-release-load-web-{i}.bin".encode()).digest(profile["mib"] << 20)
        names = [f"sync-{i}-{n}.bin" for n in range(profile["files"])]
        batch = {name: sha256(shake_256(name.encode()).digest(4096)).hexdigest() for name in names}
        load["files"].update(batch)
        content = f"round {i}".encode()
        load["virtual"][f"projected-{i}.txt"] = sha256(content).hexdigest()
        load["mapping"] = dict(origin=str(i), base=str(i))
        cycle = dict(head=str(i), mapping=load["mapping"], web_sha256=sha256(data).hexdigest(),
                     sync_sha256=sha256(json.dumps(batch, sort_keys=True).encode()).hexdigest(),
                     file_id=fixture.live.probe.file_id(content), web_upload_ms=25, web_download_ms=50,
                     web_upload_mib_per_s=80, web_download_mib_per_s=40, sync_batch_ms=2000,
                     sync_batch_mib_per_s=1 / 128, virtual_visible_ms=12, virtual_convergence_ms=64)
        if i == -1:
            load["warmup"] = cycle
        else:
            load["samples"].append(cycle)
    del load["files"]["sync--1-0.bin"]
    load["stats"] = dict(head="last", count=7, size=7 * 4096)
    return dict(label=label, input_sha256="source", mysql_uuid=None, load=load,
                handoff=dict(process=dict(container="takeover-" + label)), metrics=fixture.measures(load, profile))


class ReleaseLoad(unittest.TestCase):
    def test_same_process_owns_both_listeners(self):
        pipe = "/tmp/seaf/seafile-data/seafile.sock"
        observed = dict(pid=6, socket=pipe, http="127.0.0.1:8082", before=True, after=True)
        fixture.check_listeners(dict(listeners=observed), 6, pipe)
        for change in (dict(pid=7), dict(http="0.0.0.0:8082"), dict(socket="other"), dict(after=False)):
            with self.assertRaises(ValueError):
                fixture.check_listeners(dict(listeners={**observed, **change}), 6, pipe)

    def test_locked_profile(self):
        self.assertEqual(fixture.FORMAL, dict(rounds=3, seconds=180, cycles=2, files=64, mib=24))
        self.assertEqual(fixture.TRIAL, {**fixture.FORMAL, "seconds": 1, "rounds": 1})

    def test_independent_copies(self):
        a, b = row(), row("C2")
        b["load"]["system"]["total_bytes"] += 1024
        self.assertEqual(fixture.compare([a, b]), 1)
        for change in (dict(input_sha256="other"), dict(handoff=a["handoff"])):
            with self.assertRaises(ValueError):
                fixture.compare([a, {**b, **change}])
        for key in ("arch", "cpu"):
            changed = deepcopy(b)
            changed["load"]["system"][key] = "other"
            with self.assertRaises(ValueError):
                fixture.compare([a, changed])
        a["mysql_uuid"] = b["mysql_uuid"] = "reuse"
        with self.assertRaises(ValueError):
            fixture.compare([a, b])

    def test_contents_and_progress(self):
        load = row()["load"]
        fixture.check_work(load, fixture.SMOKE)
        for key in ("files", "virtual", "stats"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                fixture.check_work({**load, key: {}}, fixture.SMOKE)
        for key in ("web_sha256", "sync_sha256", "file_id", "head", "mapping"):
            changed = deepcopy(load)
            changed["samples"][0][key] = load["warmup"][key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                fixture.check_work(changed, fixture.SMOKE)

    def test_stale_mapping(self):
        data = row()["load"]
        data["samples"][0]["mapping"]["base"] = "stale"
        with self.assertRaisesRegex(ValueError, "投影"):
            fixture.check_work(data, fixture.SMOKE)

    def test_incomplete_profile(self):
        data = row()["load"]
        for change in (dict(samples=[]), dict(wall_seconds=.99), dict(warmup=None), dict(observations=[]), dict(hwm_mib={})):
            with self.assertRaises(ValueError):
                fixture.measures({**data, **change}, fixture.SMOKE)
        with self.assertRaises(ValueError):
            fixture.measures(data, fixture.FORMAL)
        data["samples"][0]["sync_batch_ms"] = -1
        with self.assertRaises(ValueError):
            fixture.measures(data, fixture.SMOKE)

    def test_mapping_checked_after_stable_publication(self):
        data = row()["load"]
        result = fixture.measures(data, fixture.SMOKE)
        self.assertEqual(result["virtual_visible_ms"]["p95"], 12)
        self.assertEqual(result["virtual_convergence_ms"]["p95"], 64)
        for point in (data["warmup"], data["samples"][0]):
            for too_late in (0, 15, 65):
                point["virtual_visible_ms"] = too_late
                with self.assertRaises(ValueError):
                    fixture.measures(data, fixture.SMOKE)
            point["virtual_visible_ms"] = 12

    def test_metrics(self):
        copies = [row(k) for k in ("C1", "C2", "Rust")]
        copies[2]["load"]["observations"][0]["rss_mib"]["core"] = 15
        copies[2]["metrics"] = fixture.measures(copies[2]["load"], fixture.SMOKE)
        rounds = [dict(copies=copies, matched=1)]
        metrics = fixture.summarize_rounds(rounds, fixture.SMOKE)
        self.assertEqual(metrics["core_rss_mib.p95"], dict(c=10, rust=15, difference=5, ratio=1.5))
        self.assertEqual(metrics["runtime_rss_mib.max"]["rust"], 23)
        self.assertIsNone(metrics["sqlite_busy_rate"]["ratio"])
        with self.assertRaises(ValueError):
            fixture.summarize_rounds(rounds, fixture.FORMAL)
        copies[2]["metrics"]["core_rss_mib"]["p95"] = 10
        with self.assertRaises(ValueError):
            fixture.summarize_rounds(rounds, fixture.SMOKE)

    def test_cross_round_identity(self):
        profile = dict(fixture.SMOKE, rounds=2)
        first = dict(copies=[row(k) for k in ("C1", "C2", "Rust")], matched=1)
        second = deepcopy(first)
        with self.assertRaisesRegex(ValueError, "容器"):
            fixture.summarize_rounds([first, second], profile)
        for copy in second["copies"]:
            for phase in ("load", "handoff"):
                copy[phase]["process"]["container"] += "-second"
        fixture.summarize_rounds([first, second], profile)
        for copy in second["copies"]:
            copy["input_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "input"):
            fixture.summarize_rounds([first, second], profile)
        for sample in (first, second):
            for copy in sample["copies"]:
                copy["input_sha256"] = "source"
                copy["mysql_uuid"] = copy["label"]
                copy["load"]["locks"] = dict(innodb_row_lock_time=0, innodb_row_lock_waits=0)
        with self.assertRaisesRegex(ValueError, "复用 MySQL"):
            fixture.summarize_rounds([first, second], profile)

    def test_incomplete_observations(self):
        data = row()["load"]
        point, = data["observations"]
        for change in (dict(seconds=-1), dict(seconds=float("inf")),
                       dict(rss_mib={"core": 10}), dict(rss_mib={"core": 0, "reader": 10}),
                       dict(lock_ms=-1), dict(busy=None)):
            with self.assertRaises(ValueError):
                fixture.measures({**data, "observations": [{**point, **change}]}, fixture.SMOKE)
        with self.assertRaisesRegex(ValueError, "采样时间"):
            fixture.measures({**data, "observations": [point, point]}, fixture.SMOKE)

    def test_distinct_lock_observations(self):
        data = row()["load"]
        data["locks"] = dict(innodb_row_lock_time=20, innodb_row_lock_waits=2)
        with self.assertRaisesRegex(ValueError, "InnoDB"):
            fixture.measures(data, fixture.SMOKE)
        del data["observations"][0]["busy"], data["observations"][0]["lock_ms"]
        actual = fixture.measures(data, fixture.SMOKE)
        self.assertEqual(actual["innodb_row_lock_waits"], 2)
        self.assertNotIn("sqlite_busy_rate", actual)


if __name__ == "__main__":
    unittest.main()
