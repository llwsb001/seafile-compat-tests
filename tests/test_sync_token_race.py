"""拒绝把提前退出、孤立记录或重启丢失证据当作并发登记通过。"""

from copy import deepcopy
import unittest

if __package__:
    from . import peer_race_fixture as race
else:
    import peer_race_fixture as race


class PeerRaceTest(unittest.TestCase):
    def test_candidate_must_wait_revoke_and_stay_clean(self):
        for backend in ("sqlite", "mysql"):
            copies = [
                {"input_sha256": "same", "mysql_uuid": i,
                 "processes": [{"container": (i, phase)} for phase in race.PHASES],
                 "cases": race.expected(backend, i != 2)}
                for i in range(3)
            ]
            report = {"equivalent": False, "instances": copies}
            race.verify(backend, report)
            for name in race.CASES:
                for bad in ({"middle": [1, 1]}, {"pending": False}, {"inflight": 403}, {"rpc": [-1, 500, "error"]}):
                    with self.subTest(backend=backend, name=name, change=bad), self.assertRaises(ValueError):
                        invalid = deepcopy(report)
                        invalid["instances"][2]["cases"][0][name].update(bad)
                        race.verify(backend, invalid)
            for index in range(3):
                with self.assertRaises(ValueError):
                    invalid = deepcopy(report)
                    invalid["instances"][2]["cases"][index]["peers"].append(["device", "late"])
                    race.verify(backend, invalid)
            with self.assertRaises(ValueError):
                copies[0]["cases"] = copies[2]["cases"]
                race.verify(backend, report)

    def test_positive_control_and_original_are_distinct(self):
        for backend in ("sqlite", "mysql"):
            c = race.expected(backend, True)[0]
            rust = race.expected(backend, False)[0]
            self.assertEqual(rust["keep"], 200)
            self.assertEqual(rust["peers"], [["keep", "late"]])
            self.assertEqual(rust["read"]["keep"], [200, 200])
            self.assertEqual(rust["read"]["unpaired"], [403, 403])
            self.assertEqual(c["read"]["unpaired"], [200, 200])
            self.assertEqual(c["device"]["inflight"], 403 if backend == "sqlite" else 200)
