#!/usr/bin/env python3
"""Checks for `unanswered` in the answer of POST /api/control: true when the owner's command may have
reached CarLinko and CarLinko's own answer did not come back, left out in every other case. The real
HTTP handler and the real `requests` talk to a fake CarLinko on localhost; nothing here reaches the
network or touches real data.

    python3 tools/control_unanswered_selftest.py
"""
import atexit
import contextlib
import errno
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)
os.environ["CARLINKO_DATA"] = _TMP.name        # never the real creds.json / token.txt
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auth     # noqa: E402
import requests  # noqa: E402
import server   # noqa: E402
import urllib3  # noqa: E402

OP = "741001"                                  # A/C on
SOON = -7                                      # `timeOut` + 8 s is the wait for an answer: 1 s here
STALE = {"code": "9997", "msg": "login expired"}
OFFLINE = {"code": "50043", "msg": "device network poor"}
AWAKE = {"code": "0000", "data": "x__77" + "00" * 23}
AUTH_OK = {"code": "0000", "data": "x__780100"}
OFF, ON = {"ac_on": False}, {"ac_on": True}

# How the fake may treat a request it has read in full, beside a dict (answered as JSON)
SILENT, DROP, HALF = "silent", "drop", "half"


def ack(status, op=OP):
    return {"code": "0000", "msg": "OK", "data": "x__" + op + status}


def closed_port():
    """A port of this machine on which nothing listens."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


class Raw(str):
    """A body sent as it is, with HTTP 502."""


class Redirect:
    """An answer that sends the client on to `location`."""

    def __init__(self, status, location):
        self.status, self.location = status, location


class FakeCarLinko:
    """Answers remoteControl POSTs from `steps`, in order, and keeps the opcodes it was sent."""

    def __init__(self):
        self.steps, self.sent = [], []
        self.hang_up = False                   # close every connection before reading from it
        self.done = threading.Event()
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.done.set()
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn, contextlib.suppress(OSError):
            if self.hang_up:
                return
            f = conn.makefile("rb")
            length = 0
            for line in iter(f.readline, b"\r\n"):
                if not line:
                    return                     # nothing was sent on this connection
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            self.sent.append(json.loads(f.read(length))["data"])
            step = self.steps.pop(0)
            if step is SILENT:
                self.done.wait(10)
            elif step is HALF:
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"code": "00')
            elif isinstance(step, Redirect):
                conn.sendall(("HTTP/1.1 %d Moved\r\nLocation: %s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                              % (step.status, step.location)).encode())
            elif step is not DROP:
                status, body = ("502 Bad Gateway", step) if isinstance(step, Raw) else ("200 OK", json.dumps(step))
                conn.sendall(("HTTP/1.1 %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                              % (status, len(body), body)).encode())


class Base(unittest.TestCase):
    def setUp(self):
        self.write_creds(vehicle_id="V1", device_sn="SN")
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("tok")                     # fresh: a 0x44 does not log in again
        self.fake = FakeCarLinko()
        self.addCleanup(self.fake.close)
        self.base = "http://127.0.0.1:%d" % self.fake.port
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        thread = threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.patch(server, "DEMO", False)
        self.patch(auth, "api_base", lambda *a: self.base)
        self.login = self.patch(auth, "login", side_effect=lambda *a, **k: "new")
        self.patch(server, "_vehicle_raw", return_value={})
        self.patch(server, "_control_data", side_effect=lambda op, extra=b"", owner=None: op)
        self.patch(server, "live_poll", return_value=(True, "ok"))
        self.patch(server, "_latest_body_state", return_value=dict(OFF))

    def patch(self, target, name, *args, **kwargs):
        p = patch.object(target, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def write_creds(self, **creds):
        with open(os.path.join(_TMP.name, "creds.json"), "w") as f:
            json.dump(creds, f)

    def old_token(self):
        t = time.time() - 2 * 3600
        os.utime(auth.TOKEN_FILE, (t, t))

    def car_wants_the_time(self):
        """A 0x44 is answered with the authorisation time (7801), which has a day to run."""
        end = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 86400))
        self.patch(server, "_vehicle_raw", return_value={"endTime": end})
        self.patch(server, "_control_data",
                   side_effect=lambda op, extra=b"", owner=None: "7801-time" if op == "7801" else op)

    def through_a_proxy(self, port):
        self.base = "http://car.invalid"
        self.patch(requests.sessions, "get_environ_proxies",
                   return_value={"http": "http://127.0.0.1:%d" % port})

    def control(self, *steps, op=OP, **body):
        return self.post("/api/control", {"data": op, **body}, *steps)

    def post(self, path, body, *steps):
        self.fake.steps, self.fake.sent = list(steps), []
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.httpd.server_port, path),
                                     data=json.dumps(body).encode())
        with urllib.request.urlopen(req, timeout=30) as r:
            self.assertEqual(r.status, 200)
            return json.load(r)

    def assertUnanswered(self, res, sent):
        self.assertIs(res["ok"], False)
        self.assertIs(res.get("unanswered"), True, res)
        self.assertEqual(self.fake.sent, sent)                # and nothing went out a second time

    def assertAnswered(self, res, sent, ok=False):
        self.assertIs(res["ok"], ok, res)
        self.assertNotIn("unanswered", res)
        self.assertEqual(self.fake.sent, sent)


class NothingLeft(Base):
    """Certain that CarLinko never got the command: a plain failure, as before."""

    def test_connection_refused(self):
        self.base = "http://127.0.0.1:%d" % closed_port()
        self.assertAnswered(self.control(), [])

    def test_a_proxy_that_refuses(self):
        self.through_a_proxy(closed_port())
        self.assertAnswered(self.control(), [])

    def test_no_connection(self):
        for name, error in (("connect time-out", socket.timeout("timed out")),
                            ("no route", OSError(errno.EHOSTUNREACH, "No route to host")),
                            ("unknown host", socket.gaierror(8, "not known"))):
            with self.subTest(name), \
                 patch("urllib3.util.connection.create_connection", side_effect=error) as connect:
                self.assertAnswered(self.control(), [])
                self.assertEqual(connect.call_count, 1)

    def test_a_certificate_that_does_not_verify(self):
        self.base = "https://127.0.0.1:%d" % self.fake.port
        error = ssl.SSLCertVerificationError(1, "certificate verify failed")
        with patch.object(ssl.SSLContext, "wrap_socket", side_effect=error):
            self.assertAnswered(self.control(), [])

    def test_a_request_that_cannot_be_built(self):
        self.base = "https://"                                # no host
        self.assertAnswered(self.control(), [])
        self.base = "http://127.0.0.1:%d" % self.fake.port
        for token in ("two\nlines", "t\u014dken"):            # not a header, not latin-1
            with self.subTest(token), patch.object(server, "_read_token", return_value=token):
                self.assertAnswered(self.control(), [])
        for limit in (-8, 10 ** 30, 10 ** 400):               # a wait of 0 s, and two no clock holds
            with self.subTest(limit):
                self.assertAnswered(self.control(timeOut=limit), [])

    def test_bad_opcode_and_missing_ids(self):
        self.assertEqual(self.control(op="xyz"), {"ok": False, "error": "opcode must be short hex"})
        self.write_creds()
        self.assertAnswered(self.control(), [])

    def test_no_token_and_a_login_without_an_answer(self):
        os.remove(auth.TOKEN_FILE)
        self.login.side_effect = requests.ReadTimeout("login timed out")
        self.assertEqual(self.control(), {"ok": False, "error": "login timed out"})
        self.assertEqual(self.fake.sent, [])


class NoAnswer(Base):
    """The command went out, or may have, and nothing readable came back."""

    def test_answer_time_out(self):
        self.assertUnanswered(self.control(SILENT, timeOut=SOON), [OP])

    def test_connection_broken_after_the_body(self):
        self.assertUnanswered(self.control(DROP), [OP])

    def test_an_answer_that_breaks_off(self):
        self.assertUnanswered(self.control(HALF), [OP])

    def test_an_answer_that_is_not_carlinkos(self):
        for body in (Raw("<html>Bad Gateway</html>"), Raw(""), [], None, "x",
                     {"status": 500, "error": "Internal Server Error"}, {"code": None}, {"code": ""}):
            with self.subTest(body=body):
                self.assertUnanswered(self.control(body), [OP])

    def test_a_connection_lost_before_it_is_known_whether_anything_left(self):
        self.base = "https://127.0.0.1:%d" % self.fake.port
        self.fake.hang_up = True                              # mid-handshake: looks like a lost answer
        self.assertUnanswered(self.control(), [])

    def test_a_connection_lost_behind_a_proxy(self):
        lost = urllib3.exceptions.ProxyError("Unable to connect to proxy", ConnectionResetError(errno.ECONNRESET, "reset"))
        error = requests.exceptions.ProxyError(urllib3.exceptions.MaxRetryError(None, "/", lost))
        self.assertIs(server._never_left(error), False)
        self.through_a_proxy(self.fake.port)
        self.assertUnanswered(self.control(DROP), [OP])

    def test_a_redirect_to_an_address_that_cannot_be_reached(self):
        """The first address has the command, whatever the error of the second one proves."""
        connect = urllib3.util.connection.create_connection
        no_way = {"unknown.invalid": socket.gaierror(8, "not known"), "slow.invalid": socket.timeout("timed out")}

        def dial(address, *args, **kwargs):
            if address[0] in no_way:
                raise no_way[address[0]]
            return connect(address, *args, **kwargs)
        self.patch(urllib3.util.connection, "create_connection", dial)
        self.patch(ssl.SSLContext, "wrap_socket",
                   side_effect=ssl.SSLCertVerificationError(1, "certificate verify failed"))
        for status in (301, 302, 303, 307, 308):
            for second in ("http://127.0.0.1:%d/" % closed_port(), "http://unknown.invalid/",
                           "http://slow.invalid/", "https://127.0.0.1:%d/" % self.fake.port):
                with self.subTest(status=status, second=second):
                    self.assertUnanswered(self.control(Redirect(status, second)), [OP])

    def test_only_the_mark_is_new(self):
        with patch("requests.post", side_effect=requests.ReadTimeout("read timed out")):
            self.assertEqual(self.control(), {"ok": False, "error": "read timed out", "unanswered": True})

    def test_the_mark_is_not_logged_as_a_field_of_carlinkos(self):
        with self.assertLogs(server.LOG, "INFO") as logs:
            self.assertUnanswered(self.control({"status": 500}), [OP])
        line, = [m for m in logs.output if "control %s ->" % OP in m]
        self.assertIn("extra=status", line)
        self.assertNotIn("unanswered", line)


class Answered(Base):
    """CarLinko's own answer, whatever it says, is an answer."""

    def test_success(self):
        res = self.control(ack("00"))
        self.assertAnswered(res, [OP], ok=True)
        self.assertEqual(res, {"ok": True, "code": "0000", "msg": "OK", "status": "00", "result": "00",
                               "reason": None, "mode": "plain", "confirmed": True})

    def test_a_refusal_and_a_car_that_is_offline(self):
        for reply in (ack("44"), ack("96"), {"code": "0000", "data": "x__7404"}, OFFLINE,
                      {"code": "500", "msg": "system error"}):
            with self.subTest(reply):
                self.assertAnswered(self.control(reply), [OP])

    def test_an_answer_after_a_redirect(self):
        self.assertAnswered(self.control(Redirect(307, self.base), ack("00")), [OP, OP], ok=True)

    def test_the_climate_routes_do_not_have_the_field(self):
        self.patch(server, "control_caps", return_value={
            "ac": {"temp": True, "min": 16, "max": 30, "step": 0.5},
            "seats": {"heat": {"left": 3, "right": 3, "rear": 0}}})
        for path, body in (("/api/actemp", {"celsius": 22}),
                           ("/api/seat", {"kind": "heat", "seat": "left", "level": 1})):
            for lost in (DROP, {}):
                with self.subTest(path, lost=lost):
                    res = self.post(path, body, lost)
                    self.assertEqual(len(self.fake.sent), 1, res)
                    self.assertAnswered(res, self.fake.sent)


class SecondTries(Base):
    """send_control() may post more than once; the mark is about the post that decides the answer."""

    def test_stale_token_then_no_answer(self):
        for lost in (DROP, Raw("<html>"), [], {}):
            with self.subTest(lost=lost):
                self.assertUnanswered(self.control(STALE, lost), [OP, OP])

    def test_stale_token_then_an_answer(self):
        self.assertAnswered(self.control(STALE, ack("00")), [OP, OP], ok=True)
        self.assertAnswered(self.control(STALE, OFFLINE), [OP, OP])

    def test_stale_token_then_a_login_without_an_answer(self):
        self.login.side_effect = requests.ReadTimeout("login timed out")
        res = self.control(STALE)
        self.assertAnswered(res, [OP])                        # 9997: CarLinko did not take the command
        self.assertEqual(res["msg"], "relogin failed: login timed out")

    def test_stale_token_then_no_connection(self):
        first = socket.create_connection(("127.0.0.1", self.fake.port))
        with patch("urllib3.util.connection.create_connection", side_effect=[first, ConnectionRefusedError()]):
            res = self.control(STALE)
        self.assertAnswered(res, [OP])                        # 9997, and the second POST never left
        self.assertIn("relogin failed: ", res["msg"])

    def test_the_plain_frame_after_a_rejected_one(self):
        self.patch(server, "_control_data", side_effect=lambda op, extra=b"", owner=None: "enc-" + op)
        rejected = {"code": "0000", "data": "x__7404"}
        self.assertUnanswered(self.control(DROP), ["enc-" + OP])        # no plain frame after no answer
        self.assertUnanswered(self.control(rejected, DROP), ["enc-" + OP, OP])
        self.assertAnswered(self.control(rejected, ack("44")), ["enc-" + OP, OP])

    def test_the_command_again_after_the_authorisation_time(self):
        self.car_wants_the_time()
        self.assertUnanswered(self.control(ack("44"), AUTH_OK, DROP), [OP, "7801-time", OP])
        self.assertAnswered(self.control(ack("44"), AUTH_OK, ack("00")), [OP, "7801-time", OP], ok=True)

    def test_no_answer_to_the_authorisation_time_leaves_the_refusal(self):
        self.car_wants_the_time()
        for lost in (DROP, []):
            with self.subTest(lost=lost):
                res = self.control(ack("44"), lost)
                self.assertAnswered(res, [OP, "7801-time"])
                self.assertEqual(res["status"], "44")

    def test_the_command_again_after_a_fresh_login(self):
        self.old_token()
        for lost in (DROP, [], {}):
            with self.subTest(lost=lost):
                self.assertUnanswered(self.control(ack("44"), lost), [OP, OP])
        self.assertAnswered(self.control(ack("44"), ack("44")), [OP, OP])

    def test_no_fresh_login_leaves_the_refusal(self):
        self.old_token()
        self.login.side_effect = requests.ReadTimeout("login timed out")
        res = self.control(ack("44"))
        self.assertAnswered(res, [OP])
        self.assertEqual(res["status"], "44")


class Confirm(Base):
    """confirm:true: the wake-up (77) first, the command, then the car's state read back."""

    def test_no_answer(self):
        self.assertUnanswered(self.control(AWAKE, DROP, confirm=True), ["77", OP])
        res = self.control(AWAKE, {}, confirm=True)
        self.assertUnanswered(res, ["77", OP])
        self.assertIs(res["confirmed"], False)

    def test_the_mark_is_not_about_the_wake_up(self):
        for lost in (DROP, []):
            with self.subTest(lost=lost), \
                 patch.object(server, "_latest_body_state", side_effect=[OFF, ON, OFF]):
                self.assertAnswered(self.control(lost, ack("00"), confirm=True), ["77", OP], ok=True)
                self.assertAnswered(self.control(lost, ack("44"), confirm=True), ["77", OP])

    def test_an_answered_command(self):
        self.patch(server, "_latest_body_state", side_effect=[OFF, ON])
        res = self.control(AWAKE, ack("00"), confirm=True)
        self.assertAnswered(res, ["77", OP], ok=True)
        self.assertEqual((res["confirmed"], res["changed"]), (True, ["ac_on"]))

    def test_an_error_while_reading_back_is_not_a_failed_command(self):
        boom = RuntimeError("read-back broke")
        for name, how in (("live_poll", {"side_effect": boom}),
                          ("_latest_body_state", {"side_effect": [OFF, boom]})):
            with self.subTest(name), patch.object(server, name, **how):
                res = self.control(AWAKE, ack("00"), confirm=True)
                self.assertAnswered(res, ["77", OP], ok=True)
                self.assertNotIn("error", res)
                self.assertEqual((res["status"], res["confirmed"], res["changed"], res["state_after"]),
                                 ("00", False, [], OFF))


if __name__ == "__main__":
    unittest.main(verbosity=2)
