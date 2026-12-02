"""Unit tests for headline placement (split seam) in quality_enhancer."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import quality_enhancer as qe


class TestHeadlineTop(unittest.TestCase):
    def test_split_headline_centred_on_seam(self):
        block_h = 2 * 66 + 8
        top = qe._headline_top("split", block_h, 0)
        self.assertEqual(top + block_h // 2, qe.SPLIT_SEAM_Y)

    def test_split_headline_stays_off_face(self):
        # Two small lines: block must not reach deep into the facecam panel.
        block_h = 2 * qe.SPLIT_HEADLINE_MAX_SIZE + 8
        top = qe._headline_top("split", block_h, 0)
        self.assertGreater(top, qe.SPLIT_SEAM_Y - 90)
        self.assertLess(top + block_h, qe.SPLIT_SEAM_Y + 90)

    def test_blur_headline_in_top_band(self):
        top = qe._headline_top("blur", 200, 0)
        self.assertGreaterEqual(top, 110)
        self.assertLess(top + 200, 656)

    def test_split_size_cap_is_small(self):
        self.assertLessEqual(qe.SPLIT_HEADLINE_MAX_SIZE, 72)
        for _, size, _ in qe.HEADLINE_FONTS.values():
            self.assertLess(qe.SPLIT_HEADLINE_MAX_SIZE, size)


if __name__ == "__main__":
    unittest.main()
