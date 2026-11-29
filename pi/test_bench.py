#!/usr/bin/env python3
"""Unit tests of bench.py that need no gadget: the keyboard report descriptor
and the reports for key names, chords and typed text."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import bench  # noqa: E402

# Device Class Definition for HID 1.11, Appendix B.1, Protocol 1 (Keyboard)
APPENDIX_B1 = bytes.fromhex(
    "05 01 09 06 a1 01 05 07 19 e0 29 e7 15 00 25 01 75 01 95 08 81 02"
    " 95 01 75 08 81 01 95 05 75 01 05 08 19 01 29 05 91 02 95 01 75 03"
    " 91 01 95 06 75 08 15 00 25 65 05 07 19 00 29 65 81 00 c0"
)


class Descriptor(unittest.TestCase):
    def test_equals_appendix_b1(self):
        self.assertEqual(len(APPENDIX_B1), 63)
        self.assertEqual(bench.KEYBOARD_REPORT_DESC, APPENDIX_B1)


class Keys(unittest.TestCase):
    def report(self, name):
        return bench.report(*bench.parse_key(name))

    def test_single_keys(self):
        self.assertEqual(self.report("a"), bytes([0, 0, 0x04, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("0"), bytes([0, 0, 0x27, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("enter"), bytes([0, 0, 0x28, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("f12"), bytes([0, 0, 0x45, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("del"), bytes([0, 0, 0x4C, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("up"), bytes([0, 0, 0x52, 0, 0, 0, 0, 0]))

    def test_chords(self):
        self.assertEqual(self.report("ctrl+alt+del"), bytes([0x05, 0, 0x4C, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("ctrl+alt+f2"), bytes([0x05, 0, 0x3B, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("shift+tab"), bytes([0x02, 0, 0x2B, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("CTRL+C"), bytes([0x01, 0, 0x06, 0, 0, 0, 0, 0]))

    def test_unknown_key(self):
        for name in ("bogus", "ctrl+", "f13", "ctrl+alt+nope"):
            with self.assertRaises(bench.BenchError):
                bench.parse_key(name)

    def test_release_report(self):
        self.assertEqual(bench.report(0, []), bytes(8))


class Typing(unittest.TestCase):
    def test_us_layout(self):
        self.assertEqual(bench.US_LAYOUT["h"], (0, 0x0B))
        self.assertEqual(bench.US_LAYOUT["H"], (0x02, 0x0B))
        self.assertEqual(bench.US_LAYOUT["!"], (0x02, 0x1E))
        self.assertEqual(bench.US_LAYOUT[" "], (0, 0x2C))
        self.assertEqual(bench.US_LAYOUT["\n"], (0, 0x28))
        self.assertEqual(bench.US_LAYOUT["?"], (0x02, 0x38))

    def test_untypeable(self):
        with self.assertRaises(bench.BenchError):
            bench.type_text("héllo", 50, 100)


if __name__ == "__main__":
    unittest.main()
