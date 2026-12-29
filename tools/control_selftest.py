#!/usr/bin/env python3
"""Checks for the 0x44 retry in send_control() (#26): a 0x44 from an old token gets one fresh login
and one resend of the same frame; a 0x44 from a fresh token, a done command and a failed login are
left alone. Nothing here touches the network or real data.

    python3 tools/control_selftest.py
"""
import atexit
import calendar
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)
os.environ["CARLINKO_DATA"] = _TMP.name        # never the real creds.json / token.txt
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auth     # noqa: E402
import carlinko_crypto  # noqa: E402
import server   # noqa: E402

OP = "741001"
REFUSED = {"code": "0000", "data": "x__" + OP + "44"}
DONE = {"code": "0000", "data": "x__" + OP + "00"}
BARE_REJECT = {"code": "0000", "data": "x__7444"}      # a frame the T-Box could not read, not a verdict
AUTH_OK = {"code": "0000", "data": "x__780100"}        # the T-Box took the authorisation time
VIN, UID = "LVVDB11B0TD000001", "42"
NOW = 1_800_000_000
END = "2027-03-01 08:00:00"                          # UTC, as /user/vehicle reports it
LEFT = calendar.timegm(time.strptime(END, "%Y-%m-%d %H:%M:%S")) - NOW


def setUpModule():
    # A 0x44 asks /user/vehicle for the authorisation time (AUTH_TIME_OP): no car here, so no time,
    # and nothing below reaches the network. AuthTimeHandshake gives it one.
    p = patch.object(server, "_vehicle_raw", return_value={})
    p.start()
    unittest.addModuleCleanup(p.stop)


class Retry44(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(_TMP.name, "creds.json"), "w") as f:
            json.dump({"vehicle_id": "1", "device_sn": "SN", "control_plain": True}, f)
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("old-token")
        self.age(2 * 3600)

    def age(self, seconds):
        t = time.time() - seconds
        os.utime(auth.TOKEN_FILE, (t, t))

    def run_with(self, replies, login=None, op=OP):
        """Run send_control(op) with `replies` as what each POST answers, in order."""
        sent = []
        def once(vid, dsn, data, timeout):
            sent.append(data)
            return dict(replies[len(sent) - 1]), False      # (reply, relogin), as the real one
        with patch.object(server, "_control_data", side_effect=lambda op: op), \
             patch.object(server, "_send_control_once", side_effect=once), \
             patch.object(auth, "login", side_effect=login or (lambda *a, **k: "new")) as lg:
            d = server.send_control(op)
        return d, sent, lg.call_count

    def test_old_token_relogs_and_resends_once(self):
        d, sent, logins = self.run_with([REFUSED, DONE])
        self.assertEqual((logins, sent), (1, [OP, OP]))
        self.assertTrue(d.get("relogged"))
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "00")

    def test_still_44_after_fresh_login_is_not_retried_again(self):
        d, sent, logins = self.run_with([REFUSED, REFUSED])
        self.assertEqual((logins, len(sent)), (1, 2))
        self.assertTrue(d.get("relogged"))

    def test_fresh_token_is_taken_as_allow_list(self):
        self.age(60)
        d, sent, logins = self.run_with([REFUSED])
        self.assertEqual((logins, len(sent)), (0, 1))
        self.assertFalse(d.get("relogged"))

    def test_done_command_never_relogs(self):
        d, sent, logins = self.run_with([DONE])
        self.assertEqual((logins, len(sent)), (0, 1))

    def test_login_refused_keeps_the_original_verdict(self):
        def boom(*a, **k): raise auth.LoginWait("guard", wait=60)
        d, sent, logins = self.run_with([REFUSED], login=boom)
        self.assertEqual(len(sent), 1)
        self.assertIn("relogin_error", d)
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")

    def test_an_init_command_never_relogs(self):                 # 77 / forcerefresh: no verdict to refuse
        d, sent, logins = self.run_with([{"code": "0000", "data": "x__77" + "00" * 23}], op="77")
        self.assertEqual((logins, len(sent)), (0, 1))

    def test_a_bare_frame_rejection_is_not_a_0x44_verdict(self):
        d, sent, logins = self.run_with([BARE_REJECT, BARE_REJECT])    # mode fallback, no login
        self.assertEqual(logins, 0)
        self.assertFalse(d.get("relogged"))

    def test_a_gateway_error_never_relogs(self):
        d, sent, logins = self.run_with([{"code": "-1", "msg": "no reply"}])
        self.assertEqual((logins, len(sent)), (0, 1))

    def test_a_token_the_first_post_already_refreshed_is_not_refreshed_again(self):
        # _send_control_once logs in itself on a 9997; the token is then minutes old, not hours
        def once(vid, dsn, data, timeout):
            self.age(5)
            return dict(REFUSED), True
        with patch.object(server, "_control_data", side_effect=lambda op: op), \
             patch.object(server, "_send_control_once", side_effect=once) as post, \
             patch.object(auth, "login") as lg:
            d = server.send_control(OP)
        self.assertEqual((lg.call_count, post.call_count), (0, 1))
        self.assertFalse(d.get("relogged"))

    def test_the_resend_is_logged_after_the_relogin(self):
        with self.assertLogs(server.LOG, "INFO") as logs:
            self.run_with([REFUSED, DONE])
        self.assertTrue(any("(after relogin)" in line for line in logs.output))

    def test_a_refused_login_is_logged_not_raised(self):
        def boom(*a, **k): raise auth.LoginWait("login backoff 60s", wait=60)
        with self.assertLogs(server.LOG, "WARNING") as logs:
            self.run_with([REFUSED], login=boom)
        self.assertIn("no resend after 0x44", logs.output[0])

    def test_two_commands_on_one_old_token_log_in_once(self):
        calls = []
        def login(*a, **k):
            calls.append(1)
            time.sleep(0.05)                                    # long enough for the other to queue
            self.age(1)                                         # what a real login does to token.txt
            return "new"
        results = []
        sent_lock = threading.Lock()
        def once(vid, dsn, data, timeout):
            with sent_lock:
                n = len(results)
                results.append(data)
            return (dict(REFUSED) if n < 2 else dict(DONE)), False
        with patch.object(server, "_control_data", side_effect=lambda op: op), \
             patch.object(server, "_send_control_once", side_effect=once), \
             patch.object(auth, "login", side_effect=login):
            ts = [threading.Thread(target=server.send_control, args=(OP,)) for _ in range(2)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 4)                       # each command: refused, then resent


class ReplyShape(unittest.TestCase):
    """What a client reads: control_result() is the one place every /api/control, /api/actemp,
    /api/seat and confirm:true reply is built, so the new wording and `relogged` live there."""
    ALLOW_LIST = "No operation permission: this CarLinko account isn't authorised on the car's T-Box"
    REFRESHED = ("No operation permission, even after refreshing the session: this CarLinko account "
                 "isn't authorised on the car's T-Box")

    def test_a_refused_resend_says_the_session_was_refreshed(self):
        r = server.control_result(OP, {**REFUSED, "relogged": True, "mode": "encrypted"})
        self.assertEqual((r["ok"], r["status"], r["result"]), (False, "44", "44"))
        self.assertEqual(r["reason"], self.REFRESHED)
        self.assertIs(r["relogged"], True)

    def test_a_refusal_without_a_relogin_keeps_the_allow_list_wording(self):
        r = server.control_result(OP, dict(REFUSED))
        self.assertEqual(r["reason"], self.ALLOW_LIST)
        self.assertNotIn("relogged", r)

    def test_a_done_resend_reports_relogged_and_the_car_confirmed(self):
        r = server.control_result(OP, {**DONE, "relogged": True})
        self.assertEqual((r["ok"], r["result"], r["reason"], r["confirmed"]), (True, "00", None, True))
        self.assertIs(r["relogged"], True)

    def test_a_reply_that_never_relogged_has_no_relogged_key(self):
        self.assertNotIn("relogged", server.control_result(OP, dict(DONE)))

    def test_the_reason_is_unchanged_for_other_refusals(self):
        r = server.control_result(OP, {"code": "0000", "data": "x__" + OP + "52", "relogged": True})
        self.assertNotEqual(r["reason"], self.REFRESHED)


class ThroughTheRealPost(unittest.TestCase):
    """send_control() -> _send_control_once() -> requests.post, only the network patched: the AES
    frame goes out twice, byte for byte the same, each POST signed afresh."""
    CREDS = {"vehicle_id": "V1", "device_sn": "SN-SECRET", "user_id": "42",
             "vehicle": {"model": "TIGGO 7 CSH", "vin": "LVVDB11B0TD000001"}}

    def setUp(self):
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("old-token")
        t = time.time() - 3 * 86400
        os.utime(auth.TOKEN_FILE, (t, t))

    def test_the_encrypted_frame_is_resent_unchanged_with_the_new_token(self):
        replies = [{"code": "0000", "msg": "OK", "data": "SN-SECRET__" + OP + "44"},
                   {"code": "0000", "msg": "OK", "data": "SN-SECRET__" + OP + "00"}]
        posts = Mock(side_effect=lambda *a, **k: Mock(json=Mock(return_value=replies.pop(0))))
        def login(*a, **k):
            with open(auth.TOKEN_FILE, "w") as f:
                f.write("new-token")
            return "new-token"
        with patch.object(server, "_creds", return_value=self.CREDS), \
             patch.object(auth, "api_base", return_value="https://example.invalid"), \
             patch.object(auth, "login", side_effect=login) as lg, \
             patch("requests.post", posts), \
             self.assertLogs(server.LOG, "INFO") as logs:
            d = server.send_control(OP)
        self.assertEqual((lg.call_count, posts.call_count), (1, 2))
        first, second = (c.kwargs for c in posts.call_args_list)
        self.assertTrue(json.loads(first["data"])["data"].startswith("66"))     # the AES frame
        self.assertEqual(first["data"], second["data"])
        self.assertEqual((first["headers"]["token"], second["headers"]["token"]),
                         ("old-token", "new-token"))
        self.assertTrue(d["relogged"])
        self.assertEqual(d["mode"], "encrypted")
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "00")
        self.assertEqual(sum("(after relogin)" in line for line in logs.output), 1)
        self.assertFalse(any("SN-SECRET" in line or "new-token" in line for line in logs.output))


class AuthTimeHandshake(unittest.TestCase):
    """A 0x44 on an authorised account: hand the T-Box the seconds left on the authorisation (`7801`),
    and on its `780100` send the refused command again. Captured from app 1.14.10 on 2026-12-22
    (A/C on -> 74100144, 7801 -> 780100, A/C on -> 74100100). The frame's bytes were checked against
    that capture's ciphertext by hand; the capture carries a real VIN and user id, so it is not in the
    repo, and these tests only pin that the frame is built to the layout documented in
    docs/control-opcodes.md."""
    CREDS = {"vehicle_id": "V1", "device_sn": "SN", "user_id": UID, "vehicle": {"vin": VIN}}

    def setUp(self):
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("tok")                                   # fresh: the #26 re-login must not fire
        self.sent = []

    def run_with(self, replies, vehicle=None, creds=None):
        """send_control(OP) with `replies` answering each POST in order; returns (reply, logins)."""
        def once(vid, dsn, data, timeout):
            self.sent.append(data)
            return dict(replies[len(self.sent) - 1]), False
        vehicle = {"endTime": END} if vehicle is None else vehicle
        with patch.object(server, "_creds", return_value=creds or self.CREDS), \
             patch.object(server, "_vehicle_raw", return_value=vehicle), \
             patch.object(server.time, "time", return_value=NOW), \
             patch.object(server, "_token_age", return_value=0.0), \
             patch.object(server, "_send_control_once", side_effect=once), \
             patch.object(auth, "login") as lg:
            return server.send_control(OP), lg.call_count

    def rebuilt(self, frame, opcode, extra=b"", identity=None):
        """The frame the app would send for `opcode`, built again from the random bytes `frame`
        carries. Equal to `frame` means it carries exactly that opcode, (VIN, user id, for a 74xx)
        and `extra` (the repo has the AES encrypt only, so a frame is checked by rebuilding it)."""
        return carlinko_crypto.build_control_payload(opcode, VIN, UID, rand=bytes.fromhex(frame[2:18]),
                                                     extra=extra, identity=identity)

    def test_a_0x44_is_answered_with_the_time_and_the_same_command_again(self):
        d, logins = self.run_with([REFUSED, AUTH_OK, DONE])
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[1], self.rebuilt(self.sent[1], "7801", b"\x00" + LEFT.to_bytes(4, "big")))
        self.assertEqual(self.sent[2], self.rebuilt(self.sent[2], OP))   # the command, as the app sends it
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "00")
        self.assertEqual(logins, 0)                                      # no re-login: the phone stays in

    OWNED = {"endTime": END, "ownerId": 7}
    OWNER_ID = VIN.encode() + b"\x007\x00" + UID.encode() + b"\x00"

    def test_the_owner_frame_goes_first_and_its_longer_ack_counts(self):
        ack = {"code": "0000", "data": "x__7801000010E4"}             # as a Tiggo 7 answered it
        d, _ = self.run_with([REFUSED, ack, DONE], vehicle=self.OWNED)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[1], self.rebuilt(self.sent[1], "7801", b"\x00" + LEFT.to_bytes(4, "big"),
                                                     identity=self.OWNER_ID))
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "00")

    def test_a_car_that_refuses_the_owner_frame_gets_the_older_one(self):
        no = {"code": "0000", "data": "x__780102000000"}
        d, _ = self.run_with([REFUSED, no, AUTH_OK, DONE], vehicle=self.OWNED)
        self.assertEqual(self.sent[2], self.rebuilt(self.sent[2], "7801", b"\x00" + LEFT.to_bytes(4, "big")))
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "00")
        self.sent.clear()
        d, _ = self.run_with([REFUSED, no, no], vehicle=self.OWNED)
        self.assertEqual(len(self.sent), 3)                           # both refused: no resend
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")

    def test_the_resend_keeps_the_mode_the_command_first_went_out_in(self):
        d, _ = self.run_with([REFUSED, AUTH_OK, DONE])
        self.assertEqual(d["mode"], "encrypted")

    def test_a_car_that_takes_no_time_keeps_its_0x44(self):
        d, _ = self.run_with([REFUSED, {"code": "0000", "data": "x__780144"}])
        self.assertEqual(len(self.sent), 2)                           # the command is not sent again
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")

    def test_a_gateway_error_on_the_time_keeps_the_0x44(self):
        d, _ = self.run_with([REFUSED, {"code": "-1", "msg": "no reply"}])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")

    def test_a_still_refused_resend_is_reported_as_refused(self):
        d, _ = self.run_with([REFUSED, AUTH_OK, REFUSED])
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")

    def test_no_end_time_means_no_handshake(self):
        for vehicle in ({}, {"endTime": None}, {"endTime": "never"}):
            self.sent.clear()
            d, _ = self.run_with([REFUSED], vehicle=vehicle)
            self.assertEqual(len(self.sent), 1, vehicle)
            self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")

    def test_an_authorisation_that_has_run_out_is_not_handed_over(self):
        self.assertIsNone(self.left("2020-01-01 00:00:00"))

    def test_an_end_time_too_far_for_four_bytes_is_not_handed_over(self):
        self.assertIsNone(self.left("2300-01-01 00:00:00"))

    def test_seconds_left_is_counted_in_utc(self):
        self.assertEqual(self.left(END), LEFT)

    def left(self, end):
        with patch.object(server, "_vehicle_raw", return_value={"endTime": end}):
            return server._auth_seconds_left(now=NOW)

    def test_a_car_without_a_vin_has_no_frame_to_send(self):
        creds = {**self.CREDS, "vehicle": {}}
        with patch.object(server, "_creds", return_value=creds), \
             patch.object(server, "_vehicle_raw", return_value={"endTime": END}):
            self.assertEqual(server._auth_time_frames(now=NOW), [])

    def test_a_done_command_never_asks_for_the_time(self):
        d, _ = self.run_with([DONE])
        self.assertEqual(len(self.sent), 1)

    def test_an_init_command_never_asks_for_the_time(self):
        reply = {"code": "0000", "data": "x__77" + "00" * 23}
        with patch.object(server, "_vehicle_raw", side_effect=AssertionError("asked")):
            self.assertIs(server._resend_after_auth_time("77", "77", reply, "V1", "SN", 20), reply)


class ConfirmedCommand(unittest.TestCase):
    """control_and_confirm() = wake (77) + one send_control(): the retry sits inside the second call,
    so the wake is not repeated and nothing above it can send the command twice."""

    def test_the_wake_is_sent_once_and_the_command_is_resent_once(self):
        with open(os.path.join(_TMP.name, "creds.json"), "w") as f:
            json.dump({"vehicle_id": "1", "device_sn": "SN"}, f)
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("old-token")
        t = time.time() - 2 * 3600
        os.utime(auth.TOKEN_FILE, (t, t))
        op = "740400"                                  # find car: acked, nothing to read back
        replies = {"77": [{"code": "0000", "data": "x__77" + "00" * 23}],
                   op: [{"code": "0000", "data": "x__" + op + "44"},
                        {"code": "0000", "data": "x__" + op + "00"}]}
        sent = []
        def once(vid, dsn, data, timeout):
            sent.append(data)
            return replies[data].pop(0), False
        with patch.object(server, "_control_data", side_effect=lambda o: o), \
             patch.object(server, "_send_control_once", side_effect=once), \
             patch.object(server, "_latest_body_state", return_value=None), \
             patch.object(server.time, "sleep"), \
             patch.object(auth, "login", return_value="new") as lg:
            res = server.control_and_confirm(op)
        self.assertEqual((sent, lg.call_count), (["77", op, op], 1))
        self.assertTrue(res["ok"] and res["confirmed"])
        self.assertIs(res["relogged"], True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
