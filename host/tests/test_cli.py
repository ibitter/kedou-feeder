"""test_cli.py - CLI 参数校验与安全约束（不连硬件）"""
from __future__ import annotations

import os
import sys
import unittest

HOST_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HOST_DIR)

import photon_protocol as pp                       # noqa: E402
from feeder_cli import _mm_to_tenths, _require_unicast  # noqa: E402


class TestMmToTenths(unittest.TestCase):
    def test_valid_values(self):
        self.assertEqual(_mm_to_tenths(4), 40)
        self.assertEqual(_mm_to_tenths(2), 20)
        self.assertEqual(_mm_to_tenths(0.1), 1)
        self.assertEqual(_mm_to_tenths(25.5), 255)

    def test_reject_out_of_range(self):
        # 旧实现会 & 0xFF：30mm → 44 tenths → 实际 4.4mm，必须拒绝
        for mm in (30, 25.6, 0, 0.04, -4):
            with self.assertRaises(SystemExit):
                _mm_to_tenths(mm)

    def test_reject_non_01mm_step(self):
        with self.assertRaises(SystemExit):
            _mm_to_tenths(4.26)


class TestRequireUnicast(unittest.TestCase):
    def test_broadcast_rejected(self):
        self.assertEqual(_require_unicast(pp.BROADCAST, "feed"), 2)

    def test_unicast_allowed(self):
        self.assertIsNone(_require_unicast(0x03, "feed"))
        self.assertIsNone(_require_unicast(0xFE, "trim"))


if __name__ == "__main__":
    unittest.main()
