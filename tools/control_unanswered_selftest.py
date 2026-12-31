#!/usr/bin/env python3
"""Checks for `unanswered` in the answer of POST /api/control and of the other routes that change
something (ROUTES): true when the owner's command may have reached CarLinko and CarLinko's own answer
did not come back, left out in every other case. The real HTTP handler and the real `requests` talk to a
fake CarLinko on localhost; nothing here reaches the network or touches real data.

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

SETTING = "PUT /user/device/manage/"
ROUTES = {                                     # beside /api/control: a body for it, and what goes out
    "/api/forcerefresh": ({}, "77"),
    "/api/actemp": ({"celsius": 22}, "7411AC"),
    "/api/seat": ({"kind": "heat", "seat": "left", "level": 1}, "741501"),
    "/api/targetsoc": ({"targetSoc": 90, "confirm": True}, SETTING + "targetSoc"),
    "/api/airduration": ({"minutes": 15, "confirm": True}, SETTING + "airDuration"),
    "/api/alertconfig": ({"configName": "BATTERY_ANOMALY", "enabled": False, "confirm": True},
                         SETTING + "terminalNoticeConfig"),
    "/api/chargeschedule": ({"enabled": True, "hour": 1, "confirm": True}, SETTING + "batterySchedule"),
    "/api/scheduledtravel": ({"enabled": True, "hour": 7, "confirm": True}, SETTING + "terminalNoticeConfig"),
}
VEHICLE_RAW = server._vehicle_raw              # Base replaces it
READ = ["GET /user/vehicle"]


def vehicle(minutes=10):
    """An answer to GET /user/vehicle, for a car with a settable A/C temperature, run time and seat heat."""
    ac = {"SetTemperature": True, "SetTemperatureMin": 16, "SetTemperatureMax": 30, "TemperatureStepValue": 0.5,
          "SetDuration": True, "DriverHeater": True, "LeftHeaterList": [True] * 3}
    return {"code": "0000", "data": [{"vehicleControlConfig": {"A/C": ac}, "airDuration": minutes}]}

# How the fake may treat a request it has read in full, beside a dict (answered as JSON)
SILENT, DROP, HALF = "silent", "drop", "half"


def ack(status, op=OP):
    return {"code": "0000", "msg": "OK", "data": "x__" + op + status}


def closed_port():
    """A port of this machine on which nothing listens."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


class Raw(str):
    """A body sent as it is, with HTTP 502 or another `status`."""
    status = 502


def error(status, reply):
    """`reply` as JSON, like any answer of CarLinko's, but with an HTTP error status."""
    raw = Raw(json.dumps(reply))
    raw.status = status
    return raw


GATEWAY = error(504, {"code": "504", "msg": "Gateway Timeout"})


class Redirect:
    """An answer that sends the client on to `location`."""

    def __init__(self, status, location):
        self.status, self.location = status, location


class FakeCarLinko:
    """Answers requests from `steps`, in order, and keeps what it was sent: the opcode of a remoteControl
    POST, the method and path of anything else."""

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
            head, length = [], 0
            for line in iter(f.readline, b"\r\n"):
                if not line:
                    return                     # nothing was sent on this connection
                head.append(line.decode())
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            body = json.loads(f.read(length) or "{}")
            self.sent.append(body["data"] if "data" in body else " ".join(head[0].split()[:2]))
            step = self.steps.pop(0)
            if step is SILENT:
                self.done.wait(10)
            elif step is HALF:
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"code": "00')
            elif isinstance(step, Redirect):
                conn.sendall(("HTTP/1.1 %d Moved\r\nLocation: %s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                              % (step.status, step.location)).encode())
            elif step is not DROP:
                status, body = (step.status, step) if isinstance(step, Raw) else (200, json.dumps(step))
                conn.sendall(("HTTP/1.1 %d Status\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                              % (status, len(body), body)).encode())


class Base(unittest.TestCase):
    def setUp(self):
        self.write_creds(vehicle_id="1", device_sn="SN")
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

    def no_connection_after(self, n):
        """The first `n` connections to the fake are made, the next one is refused."""
        made = [socket.create_connection(("127.0.0.1", self.fake.port)) for _ in range(n)]
        self.patch(urllib3.util.connection, "create_connection", side_effect=made + [ConnectionRefusedError()])

    def through_a_proxy(self, port):
        self.base = "http://car.invalid"
        self.patch(requests.sessions, "get_environ_proxies",
                   return_value={"http": "http://127.0.0.1:%d" % port})

    def control(self, *steps, op=OP, **body):
        return self.post("/api/control", {"data": op, **body}, *steps)

    def post(self, path, body, *steps):
        """POST `body` to the server, or GET when it is None, while the fake answers with `steps`."""
        self.fake.steps, self.fake.sent = list(steps), []
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.httpd.server_port, path),
                                     data=None if body is None else json.dumps(body).encode())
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

    def test_a_server_error_is_not_carlinkos_answer(self):
        """Whatever its body says. The rest of the answer is what the same body gives with HTTP 200."""
        for status, body in ((500, {"code": 500}), (502, OFFLINE), (503, ack("96")), (504, {"code": "504"}),
                             (599, {"code": "0000", "data": "x__7404"})):
            with self.subTest(status=status, body=body):
                res = self.control(error(status, body))
                self.assertUnanswered(res, [OP])
                del res["unanswered"]
                self.assertEqual(res, self.control(body))

    def test_a_server_error_after_a_redirect(self):
        self.assertUnanswered(self.control(Redirect(307, self.base), GATEWAY), [OP, OP])

    def test_a_connection_lost_before_it_is_known_whether_anything_left(self):
        self.base = "https://127.0.0.1:%d" % self.fake.port
        self.fake.hang_up = True                              # mid-handshake: looks like a lost answer
        self.assertUnanswered(self.control(), [])

    def test_a_connection_lost_behind_a_proxy(self):
        lost = urllib3.exceptions.ProxyError("Unable to connect to proxy",
                                             ConnectionResetError(errno.ECONNRESET, "reset"))
        error = requests.exceptions.ProxyError(urllib3.exceptions.MaxRetryError(None, "/", lost))
        self.assertIs(auth.never_left(error), False)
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
                self.assertAnswered(self.control(error(499, reply)), [OP])     # only a 5xx is a server error

    def test_an_answer_after_a_redirect(self):
        self.assertAnswered(self.control(Redirect(307, self.base), ack("00")), [OP, OP], ok=True)


class SecondTries(Base):
    """send_control() may post more than once; the mark is about the post that decides the answer."""

    def test_stale_token_then_no_answer(self):
        for lost in (DROP, Raw("<html>"), [], {}, GATEWAY):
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

    def test_a_server_error_that_asks_for_a_second_try(self):
        """It gets the one it always got. Only a success takes the mark of the first POST away."""
        stale, refused = error(500, STALE), error(500, ack("44"))
        self.assertAnswered(self.control(stale, ack("00")), [OP, OP], ok=True)
        self.assertUnanswered(self.control(stale, OFFLINE), [OP, OP])
        self.login.side_effect = requests.ReadTimeout("login timed out")
        res = self.control(stale)
        self.assertUnanswered(res, [OP])
        self.assertEqual(res["msg"], "relogin failed: login timed out")
        self.old_token()
        self.assertUnanswered(self.control(refused), [OP])
        self.login.side_effect = None
        self.assertUnanswered(self.control(refused, ack("44")), [OP, OP])

    def test_a_server_error_that_asks_for_the_authorisation_time(self):
        refused = error(500, ack("44"))
        self.car_wants_the_time()
        self.assertAnswered(self.control(refused, AUTH_OK, ack("00")), [OP, "7801-time", OP], ok=True)
        self.assertUnanswered(self.control(refused, AUTH_OK, ack("44")), [OP, "7801-time", OP])
        # the mark is about the command, not about the frame with the time
        self.assertAnswered(self.control(ack("44"), error(500, AUTH_OK), ack("44")), [OP, "7801-time", OP])
        self.no_connection_after(2)
        self.assertUnanswered(self.control(refused, AUTH_OK), [OP, "7801-time"])

    def test_a_server_error_that_asks_for_the_plain_frame(self):
        self.patch(server, "_control_data", side_effect=lambda op, extra=b"", owner=None: "enc-" + op)
        rejected = error(500, {"code": "0000", "data": "x__7404"})
        self.assertAnswered(self.control(rejected, ack("00")), ["enc-" + OP, OP], ok=True)
        self.write_creds(vehicle_id="1", device_sn="SN")                 # forget that plain worked
        self.assertUnanswered(self.control(rejected, ack("96")), ["enc-" + OP, OP])
        self.write_creds(vehicle_id="1", device_sn="SN")
        self.no_connection_after(1)
        self.assertUnanswered(self.control(rejected), ["enc-" + OP])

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
        for lost in (DROP, [], GATEWAY):
            with self.subTest(lost=lost):
                res = self.control(ack("44"), lost)
                self.assertAnswered(res, [OP, "7801-time"])
                self.assertEqual(res["status"], "44")

    def test_the_command_again_after_a_fresh_login(self):
        self.old_token()
        for lost in (DROP, [], {}, GATEWAY):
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
        for lost in (DROP, [], GATEWAY):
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


class OtherRoutes(Base):
    """Every other route that changes something keeps the rule of /api/control."""

    def setUp(self):
        super().setUp()
        self.patch(server, "_vehicle_raw", VEHICLE_RAW)
        self.patch(server, "_VEH_CACHE", {"t": time.time(), "v": vehicle()["data"][0]})

    def on_every_route(self, check, **about):
        """check(send, out): send(*steps) calls the route, `out` is what it sends to CarLinko."""
        for path, (body, out) in ROUTES.items():
            with self.subTest(path, **about):
                server._VEH_CACHE["t"] = time.time()          # /api/airduration has it read again
                check(lambda *steps: self.post(path, body, *steps), out)

    def set_clock(self):
        """The server's clock runs ahead by the seconds in the list this returns."""
        clock, ahead = time.time, [0]
        self.patch(time, "time", lambda: clock() + ahead[0])
        return ahead

    def change(self, reply):
        """A run-time change that CarLinko answers with `reply`."""
        self.post("/api/airduration", ROUTES["/api/airduration"][0], reply)

    def look(self, *steps):
        """(run time /api/controls shows, or None without the controls; what was sent for it)."""
        caps = self.post("/api/controls", None, *steps).get("caps")
        return caps and caps["ac"]["airDuration"], self.fake.sent

    def test_nothing_left(self):
        self.base = "http://127.0.0.1:%d" % closed_port()
        self.on_every_route(lambda send, out: self.assertAnswered(send(), []))
        with patch("urllib3.util.connection.create_connection", side_effect=socket.timeout("timed out")):
            self.on_every_route(lambda send, out: self.assertAnswered(send(), []))

    def test_answer_time_out(self):
        request = requests.Session.request
        self.patch(requests.Session, "request", lambda *a, **k: request(*a, **{**k, "timeout": 0.3}))
        self.on_every_route(lambda send, out: self.assertUnanswered(send(SILENT), [out]))

    def test_no_answer_of_carlinkos(self):
        for lost in (DROP, HALF, Raw("<html>Bad Gateway</html>"), [], None, {"status": 500}, {"code": ""},
                     GATEWAY, error(500, {"code": 500}), error(503, OFFLINE), error(500, [])):
            self.on_every_route(lambda send, out: self.assertUnanswered(send(lost), [out]), lost=lost)

    def test_a_redirect_to_an_address_that_cannot_be_reached(self):
        for status in (302, 307):
            away = Redirect(status, "http://127.0.0.1:%d/" % closed_port())
            self.on_every_route(lambda send, out: self.assertUnanswered(send(away), [out]), status=status)

    def test_only_the_mark_is_new(self):
        lost = requests.ReadTimeout("read timed out " * 20)       # and the text is cut where it always was
        with patch("requests.post", side_effect=lost) as post, patch("requests.put", side_effect=lost) as put:
            self.on_every_route(lambda send, out: self.assertEqual(
                send(), {"ok": False, "error": str(lost)[:160 if out == "77" else 180], "unanswered": True}))
        self.assertEqual([c.kwargs["timeout"] for c in post.call_args_list + put.call_args_list],
                         [23, 28, 28] + 5 * [20])                 # seconds, as docs/api-map.md says

    def test_an_answer(self):
        for reply in ({"code": "500", "msg": "system error"}, OFFLINE):
            self.on_every_route(lambda send, out: self.assertAnswered(send(reply), [out]), reply=reply)
        done = {"code": "0000", "msg": "OK", "data": None}
        self.on_every_route(lambda send, out: self.assertAnswered(send(done), [out], ok=True))

    def test_a_stale_token(self):
        done = {"code": "0000", "msg": "OK", "data": None}
        self.on_every_route(lambda send, out: self.assertAnswered(send(STALE, done), [out, out], ok=True))
        for lost in (DROP, [], {}, GATEWAY):
            self.on_every_route(lambda send, out: self.assertUnanswered(send(STALE, lost), [out, out]), lost=lost)
        stale = error(500, STALE)
        self.on_every_route(lambda send, out: self.assertUnanswered(send(stale, OFFLINE), [out, out]))
        self.login.side_effect = requests.ReadTimeout("login timed out")      # the write was not taken
        self.on_every_route(lambda send, out: self.assertAnswered(send(STALE), [out]))
        self.on_every_route(lambda send, out: self.assertUnanswered(send(stale), [out]))

    def test_a_preview_and_a_value_that_is_not_allowed_send_nothing(self):
        for path, (body, out) in ROUTES.items():
            if out.startswith(SETTING):
                with self.subTest(path):
                    self.assertAnswered(self.post(path, {**body, "confirm": False}), [], ok=None)
        for path, body in (("/api/actemp", {"celsius": 99}),
                           ("/api/seat", {"kind": "heat", "seat": "rear", "level": 1}),
                           ("/api/targetsoc", {"confirm": True}),
                           ("/api/airduration", {"minutes": 7, "confirm": True})):
            with self.subTest(path, body=body):
                self.assertAnswered(self.post(path, body), [])

    def test_the_mark_is_not_about_a_read_before_the_command(self):
        for path in ("/api/actemp", "/api/seat"):
            body, out = ROUTES[path]
            for lost in (DROP, Raw("<html>")):
                with self.subTest(path, lost=lost):
                    server._VEH_CACHE["t"] = 0.0
                    self.assertAnswered(self.post(path, body, lost), READ)
                    self.assertUnanswered(self.post(path, body, vehicle(), lost), READ + [out])

    def test_a_read_has_no_mark(self):
        for path, out in (("/api/carloc", "POST /maps/deviceLocate"),
                          ("/api/settings", "GET /user/device/manage/terminalNoticeConfig/1")):
            for lost in (DROP, {}, GATEWAY):
                with self.subTest(path, lost=lost):
                    self.assertAnswered(self.post(path, None, lost), [out])

    def test_the_climate_routes_after_a_44(self):
        body, out = ROUTES["/api/actemp"]
        self.old_token()
        res = self.post("/api/actemp", body, ack("44", out), DROP)
        self.assertUnanswered(res, [out, out])
        self.assertEqual((res["status"], res["opcode"]), ("44", out))
        self.car_wants_the_time()
        server._VEH_CACHE["t"] = 0.0
        self.patch(server, "control_caps", return_value={"ac": {"temp": True, "min": 16, "max": 30, "step": 0.5}})
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("tok")
        self.assertAnswered(self.post("/api/actemp", body, ack("44", out), DROP), [out, "7801-time"])

    def test_the_mark_stands_beside_ok_false_only(self):
        self.write_creds(vehicle_id="1", device_sn="SN", refresh_opcode=OP)
        self.old_token()                       # both replies are `ok: true` by the rules of the two routes
        self.assertAnswered(self.post("/api/forcerefresh", {}, ack("44"), DROP), [OP, OP], ok=True)
        self.assertAnswered(self.control(ack("44FF"), DROP), [OP, OP], ok=True)
        self.assertAnswered(self.control(error(500, ack("00"))), [OP], ok=True)
        self.write_creds(vehicle_id="1", device_sn="SN")
        done = error(500, {"code": "0000", "msg": "OK", "data": None})
        self.on_every_route(lambda send, out: self.assertAnswered(send(done), [out], ok=True))

    def test_the_run_time_is_read_again_when_it_may_have_changed(self):
        body, out = ROUTES["/api/airduration"]
        for reply, again in ((DROP, True), ({}, True), ({"code": "0000"}, True), (OFFLINE, False)):
            with self.subTest(reply=reply):
                server._VEH_CACHE.update(t=time.time(), v=vehicle(10)["data"][0])
                self.post("/api/airduration", body, reply)
                self.assertEqual(self.fake.sent, [out])
                caps = self.post("/api/controls", None, vehicle(15))["caps"]
                self.assertEqual(self.fake.sent, READ if again else [])
                self.assertEqual(caps["ac"]["airDuration"], 15 if again else 10)

    def test_a_read_that_began_before_the_change_is_not_kept(self):
        body, _ = ROUTES["/api/airduration"]
        get = requests.get
        for reply in (DROP, {"code": "0000"}):
            def overtaken(*args, **kwargs):
                old = get(*args, **kwargs)                    # the change ends while this read is under way
                self.post("/api/airduration", body, reply)
                return old
            with self.subTest(reply=reply):
                server._VEH_CACHE["t"] = 0.0
                with patch("requests.get", overtaken):
                    self.post("/api/controls", None, vehicle(10))
                caps = self.post("/api/controls", None, vehicle(15))["caps"]
                self.assertEqual((self.fake.sent, caps["ac"]["airDuration"]), (READ, 15))

    def test_how_long_the_run_time_is_kept_after_a_change(self):
        """(seconds after the change, whether /api/controls reads CarLinko then), one look after another."""
        ahead = self.set_clock()
        for reply, looks in (
                (DROP, ((1, True), (55, False), (65, True), (3600, False), (3700, True))),
                (GATEWAY, ((50, True), (100, False), (115, True), (3600, False))),
                (DROP, ((70, True), (100, False), (200, True), (3700, False))),   # nobody looked at first
                ({"code": "0000"}, ((1, True), (65, False), (3500, False), (3700, True)))):
            with self.subTest(reply=reply, looks=looks):
                self.change(reply)
                start = ahead[0]
                for after, reads in looks:
                    ahead[0] = start + after
                    self.assertEqual((after, self.look(vehicle())[1]), (after, READ if reads else []))
            ahead[0] += 7200

    def test_a_failed_second_read_keeps_the_controls(self):
        ahead = self.set_clock()
        temp, out = ROUTES["/api/actemp"]
        for failed in (DROP, {"code": "0000", "data": []}, STALE, GATEWAY, Raw("<html>")):
            with self.subTest(failed=failed):
                self.change(DROP)
                self.assertEqual(self.look(vehicle(15)), (15, READ))
                ahead[0] += 65
                self.assertEqual(self.look(failed), (15, READ))
                self.assertEqual(self.look(), (15, []))                 # one more read, not one at every look
                ahead[0] += 3600
                self.assertEqual(self.look(DROP), (None, READ))         # older than an hour
                self.change(DROP)
                self.look(vehicle(15))
                ahead[0] += 65
                self.assertAnswered(self.post("/api/actemp", temp, failed, ack("00", out)), READ + [out], ok=True)
        self.change(DROP)
        self.look(vehicle(15))
        ahead[0] += 65
        os.remove(auth.TOKEN_FILE)
        self.assertEqual(self.look(), (15, []))
        self.login.assert_not_called()                                  # it can sign the phone out

    def test_a_failed_first_read_does_not_show_the_old_run_time(self):
        for reply in (DROP, {"code": "0000"}):
            with self.subTest(reply=reply):
                server._VEH_CACHE.update(t=time.time(), v=vehicle(10)["data"][0])
                self.change(reply)
                self.assertEqual(self.look(DROP), (None, READ))
                self.assertEqual(self.look(vehicle(15)), (15, READ))

    def test_a_change_during_the_failing_second_read(self):
        ahead = self.set_clock()
        for reply in (DROP, {"code": "0000"}):
            def overtaken(*args, **kwargs):
                self.change(reply)
                raise requests.ConnectionError("broken")
            with self.subTest(reply=reply):
                self.change(DROP)
                self.look(vehicle(10))
                ahead[0] += 65
                with patch("requests.get", overtaken):
                    self.look()
                self.assertEqual(self.look(DROP), (None, READ))         # not the 10 from before the change
                self.assertEqual(self.look(vehicle(15)), (15, READ))
                ahead[0] += 65
                self.assertEqual(self.look(vehicle(15)), (15, READ if reply is DROP else []))

    def test_a_clock_set_back_before_the_change(self):
        ahead = self.set_clock()
        for reply in (DROP, {"code": "0000"}):
            with self.subTest(reply=reply):
                server._VEH_CACHE["t"] = 0.0
                self.assertEqual(self.look(vehicle(10)), (10, READ))
                ahead[0] -= 30
                self.change(reply)
                self.assertEqual(self.look(vehicle(15)), (15, READ))

    def test_a_clock_set_back_after_the_change(self):
        ahead = self.set_clock()
        for reply, reads in ((DROP, 2), ({"code": "0000"}, 1)):
            with self.subTest(reply=reply):
                self.change(reply)
                ahead[0] -= 100
                sent = []
                for _ in range(20):                                     # a look every ten seconds
                    sent += self.look(vehicle(15))[1]
                    ahead[0] += 10
                self.assertEqual(sent, reads * READ)


if __name__ == "__main__":
    unittest.main(verbosity=2)
