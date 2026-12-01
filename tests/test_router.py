import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path

from machinations.config import Config, Rung, VendorCfg
from machinations.router import (available, pick_compressor, pick_polisher, pick_reviewer,
                                 pick_worker)
from machinations.store import Store

NOW = 1000.0


def vcfg(**kw):
    base = dict(bin="x", max_concurrent=2, max_runs_per_window=10,
                window_seconds=100, reserve_fraction=0.2)
    base.update(kw)
    return VendorCfg(**base)


def rung(v):
    return Rung(vendor=v, model=f"{v}-m", effort="high")


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "mach.db", clock=lambda: NOW)
        self.cfg = Config(
            home=Path(self.tmp.name), repos={},
            vendors={"claude": vcfg(), "codex": vcfg(), "agy": vcfg()},
            routing={
                "feature": [rung("claude"), rung("codex"), rung("agy")],
                "review": [rung("claude"), rung("codex"), rung("agy")],
                "compress": [rung("agy"), rung("codex")],
            },
            risky_classes=frozenset(), review_only_classes=frozenset(), env_allow=[],
        )
        self.run_counts = Counter()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def task(self, **fields):
        t = self.store.add_task(repo="r", cls=fields.pop("cls", "feature"), title="t",
                                statement="s", acceptance="a", verify_cmd=None,
                                pinned_vendor=fields.pop("pinned_vendor", None))
        return self.store.update(t.id, **fields) if fields else t

    def avail(self, v):
        return available(v, self.store, self.cfg, NOW, self.run_counts)

    def worker(self, t):
        return pick_worker(t, self.store, self.cfg, NOW, self.run_counts)

    def use_runs(self, vendor, n):
        t = self.task()
        for i in range(n):
            self.store.start_run(t.id, "work", i, vendor, "m", "high")

    def test_available_by_default(self):
        self.assertTrue(self.avail("claude"))

    def test_cooldown_blocks_until_it_passes(self):
        self.store.set_cooldown("claude", NOW + 10, "rate limit")
        self.assertFalse(self.avail("claude"))
        self.assertFalse(available("claude", self.store, self.cfg, NOW + 9, self.run_counts))
        self.assertTrue(available("claude", self.store, self.cfg, NOW + 11, self.run_counts))

    def test_concurrency_cap_blocks(self):
        self.run_counts["claude"] = 2
        self.assertFalse(self.avail("claude"))
        self.run_counts["claude"] = 1
        self.assertTrue(self.avail("claude"))

    def test_reserve_fraction_blocks_at_eight_of_ten(self):
        self.use_runs("claude", 7)
        self.assertTrue(self.avail("claude"))
        self.use_runs("claude", 1)
        self.assertFalse(self.avail("claude"))

    def test_runs_outside_window_do_not_count(self):
        self.use_runs("claude", 8)
        late = NOW + 101
        self.assertTrue(available("claude", self.store, self.cfg, late, self.run_counts))

    def test_worker_starts_at_ladder_step(self):
        self.assertEqual(self.worker(self.task()).vendor, "claude")
        self.assertEqual(self.worker(self.task(ladder_step=1)).vendor, "codex")

    def test_ladder_step_past_end_clamps_to_last(self):
        self.assertEqual(self.worker(self.task(ladder_step=9)).vendor, "agy")

    def test_unavailable_rung_falls_through_then_wraps(self):
        t = self.task(ladder_step=1)
        self.store.set_cooldown("codex", NOW + 5, "x")
        self.assertEqual(self.worker(t).vendor, "agy")
        self.store.set_cooldown("agy", NOW + 5, "x")
        self.assertEqual(self.worker(t).vendor, "claude")
        self.store.set_cooldown("claude", NOW + 5, "x")
        self.assertIsNone(self.worker(t))

    def test_pinned_vendor_honoured_only_at_attempt_zero(self):
        t = self.task(pinned_vendor="agy")
        self.assertEqual(self.worker(t).vendor, "agy")
        self.store.set_cooldown("agy", NOW + 5, "x")
        self.assertIsNone(self.worker(t))
        t2 = self.task(pinned_vendor="agy", attempts=1)
        self.assertEqual(self.worker(t2).vendor, "claude")

    def test_unknown_class_raises_keyerror(self):
        t = self.task(cls="nope")
        with self.assertRaises(KeyError):
            self.worker(t)

    def test_reviewer_differs_from_author(self):
        t = self.task(author_vendor="claude")
        self.assertEqual(pick_reviewer(t, self.store, self.cfg, NOW, self.run_counts).vendor, "codex")

    def test_reviewer_skips_unavailable(self):
        t = self.task(author_vendor="claude")
        self.store.set_cooldown("codex", NOW + 5, "x")
        self.assertEqual(pick_reviewer(t, self.store, self.cfg, NOW, self.run_counts).vendor, "agy")

    def test_reviewer_none_when_only_author_available(self):
        t = self.task(author_vendor="claude")
        self.store.set_cooldown("codex", NOW + 5, "x")
        self.store.set_cooldown("agy", NOW + 5, "x")
        self.assertIsNone(pick_reviewer(t, self.store, self.cfg, NOW, self.run_counts))

    def test_compressor_first_available(self):
        self.assertEqual(pick_compressor(self.store, self.cfg, NOW, self.run_counts).vendor, "agy")
        self.store.set_cooldown("agy", NOW + 5, "x")
        self.assertEqual(pick_compressor(self.store, self.cfg, NOW, self.run_counts).vendor, "codex")
        self.store.set_cooldown("codex", NOW + 5, "x")
        self.assertIsNone(pick_compressor(self.store, self.cfg, NOW, self.run_counts))


    def test_polisher_uses_the_compress_ladder_without_a_polish_route(self):
        self.assertEqual(pick_polisher(self.store, self.cfg, NOW, self.run_counts).vendor, "agy")
        self.store.set_cooldown("agy", NOW + 5, "x")
        self.assertEqual(pick_polisher(self.store, self.cfg, NOW, self.run_counts).vendor, "codex")
        self.run_counts["codex"] = 2
        self.assertIsNone(pick_polisher(self.store, self.cfg, NOW, self.run_counts))

    def test_polisher_uses_its_own_route_when_given(self):
        cfg = replace(self.cfg, routing={**self.cfg.routing, "polish": [rung("claude")]})
        self.assertEqual(pick_polisher(self.store, cfg, NOW, self.run_counts).vendor, "claude")
        self.store.set_cooldown("claude", NOW + 5, "x")
        self.assertIsNone(pick_polisher(self.store, cfg, NOW, self.run_counts))


if __name__ == "__main__":
    unittest.main()
