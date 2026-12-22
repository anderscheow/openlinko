#!/usr/bin/env python3
"""Pure alert parity and durable dispatcher checks, with no live relay."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import charge_activity as activity
import push_dispatcher as dispatch
import push_evaluator as evaluator
import push_registrations as registrations
import server


SECRET = "a" * 64
RULES = {"v": 1, "rules": {"soc_below": {"on": True, "t": 20}}}
SERVICE = {"last_odo": None, "last_date": None,
           "interval_km": None, "interval_months": None}


def binding(installation_id, *, rules=RULES, plus=True, service=SERVICE, time_zone="UTC",
            **extra):
    return registrations.validate(installation_id, {
        "sender_secret": SECRET, "rules": rules, "locale": "en",
        "service": service, "plus": plus, "time_zone": time_zone, **extra,
    })


def frame(battery, odometer, *, volt12=12.6, unlocked=False, doors=0, tyre=None,
          charge_state=0, charge_power=0.0, charge_remain=0):
    """A raw status blob at the offsets server.decode() reads."""
    b = bytearray(72)
    b[2] = doors
    b[3] = 1 if unlocked else 0
    b[12:14] = round(volt12 * 100).to_bytes(2, "big")
    b[18:21] = odometer.to_bytes(3, "big")
    b[28] = battery
    b[44:52] = bytes(tyre or [0xFF] * 8)
    b[57] = charge_state
    b[58:60] = charge_remain.to_bytes(2, "big")
    b[62:64] = round(charge_power * 10).to_bytes(2, "big")
    return b.hex()


def snapshot(**changes):
    value = {"charging": False, "battery": 60, "moving": False,
             "unlocked": False, "doors": 0, "trunk_open": False,
             "sunroof_open": False, "windows_open": None, "tyre_status": "Normal",
             "tyre_indirect": True, "tyre_unit": "psi", "tpms": [],
             "volt12_status": "ok", "volt12": 12.6, "odometer": 12000}
    value.update(changes)
    return value


class AlertParityTest(unittest.TestCase):
    def test_charge_crossing_and_stop_match_dart(self):
        rules = {"charge_complete": {"on": True, "t": 80},
                 "charge_stopped": {"on": True}}
        events, memory = evaluator.evaluate(
            rules, {"charging": True, "soc": 79},
            snapshot(charging=True, battery=82), SERVICE)
        self.assertEqual(events, [{"kind": "charge_complete", "value": 82}])
        events, _ = evaluator.evaluate(rules, memory, snapshot(battery=82), SERVICE)
        self.assertEqual(events, [])
        events, _ = evaluator.evaluate(rules, {"charging": True, "soc": 40},
                                       snapshot(battery=34), SERVICE)
        self.assertEqual(events, [{"kind": "charge_stopped", "value": 34}])

    def test_charge_started_waits_for_the_estimate_and_speaks_once(self):
        rules = {"charge_started": {"on": True}}
        # Plugged in: the car's first estimate is taken before the charger has ramped up.
        events, memory = evaluator.evaluate(
            rules, {"charging": False, "soc": 22},
            snapshot(charging=True, battery=22, charge_elapsed_min=0,
                     charge_remaining_min=351), SERVICE)
        self.assertEqual(events, [])
        self.assertNotIn("charge_started", memory["fired"])
        events, memory = evaluator.evaluate(
            rules, memory, snapshot(charging=True, battery=25, charge_elapsed_min=5,
                                    charge_remaining_min=141), SERVICE)
        self.assertEqual(events, [{"kind": "charge_started", "value": 141}])
        events, memory = evaluator.evaluate(
            rules, memory, snapshot(charging=True, battery=26, charge_elapsed_min=6,
                                    charge_remaining_min=140), SERVICE)
        self.assertEqual(events, [])
        # Unplugged re-arms it for the next charge.
        _, memory = evaluator.evaluate(rules, memory, snapshot(battery=26), SERVICE)
        self.assertNotIn("charge_started", memory["fired"])

    def test_charge_started_is_quiet_about_an_old_charge_and_a_missing_estimate(self):
        rules = {"charge_started": {"on": True}}
        # A cold start or an upgrade an hour and a half into a charge: not news.
        events, memory = evaluator.evaluate(
            rules, {}, snapshot(charging=True, charge_elapsed_min=90,
                                charge_remaining_min=60), SERVICE)
        self.assertEqual(events, [])
        self.assertIn("charge_started", memory["fired"])
        # The car gave no estimate, or a finished one: announced with none.
        for remaining in (None, 0):
            events, _ = evaluator.evaluate(
                rules, {"charging": False}, snapshot(charging=True, charge_elapsed_min=5,
                                                     charge_remaining_min=remaining), SERVICE)
            self.assertEqual(events, [{"kind": "charge_started", "value": None}])

    def test_charge_started_without_the_cars_flag_follows_the_transition(self):
        rules = {"charge_started": {"on": True}}
        # An older server, or a charge only the SoC detector saw: no elapsed time to wait on,
        # and no estimate it could vouch for.
        events, _ = evaluator.evaluate(
            rules, {"charging": False}, snapshot(charging=True, charge_remaining_min=351),
            SERVICE)
        self.assertEqual(events, [{"kind": "charge_started", "value": None}])
        events, memory = evaluator.evaluate(rules, {}, snapshot(charging=True), SERVICE)
        self.assertEqual(events, [])
        events, _ = evaluator.evaluate(rules, memory, snapshot(charging=True), SERVICE)
        self.assertEqual(events, [])

    def test_conditions_and_rearming_match_dart(self):
        rules = {kind: {"on": True} for kind in registrations.KINDS
                 if kind not in ("charge_started", "charge_complete", "charge_stopped",
                                 "soc_below")}
        first = snapshot(unlocked=True, doors=1, tyre_status="Check tyres",
                         volt12_status="low", volt12=11.7)
        events, memory = evaluator.evaluate(rules, {"charging": False, "soc": 60},
                                            first, SERVICE)
        self.assertEqual({e["kind"] for e in events},
                         {"left_unlocked", "panel_open", "tyre_pressure", "volt12_low"})
        repeat, memory = evaluator.evaluate(rules, memory, first, SERVICE)
        self.assertEqual(repeat, [])
        _, memory = evaluator.evaluate(rules, memory, snapshot(), SERVICE)
        rearmed, _ = evaluator.evaluate(rules, memory, first, SERVICE)
        self.assertEqual({e["kind"] for e in rearmed},
                         {"left_unlocked", "panel_open", "tyre_pressure", "volt12_low"})

    def test_service_due_needs_last_odometer(self):
        rules = {"service_due": {"on": True}}
        events, _ = evaluator.evaluate(rules, {}, snapshot(), SERVICE)
        self.assertEqual(events, [])
        configured = {**SERVICE, "last_odo": 3000, "interval_km": 10000}
        events, _ = evaluator.evaluate(rules, {}, snapshot(odometer=12001), configured)
        self.assertEqual(events, [{"kind": "service_due", "value": None}])

    def test_soc_threshold_only_when_not_charging(self):
        rules = {"soc_below": {"on": True, "t": 20}}
        events, _ = evaluator.evaluate(rules, {}, snapshot(battery=19, charging=True), SERVICE)
        self.assertEqual(events, [])
        events, _ = evaluator.evaluate(rules, {}, snapshot(battery=19), SERVICE)
        self.assertEqual(events, [{"kind": "soc_below", "value": 19}])

    def test_parked_panels_tyres_and_voltage(self):
        rules = {"left_unlocked": {"on": True}, "panel_open": {"on": True},
                 "tyre_pressure": {"on": True}, "volt12_low": {"on": True}}
        # A car being driven is not "left" anywhere: neither unlocked nor open counts.
        driving = snapshot(moving=True, unlocked=True, doors=1, windows_open=True)
        events, _ = evaluator.evaluate(rules, {}, driving, SERVICE)
        self.assertEqual(events, [])
        observed = snapshot(unlocked=True, windows_open=True,
                            tyre_indirect=False, tpms=[{"valid": True, "psi": 1.8}],
                            tyre_unit="bar", volt12_status=None, volt12=11.8)
        events, _ = evaluator.evaluate(rules, {}, observed, SERVICE)
        self.assertEqual({event["kind"] for event in events},
                         {"left_unlocked", "panel_open", "tyre_pressure", "volt12_low"})
        indirect = snapshot(tyre_indirect=True, tpms=[{"valid": True, "psi": 1.8}],
                            tyre_unit="bar")
        events, _ = evaluator.evaluate(rules, {}, indirect, SERVICE)
        self.assertEqual(events, [])

    def test_parked_and_open_waits_out_the_dwell(self):
        rules = {"left_unlocked": {"on": True}, "panel_open": {"on": True}}
        dwell = evaluator.PARKED_DWELL_SEC
        open_car = snapshot(unlocked=True, doors=1)
        memory = {"charging": False, "soc": 60}
        # First sighting starts the wait; nothing fires and nothing latches.
        events, memory = evaluator.evaluate(rules, memory, open_car, SERVICE, ts=1000)
        self.assertEqual(events, [])
        self.assertEqual(memory["fired"], [])
        events, memory = evaluator.evaluate(rules, memory, open_car, SERVICE, ts=1000 + dwell - 1)
        self.assertEqual(events, [])
        # A shut frame in between is the owner locking up: the wait starts over.
        _, memory = evaluator.evaluate(rules, memory, snapshot(), SERVICE, ts=1000 + dwell)
        self.assertNotIn("since", memory)
        events, memory = evaluator.evaluate(rules, memory, open_car, SERVICE, ts=2000)
        self.assertEqual(events, [])
        events, memory = evaluator.evaluate(rules, memory, open_car, SERVICE, ts=2000 + dwell)
        self.assertEqual({e["kind"] for e in events}, {"left_unlocked", "panel_open"})
        self.assertNotIn("since", memory)
        # Latched: silent until it clears.
        events, _ = evaluator.evaluate(rules, memory, open_car, SERVICE, ts=2000 + 2 * dwell)
        self.assertEqual(events, [])

    def test_first_evaluation_does_not_wait(self):
        # The dispatcher's baseline pass drops these events and keeps the latch, so a car already
        # open when a phone registers is never announced -- and never waits for a dwell either.
        rules = {"left_unlocked": {"on": True}}
        _, memory = evaluator.evaluate(rules, {}, snapshot(unlocked=True), SERVICE, ts=1000)
        self.assertEqual(memory["fired"], ["left_unlocked"])
        self.assertNotIn("since", memory)

    def test_panel_open_says_what_is_open(self):
        rules = {"panel_open": {"on": True}}
        # Two doors and the sunroof; byte 2's undecoded high bits are no door.
        events, _ = evaluator.evaluate(
            rules, {}, snapshot(doors=1 | 4 | 64, sunroof_open=True), SERVICE)
        self.assertEqual(events, [{"kind": "panel_open", "value": 1 | 4 | 32}])
        events, _ = evaluator.evaluate(
            rules, {}, snapshot(trunk_open=True, windows_open=True), SERVICE)
        self.assertEqual(events, [{"kind": "panel_open", "value": 16 | 64}])
        # A silent field is not "closed", and not "open" either.
        events, _ = evaluator.evaluate(
            rules, {}, snapshot(doors=None, trunk_open=None), SERVICE)
        self.assertEqual(events, [])

    def test_low_12v_status_without_a_reading_has_no_value(self):
        rules = {"volt12_low": {"on": True}}
        for volts in (0, None, 0.0):
            events, _ = evaluator.evaluate(
                rules, {}, snapshot(volt12_status="low", volt12=volts), SERVICE)
            self.assertEqual(events, [{"kind": "volt12_low", "value": None}])
        events, _ = evaluator.evaluate(
            rules, {}, snapshot(volt12_status="critical", volt12=11.7), SERVICE)
        self.assertEqual(events, [{"kind": "volt12_low", "value": 11.7}])

    def test_low_12v_week_beside_a_healthy_reading_quotes_no_number(self):
        # The status is the week's lowest held level; 13.4 V is the car awake right now.
        # "It reads 13.4V. The car may not wake up." contradicts itself.
        rules = {"volt12_low": {"on": True}}
        for volts in (13.4, 12.57, evaluator.VOLT12_LOW):
            events, _ = evaluator.evaluate(
                rules, {}, snapshot(volt12_status="low", volt12=volts), SERVICE)
            self.assertEqual(events, [{"kind": "volt12_low", "value": None}])
        events, _ = evaluator.evaluate(
            rules, {}, snapshot(volt12_status="low", volt12=12.15), SERVICE)
        self.assertEqual(events, [{"kind": "volt12_low", "value": 12.15}])

    def test_evaluator_quotes_against_the_dashboards_low_line(self):
        self.assertEqual(evaluator.VOLT12_LOW, server.VOLT12_LOW)


class Volt12WatchTest(unittest.TestCase):
    """The 12V status is the lowest level the battery *held* over seven days."""

    NOW = 1_780_000_000

    def watch(self, readings):
        """readings: [(seconds before NOW, volts)]."""
        data = [(self.NOW - ago, "", {"volt12": volts}) for ago, volts in sorted(
            readings, key=lambda r: -r[0])]
        return server._volt12_watch(data, self.NOW)

    def parked(self, volts, hours=8, start=3 * 86400):
        """A night parked: the car's cached reading, polled every 30 s."""
        return [(start - s, volts) for s in range(0, hours * 3600, 30)]

    def test_an_ordinary_night_is_ok(self):
        # A healthy battery rests at 12.36-12.57 V; the old 12.5 V line called that "low".
        watch = self.watch(self.parked(12.36) + self.parked(12.57, start=86400))
        self.assertEqual(watch, {"volt12_min7d": 12.36, "volt12_status": "ok"})

    def test_a_sag_while_the_car_wakes_is_not_counted(self):
        sag = [(3 * 86400 + 60, 12.15), (3 * 86400 + 30, 12.15), (3 * 86400, 13.42)]
        watch = self.watch(self.parked(12.36, start=4 * 86400) + sag + self.parked(13.42))
        self.assertEqual(watch["volt12_status"], "ok")
        self.assertEqual(watch["volt12_min7d"], 12.36)

    def test_a_battery_that_stays_low_is_low_then_critical(self):
        self.assertEqual(self.watch(self.parked(12.15)),
                         {"volt12_min7d": 12.15, "volt12_status": "low"})
        self.assertEqual(self.watch(self.parked(11.73)),
                         {"volt12_min7d": 11.73, "volt12_status": "critical"})

    def test_a_reading_flickering_between_two_steps_holds_the_higher(self):
        flicker = [(3 * 86400 - s, 11.73 if (s // 30) % 2 else 11.94)
                   for s in range(0, 3600, 30)]
        self.assertEqual(self.watch(flicker),
                         {"volt12_min7d": 11.94, "volt12_status": "low"})

    def test_a_week_old_low_has_expired(self):
        watch = self.watch(self.parked(11.73, start=8 * 86400) + self.parked(12.57))
        self.assertEqual(watch["volt12_status"], "ok")

    def test_no_opinion_until_a_reading_has_held(self):
        self.assertEqual(self.watch([(60, 11.73), (30, 11.73)]), {})
        self.assertEqual(self.watch([]), {})

    def test_service_due_counts_days_on_the_phone(self):
        # Due 31 March. On 2 March that is 29 days away (due); on 1 March, 30 (not yet).
        rules = {"service_due": {"on": True}}
        service = {"last_odo": 0, "last_date": "2026-01-31",
                   "interval_km": 100000, "interval_months": 2}
        ts = int(datetime(2026, 3, 1, 16, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(dispatch._local_date(ts, "UTC"), date(2026, 3, 1))
        self.assertEqual(dispatch._local_date(ts, "Asia/Kuala_Lumpur"), date(2026, 3, 2))
        due, _ = evaluator.evaluate(rules, {}, snapshot(), service,
                                    today=dispatch._local_date(ts, "Asia/Kuala_Lumpur"))
        self.assertEqual(due, [{"kind": "service_due", "value": None}])
        early, _ = evaluator.evaluate(rules, {}, snapshot(), service,
                                      today=dispatch._local_date(ts, "UTC"))
        self.assertEqual(early, [])

    def test_missing_odometer_reads_as_zero_like_dart(self):
        rules = {"service_due": {"on": True}}
        by_date = {"last_odo": 0, "last_date": "2025-01-01",
                   "interval_km": 10000, "interval_months": 12}
        events, _ = evaluator.evaluate(rules, {}, snapshot(odometer=None), by_date,
                                       today=date(2026, 3, 1))
        self.assertEqual(events, [{"kind": "service_due", "value": None}])

    def test_windows_byte_is_unknown_on_jaecoo(self):
        summary = {"vehicle": {"model": "Jaecoo J5 EV"}, "charging": {"active": False},
                   "battery": 50, "windows": 16}
        self.assertIsNone(dispatch.alert_snapshot(summary)["windows_open"])
        summary["vehicle"]["model"] = "Omoda E5"
        self.assertTrue(dispatch.alert_snapshot(summary)["windows_open"])


class FakeRelay:
    def __init__(self, statuses=(202,)):
        self.statuses = list(statuses)
        self.sent = []
        self.during_send = None

    def send(self, installation_id, secret, event):
        self.sent.append((installation_id, secret, event))
        hook, self.during_send = self.during_send, None
        if hook:
            hook()
        return self.statuses.pop(0) if self.statuses else 202

    def send_activity(self, installation_id, secret, payload):
        self.sent.append((installation_id, secret, {"activity": payload}))
        return self.statuses.pop(0) if self.statuses else 202


class ChargeActivityPlanTest(unittest.TestCase):
    """The Python mirror of planChargeActivity, on the 2026-10-28 charge."""

    def charging(self, **changes):
        return snapshot(**{"charging": True, "battery": 22, "charge_elapsed_min": 1,
                           "charge_remaining_min": 351, "charge_rate_kw": 2.8,
                           "charge_mode": "ac", "charge_state": 1, **changes})

    def test_a_charge_starts_estimating_then_quotes_the_settled_finish(self):
        step, content, memory = activity.plan({}, self.charging(), 1000, 80)
        self.assertEqual(step, "start")
        self.assertEqual(content, {"phase": "charging", "soc": 22, "updated_at": 1000,
                                   "target_pct": 80, "rate_kw": 2.8, "mode": "ac",
                                   "finish_at": None, "estimating": True})
        # Too soon after the last push, even though the estimate settled.
        settled = self.charging(charge_elapsed_min=5, charge_remaining_min=141)
        self.assertIsNone(activity.plan(memory, settled, 1060, 80)[0])
        step, content, memory = activity.plan(memory, settled, 1000 + activity.UPDATE_GAP, 80)
        self.assertEqual(step, "update")
        self.assertEqual(content["finish_at"], 1000 + activity.UPDATE_GAP + 141 * 60)
        self.assertFalse(content["estimating"])
        # Nothing on screen would move: no push.
        same = self.charging(charge_elapsed_min=6, charge_remaining_min=140)
        self.assertIsNone(activity.plan(memory, same, 1000 + 2 * activity.UPDATE_GAP, 80)[0])

    def test_a_dc_charge_is_pushed_every_minute_and_an_ac_one_every_two(self):
        """DC moves a percent about every minute: two-minute steps read as a frozen activity.
        Sixty updates an hour plus the start and the end stay under the relay's 90."""
        self.assertEqual((activity.update_gap("ac"), activity.update_gap(None)),
                         (activity.UPDATE_GAP, activity.UPDATE_GAP))
        self.assertLess(activity.update_gap("dc"), activity.UPDATE_GAP)
        self.assertLessEqual(3600 // activity.update_gap("dc") + 2, 90)
        dc = self.charging(charge_mode="dc", charge_rate_kw=58.0, charge_elapsed_min=10,
                           charge_remaining_min=30, battery=40)
        _, _, memory = activity.plan({}, dc, 1000, 80)
        up = self.charging(charge_mode="dc", charge_rate_kw=58.0, charge_elapsed_min=11,
                           charge_remaining_min=29, battery=41)
        self.assertIsNone(activity.plan(memory, up, 1000 + activity.update_gap("dc") - 1, 80)[0])
        self.assertEqual(activity.plan(memory, up, 1000 + activity.update_gap("dc"), 80)[0], "update")
        ac = self.charging(battery=41, charge_elapsed_min=11)
        _, _, memory = activity.plan({}, self.charging(charge_elapsed_min=10), 1000, 80)
        self.assertIsNone(activity.plan(memory, ac, 1000 + activity.update_gap("dc"), 80)[0])

    def test_the_end_reads_complete_or_stopped_like_the_alerts(self):
        _, _, memory = activity.plan({}, self.charging(), 1000, 80)
        done = snapshot(battery=80, charge_state=2)
        step, content, memory = activity.plan(memory, done, 2000, 80)
        self.assertEqual((step, content["phase"], content["rate_kw"]), ("end", "complete", None))
        self.assertIsNone(activity.plan(memory, done, 3000, 80)[0])
        _, _, memory = activity.plan({}, self.charging(), 1000, None)
        step, content, _ = activity.plan(memory, snapshot(battery=61), 2000, None)
        self.assertEqual((step, content["phase"]), ("end", "stopped"))

    def ended(self, session=None, **changes):
        """The frame a charge ends on, carrying the dashboard's session for that charge."""
        return snapshot(**{
            "battery": 100, "charge_state": 2, "charge_metered": True, "currency": "MYR",
            "charge_session": {"ongoing": False, "dur_min": 112, "kwh": 38.0, "kwh_billed": 41.2,
                               "cost": 9, "cost_exact": 8.72, "price_source": "period",
                               "soc0": 18, "soc1": 100, **(session or {})},
            **changes})

    def end_content(self, frame):
        _, _, memory = activity.plan({}, self.charging(), 1000, 80)
        return activity.plan(memory, frame, 2000, 80)[1]

    def test_the_end_says_how_long_and_what_it_cost(self):
        content = self.end_content(self.ended())
        self.assertEqual({key: content[key] for key in activity.OUTCOME_KEYS},
                         {"start_soc": 18, "duration_min": 112, "energy_kwh": 41.2,
                          "cost": 8.72, "cost_approx": False, "currency": "MYR"})

    def test_a_cost_known_only_to_the_unit_is_an_estimate_where_there_are_cents(self):
        rounded = self.end_content(self.ended({"cost_exact": None}))
        self.assertEqual((rounded["cost"], rounded["cost_approx"]), (9.0, True))
        rupiah = self.end_content(self.ended({"cost_exact": None, "cost": 115800}, currency="IDR"))
        self.assertEqual((rupiah["cost"], rupiah["cost_approx"]), (115800.0, False))

    def test_a_flat_default_tariff_is_not_quoted_but_the_rest_is(self):
        content = self.end_content(self.ended({"price_source": "default"}))
        self.assertEqual((content["cost"], content["currency"], content["duration_min"]),
                         (None, None, 112))
        # An older dashboard names no source: unknown, not wrong, so it shows what it showed.
        self.assertEqual(self.end_content(self.ended({"price_source": None}))["cost"], 8.72)

    def test_the_meters_kwh_only_where_the_dashboard_meters(self):
        self.assertEqual(self.end_content(self.ended(charge_metered=False))["energy_kwh"], 38.0)

    def test_a_session_that_is_not_this_charge_adds_nothing(self):
        for frame in (self.ended({"ongoing": True}), self.ended({"soc1": 90}),
                      self.ended(charge_session=None)):
            content = self.end_content(frame)
            self.assertFalse(set(activity.OUTCOME_KEYS) & set(content), frame["charge_session"])

    def test_a_charge_in_progress_never_carries_an_outcome(self):
        mid = self.charging(charge_session=self.ended()["charge_session"], currency="MYR")
        step, content, _ = activity.plan({}, mid, 1000, 80)
        self.assertEqual(step, "start")
        self.assertFalse(set(activity.OUTCOME_KEYS) & set(content))

    def test_nothing_happens_without_a_charge(self):
        self.assertEqual(activity.plan({}, snapshot(), 1000, 80), (None, None, {}))

    def test_the_tick_is_the_charge_target_only_while_that_rule_is_on(self):
        self.assertIsNone(activity.target_pct({}))
        self.assertIsNone(activity.target_pct({"charge_complete": {"on": False, "t": 90}}))
        self.assertEqual(activity.target_pct({"charge_complete": {"on": True, "t": 90}}), 90)
        self.assertEqual(activity.target_pct({"charge_complete": {"on": True}}), 80)


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.telemetry = os.path.join(self.temp.name, "telemetry.db")
        self.push = os.path.join(self.temp.name, "push.db")
        with closing(sqlite3.connect(self.telemetry)) as conn:
            conn.execute("CREATE TABLE telemetry(ts INTEGER PRIMARY KEY,dt TEXT,online INTEGER,raw TEXT)")
            conn.commit()
        self.now = 1770000000
        self.latest = {"updated": "", "battery": 25, "online": True,
                       "charging": {"active": False}, "vehicle": {"model": "Omoda E5"},
                       "moving": False, "unlocked": False, "doors": 0,
                       "trunk_open": False, "sunroof_open": False, "windows": 0,
                       "tyre_status": "Normal", "tyre_indirect": True,
                       "tyre_unit": "psi", "tpms": [], "volt12_status": "ok",
                       "volt12": 12.6, "odometer": 12000}
        self.snapshots = {}
        self.relay = FakeRelay()
        self.worker = self.dispatcher("owner-one")

    def dispatcher(self, owner):
        """A worker on this test's databases; its held connection is closed on cleanup, before the
        temporary directory goes (cleanups run last-in, first-out)."""
        worker = dispatch.Dispatcher(self.telemetry, self.push, self.relay,
                                     summary_reader=self.reader, now=lambda: self.now,
                                     owner=owner)
        self.addCleanup(worker.close)
        return worker

    def reader(self, ts, dt, raw, now):
        return self.snapshots[ts]

    def row(self, ts, raw, *, battery=None, online=1):
        dt = "2026-02-02 00:%02d:%02d" % ((ts // 60) % 60, ts % 60)
        with closing(sqlite3.connect(self.telemetry)) as conn:
            conn.execute("INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?)",
                         (ts, dt, online, raw))
            conn.commit()
        self.latest["updated"] = dt
        if battery is not None:
            self.latest["battery"] = battery
        self.snapshots[ts] = dict(self.latest)

    def test_first_frame_baselines_then_crossing_sends_once(self):
        registrations.put(self.push, binding("installation_1234567890"))
        self.row(self.now - 20, "aaa", battery=25)
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.relay.sent, [])
        self.row(self.now - 10, "bbb", battery=15)
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 1)
        self.assertEqual(self.relay.sent[0][2]["kind"], "soc_below")
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 1)
        self.row(self.now - 5, "bbb", battery=15)  # touch of same condition
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 1)
        with closing(registrations._connect(self.push)) as conn:
            self.assertEqual(conn.execute("SELECT state FROM push_outbox").fetchone()[0], "sent")

    def test_queued_fresh_rows_are_evaluated_in_order(self):
        registrations.put(self.push, binding("installation_1234567890"))
        self.row(self.now - 20, "aaa", battery=25)
        self.row(self.now - 15, "bbb", battery=15)
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 1)
        self.assertEqual(self.relay.sent[0][2]["kind"], "soc_below")

    def test_stale_frame_and_second_owner_do_not_dispatch(self):
        registrations.put(self.push, binding("installation_1234567890"))
        self.row(self.now - 300, "old", battery=15)
        self.worker.run_once()
        self.assertEqual(self.relay.sent, [])
        other = self.dispatcher("owner-two")
        self.assertFalse(other.run_once())
        self.assertTrue(dispatch.healthy(self.push, now=self.now))

    def state(self):
        with closing(registrations._connect(self.push)) as conn:
            return conn.execute("""SELECT owner,lease_until,heartbeat_at
                FROM push_dispatcher_state""").fetchone()

    def test_one_connection_is_held_so_no_sidecar_file_comes_and_goes(self):
        self.row(self.now - 10, "aaa", battery=25)
        self.worker.run_once()
        held = self.worker._conn
        self.assertIsNotNone(held)
        with closing(sqlite3.connect(self.push)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        for _ in range(3):
            self.now += 2
            self.worker.run_once()
            self.assertIs(self.worker._conn, held)
            # A WAL held open stays on disk; a per-statement connection deletes it on close.
            self.assertTrue(os.path.exists(self.push + "-wal"))
            self.assertFalse(os.path.exists(self.push + "-journal"))

    def test_close_reopens_the_connection_on_the_next_tick(self):
        self.row(self.now - 10, "aaa", battery=25)
        self.worker.run_once()
        self.worker.close()
        self.assertIsNone(self.worker._conn)
        self.worker.close()  # closing twice is fine
        self.assertTrue(self.worker.run_once())
        self.assertIsNotNone(self.worker._conn)

    def test_lease_is_written_only_when_it_runs_low(self):
        self.row(self.now - 10, "aaa", battery=25)
        self.worker.run_once()
        owner, lease_until, heartbeat = self.state()
        self.assertEqual((owner, lease_until, heartbeat),
                         ("owner-one", self.now + dispatch.LEASE_SECONDS, self.now))
        start = self.now
        # Ticks while more than LEASE_RENEW_BELOW is left only read the lease.
        self.now = start + dispatch.LEASE_SECONDS - dispatch.LEASE_RENEW_BELOW - 1
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.state(), (owner, lease_until, heartbeat))
        self.assertTrue(dispatch.healthy(self.push, now=self.now))
        # Once it is down to LEASE_RENEW_BELOW it is renewed for a full lease.
        self.now = start + dispatch.LEASE_SECONDS - dispatch.LEASE_RENEW_BELOW
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.state(),
                         (owner, self.now + dispatch.LEASE_SECONDS, self.now))
        self.assertTrue(dispatch.healthy(self.push, now=self.now))

    def test_lease_is_renewed_when_the_clock_has_gone_backwards(self):
        self.row(self.now - 10, "aaa", battery=25)
        self.worker.run_once()
        self.now -= 3600  # a lease "from the future" would otherwise never come due
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.state(),
                         ("owner-one", self.now + dispatch.LEASE_SECONDS, self.now))
        self.assertTrue(dispatch.healthy(self.push, now=self.now))

    def test_an_unrenewed_lease_still_lets_a_new_worker_take_over_once_it_lapses(self):
        self.row(self.now - 10, "aaa", battery=25)
        self.worker.run_once()
        self.now += dispatch.LEASE_SECONDS - dispatch.LEASE_RENEW_BELOW - 1
        self.worker.run_once()  # reads the lease, writes nothing
        replacement = self.dispatcher("owner-two")
        self.assertFalse(replacement.run_once())
        self.now += dispatch.LEASE_SECONDS  # the old worker stopped renewing: it lapses
        self.assertTrue(replacement.run_once())
        self.assertFalse(self.worker.run_once())

    def test_retry_uses_same_event_id_and_lapsed_plus_tracks_memory(self):
        registrations.put(self.push, binding("installation_1234567890"))
        registrations.put(self.push, binding("installation_abcdefghij", plus=False))
        self.relay.statuses = [503, 202]
        self.row(self.now - 20, "aaa", battery=25)
        self.worker.run_once()
        self.row(self.now - 10, "bbb", battery=15)
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 1)
        self.now += 31
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 2)
        self.assertEqual(self.relay.sent[0][2]["event_id"],
                         self.relay.sent[1][2]["event_id"])
        with closing(registrations._connect(self.push)) as conn:
            memory = conn.execute("""SELECT memory_json FROM push_installations
                WHERE installation_id=?""", ("installation_abcdefghij",)).fetchone()[0]
        self.assertIn("soc_below", json.loads(memory)["fired"])

    def test_two_phones_keep_distinct_thresholds(self):
        registrations.put(self.push, binding("installation_1234567890"))
        low = {"v": 1, "rules": {"soc_below": {"on": True, "t": 10}}}
        registrations.put(self.push, binding("installation_abcdefghij", rules=low))
        self.row(self.now - 20, "aaa", battery=25)
        self.worker.run_once()
        self.row(self.now - 10, "bbb", battery=15)
        self.worker.run_once()
        self.assertEqual([sent[0] for sent in self.relay.sent],
                         ["installation_1234567890"])
        self.row(self.now - 5, "ccc", battery=5)
        self.worker.run_once()
        self.assertEqual([sent[0] for sent in self.relay.sent],
                         ["installation_1234567890", "installation_abcdefghij"])

    def test_charge_started_goes_out_as_the_finish_time_on_the_phones_clock(self):
        rules = {"v": 1, "rules": {"charge_started": {"on": True}}}
        registrations.put(self.push, binding("installation_1234567890", rules=rules,
                                             time_zone="Asia/Kuala_Lumpur"))
        self.row(self.now - 20, "aaa", battery=22)
        self.worker.run_once()
        self.latest["charging"] = {"active": True, "elapsed_min": 5, "remaining_min": 141}
        self.row(self.now - 10, "bbb", battery=25)
        self.worker.run_once()
        self.assertEqual(len(self.relay.sent), 1)
        sent = self.relay.sent[0][2]
        finish = datetime.fromtimestamp(self.now - 10 + 141 * 60, dispatch.ZoneInfo(
            "Asia/Kuala_Lumpur"))
        self.assertEqual((sent["kind"], sent["value"]),
                         ("charge_started", finish.hour * 60 + finish.minute))

    def activities(self):
        return [sent[2]["activity"] for sent in self.relay.sent if "activity" in sent[2]]

    def test_the_live_activity_follows_the_charge_with_the_app_closed(self):
        registrations.put(self.push, binding("installation_1234567890",
                                             charge_activity=True,
                                             time_zone="Asia/Kuala_Lumpur"))
        self.row(self.now - 20, "aaa", battery=22)
        self.worker.run_once()
        self.assertEqual(self.activities(), [])
        self.latest["charging"] = {"active": True, "elapsed_min": 1, "remaining_min": 351,
                                   "rate_kw": 2.8, "mode": "ac", "state": 1}
        self.row(self.now - 10, "bbb", battery=22)
        self.worker.run_once()
        start = self.activities()[-1]
        self.assertEqual(start["event"], "start")
        self.assertNotIn("vehicle_label", start)  # nothing that identifies the car
        self.assertTrue(start["content"]["estimating"])
        self.assertNotIn("alert_minute", start)  # no settled finish to quote yet
        self.now += 300
        self.latest["charging"] = {"active": True, "elapsed_min": 6, "remaining_min": 141,
                                   "rate_kw": 6.1, "mode": "ac", "state": 1}
        self.row(self.now - 10, "ccc", battery=25)
        self.worker.run_once()
        update = self.activities()[-1]
        self.assertEqual((update["event"], update["content"]["soc"]), ("update", 25))
        self.assertEqual(update["content"]["finish_at"], self.now - 10 + 141 * 60)
        self.now += 60
        self.latest["charging"] = {"active": False, "state": 2}
        self.row(self.now - 10, "ddd", battery=80)
        self.worker.run_once()
        end = self.activities()[-1]
        self.assertEqual((end["event"], end["content"]["phase"]), ("end", "complete"))
        self.assertEqual(len(self.activities()), 3)

    def test_a_relay_that_predates_the_outcome_still_ends_the_activity(self):
        registrations.put(self.push, binding("installation_1234567890",
                                             charge_activity=True,
                                             time_zone="Asia/Kuala_Lumpur"))
        self.row(self.now - 20, "aaa", battery=22)
        self.worker.run_once()
        self.latest["charging"] = {"active": True, "elapsed_min": 6, "remaining_min": 141,
                                   "rate_kw": 6.1, "mode": "ac", "state": 1}
        self.row(self.now - 10, "bbb", battery=22)
        self.worker.run_once()
        self.now += 60
        self.latest["currency"] = {"code": "MYR"}
        self.latest["charging"] = {"active": False, "state": 2, "session": {
            "ongoing": False, "dur_min": 112, "kwh": 38.0, "kwh_billed": 41.2, "cost": 9,
            "cost_exact": 8.72, "price_source": "period", "soc0": 18, "soc1": 80}}
        # The relay knows nothing of the new keys: it refuses the first end, then takes the
        # same end without them.
        self.relay.statuses = [400]
        self.row(self.now - 10, "ddd", battery=80)
        self.worker.run_once()
        ends = [a for a in self.activities() if a["event"] == "end"]
        self.assertEqual(len(ends), 2)
        self.assertEqual(ends[0]["content"]["cost"], 8.72)
        self.assertNotIn("cost", ends[1]["content"])
        self.assertEqual((ends[1]["event_id"], ends[1]["content"]["phase"], ends[1]["content"]["soc"]),
                         (ends[0]["event_id"], "complete", 80))

    def test_a_refusal_of_content_without_the_new_keys_is_still_final(self):
        registrations.put(self.push, binding("installation_1234567890",
                                             charge_activity=True,
                                             time_zone="Asia/Kuala_Lumpur"))
        self.row(self.now - 20, "aaa", battery=22)
        self.worker.run_once()
        self.latest["charging"] = {"active": True, "elapsed_min": 1, "remaining_min": 351,
                                   "rate_kw": 2.8, "mode": "ac", "state": 1}
        self.relay.statuses = [400]
        self.row(self.now - 10, "bbb", battery=22)
        self.worker.run_once()
        # Sent once and refused: with no new keys to strip there is nothing to retry.
        self.assertEqual(len(self.activities()), 1)
        self.assertEqual(self.activities()[0]["event"], "start")

    # --- unplug reminders -------------------------------------------------------------------

    REMINDERS = {"offsets_min": [0, 10, 20], "before_eta_min": None}

    def remind(self, installation="installation_1234567890", reminders=None, **extra):
        registrations.put(self.push, binding(installation, charge_reminders=reminders or self.REMINDERS,
                                             **extra))

    def charge_then_finish(self, battery_end=100, state=2, frames=0):
        """A baseline frame, a charge, then the frame it ends on. Returns the end frame's time."""
        self.latest["charging"] = {"active": False}
        self.row(self.now - 90, "r0", battery=70)
        self.worker.run_once()
        self.now += 30
        self.latest["charging"] = {"active": True, "elapsed_min": 20, "remaining_min": 30,
                                   "rate_kw": 7.0, "mode": "ac", "state": 1}
        self.row(self.now - 5, "r1", battery=80)
        self.worker.run_once()
        self.now += 30
        self.latest["charging"] = {"active": False, "state": state}
        self.row(self.now - 5, "r2", battery=battery_end)
        self.worker.run_once()
        return self.now - 5

    def unplug_rows(self):
        with closing(registrations._connect(self.push)) as conn:
            return conn.execute("""SELECT value,state,next_attempt,occurred_at FROM push_outbox
                WHERE kind='charge_unplug' ORDER BY value,event_id""").fetchall()

    def sent_kinds(self):
        return [(s[2]["kind"], s[2]["value"]) for s in self.relay.sent if "kind" in s[2]]

    def test_a_finished_charge_schedules_reminders_that_a_drive_cancels(self):
        self.remind()
        ended = self.charge_then_finish()
        # "When it finishes" is due now and goes; the others wait for their time.
        self.assertEqual(self.sent_kinds(), [("charge_unplug", 0)])
        waiting = [r for r in self.unplug_rows() if r[1] == "pending"]
        self.assertEqual([(r[0], r[2], r[3]) for r in waiting],
                         [(10, ended + 600, ended + 600), (20, ended + 1200, ended + 1200)])
        self.now += 600
        self.worker.run_once()
        self.assertEqual(self.sent_kinds(), [("charge_unplug", 0), ("charge_unplug", 10)])
        # The car moves: the owner has come back, so the last one never goes.
        self.latest["moving"] = True
        self.row(self.now - 5, "r3", battery=100)
        self.worker.run_once()
        self.now += 700
        self.worker.run_once()
        self.assertEqual(len(self.sent_kinds()), 2)
        self.assertEqual([r[1] for r in self.unplug_rows()], ["sent", "sent", "cancelled"])

    def test_unlocking_the_car_does_not_cancel_a_reminder(self):
        self.remind()
        self.charge_then_finish()
        self.latest["unlocked"] = True            # a door opened to fetch a bag, cable still in
        self.row(self.now - 5, "r3", battery=100)
        self.worker.run_once()
        self.assertEqual([r[1] for r in self.unplug_rows()], ["sent", "pending", "pending"])

    def test_a_new_charge_cancels_the_rest(self):
        self.remind()
        self.charge_then_finish()
        self.latest["charging"] = {"active": True, "elapsed_min": 1, "remaining_min": 200,
                                   "rate_kw": 7.0, "mode": "ac", "state": 1}
        self.row(self.now - 5, "r3", battery=95)
        self.worker.run_once()
        self.assertEqual([r[1] for r in self.unplug_rows()], ["sent", "cancelled", "cancelled"])

    def test_the_first_reminder_is_skipped_when_charge_complete_just_told_them(self):
        # A 100% target is crossed on the very frame the charge ends, so the alert and "when it
        # finishes" would buzz together: the alert goes and the reminder waits for its next time.
        self.remind(rules={"v": 1, "rules": {"charge_complete": {"on": True, "t": 100}}})
        self.charge_then_finish()
        self.assertEqual([k for k, _ in self.sent_kinds()], ["charge_complete"])
        self.assertEqual([r[0] for r in self.unplug_rows()], [10, 20])

    def test_the_first_reminder_goes_when_charge_complete_fired_earlier_in_the_charge(self):
        # An 80% target is crossed mid-charge, long before the end, so nothing doubles at the end.
        self.remind(rules={"v": 1, "rules": {"charge_complete": {"on": True, "t": 80}}})
        self.charge_then_finish()
        self.assertEqual([k for k, _ in self.sent_kinds()], ["charge_complete", "charge_unplug"])
        self.assertEqual([r[0] for r in self.unplug_rows()], [0, 10, 20])

    def test_a_charge_that_stopped_short_is_never_a_reminder(self):
        self.remind()
        self.charge_then_finish(battery_end=58, state=5)     # a breaker, a cable, an owner
        self.assertEqual(self.unplug_rows(), [])
        self.assertEqual(self.sent_kinds(), [])

    def test_a_phone_without_plus_or_without_a_schedule_gets_none(self):
        self.remind("installation_1234567890", plus=False)
        registrations.put(self.push, binding("installation_0987654321"))
        self.charge_then_finish()
        self.assertEqual(self.unplug_rows(), [])

    def test_a_phone_with_every_alert_off_still_gets_its_reminders(self):
        self.remind(rules={"v": 1, "rules": {}})
        self.charge_then_finish()
        self.assertEqual([r[0] for r in self.unplug_rows()], [0, 10, 20])

    def test_before_it_finishes_is_said_once_after_the_estimate_settles(self):
        self.remind(reminders={"offsets_min": [], "before_eta_min": 10})
        self.latest["charging"] = {"active": True, "elapsed_min": 2, "remaining_min": 8,
                                   "rate_kw": 7.0, "mode": "ac", "state": 1}
        self.row(self.now - 5, "e0", battery=80)           # unsettled: the car's pre-ramp guess
        self.worker.run_once()
        self.assertEqual(self.sent_kinds(), [])
        for n, remaining in enumerate((9, 8, 7)):
            self.now += 30
            self.latest["charging"] = {"active": True, "elapsed_min": 12 + n, "remaining_min": remaining,
                                       "rate_kw": 7.0, "mode": "ac", "state": 1}
            self.row(self.now - 5, f"e{n + 1}", battery=85)
            self.worker.run_once()
        self.assertEqual(self.sent_kinds(), [("charge_ending_soon", 9)])

    def test_registering_again_keeps_an_unchanged_schedule_and_drops_a_changed_one(self):
        self.remind()
        self.charge_then_finish()
        with closing(registrations._connect(self.push)) as conn, conn:
            conn.execute("""INSERT INTO push_outbox(event_id,installation_id,kind,value,occurred_at,
                expires_at,next_attempt) VALUES ('stale_alert_000000000000','installation_1234567890',
                'soc_below',19,1,2,3)""")
        # The app opens at the charger and registers again with the same schedule.
        self.remind()
        self.assertEqual([r[1] for r in self.unplug_rows()], ["sent", "pending", "pending"])
        with closing(registrations._connect(self.push)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM push_outbox WHERE kind='soc_below'")
                             .fetchone()[0], 0)
        # A different schedule drops what the old one queued; none at all drops it and the memory.
        self.remind(reminders={"offsets_min": [30], "before_eta_min": None})
        self.assertEqual([r[1] for r in self.unplug_rows()], ["sent"])
        registrations.put(self.push, binding("installation_1234567890"))
        with closing(registrations._connect(self.push)) as conn:
            self.assertIsNone(conn.execute("""SELECT reminders_json,reminders_memory_json
                FROM push_installations""").fetchone()[1])

    def test_unplugged_drops_every_phones_reminders_and_snooze_asks_again_within_a_cap(self):
        self.remind("installation_1234567890")
        self.remind("installation_0987654321")
        ended = self.charge_then_finish()
        self.assertEqual(len([r for r in self.unplug_rows() if r[1] == "pending"]), 4)
        dropped, queued = registrations.snooze_reminders(self.push, now=self.now)
        self.assertEqual((dropped, queued), (4, 2))
        later = [r for r in self.unplug_rows() if r[1] == "pending"]
        self.assertEqual([(r[0], r[2]) for r in later],
                         [((self.now + 600 - ended) // 60, self.now + 600)] * 2)
        # One charge sends at most six: three scheduled, then one more per snooze, and the snooze that
        # would be the seventh drops what is pending and queues nothing.
        for _ in range(2):
            self.assertEqual(registrations.snooze_reminders(self.push, now=self.now), (2, 2))
        self.assertEqual(registrations.snooze_reminders(self.push, now=self.now), (2, 0))
        self.assertEqual(registrations.cancel_reminders(self.push), 0)
        # After "unplugged" there is nothing for a late snooze to attach to.
        self.remind("installation_1234567890")      # unchanged, so nothing is dropped
        self.assertEqual(registrations.snooze_reminders(self.push, now=self.now), (0, 0))

    def test_a_snooze_a_day_later_has_nothing_to_remind_about(self):
        self.remind()
        self.charge_then_finish()
        self.assertEqual(registrations.snooze_reminders(self.push, now=self.now + 4 * 3600)[1], 0)

    def test_the_binding_names_reminders_only_in_the_shape_the_dashboard_checks(self):
        ok = binding("installation_1234567890", charge_reminders=self.REMINDERS)
        self.assertEqual(ok["charge_reminders"], self.REMINDERS)
        # An older app sends no such field: the binding is as it always was.
        self.assertIsNone(binding("installation_1234567890")["charge_reminders"])
        for bad in ({"offsets_min": [0, 10, 20, 30], "before_eta_min": None},
                    {"offsets_min": [10, 5], "before_eta_min": None},
                    {"offsets_min": [10, 10], "before_eta_min": None},
                    {"offsets_min": [7], "before_eta_min": None},
                    {"offsets_min": [10.0], "before_eta_min": None},
                    {"offsets_min": [True], "before_eta_min": None},
                    {"offsets_min": [], "before_eta_min": None},
                    {"offsets_min": [10], "before_eta_min": 7},
                    {"offsets_min": [10]}, None, [], {"offsets_min": [10], "before_eta_min": None,
                                                      "extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                binding("installation_1234567890", charge_reminders=bad)
        # The two kinds of lead are independent and either may stand alone.
        for config in ({"offsets_min": [], "before_eta_min": 5},
                       {"offsets_min": [0, 5, 10], "before_eta_min": 15}):
            binding("installation_1234567890", charge_reminders=config)

    def test_no_activity_without_the_setting(self):
        registrations.put(self.push, binding("installation_1234567890"))
        registrations.put(self.push, binding("installation_0987654321",
                                             charge_activity=True))
        self.row(self.now - 20, "aaa", battery=22)
        self.worker.run_once()
        self.latest["charging"] = {"active": True, "elapsed_min": 1, "remaining_min": 351}
        self.row(self.now - 10, "bbb", battery=22)
        self.worker.run_once()
        sent = [s for s in self.relay.sent if "activity" in s[2]]
        self.assertEqual([s[0] for s in sent], ["installation_0987654321"])

    def test_a_retried_start_keeps_its_place_ahead_of_newer_states(self):
        registrations.put(self.push, binding("installation_1234567890",
                                             charge_activity=True))
        self.relay.statuses = [503]
        self.row(self.now - 30, "aaa", battery=22)
        self.worker.run_once()
        self.latest["charging"] = {"active": True, "elapsed_min": 1, "remaining_min": 351}
        self.row(self.now - 20, "bbb", battery=22)
        self.worker.run_once()  # the start fails once
        self.now += 150
        self.latest["charging"] = {"active": True, "elapsed_min": 6, "remaining_min": 141}
        self.row(self.now - 10, "ccc", battery=26)
        self.worker.run_once()
        last = self.activities()[-1]
        self.assertEqual((last["event"], last["content"]["soc"]), ("start", 26))

    def test_a_relay_without_the_activity_route_does_not_cost_the_binding(self):
        registrations.put(self.push, binding("installation_1234567890", charge_activity=True))
        self.row(self.now - 20, "aaa", battery=22)
        self.worker.run_once()
        self.relay.statuses = [404]
        self.latest["charging"] = {"active": True, "elapsed_min": 1, "remaining_min": 351}
        self.row(self.now - 10, "bbb", battery=22)
        self.worker.run_once()
        self.assertEqual(registrations.count(self.push), 1)

    def test_new_worker_takes_over_after_lease_expires(self):
        self.row(self.now - 10, "aaa", battery=25)
        self.worker.run_once()
        replacement = self.dispatcher("owner-two")
        self.assertFalse(replacement.run_once())
        self.now += dispatch.LEASE_SECONDS + 1
        self.assertTrue(replacement.run_once())

    def test_slow_send_hands_over_without_a_second_sender(self):
        registrations.put(self.push, binding("installation_1234567890"))
        registrations.put(self.push, binding("installation_abcdefghij"))
        self.row(self.now - 20, "aaa", battery=25)
        self.worker.run_once()
        replacement = self.dispatcher("owner-two")

        def outlive_the_lease():
            self.now += dispatch.LEASE_SECONDS + 1
            self.assertTrue(replacement.run_once())

        self.relay.during_send = outlive_the_lease
        self.row(self.now - 10, "bbb", battery=15)
        self.assertTrue(self.worker.run_once())
        # The slow send finished, the replacement sent the other event, and the original worker
        # stopped at its next lease check rather than draining alongside it.
        self.assertEqual(sorted(sent[0] for sent in self.relay.sent),
                         ["installation_1234567890", "installation_abcdefghij"])
        self.assertEqual(len({sent[2]["event_id"] for sent in self.relay.sent}), 2)
        self.assertFalse(self.worker.run_once())
        with closing(registrations._connect(self.push)) as conn:
            self.assertEqual(conn.execute("SELECT owner FROM push_dispatcher_state").fetchone()[0],
                             "owner-two")
            self.assertEqual({row[0] for row in conn.execute("SELECT state FROM push_outbox")},
                             {"sent"})

    def test_relay_revocation_drops_the_binding(self):
        registrations.put(self.push, binding("installation_1234567890"))
        registrations.put(self.push, binding("installation_abcdefghij"))
        self.relay.statuses = [401, 202]
        self.row(self.now - 20, "aaa", battery=25)
        self.worker.run_once()
        self.row(self.now - 10, "bbb", battery=15)
        self.worker.run_once()
        self.assertEqual(registrations.count(self.push), 1)
        with closing(registrations._connect(self.push)) as conn:
            self.assertEqual([row[0] for row in conn.execute(
                "SELECT state FROM push_outbox")], ["sent"])

    def test_low_12v_without_a_reading_is_queued(self):
        rules = {"v": 1, "rules": {"volt12_low": {"on": True}}}
        registrations.put(self.push, binding("installation_1234567890", rules=rules))
        self.row(self.now - 20, "aaa")
        self.worker.run_once()
        self.latest.update(volt12_status="low", volt12=0)
        self.row(self.now - 10, "bbb")
        self.worker.run_once()
        self.assertEqual([(sent[2]["kind"], sent[2]["value"]) for sent in self.relay.sent],
                         [("volt12_low", None)])

    def test_service_day_follows_each_phone_time_zone(self):
        rules = {"v": 1, "rules": {"service_due": {"on": True}}}
        service = {"last_odo": 0, "last_date": "2026-01-31",
                   "interval_km": 100000, "interval_months": 2}
        registrations.put(self.push, binding("installation_utc_123456", rules=rules,
                                             service=service, time_zone="UTC"))
        registrations.put(self.push, binding("installation_kl_1234567", rules=rules,
                                             service=service, time_zone="Asia/Kuala_Lumpur"))
        # 23:00 in Kuala Lumpur on 1 March: 30 days to go everywhere, so both baseline quietly.
        first = int(datetime(2026, 3, 1, 15, 0, tzinfo=timezone.utc).timestamp())
        self.now = first + 5
        self.row(first, "aaa")
        self.worker.run_once()
        # 00:30 on 2 March there, still 1 March in UTC.
        second = int(datetime(2026, 3, 1, 16, 30, tzinfo=timezone.utc).timestamp())
        self.now = second + 5
        self.row(second, "bbb")
        self.worker.run_once()
        self.assertEqual([sent[0] for sent in self.relay.sent], ["installation_kl_1234567"])


class TelemetryWindowTest(unittest.TestCase):
    """The bounded reader must agree with summary() on every field an alert reads."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = os.path.join(self.temp.name, "carlinko.db")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE telemetry(ts INTEGER PRIMARY KEY,dt TEXT,online INTEGER,raw TEXT)")
            conn.commit()
        p = patch.object(server, "DB", self.db)
        p.start()
        self.addCleanup(p.stop)
        # server.telemetry() and summary() keep the decoded frames and the answer between calls;
        # a test must not read the last one's, whatever its timestamps and row count.
        cache = patch.object(server, "_summary_cache", None)
        cache.start()
        self.addCleanup(cache.stop)
        server._TELE.update(ts=None, n=0, data=[], memo={})
        self.addCleanup(server._TELE.update, ts=None, n=0, data=[], memo={})
        self.window = dispatch.TelemetryWindow(self.db, server)
        self.checked = []

    def insert(self, ts, raw, online=1):
        dt = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?)", (ts, dt, online, raw))
            conn.commit()
        return dt

    def check(self, ts, raw):
        dt = self.insert(ts, raw)
        now = ts + 5
        with patch("time.time", return_value=now):
            full = dispatch.alert_snapshot(server.summary())
            bounded = dispatch.alert_snapshot(self.window.read(ts, dt, raw, now))
        self.assertEqual(bounded, full)
        self.checked.append(full)
        return full

    def test_window_matches_full_summary(self):
        start = 1_780_000_000
        # A soft tyre seen nine days ago, outside the window, then only sleeping sensors.
        self.insert(start, frame(70, 1000, tyre=[20, 20, 20, 20, 80, 80, 80, 80]))
        ts, odo, battery = start, 1000, 70
        for hour in range(1, 9 * 24):
            ts = start + hour * 3600
            odo += 3 if hour % 5 == 0 else 0
            battery = max(30, battery - (1 if hour % 7 == 0 else 0))
            # Two hours parked at 12.0 V four days from the end make the 7-day status "low".
            volts = 12.0 if 9 * 24 - 98 <= hour <= 9 * 24 - 96 else 12.6
            self.insert(ts, frame(battery, odo, volt12=volts))
        parked = self.check(ts + 60, frame(battery, odo))
        self.assertEqual(parked["tyre_status"], "Check tyres")
        self.assertEqual(parked["volt12_status"], "low")
        self.assertFalse(parked["charging"])
        # A slow AC charge the car does not flag: only the SoC-rise detector can see it.
        ts += 60
        for minute in range(1, 41):
            ts += 60
            charging = self.check(ts, frame(battery + minute // 4, odo))
        self.assertTrue(charging["charging"])
        # Then the car's own charging flag, then a drive.
        ts += 60
        self.assertTrue(self.check(ts, frame(battery + 11, odo, charge_state=1,
                                             charge_power=6.6))["charging"])
        ts += 60
        self.check(ts, frame(battery + 11, odo, unlocked=True, doors=1))
        ts += 60
        driving = self.check(ts, frame(battery + 11, odo + 1, unlocked=True))
        self.assertTrue(driving["moving"])
        # The charge the car just left is the latest session, priced and closed, and the window
        # carries the currency: what the charging Live Activity ends on.
        self.assertIs(driving["charge_session"]["ongoing"], False)
        self.assertEqual(driving["charge_session"]["price_source"], "default")
        self.assertIsNotNone(driving["charge_session"]["cost_exact"])
        self.assertEqual(driving["currency"], "IDR")
        self.assertGreater(len(self.checked), 40)

    def test_a_car_that_reports_charging_at_zero_kw_has_no_zero_rate(self):
        # The Chery Q sends charge_state 1 and 0 kW in b62-63 on every charge (#29): charging, but
        # not a real 0, so neither summary() nor the bounded reader may hand the Live Activity one.
        ts, odo, battery = 1_780_000_000, 1000, 50
        self.insert(ts, frame(battery, odo))
        charging = self.check(ts + 60, frame(battery, odo, charge_state=1, charge_power=0.0))
        self.assertTrue(charging["charging"])
        self.assertNotEqual(charging["charge_rate_kw"], 0)

    def test_a_charge_the_car_flagged_ends_when_the_car_says_so(self):
        # The SoC detector holds a session open for IDLE_GAP after its last rise; a charge the car
        # flagged is over the moment the flag drops -- complete, then unplugged.
        ts, odo, battery = 1_780_000_000, 1000, 60
        self.insert(ts, frame(battery, odo))
        ts += 60
        self.check(ts, frame(battery, odo, charge_state=1, charge_remain=351))
        for minute in range(1, 31):
            ts += 60
            charging = self.check(ts, frame(battery + minute // 2, odo, charge_state=1,
                                            charge_power=6.1, charge_remain=140 - minute))
        self.assertTrue(charging["charging"])
        self.assertEqual(charging["charge_elapsed_min"], 30)
        self.assertEqual(charging["charge_remaining_min"], 110)
        ts += 60
        complete = self.check(ts, frame(battery + 15, odo, charge_state=2))
        self.assertFalse(complete["charging"])
        self.assertIsNone(complete["charge_elapsed_min"])
        ts += 60
        self.assertFalse(self.check(ts, frame(battery + 15, odo))["charging"])
        with patch("time.time", return_value=ts + 5):
            session = server.summary()["charging"]["session"]
        self.assertFalse(session["ongoing"])


if __name__ == "__main__":
    unittest.main()
