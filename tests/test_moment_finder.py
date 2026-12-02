"""Unit tests for moment_finder v2 scoring (synthetic curves, no ffmpeg)."""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import moment_finder as mf


def curves_with(base, **typed):
    curves = {"base": np.asarray(base, dtype=float)}
    for name in mf.MOMENT_TYPES:
        curves[name] = np.asarray(typed.get(name, np.zeros_like(curves["base"])), dtype=float)
    return curves


def bump(n, centre_s, width_s=2.0, height=1.0):
    t = np.arange(n) * mf.STEP
    return height * np.exp(-((t - centre_s) ** 2) / (2 * (width_s / 2) ** 2))


class TestWindowScoring(unittest.TestCase):
    def test_clutch_peak_late_wins(self):
        n = 120  # 60 s
        base = 0.15 + bump(n, 42, 3, 0.85) + bump(n, 18, 3, 0.4)
        clutch = bump(n, 42, 3, 1.0)
        curves = curves_with(base, clutch=clutch)
        score, s, e, mtype, _ = mf.best_window(curves, 60.0)
        self.assertEqual(mtype, "clutch")
        self.assertLessEqual(s, 42)
        self.assertGreaterEqual(e, 44)          # payoff + reaction tail inside
        self.assertGreater((42 - s) / (e - s), 0.45)  # peak in back half

    def test_funny_needs_laugh_tail(self):
        n = 120
        base = 0.15 + bump(n, 30, 2, 0.7) + bump(n, 33, 4, 0.5) + bump(n, 50, 2, 0.75)
        funny = bump(n, 32, 5, 1.0)
        curves = curves_with(base, funny=funny)
        _, s, e, mtype, _ = mf.best_window(curves, 60.0)
        self.assertEqual(mtype, "funny")
        self.assertLessEqual(s, 30)
        self.assertGreaterEqual(e, 34)

    def test_dead_air_opening_penalised(self):
        n = 120
        base = np.full(n, 0.05)
        base[40:80] = 0.5
        base += bump(n, 35, 2, 0.6)
        curves = curves_with(base)
        dead_score, _, _ = mf.score_window(curves, 0.0, 30.0)
        live_score, _, _ = mf.score_window(curves, 15.0, 45.0)
        self.assertGreater(live_score, dead_score)

    def test_peak_at_very_end_penalised(self):
        n = 120
        base = 0.2 + bump(n, 44.5, 1.5, 0.8)
        curves = curves_with(base)
        cut_score, _, _ = mf.score_window(curves, 15.0, 45.0)   # peak at the cut
        tail_score, _, _ = mf.score_window(curves, 15.0, 50.0)  # peak + tail
        self.assertGreater(tail_score, cut_score)


class TestSpeechClassification(unittest.TestCase):
    def test_clutch_words(self):
        words = [(1.0, 1.3, "clutch"), (1.5, 1.8, "1v3"), (2.0, 2.3, "ace"),
                 (2.5, 2.8, "insane")]
        self.assertEqual(mf.classify_words(words), "clutch")

    def test_funny_words(self):
        words = [(1.0, 1.4, "hahaha"), (1.6, 1.9, "lol"), (2.1, 2.4, "bruh"),
                 (2.6, 2.9, "funny")]
        self.assertEqual(mf.classify_words(words), "funny")

    def test_no_words(self):
        self.assertIsNone(mf.classify_words(None))


class TestEditHints(unittest.TestCase):
    def test_clutch_gets_slowmo(self):
        hints = mf._edit_hints("clutch", 10.0, 30.0)
        self.assertIsNotNone(hints["slowmo"])
        self.assertGreater(hints["punch_strength"], 0.14)

    def test_fail_gets_freeze(self):
        hints = mf._edit_hints("fail", 10.0, 30.0)
        self.assertEqual(hints["freeze_at"], 30.0)


if __name__ == "__main__":
    unittest.main()
