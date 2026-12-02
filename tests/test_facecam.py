"""Unit tests for facecam grouping/box logic (no OpenCV needed)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from smart_editing import _facecam_box

W, H = 1920, 1080


class TestFacecamBox(unittest.TestCase):
    def test_corner_facecam_found(self):
        # Face near bottom-left, detected in 6 of 16 samples, slight movement.
        found = [(200 + 5 * i, 900 - 3 * i, 110) for i in range(6)]
        box = _facecam_box(found, W, H, samples=16)
        self.assertIsNotNone(box)
        x, y, w, h = box
        self.assertLessEqual(x, 200)
        self.assertGreaterEqual(x + w, 200)
        self.assertAlmostEqual(w / h, 1080 / 640, delta=0.05)

    def test_sparse_detection_still_found(self):
        # Old logic needed 50% of samples; 5/16 consistent hits is a facecam.
        found = [(1700, 180, 90)] * 5
        self.assertIsNotNone(_facecam_box(found, W, H, samples=16))

    def test_scattered_faces_rejected(self):
        found = [(100, 100, 80), (1800, 900, 80), (900, 500, 80), (300, 800, 80)]
        self.assertIsNone(_facecam_box(found, W, H, samples=16))

    def test_large_centre_face_rejected(self):
        # A big centred face is a gameplay character, not a facecam.
        found = [(960, 540, 500)] * 8
        self.assertIsNone(_facecam_box(found, W, H, samples=16))

    def test_small_centre_facecam_allowed(self):
        # Some streamers put a small facecam bottom-centre.
        found = [(960, 950, 100)] * 6
        self.assertIsNotNone(_facecam_box(found, W, H, samples=16))

    def test_no_detections(self):
        self.assertIsNone(_facecam_box([], W, H, samples=16))


if __name__ == "__main__":
    unittest.main()
