#!/usr/bin/env python3
"""Checks for the dashboard switch that sits on top of the opt-in car location feature (#23): the switch's
file, the two routes that flip and erase, the status the dashboard reports, and the location thread following
the switch live. The position checks themselves (jump check, first position, shifted-decimal repairs, 50052) are
tools/location_selftest.py, which is upstream's. Nothing here touches the network or the owner's real data.

    python3 tools/location_switch_selftest.py
"""
import atexit
import contextlib
import io
import json
import math
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)
os.environ["CARLINKO_DATA"] = _TMP.name        # both modules read it at import: never the real creds.json
sys.path.insert(0, os.path.dirname(__file__))
import auth
import location_settings
import logger
import server




# A first position inside lat +-9 or lng +-18 is read again before it is kept (a shifted decimal point
# lands there), so the logger's fixtures sit outside both bands and are kept on the first read.
FIX = (13.7563, 100.5018)

class ServerHarness(unittest.TestCase):
    """A dashboard on a throwaway data dir; no tests of its own."""
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        for name, value in (("_DATA", self.data.name), ("DEMO", False),
                            ("DB", os.path.join(self.data.name, "carlinko.db"))):
            p = patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_port
        server._ensure_db()
        self.now = int(time.time())

    def creds(self, **kw):
        with open(os.path.join(self.data.name, "creds.json"), "w") as f:
            json.dump(kw, f)

    def seed(self, rows):
        conn = sqlite3.connect(server.DB)
        conn.executescript(logger.LOC_SCHEMA)
        conn.executemany("INSERT INTO positions(ts, lat, lng, moving) VALUES (?,?,?,?)", rows)
        conn.commit()
        conn.close()

    def get(self, path, cookie=None):
        req = urllib.request.Request(self.base + path, headers={"Cookie": cookie} if cookie else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            self.addCleanup(e.close)
            return e.code, None

    def post(self, path, body=None, cookie=None, ctype="application/json", raw=None):
        data = raw if raw is not None else json.dumps(body).encode()
        headers = {"Content-Type": ctype} if ctype else {}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            self.addCleanup(e.close)
            try:
                return e.code, json.loads(e.read().decode() or "null")
            except ValueError:
                return e.code, None

    def settings_file(self):
        return os.path.join(self.data.name, "location.json")


class SettingsTest(unittest.TestCase):
    """location_settings.py: where the switch lives, and why it is not creds.json."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.d = self.dir.name

    def write(self, name, text):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(text)

    def test_the_file_beats_creds_and_creds_is_only_the_default(self):
        self.assertFalse(location_settings.enabled(self.d))                      # nothing anywhere: off
        self.write("creds.json", json.dumps({"location": True}))
        self.assertTrue(location_settings.enabled(self.d))                       # creds default
        self.write("location.json", json.dumps({"enabled": False}))
        self.assertFalse(location_settings.enabled(self.d))                      # the owner's switch wins
        self.write("creds.json", json.dumps({"location": False}))
        self.write("location.json", json.dumps({"enabled": True}))
        self.assertTrue(location_settings.enabled(self.d))
        self.assertTrue(location_settings.enabled(self.d, {"location": False}))  # creds passed in: still the file

    def test_a_garbage_file_is_ignored_and_an_unreadable_value_is_off(self):
        self.write("creds.json", json.dumps({"location": True}))
        for junk in ("", "{", "[]", "null", '"on"', "{}", '{"other": 1}'):
            self.write("location.json", junk)
            self.assertTrue(location_settings.enabled(self.d), junk)             # falls back to creds
        self.write("location.json", json.dumps({"enabled": "maybe"}))
        self.assertFalse(location_settings.enabled(self.d))                      # never read as the creds default
        self.write("location.json", json.dumps({"enabled": "true"}))
        self.assertTrue(location_settings.enabled(self.d))

    def test_the_write_is_atomic_and_owner_only(self):
        location_settings.set_enabled(self.d, True)
        path = os.path.join(self.d, "location.json")
        self.assertEqual(json.load(open(path)), {"enabled": True})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual([f for f in os.listdir(self.d) if f.endswith(".tmp")], [])
        with patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                location_settings.set_enabled(self.d, False)
        self.assertEqual(json.load(open(path)), {"enabled": True})               # the old file is intact
        self.assertEqual([f for f in os.listdir(self.d) if f.endswith(".tmp")], [])

    def test_keep_days(self):
        for creds, want in (({}, 90), ({"location_keep_days": 30}, 30), ({"location_keep_days": "7"}, 7),
                            ({"location_keep_days": 0}, 0), ({"location_keep_days": -5}, 90),
                            ({"location_keep_days": "soon"}, 90), ({"location_keep_days": ""}, 90),
                            ({"location_keep_days": 10 ** 9}, 36500), (None, 90)):
            self.assertEqual(location_settings.keep_days(creds), want, creds)




class SwitchTest(ServerHarness):
    """The dashboard side of the switch: status values, the two POST routes, the capability."""

    def test_the_capability_is_advertised_on_or_off_but_never_in_demo(self):
        for creds in ({}, {"location": True}):
            self.creds(**creds)
            _, st = self.get("/api/status")
            self.assertIn("car_location", st["capabilities"], creds)
        self.assertEqual(st["capabilities"], list(server.CAPABILITIES))
        with patch.object(server, "DEMO", True):
            _, demo = self.get("/api/status")
        self.assertNotIn("car_location", demo["capabilities"])

    def pause(self, key="paused_until", value="1900000000"):
        """What the logger writes when CarLinko has no position for this car (see logger._loc_step)."""
        conn = sqlite3.connect(server.DB)
        conn.executescript(logger.LOC_SCHEMA)
        conn.execute("INSERT OR REPLACE INTO loc_state(k, v) VALUES (?, ?)", (key, value))
        conn.commit()
        conn.close()

    def test_get_reports_why_there_is_no_pin(self):
        _, d = self.get("/api/location")
        self.assertEqual((d["enabled"], d["status"], d["gated"], d["keep_days"]), (False, "off", False, 90))
        self.creds(location=True, location_keep_days=30)
        _, d = self.get("/api/location")
        self.assertEqual((d["enabled"], d["status"], d["keep_days"]), (True, "waiting", 30))   # no table yet
        self.pause()                                                              # 3 x 50052 and no fix ever
        self.assertEqual(self.get("/api/location")[1]["status"], "unsupported")
        self.seed([(self.now - 60, 3.139, 101.6869, 0)])
        self.assertEqual(self.get("/api/location")[1]["status"], "ok")           # a car that has had a fix supports it
        self.creds(location=False)
        self.assertEqual(self.get("/api/location")[1]["status"], "off")          # off wins over a pause
        server.set_dashboard_password("test-password")
        self.assertTrue(self.get("/api/location", "sid=" + server.make_session())[1]["gated"])

    def test_closed_for_good_is_unsupported_too(self):
        self.creds(location=True)
        self.pause("closed", "SN1")
        self.assertEqual(self.get("/api/location")[1]["status"], "unsupported")

    def test_a_closed_car_does_not_follow_a_swap(self):
        """The logger closes per car ('closed' = that car's device_sn) and a swap gives the new car its own
        tries ('sn' moves on), so the new car is waiting, not unsupported, until its own checks say so."""
        self.creds(location=True)
        self.pause("closed", "SN1")
        self.pause("sn", "SN1")
        self.assertEqual(self.get("/api/location")[1]["status"], "unsupported")
        self.pause("sn", "SN2")
        self.assertEqual(self.get("/api/location")[1]["status"], "waiting")

    def test_both_routes_need_a_session_when_gated(self):
        server.set_dashboard_password("test-password")
        sid = "sid=" + server.make_session()
        for path, body in (("/api/location/settings", {"enabled": True}), ("/api/location/erase", {})):
            self.assertEqual(self.post(path, body)[0], 401, path)
            self.assertEqual(self.post(path, body, sid)[0], 200, path)
        self.assertFalse(os.path.exists(self.settings_file()) and not location_settings.enabled(self.data.name))

    def test_bad_requests_are_400_and_change_nothing(self):
        for body, kw in (({"enabled": "yes"}, {}), ({"enabled": 1}, {}), ({}, {}), ([True], {}),
                         ({"enabled": True}, {"ctype": "text/plain"}), ({"enabled": True}, {"ctype": None}),
                         (None, {"raw": b"{"}), (None, {"raw": b"\xff\xfe"})):
            self.assertEqual(self.post("/api/location/settings", body, **kw), (400, {"error": "bad_request"}), (body, kw))
        self.assertEqual(self.post("/api/location/erase", {}, ctype="text/plain")[0], 400)
        self.assertEqual(self.post("/api/location/erase", None, raw=b"[1]")[0], 400)
        self.assertFalse(os.path.exists(self.settings_file()))

    def test_switching_an_open_dashboard_on_asks_first(self):
        self.assertEqual(self.post("/api/location/settings", {"enabled": True}), (409, {"error": "not_gated"}))
        self.assertEqual(self.post("/api/location/settings", {"enabled": True, "allow_open": "true"})[0], 409)
        self.assertFalse(os.path.exists(self.settings_file()))
        status, d = self.post("/api/location/settings", {"enabled": True, "allow_open": True})
        self.assertEqual(status, 200)
        self.assertEqual((d["ok"], d["enabled"], d["status"], d["gated"]), (True, True, "waiting", False))
        self.assertEqual(json.load(open(self.settings_file())), {"enabled": True})
        status, d = self.post("/api/location/settings", {"enabled": False})        # off never needs allow_open
        self.assertEqual((status, d["ok"], d["enabled"], d["status"]), (200, True, False, "off"))

    def test_a_gated_dashboard_switches_on_without_allow_open(self):
        server.set_dashboard_password("test-password")
        status, d = self.post("/api/location/settings", {"enabled": True}, "sid=" + server.make_session())
        self.assertEqual((status, d["enabled"], d["gated"]), (200, True, True))

    def test_the_switch_outlives_a_creds_rewrite(self):
        server.set_dashboard_password("test-password")
        sid = "sid=" + server.make_session()
        self.post("/api/location/settings", {"enabled": True}, sid)
        self.creds(location=False)                         # what railway_start.sh does to creds.json on every boot
        self.assertTrue(self.get("/api/location", sid)[1]["enabled"])
        self.creds(location=True)
        self.post("/api/location/settings", {"enabled": False}, sid)
        self.assertFalse(self.get("/api/location", sid)[1]["enabled"])

    def test_demo_refuses_both_and_stays_off(self):
        with patch.object(server, "DEMO", True):
            self.assertEqual(self.post("/api/location/settings", {"enabled": True}), (409, {"error": "demo"}))
            self.assertEqual(self.post("/api/location/erase", {}), (409, {"error": "demo"}))
            self.assertEqual(self.get("/api/location")[1]["status"], "off")
        self.assertFalse(os.path.exists(self.settings_file()))

    def test_erase_counts_what_it_deleted_and_works_with_location_off(self):
        self.assertEqual(self.post("/api/location/erase", {}), (200, {"ok": True, "deleted": 0}))   # no table at all
        self.seed([(self.now - 300, 1.0, 2.0, 1), (self.now - 200, 1.1, 2.1, 1), (self.now - 100, 1.2, 2.2, 0)])
        self.assertFalse(self.get("/api/location")[1]["enabled"])                  # location is off
        self.assertEqual(self.post("/api/location/erase", {}), (200, {"ok": True, "deleted": 3}))
        self.assertEqual(self.post("/api/location/erase", {}), (200, {"ok": True, "deleted": 0}))
        conn = sqlite3.connect(server.DB)
        self.assertEqual(conn.execute("select count(*) from positions").fetchone()[0], 0)
        conn.close()

    def test_a_lock_that_outlasts_the_wait_is_not_reported_as_zero(self):
        self.seed([(self.now - 100, 1.2, 2.2, 0)])
        with patch.object(server, "location_erase", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.post("/api/location/erase", {}), (503, {"error": "busy"}))


class LoggerSwitchTest(unittest.TestCase):
    """The location thread follows the switch live: idle while off, lazy tables, and a car CarLinko has no
    position for is asked again once the switch goes off and on."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.d = self.dir.name
        with open(os.path.join(self.d, "creds.json"), "w") as f:
            json.dump({"device_sn": "SN1"}, f)
        for name, value in (("_DATA", self.d), ("LOC_PARKED", 0)):
            p = patch.object(logger, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.locate = MagicMock(return_value=FIX)
        p = patch.object(logger, "locate", self.locate)
        p.start()
        self.addCleanup(p.stop)
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(logger.SCHEMA)
        self.addCleanup(self.conn.close)
        self.t = 1_800_000_000.0
        self.out = io.StringIO()

    def tick(self, st, dt=5):
        self.t += dt
        with contextlib.redirect_stdout(self.out):
            return logger._loc_tick(self.conn, st, self.t)

    def has_table(self, name="positions"):
        return bool(self.conn.execute("select 1 from sqlite_master where name=?", (name,)).fetchone())

    def state(self):
        """The daily-check bookkeeping. 'sn' / 'sn_since' (which car the stored rows are from) are left out:
        they are not part of what the switch forgets."""
        return dict(self.conn.execute("select k, v from loc_state where k not in ('sn', 'sn_since')").fetchall())

    def stored(self):
        return self.conn.execute("select count(*) from positions").fetchone()[0]

    def run_until_closed(self, st):
        """Three 50052s (a minute apart), then the two daily checks: the thread closes for good."""
        self.locate.return_value = "unsupported"
        for dt in (5, 60, 60):
            st = self.tick(st, dt=dt)
        self.assertIn("paused_until", self.state())
        for _ in range(2):
            st = self.tick(st, dt=86400 + 5)
        self.assertTrue(st.closed)
        return st

    def test_off_does_nothing_then_on_starts_lazily_then_off_stops_at_once(self):
        st = None
        for _ in range(3):
            st = self.tick(st)
        self.assertIsNone(st)
        self.assertFalse(self.has_table())                                       # no table while off
        self.locate.assert_not_called()                                          # and no request
        location_settings.set_enabled(self.d, True)
        st = self.tick(st)
        self.assertIsNotNone(st)
        self.assertTrue(self.has_table())                                        # created on switching on
        self.assertTrue(self.has_table("loc_state"))
        self.assertEqual(self.locate.call_count, 1)                              # the owed parked fix
        self.assertEqual(self.conn.execute("select moving from positions").fetchall(), [(0,)])
        st = self.tick(st)
        self.assertEqual(self.locate.call_count, 1)                              # parked, nothing owed any more
        location_settings.set_enabled(self.d, False)
        st = self.tick(st)
        self.assertIsNone(st)
        st = self.tick(st, dt=600)
        self.assertEqual(self.locate.call_count, 1)                              # nothing after off
        self.assertEqual(self.stored(), 1)                                       # data kept

    def test_creds_alone_still_switches_it_on_as_the_default(self):
        with open(os.path.join(self.d, "creds.json"), "w") as f:
            json.dump({"location": True, "device_sn": "SN1"}, f)
        st = self.tick(None)
        self.assertIsNotNone(st)
        location_settings.set_enabled(self.d, False)                             # the dashboard switch beats it
        self.assertIsNone(self.tick(st))

    def test_a_car_with_no_position_pauses_for_a_day_and_the_dashboard_can_see_it(self):
        location_settings.set_enabled(self.d, True)
        self.locate.return_value = "unsupported"
        st = None
        for dt in (5, 60):
            st = self.tick(st, dt=dt)
        self.assertEqual(self.state(), {})                                       # two misses: still trying
        st = self.tick(st, dt=60)
        self.assertEqual(self.locate.call_count, 3)
        self.assertIn("paused_until", self.state())                              # what /api/location reads
        st = self.tick(st, dt=3600)
        self.assertEqual(self.locate.call_count, 3)                              # paused: no asking for a day

    def test_off_and_on_again_asks_a_paused_car_afresh(self):
        location_settings.set_enabled(self.d, True)
        self.locate.return_value = "unsupported"
        st = None
        for dt in (5, 60, 60):
            st = self.tick(st, dt=dt)
        self.assertIn("paused_until", self.state())
        location_settings.set_enabled(self.d, False)
        st = self.tick(st)
        self.assertEqual(self.state(), {})                                       # forgotten when it goes off
        self.locate.return_value = FIX
        location_settings.set_enabled(self.d, True)
        st = self.tick(st)
        self.assertEqual(self.locate.call_count, 4)                              # asked at once, not in a day
        self.assertEqual(self.stored(), 1)

    def test_a_restart_does_not_start_the_asking_over(self):
        location_settings.set_enabled(self.d, True)
        self.locate.return_value = "unsupported"
        st = None
        for dt in (5, 60, 60):
            st = self.tick(st, dt=dt)
        self.assertEqual(self.locate.call_count, 3)
        st = self.tick(None, dt=10)                                              # a new process, same database
        self.assertEqual(self.locate.call_count, 3)                              # still paused: no fourth read
        self.assertIn("paused_until", self.state())

    def test_closed_for_good_stays_closed_over_a_restart_until_the_switch_goes_off(self):
        location_settings.set_enabled(self.d, True)
        st = self.run_until_closed(None)
        calls = self.locate.call_count
        self.assertEqual(self.state().get("closed"), "SN1")
        st = self.tick(st, dt=86400)
        self.assertEqual(self.locate.call_count, calls)                          # closed: never again
        st = self.tick(None, dt=5)                                               # a restart
        self.assertTrue(st.closed)
        self.assertEqual(self.locate.call_count, calls)
        location_settings.set_enabled(self.d, False)
        st = self.tick(st)
        self.assertIsNone(st)
        self.assertEqual(self.state(), {})
        self.locate.return_value = FIX
        location_settings.set_enabled(self.d, True)
        st = self.tick(st)
        self.assertEqual(self.locate.call_count, calls + 1)                      # asked again
        self.assertFalse(st.closed)
        self.assertEqual(self.stored(), 1)

    def test_a_closed_car_still_ages_out_old_fixes(self):
        """A closed capture has no _loc_step to purge, so location_loop does it once a day."""
        ticks = iter([0, 90000, 180000])
        with patch.object(logger, "_loc_connect", return_value=self.conn), \
                patch.object(logger, "_loc_tick", return_value=MagicMock(closed=True)), \
                patch.object(logger, "_loc_purge") as purge, \
                patch.object(logger.time, "time", side_effect=lambda: next(ticks)), \
                patch.object(logger.time, "sleep", side_effect=[None, StopIteration]):
            with self.assertRaises(StopIteration):
                logger.location_loop()
        self.assertEqual(purge.call_count, 2)


if __name__ == "__main__":
    unittest.main()
