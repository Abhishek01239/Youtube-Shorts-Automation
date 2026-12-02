"""Unit tests for facecam grouping/box logic (no OpenCV needed)."""
import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smart_editing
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


class TestYuNetModel(unittest.TestCase):
    def test_decode_b64_model(self):
        payload = b"\x00\x01fake-onnx\xff" * 100
        with tempfile.TemporaryDirectory() as tmp:
            b64 = os.path.join(tmp, "m.b64")
            dest = os.path.join(tmp, "m.onnx")
            with open(b64, "w", encoding="ascii") as fh:
                fh.write(base64.b64encode(payload).decode("ascii"))
            self.assertEqual(smart_editing._decode_b64_model(b64, dest), dest)
            with open(dest, "rb") as fh:
                self.assertEqual(fh.read(), payload)

    def test_bundled_model_decodes(self):
        # The bundled base64 YuNet model must decode to the real ONNX size.
        self.assertTrue(os.path.exists(smart_editing._YUNET_B64))
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "yunet.onnx")
            smart_editing._decode_b64_model(smart_editing._YUNET_B64, dest)
            self.assertEqual(os.path.getsize(dest), 232589)


if __name__ == "__main__":
    unittest.main()
