#!/usr/bin/env python3
"""The dashboard's password lock when creds.json is lost or damaged (tools/dashboard_gate.py), and what
the two sign-in routes answer when something goes wrong.

A real HTTP server over a temporary data directory. Everything that would reach CarLinko or the car
is replaced by a mock, which also shows whether a request got that far.

Run from the repo root:  python3 tools/gate_selftest.py
"""

import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import types
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server

PASSWORD = "test-password"
SALT = "0011223344556677"
ACCOUNT = {"email": "owner@example.com", "password": "x", "vehicle_id": "1", "device_sn": "2"}
LOCK = {"dash_salt": SALT, "dash_pw_hash": server._hash_pw(PASSWORD, SALT)}

# What can be wrong with creds.json. None removes it, "unreadable" takes the permission away.
DAMAGED = {
    "unreadable": "unreadable",
    "empty": "",
    "not JSON": "{torn",
    "cut off": json.dumps({**ACCOUNT, **LOCK})[:-40],
    "not an object": "[]",
    "null": "null",
}
LOST = {"missing": None, "without the password": json.dumps(ACCOUNT), "an empty object": "{}", **DAMAGED}

READS = ("/api/summary", "/api/history", "/api/prices", "/api/charges", "/api/maintenance/records",
         "/api/location", "/api/route?from=1&to=2", "/api/controls", "/api/refresh", "/api/carreport",
         "/api/stream", "/api/push/status", "/car-photo", "/api/hu/addons", "/api/settings")
WRITES = (("POST", "/api/control"), ("POST", "/api/forcerefresh"), ("POST", "/api/actemp"),
          ("POST", "/api/seat"), ("POST", "/api/targetsoc"), ("POST", "/api/relogin"),
          ("POST", "/api/config"), ("POST", "/api/carphoto"), ("POST", "/api/photorefresh"),
          ("POST", "/api/chargereminders"), ("POST", "/api/location/settings"),
          ("POST", "/api/location/erase"), ("POST", "/api/charges/prices"), ("PUT", "/api/prices"),
          ("PUT", "/api/maintenance/preferences"), ("POST", "/api/hu/scan"), ("POST", "/api/login"))


class ServerTest(unittest.TestCase):
    """The server under test and the helpers; the tests are in the classes below."""
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.creds = os.path.join(self.data.name, "creds.json")
        self.gate = os.path.join(self.data.name, "gate.json")
        self.web_login = MagicMock(return_value={})
        self.to_car = MagicMock(return_value={"code": "0"})
        fakes = {"_DATA": self.data.name, "DEMO": False, "web_login": self.web_login,
                 "send_control": self.to_car, "control_and_confirm": self.to_car,
                 "live_poll": MagicMock(return_value=(False, "test")),
                 "control_caps": MagicMock(return_value={}), "_stream_start": MagicMock(),
                 "DB": os.path.join(self.data.name, "carlinko.db"),
                 "PRICE_DB": os.path.join(self.data.name, "prices.db"),
                 "MAINT_DB": os.path.join(self.data.name, "maintenance.db"),
                 "PUSH_DB": os.path.join(self.data.name, "push_alerts.db")}
        for name, value in fakes.items():
            self.use(patch.object(server, name, value))
        self.use(patch.dict(sys.modules, auth=types.SimpleNamespace(
            login=MagicMock(), login_status=MagicMock(return_value={}))))
        server._ensure_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        self.httpd.daemon_threads = True
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02},
                                  daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def use(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, content, path=None):
        """Put a file in place; None removes it, "unreadable" leaves a file nobody may read."""
        path = path or self.creds
        if os.path.exists(path):
            os.chmod(path, 0o600)
            os.remove(path)
        if content is None:
            return
        with open(path, "w") as f:
            f.write("{}" if content == "unreadable" else content)
        if content == "unreadable":
            if os.geteuid() == 0:
                self.skipTest("root reads every file")
            os.chmod(path, 0)

    def request(self, method, path, body=None, cookie=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
        try:
            headers = {"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})}
            sent = raw if raw is not None else json.dumps(body or {})
            conn.request(method, path, sent if method != "GET" else None, headers)
            response = conn.getresponse()
            if response.getheader("Content-Type") == "text/event-stream":
                return response.status, None, None
            data = response.read()
            is_json = response.getheader("Content-Type") == "application/json"
            return response.status, json.loads(data) if is_json else data, response.getheader("Set-Cookie")
        finally:
            conn.close()

    def status(self, cookie=None):
        return self.request("GET", "/api/status", cookie=cookie)[1]

    def unlock(self, password=PASSWORD):
        _, answer, cookie = self.request("POST", "/api/unlock", {"password": password})
        return cookie.split(";")[0] if answer["ok"] else None


class GateTest(ServerTest):
    def assert_locked(self):
        status = self.status()
        self.assertEqual((status["gated"], status["authed"]), (True, False))
        self.web_login.reset_mock()
        self.to_car.reset_mock()
        for method, path in [("GET", p) for p in READS] + list(WRITES):
            body = {"op": "740200", "email": "someone@example.com", "password": "x",
                    "dashboard_password": "taken"}
            self.assertEqual(self.request(method, path, body)[0], 401, f"{method} {path}")
        self.web_login.assert_not_called()
        self.to_car.assert_not_called()
        for page in ("/", "/index.html", "/v2.html", "/addons"):
            self.assertIn(b'id="unlock"', self.request("GET", page)[1], page)

    def assert_open(self):
        self.assertFalse(self.status()["gated"])
        self.assertTrue(self.status()["authed"])
        self.assertEqual(self.request("GET", "/api/summary")[0], 200)
        self.web_login.reset_mock()
        self.assertEqual(self.request("POST", "/api/login", {"email": "a@b.c", "password": "x"})[0], 200)
        self.web_login.assert_called_once()                 # the first-time setup is reachable

    # ---- a server with a password stays locked ----

    def test_a_lost_file_keeps_the_dashboard_locked_and_a_good_one_brings_it_back(self):
        good = json.dumps({**ACCOUNT, **LOCK})
        for name, content in LOST.items():
            with self.subTest(name):
                self.write(good)
                self.assert_locked()
                phone = self.unlock()
                self.write(content)
                self.assert_locked()
                # the owner is not locked out: the password still works, and so does a signed-in phone
                self.assertIsNone(self.unlock("wrong"))
                for cookie in (phone, self.unlock()):
                    self.assertTrue(self.status(cookie)["authed"])
                    self.assertEqual(self.request("GET", "/api/summary", cookie=cookie)[0], 200)
                self.request("POST", "/api/login", {"email": "a@b.c", "password": "x"}, phone)
                self.web_login.assert_called_once()
                self.write(good)
                self.assert_locked()
                self.assertTrue(self.status(phone)["authed"])
                self.assertTrue(self.status()["configured"])

    def test_a_password_without_an_account_still_guards_the_setup(self):
        self.write(json.dumps(LOCK))
        self.assertFalse(self.status()["configured"])
        self.assert_locked()

    def test_the_last_password_counts_after_a_change(self):
        self.write(json.dumps({**ACCOUNT, **LOCK}))
        self.status()
        server.set_dashboard_password("newer-password")
        self.status()
        self.write(None)
        self.assert_locked()
        self.assertIsNone(self.unlock())
        self.assertIsNotNone(self.unlock("newer-password"))

    def test_a_damaged_file_nobody_ever_read_is_locked_until_it_is_fixed(self):
        for name, content in DAMAGED.items():
            with self.subTest(name):
                self.write(content)
                self.assert_locked()
                code, answer, _ = self.request("POST", "/api/unlock", {"password": PASSWORD})
                self.assertEqual((code, answer["ok"]), (503, False))    # not "wrong password"
                self.write(json.dumps({**ACCOUNT, **LOCK}))
                self.assertIsNotNone(self.unlock())
                self.write(None, self.gate)

    def test_a_damaged_gate_file_is_never_an_open_door(self):
        for name, content in DAMAGED.items():
            with self.subTest(name):
                self.write(content, self.gate)
                self.write(None)
                self.assert_locked()
                self.write(json.dumps({**ACCOUNT, **LOCK}))             # and it is repaired from a good one
                self.assert_locked()
                self.write(None)
                self.assertIsNotNone(self.unlock())

    # ---- what is open on purpose stays open ----

    def test_a_first_install_reaches_its_setup(self):
        self.assertFalse(self.status()["configured"])
        self.assert_open()
        self.assertFalse(os.path.exists(self.gate))

    def test_a_dashboard_without_a_password_stays_open(self):
        for name, content in LOST.items():
            with self.subTest(name):
                self.write(json.dumps(ACCOUNT))
                self.assert_open()
                self.write(content)
                self.assert_open()

    def test_the_owner_can_take_the_password_off(self):
        self.write(json.dumps({**ACCOUNT, **LOCK}))
        self.assert_locked()
        self.write(json.dumps({**ACCOUNT, "dash_pw_hash": ""}))
        self.assert_open()
        self.write(None)
        self.assert_open()

    def test_demo_mode_is_never_locked_and_leaves_no_file(self):
        self.write(json.dumps({**ACCOUNT, **LOCK}))
        with patch.object(server, "DEMO", True):
            self.assertEqual((self.status()["gated"], self.status()["authed"]), (False, True))
            self.assertEqual(self.request("GET", "/api/summary")[0], 200)
        self.assertFalse(os.path.exists(self.gate))

    # ---- the second file ----

    def test_the_gate_file_is_private(self):
        self.write(json.dumps({**ACCOUNT, **LOCK}))
        self.status()
        self.assertEqual(stat.S_IMODE(os.stat(self.gate).st_mode), 0o600)
        with open(self.gate) as f:
            self.assertEqual(json.load(f), LOCK)               # the hash, and nothing about the account

    def test_a_full_disk_changes_nothing_while_the_settings_are_good(self):
        with patch.object(server.location_settings, "write_private", side_effect=OSError("disk full")):
            self.write(json.dumps({**ACCOUNT, **LOCK}))
            self.assert_locked()
            self.write(json.dumps(ACCOUNT))
            self.assertFalse(self.status()["gated"])


WEB_LOGIN = server.web_login                                   # the real one: ServerTest replaces it


class SignInAnswersTest(ServerTest):
    """A client forgets a saved password the server called wrong, so only a wrong password may say so."""
    FORM = {"email": "owner@example.com", "password": "x", "region": "sea", "dashboard_password": PASSWORD}

    def setUp(self):
        super().setUp()
        self.write(json.dumps({**ACCOUNT, **LOCK}))
        self.carlinko = MagicMock(return_value="token")
        self.use(patch.object(server, "web_login", WEB_LOGIN))
        self.no_connection = type("ConnectionError", (OSError,), {})       # as in requests: an OSError
        vehicle = MagicMock(**{"json.return_value": {"data": [{"vehicleId": 1, "deviceId": 2}]}})
        self.use(patch.dict(sys.modules, auth=types.SimpleNamespace(
            login=self.carlinko, cfg=dict, api_base=lambda: "", headers_for=lambda *a, **k: {}),
            requests=types.SimpleNamespace(get=lambda *a, **k: vehicle, RequestException=self.no_connection)))

    def assert_server_error(self, answer):
        status, body, cookie = answer
        self.assertEqual((status, body["ok"], cookie), (500, False, None))
        self.assertIn("server error", body["error"].lower())
        for internal in ("Errno", self.data.name, ".json", ".tmp", "No space", "OSError"):
            self.assertNotIn(internal, body["error"])

    def test_unlocking_when_the_session_cannot_be_written(self):
        session = os.path.join(self.data.name, server.SESSION_FILE)
        os.mkdir(session)                                      # lost, and nothing can be put in its place
        self.assert_server_error(self.request("POST", "/api/unlock", {"password": PASSWORD}))
        wrong = self.request("POST", "/api/unlock", {"password": "wrong"})
        self.assertEqual(wrong, (200, {"ok": False, "error": "Wrong password."}, None))
        os.rmdir(session)
        self.assertTrue(self.status(self.unlock())["authed"])

    def test_setting_up_when_nothing_can_be_written(self):
        self.write(None), self.write(None, self.gate)
        with patch.object(server, "_save_creds", side_effect=OSError(28, "No space left on device", self.creds)):
            self.assert_server_error(self.request("POST", "/api/login", self.FORM))
        with patch.object(server.location_settings, "write_private", side_effect=OSError(28, "No space", self.gate)):
            self.assert_server_error(self.request("POST", "/api/login", self.FORM))

    def test_what_carlinko_or_the_form_refused_is_not_a_server_error(self):
        cases = (
            (RuntimeError("login failed: {'code': '10012'}"), {}, "No CarLinko account with that email"),
            (RuntimeError("login failed: {'code': '10001'}"), {}, "Login failed (code 10001)"),
            (self.no_connection("host='secret'"), {}, "CarLinko could not be reached"),
            (None, {"region": "not a region"}, "region must be a short name"),
        )
        for error, change, text in cases:
            with self.subTest(text):
                self.write(None), self.write(None, self.gate)
                self.carlinko.side_effect = error
                status, body, cookie = self.request("POST", "/api/login", {**self.FORM, **change})
                self.assertEqual((status, body["ok"], cookie), (200, False, None))
                self.assertIn(text, body["error"])
                self.assertNotIn("secret", body["error"])

    def test_a_good_setup_signs_in(self):
        self.write(None), self.write(None, self.gate)
        status, body, cookie = self.request("POST", "/api/login", self.FORM)
        self.assertEqual((status, body["ok"]), (200, True))
        self.assertTrue(self.status(cookie.split(";")[0])["authed"])

    def test_a_malformed_request_is_the_senders_mistake(self):
        for raw in ("{torn", "[]", '"text"', '{"password": 5, "email": "a@b.c"}'):
            with self.subTest(raw):
                self.write(json.dumps({**ACCOUNT, **LOCK}))
                self.assertEqual(self.request("POST", "/api/unlock", raw=raw)[0], 400)
                self.write(None), self.write(None, self.gate)
                self.assertEqual(self.request("POST", "/api/login", raw=raw)[0], 400)


if __name__ == "__main__":
    unittest.main()
