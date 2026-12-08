#!/usr/bin/env python3
"""Per-wheel tyre state on indirect-TPMS cars (upstream 7c0a851 / 25d79a6, ported into the fork's
_tyre_state_fields so summary() and the push dispatcher's alert_summary() judge the same tyres).
Synthetic frames only; nothing here touches a car, a network or a real data directory."""
import os
import sys
import tempfile
import time
import unittest

_DATA = tempfile.mkdtemp(prefix="tyre-selftest-")
os.environ["CARLINKO_DATA"] = _DATA            # keep every file this run could write out of the repo
sys.path.insert(0, os.path.dirname(__file__))
import server


def blob(states=None, length=79):
    """A raw status blob at the offsets server.decode() reads; bytes 75-78 are FL, FR, RL, RR."""
    b = bytearray(length)
    b[18:21] = (12000).to_bytes(3, "big")
    b[28] = 60
    b[44:52] = bytes([0xFF] * 8)                # indirect TPMS: no pressure, no temperature
    if states and length >= 79:
        b[75:79] = bytes(states)
    return b.hex()


def default_out():
    return {"tyre_status": "Normal", "tyre_indirect": True,
            "tpms": [{"pos": p, "psi": None, "temp": None, "valid": False} for p in server.TPMS_POS]}


class DecodeTest(unittest.TestCase):
    def test_79_byte_frame_carries_four_states(self):
        self.assertEqual(server.decode(blob([0, 0, 1, 0]))["tyre_state"], [0, 0, 1, 0])

    def test_older_frame_has_none(self):
        self.assertIsNone(server.decode(blob(length=73))["tyre_state"])


class PerWheelTest(unittest.TestCase):
    def apply(self, states):
        out = default_out()
        server._tyre_state_fields({"tyre_state": states}, out)
        return out

    def test_rear_left_insufficient_flags_only_that_wheel(self):
        out = self.apply([0, 0, 1, 0])
        self.assertEqual(out["tyre_status"], "Check tyres")
        self.assertEqual(out["tyre_states"], [0, 0, 1, 0])
        self.assertEqual([w["warn"] for w in out["tpms"]], [False, False, True, False])
        self.assertEqual(out["tpms"][2]["state"], "Insufficient")
        self.assertEqual(out["tpms"][0]["state"], "Normal")

    def test_all_normal_leaves_status_alone(self):
        for states in ([0, 0, 0, 0], [3, 5, 6, 7]):
            out = self.apply(states)
            self.assertEqual(out["tyre_status"], "Normal")
            self.assertFalse(any(w["warn"] for w in out["tpms"]))

    def test_unknown_value_is_a_dash_never_a_warning(self):
        out = self.apply([0, 0, 9, 0])
        self.assertIsNone(out["tpms"][2]["state"])
        self.assertFalse(out["tpms"][2]["warn"])
        self.assertEqual(out["tyre_status"], "Normal")

    def test_no_states_is_unknown_not_normal(self):
        out = self.apply(None)
        self.assertIsNone(out["tyre_states"])
        self.assertNotIn("state", out["tpms"][0])
        self.assertEqual(out["tyre_status"], "Normal")

    def test_a_car_with_real_pressures_is_left_to_the_pressure_rule(self):
        out = default_out()
        out["tyre_indirect"] = False
        server._tyre_state_fields({"tyre_state": [1, 1, 1, 1]}, out)
        self.assertEqual(out["tyre_status"], "Normal")
        self.assertNotIn("state", out["tpms"][0])


class AlertParityTest(unittest.TestCase):
    """The push dispatcher judges alert_summary(), the app shows summary(): both go through
    _tyre_state_fields, so a wheel the app flags is a wheel the dispatcher can alert on."""

    def alert(self, states):
        dec = server.decode(blob(states))
        return server.alert_summary([(time.time(), "2026-12-08 10:00:00", dec)], time.time())

    def test_flagged_wheel_reaches_the_alert_summary(self):
        out = self.alert([0, 0, 1, 0])
        self.assertEqual(out["tyre_status"], "Check tyres")
        self.assertEqual(out["tpms"][2]["state"], "Insufficient")

    def test_normal_wheels_stay_normal(self):
        self.assertEqual(self.alert([0, 0, 0, 0])["tyre_status"], "Normal")


if __name__ == "__main__":
    unittest.main()
