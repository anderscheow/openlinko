#!/usr/bin/env python3
"""A phone that unlocked the dashboard stays signed in across a restart or a redeploy.

The first class boots the real railway_start.sh with CREDS_JSON on one data directory, twice, with
the logger stubbed out: no car, no network. The second checks the session rules in-process.

Run from the repo root:  python3 tools/session_selftest.py
"""

import base64
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)
import server

PASSWORD = "test-password"


def creds(password=PASSWORD, salt="0011223344556677"):
    """What an owner puts in CREDS_JSON: a password hash, and no session secret."""
    return {"region": "sea", "dash_salt": salt, "dash_pw_hash": server._hash_pw(password, salt)}


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class RedeployTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = os.path.join(tmp.name, "data")
        self.log = os.path.join(tmp.name, "log")
        self.bin = os.path.join(tmp.name, "bin")
        os.mkdir(self.bin)
        # `python` as railway_start.sh calls it: the dashboard is real, the logger never starts
        stub = os.path.join(self.bin, "python")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\n[ "$1" = server.py ] || exec sleep 60\nexec "%s" "$@"\n' % sys.executable)
        os.chmod(stub, 0o755)

    def boot(self, creds_json):
        """One deployment on the shared data directory. Returns its base URL and how to stop it."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CARLINKO_", "VOLTMOSS_"))}
        env.update(CARLINKO_DATA=self.data, CREDS_JSON=json.dumps(creds_json), PORT=str(port),
                   PATH=self.bin + os.pathsep + env["PATH"])
        with open(self.log, "a") as log:
            proc = subprocess.Popen(["bash", "railway_start.sh"], cwd=TOOLS, env=env, stdout=log,
                                    stderr=log, start_new_session=True)

        def stop():
            try:
                os.killpg(proc.pid, signal.SIGKILL)        # the stubbed logger loop goes with it
            except (ProcessLookupError, PermissionError):  # stopped already
                pass
            proc.wait()
        self.addCleanup(stop)
        base = "http://127.0.0.1:%d" % port
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/api/status", timeout=2).close()
                return base, stop
            except OSError:
                time.sleep(0.1)
        with open(self.log) as f:
            self.fail("the server did not start:\n" + f.read())

    def unlock(self, base, password=PASSWORD):
        req = urllib.request.Request(base + "/api/unlock", json.dumps({"password": password}).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(json.load(r), {"ok": True})
            return r.headers["Set-Cookie"].split(";")[0]

    def get(self, base, cookie):
        req = urllib.request.Request(base + "/api/prices", headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_a_session_outlives_a_redeploy(self):
        base, stop = self.boot(creds())
        cookie = self.unlock(base)
        self.assertEqual(self.get(base, cookie), 200)
        stop()
        base, _ = self.boot(creds())
        self.assertEqual(self.get(base, cookie), 200)
        # signing out is the phone dropping its cookie: the restart must not let it in without one
        self.assertEqual(self.get(base, "sid="), 401)

        secret_file = os.path.join(self.data, server.SESSION_FILE)
        self.assertEqual(stat.S_IMODE(os.stat(secret_file).st_mode), 0o600)
        with open(secret_file) as f:
            secret = json.load(f)["secret"]
        self.assertNotIn(cookie[len("sid="):], secret)
        with open(self.log) as f:
            log = f.read()
        for private in (secret, cookie[len("sid="):], PASSWORD, creds()["dash_pw_hash"]):
            self.assertNotIn(private, log)

    def test_a_password_changed_in_creds_json_ends_old_sessions(self):
        base, stop = self.boot(creds())
        cookie = self.unlock(base)
        stop()
        base, _ = self.boot(creds("another-password", "8899aabbccddeeff"))
        self.assertEqual(self.get(base, cookie), 401)
        self.assertEqual(self.get(base, self.unlock(base, "another-password")), 200)

    def test_a_redeploy_with_unusable_settings_stays_locked(self):
        base, stop = self.boot(creds())
        cookie = self.unlock(base)
        stop()
        for settings in ({"region": "sea"}, "not an object"):
            with self.subTest(settings):
                base, stop = self.boot(settings)
                self.assertEqual(self.get(base, "sid="), 401)
                self.assertEqual(self.get(base, cookie), 200)
                self.assertEqual(self.get(base, self.unlock(base)), 200)
                stop()

    def test_a_lost_secret_means_unlock_again(self):
        base, stop = self.boot(creds())
        cookie = self.unlock(base)
        stop()
        os.remove(os.path.join(self.data, server.SESSION_FILE))
        base, _ = self.boot(creds())
        self.assertEqual(self.get(base, cookie), 401)
        self.assertEqual(self.get(base, self.unlock(base)), 200)
        self.assertEqual(self.get(base, cookie), 401)


class SessionRulesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("_DATA", tmp.name), ("DEMO", False)):
            p = patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.path = os.path.join(tmp.name, server.SESSION_FILE)
        server.set_dashboard_password(PASSWORD)

    def test_a_damaged_secret_lets_nobody_in(self):
        good = server.make_session()
        self.assertTrue(server.valid_session(good))
        exp = str(int(time.time()) + 3600)
        for content, secret in (("", ""), ("{", ""), ("[]", ""), ("null", None), ("{}", None),
                                ('{"secret": ""}', ""), ('{"secret": null}', None),
                                ('{"secret": 7}', 7), ('{"secret": "short"}', "short"),
                                ("\x00" * 80, "")):
            with self.subTest(content=content):
                with open(self.path, "w") as f:
                    f.write(content)
                self.assertFalse(server.valid_session(good))
                # nor a cookie signed with whatever the damaged file would give
                forged = exp + "." + server._session_sig(exp, secret, server._gate())
                self.assertFalse(server.valid_session(base64.urlsafe_b64encode(forged.encode()).decode()))
                again = server.make_session()
                self.assertTrue(server.valid_session(again))
                self.assertFalse(server.valid_session(good))

    def test_only_signing_in_writes_a_secret(self):
        for cookie in ("", "x", "MS54"):
            self.assertFalse(server.valid_session(cookie))
        self.assertFalse(os.path.exists(self.path))

    def test_a_new_dashboard_password_ends_old_sessions(self):
        old = server.make_session()
        server.set_dashboard_password("another-password")
        self.assertFalse(server.valid_session(old))
        self.assertTrue(server.valid_session(server.make_session()))

    def test_a_session_still_ends_after_its_lifetime(self):
        cookie = server.make_session()
        now = time.time()
        with patch.object(server.time, "time", return_value=now + server.SESSION_TTL - 60):
            self.assertTrue(server.valid_session(cookie))
        with patch.object(server.time, "time", return_value=now + server.SESSION_TTL + 60):
            self.assertFalse(server.valid_session(cookie))

    def test_first_sign_ins_at_the_same_moment_share_one_secret(self):
        cookies, start = [], threading.Barrier(8)

        def sign_in():
            start.wait()
            cookies.append(server.make_session())
        threads = [threading.Thread(target=sign_in) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([server.valid_session(c) for c in cookies], [True] * 8)


if __name__ == "__main__":
    unittest.main()
