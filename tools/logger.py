"""CarLinko telemetry logger.
Polls the realtime WebSocket (token auth, no signing) and records each frame to SQLite.
Stores the RAW blob every poll so fields decoded later (odometer, charge flag, tyres) can
be back-filled from history.

Usage:
  python logger.py            # single poll (good for Windows Task Scheduler)
  python logger.py --loop 600 # poll every 600s forever (Ctrl-C to stop)
"""
import sys, json, time, sqlite3, argparse, os, socket, logging, traceback, threading, math
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import websocket  # websocket-client
import log_setup
import location_settings

log_setup.configure()
LOG = logging.getLogger("carlinko.telemetry")

def _failure(context, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    where = "%s:%s" % (os.path.basename(frames[-1].filename), frames[-1].lineno) if frames else "unknown"
    LOG.error("%s: %s at %s", context, type(exc).__name__, where)

def _vendor_code(reply):
    code = str(reply.get("code", "?"))
    return code if len(code) <= 12 and code.isalnum() else "?"

# Force IPv4: some hosts resolve an AAAA record and hang on the WS handshake.
_orig_gai = socket.getaddrinfo
def _gai_v4(host, port, family=0, *a, **k):
    res = _orig_gai(host, port, socket.AF_INET, *a, **k)
    return res or _orig_gai(host, port, family, *a, **k)
socket.getaddrinfo = _gai_v4

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("CARLINKO_DATA") or _HERE   # Docker data dir; else alongside the code
def _cfg():
    try:
        return json.load(open(os.path.join(_DATA, "creds.json")))
    except Exception:
        return {}
_C = _cfg()
WS_URL  = f"ws://wss-cqr-{_C.get('region','sea')}.hzhjcl.com:4002/"
# Token comes from token.txt (auto-refreshed by auth.login() on expiry); vehicle id + device SN from creds.json.
_TOKEN_FILE = os.path.join(_DATA, "token.txt")
TOKEN   = open(_TOKEN_FILE).read().strip() if os.path.exists(_TOKEN_FILE) else ""
VEHICLE = str(_C.get("vehicle_id") or "")
SN      = _C.get("device_sn") or ""
DB      = os.path.join(_DATA, "carlinko.db") if os.environ.get("CARLINKO_DATA") else os.path.join(_HERE, "..", "carlinko.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS telemetry (
  ts        INTEGER PRIMARY KEY,   -- unix seconds
  dt        TEXT,                  -- local ISO time
  battery   INTEGER,
  range_km  INTEGER,
  odo_guess INTEGER,               -- candidate odometer (bytes 12-13), validate by driving
  tyre_raw  TEXT,                  -- 8 bytes hex (4 psi + 4 temp), FF=invalid
  online    INTEGER,               -- 1 if a fresh blob arrived
  raw       TEXT                   -- full blob hex (for back-decoding)
);
"""

# Glitch guard: the cloud occasionally emits a single-frame bogus reading, then the true value
# again a couple of seconds later. Two shapes have been seen in the J5's own log:
#   * battery plunging to 0      74% -> 0% -> 74%     (2026-09-07, 09-08)
#   * range_km collapsing to 0   284 -> 0 -> 284 km    (13 times, 4 of them after the battery
#                                                       guard went in, which only looked at SoC)
# Either one stored as the newest frame puts it straight on the dashboard hero, so a suspect frame
# is HELD instead of stored, and committed only if the next frame agrees with it -- a genuine
# change survives, a glitch that snaps back does not.
#
# Range needs the confirmation step and not a blanket "range 0 with charge left is impossible"
# rule: a PHEV at its hold buffer can legitimately report 0 EV range at 15-20% SoC, and this
# logger also runs on a Tiggo 7 PHEV (#3). Holding one frame costs nothing on any car.
# Rises are left alone -- DC fast charging between sparse polls can legitimately jump.
MAX_FRAME_DROP   = 25   # SoC points between frames; more than this is physically impossible
CONFIRM_TOL      = 5    # next frame within this many SoC points of the held one => it was real
RANGE_GLITCH_MIN = 20   # km; only a range above this collapsing to exactly 0 is treated as suspect
RANGE_CONFIRM_KM = 5    # next frame at or under this => the 0 km reading was real

_last_batt  = None    # battery level of the last frame actually stored
_last_range = None    # range_km of the last frame actually stored
_pending    = None    # (ts, dt, d, blob, why) held for one-frame confirmation

def _init_glitch_guard(conn):
    global _last_batt, _last_range
    row = conn.execute("SELECT battery FROM telemetry WHERE battery IS NOT NULL "
                       "ORDER BY ts DESC LIMIT 1").fetchone()
    _last_batt = row[0] if row else None
    row = conn.execute("SELECT range_km FROM telemetry WHERE range_km IS NOT NULL "
                       "ORDER BY ts DESC LIMIT 1").fetchone()
    _last_range = row[0] if row else None

def _insert(conn, ts, dt, d, blob):
    global _last_batt, _last_range
    conn.execute("INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?,?,?,?,?)",
                 (ts, dt, d.get("battery"), d.get("range_km"), d.get("odo_guess"),
                  d.get("tyre_raw"), 1, blob))
    if d.get("battery") is not None:
        _last_batt = d["battery"]
    if d.get("range_km") is not None:
        _last_range = d["range_km"]

def _suspect(d):
    """Why this frame should be held for confirmation, or None if it can be stored now."""
    b, r = d.get("battery"), d.get("range_km")
    if b is not None and _last_batt is not None and _last_batt - b > MAX_FRAME_DROP:
        return "battery %s%% after %s%%" % (b, _last_batt)
    # range to exactly 0 while the pack barely moved: the range_km twin of the SoC glitch
    if (r == 0 and _last_range is not None and _last_range > RANGE_GLITCH_MIN
            and (b is None or _last_batt is None or abs(_last_batt - b) <= CONFIRM_TOL)):
        return "range 0 km after %s km at %s%%" % (_last_range, b)
    return None

def _confirms(held, d):
    """Does the next frame agree with the held one, i.e. was the held reading real?"""
    hb, b = held.get("battery"), d.get("battery")
    if hb is not None and b is not None and abs(b - hb) > CONFIRM_TOL:
        return False
    if held.get("range_km") == 0 and (d.get("range_km") or 0) > RANGE_CONFIRM_KM:
        return False
    return True

def _store_guarded(conn, ts, dt, d, blob):
    """Insert a decoded frame, holding back a single-frame implausible reading."""
    global _pending
    if _pending is not None and (d.get("battery") is not None or d.get("range_km") is not None):
        pts, pdt, pd, pblob, why = _pending
        _pending = None
        if _confirms(pd, d):                             # stayed there -> the change was real
            _insert(conn, pts, pdt, pd, pblob)
        else:                                            # snapped back -> one-frame glitch
            LOG.warning("%s glitch frame dropped (%s)", pdt, why)
    why = _suspect(d)
    if why:
        _pending = (ts, dt, d, blob, why)
        return d
    _insert(conn, ts, dt, d, blob)
    return d

def decode(hexstr):
    b = bytes.fromhex(hexstr)
    d = {"raw": hexstr}
    if len(b) > 30:
        d["battery"]  = b[28]
        d["range_km"] = int.from_bytes(b[29:31], "big")
        d["odo_guess"] = int.from_bytes(b[18:21], "big")  # validated =882 (0x0372)
        d["unlocked"] = b[3] != 0                         # 0=locked (see docs/api-map.md -- verified #5)
        d["speed"]    = int.from_bytes(b[14:16], "big") / 16.0
    if len(b) >= 52:
        d["tyre_raw"] = b[44:52].hex()
    if len(b) > 57:
        d["charging"] = b[57] == 1                        # car's own flag (server.decode charge_state)
    return d

def connect(attempts=3):
    last = None
    for i in range(attempts):
        try:
            return websocket.create_connection(
                WS_URL, timeout=20, suppress_origin=True,
                header=["User-Agent: Dart/3.10 (dart:io)"])
        except Exception as e:
            last = e
            time.sleep(2 + i * 2)
    raise last

def reload_config():
    """Re-read creds.json + token.txt so a fresh login (e.g. via the web login page) is picked
    up without restarting the process."""
    global TOKEN, VEHICLE, SN, WS_URL, _C
    _C = _cfg()
    VEHICLE = str(_C.get("vehicle_id") or "") or VEHICLE
    SN = _C.get("device_sn") or SN
    WS_URL = f"ws://wss-cqr-{_C.get('region','sea')}.hzhjcl.com:4002/"
    if os.path.exists(_TOKEN_FILE):
        TOKEN = open(_TOKEN_FILE).read().strip() or TOKEN

def poll_once(conn, _retried=False):
    global TOKEN
    if not _retried:
        reload_config()
        conn.executescript(SCHEMA)          # idempotent: ensure the table exists for any caller
    ws = connect()
    try:
        ws.send(json.dumps({"action": 1, "data": {"token": TOKEN, "vehicleId": VEHICLE}}))
        login = json.loads(ws.recv())
        if login.get("code") != "0000":
            try: ws.close()
            except Exception: pass
            if not _retried:
                LOG.warning("token invalid (code %s); retrying login", _vendor_code(login))
                try:
                    import auth
                    TOKEN = auth.login()
                    LOG.info("got fresh token, retrying poll")
                    return poll_once(conn, _retried=True)
                except Exception as e:                     # incl. auth.LoginWait (guard backoff)
                    _failure("self-login failed", e)
                    return None
            LOG.error("login failed after refresh (code %s)", _vendor_code(login))
            return None
        ws.send(json.dumps({"action": 6}))
        ws.send(json.dumps({"action": 0, "data": {"sn": SN}}))
        blob = None
        ws.settimeout(8)
        t_end = time.time() + 10
        while time.time() < t_end:
            try:
                j = json.loads(ws.recv())
            except Exception:
                break
            if j.get("action") == 6 and isinstance(j.get("data"), str):
                blob = j["data"]; break
    finally:
        ws.close()

    ts = int(time.time())
    dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    if blob:
        d = decode(blob)
        _store_guarded(conn, ts, dt, d, blob)
        print(f"{dt}  battery={d.get('battery')}%  range={d.get('range_km')}km  "
              f"odo?={d.get('odo_guess')}  spd={d.get('speed')}  unl={d.get('unlocked')}")
        return d
    conn.execute("INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?,?,?,?,?)",
                 (ts, dt, None, None, None, None, 0, None))
    print(f"{dt}  (no blob — car offline/basement)")
    return None

# adaptive cadence (seconds). Near-real-time while the car is doing anything -- on the road,
# charging, or the car unlocked/in use -- and ease off only when it's parked+idle or genuinely
# dark. All three
# tiers are overridable from creds.json so you can tune without editing code.
ACTIVE = int(_C.get("poll_active")  or 5)   # driving / charging / unlocked -> near real-time.
                                            # The cloud has its own push lag, so below ~5 s just
                                            # re-fetches the same frame and hammers CarLinko.
PARK   = int(_C.get("poll_parked")  or 30)  # parked, engine off, not charging: cloud just replays
                                            # the last frame, so 5 s would spam identical bytes. 30 s
                                            # still catches a wake (ignition/plug-in) within 30 s,
                                            # then it jumps to ACTIVE. Set to 5 for always-real-time.
OFFLINE_SLOW = int(_C.get("poll_offline") or 900)  # genuinely dark (basement, no signal) -> back off
HOLD = 600         # keep ACTIVE this long after the last sign of activity (bridges a brief stop)
OFFLINE_AFTER = 3  # consecutive empty polls before the car counts as dark
CHG_LOOKBACK = 900 # window (s) to spot an ongoing charge from a SoC rise. SoC is 1%-coarse, so a
                   # slow AC charge won't tick a whole percent between two polls -- comparing the
                   # latest reading to the *prior* one reads "flat" and drops us out of real-time
                   # mid-charge. Compare to the window's low instead, which still sees the gain.

def adaptive_loop(conn):
    print(f"adaptive logging to {os.path.abspath(DB)}  (active={ACTIVE}s / parked={PARK}s / dark={OFFLINE_SLOW}s)")
    active_until = 0.0
    last_odo = None
    soc_hist = []      # (ts, soc) within CHG_LOOKBACK, to spot a slow charge the prior frame can't
    miss = 0
    while True:
        try:
            st = poll_once(conn)
            conn.commit()
        except Exception as e:
            # A failed commit leaves SQLite's write transaction open. Without
            # rollback, every later poll and dashboard read can wait on the
            # same lock until the service is restarted.
            try:
                conn.rollback()
            except sqlite3.Error as rollback_error:
                _failure("poll rollback failed", rollback_error)
            _failure("poll failed", e); st = None
        now = time.time()
        if st:
            miss = 0
            soc = st.get("battery"); odo = st.get("odo_guess")
            # on the road = odometer advancing, or the car unlocked (b3 -- the "in use" hint; the
            # lock/unlock byte verified in #5, previously mistaken for ignition). Charging is
            # handled separately below (b3 is 0 on some cars while charging).
            driving = bool(st.get("unlocked")) or (last_odo is not None and odo is not None and odo > last_odo)
            if soc is not None:
                soc_hist.append((now, soc))
            if driving:
                active_until = now + HOLD
            if odo is not None: last_odo = odo
        else:
            miss += 1
        # charge detector: the car's own flag when the frame carries one -- real-time from the
        # first charging frame, so the start and the finish both land within ACTIVE, however
        # slowly the charger moves the 1%-coarse SoC. Otherwise SoC now above the window's low =>
        # still gaining => plugged in; when that charge ends the low catches up within
        # CHG_LOOKBACK and releases.
        soc_hist = [(t, s) for (t, s) in soc_hist if now - t <= CHG_LOOKBACK]
        charging = (bool(st and st.get("charging")) or
                    (bool(soc_hist) and soc_hist[-1][1] > min(s for _t, s in soc_hist)))
        awake = charging or time.time() < active_until
        if awake:                                      # on the road or plugged in -> near real-time.
            delay = ACTIVE                             # a momentary empty frame here is a transient WS
        elif miss >= OFFLINE_AFTER:                    # hiccup (car still awake), so we stay fast.
            delay = OFFLINE_SLOW                       # genuinely dark for a while -> back off
        else:
            delay = PARK                               # parked + idle + online
        time.sleep(delay)

# ---- persistent stream (recommended): hold ONE socket, like the CarLinko app does ----
# The probe proved the cloud PUSHES an action:6 frame whenever the car reports a change, as long as
# the socket is kept warm with an action:0 heartbeat. So instead of reconnecting + logging in every
# few seconds (the source of the WebSocketTimeouts and the stale gaps), open once and receive. New
# data lands the instant the car reports -- bounded only by the car's own report cadence, which no
# amount of polling can beat.
HEARTBEAT       = 5   # action:0 keepalive cadence -- matches the app; keeps the push subscription alive
STREAM_BACKSTOP = int(_C.get("stream_backstop") or 20)  # re-request action:6 this often, purely as a
                                                        # safety net for a missed push (pushes do the work)
TOUCH           = 30  # re-store the last frame at least this often so a parked car still reads
                      # "live · <30s ago" even when nothing changes and nothing is pushed
RECONNECT_WAIT  = 3   # first backoff before reopening a dropped socket; doubles per failure in a row
RECONNECT_MAX   = 120 # cap for that backoff
HEALTHY_SESSION = 120 # a socket that lived this long resets the backoff
GUARD_POLL      = 5   # while the login guard holds: re-read its local state file this often

def _store_blob(conn, blob):
    ts = int(time.time()); dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    d = decode(blob)
    _store_guarded(conn, ts, dt, d, blob)
    conn.commit()
    return d

def _stream_session(conn):
    """One connection's lifetime: login, prime a frame, then heartbeat + receive pushes until the
    socket drops or errors (which bubbles up to stream_loop, which reconnects)."""
    global TOKEN
    reload_config()
    ws = connect()
    try:
        ws.send(json.dumps({"action": 1, "data": {"token": TOKEN, "vehicleId": VEHICLE}}))
        login = json.loads(ws.recv())
        if login.get("code") != "0000":                    # token expired -> self-login, as poll_once does
            LOG.warning("token invalid (code %s); retrying login", _vendor_code(login))
            import auth
            TOKEN = auth.login()                           # guarded: may raise auth.LoginWait
            ws.send(json.dumps({"action": 1, "data": {"token": TOKEN, "vehicleId": VEHICLE}}))
            login = json.loads(ws.recv())
            if login.get("code") != "0000":
                raise RuntimeError("WS login refused with a fresh token (code %s)" % _vendor_code(login))
        ws.send(json.dumps({"action": 6}))                 # prime: pull the current frame immediately
        ws.send(json.dumps({"action": 0, "data": {"sn": SN}}))
        ws.settimeout(2)
        last_hb = last_req = last_store = time.time()
        last_blob = None
        while True:
            now = time.time()
            if now - last_hb >= HEARTBEAT:
                ws.send(json.dumps({"action": 0, "data": {"sn": SN}})); last_hb = now
            if now - last_req >= STREAM_BACKSTOP:
                ws.send(json.dumps({"action": 6})); last_req = now
            try:
                msg = ws.recv()
            except websocket.WebSocketTimeoutException:
                if last_blob and time.time() - last_store >= TOUCH:   # keep the freshness stamp live
                    _store_blob(conn, last_blob); last_store = time.time()
                continue
            try:
                j = json.loads(msg)
            except Exception:
                continue
            if j.get("action") == 6 and isinstance(j.get("data"), str):
                blob = j["data"]
                changed = blob != last_blob
                if changed or time.time() - last_store >= TOUCH:
                    d = _store_blob(conn, blob); last_store = time.time()
                    print(f"{time.strftime('%H:%M:%S')}  batt={d.get('battery')}%  "
                          f"range={d.get('range_km')}km  odo?={d.get('odo_guess')}  "
                          f"{'push' if changed else 'touch'}")
                last_blob = blob
    finally:
        try: ws.close()
        except Exception: pass

def stream_loop(conn):
    """Persistent-socket ingest: one WS, action:0 heartbeat, receive pushed frames. Reconnects on any
    drop. Low-latency and low-load -- no per-cycle handshake, so no reconnect-induced timeouts."""
    reload_config()
    conn.executescript(SCHEMA)
    print(f"streaming to {os.path.abspath(DB)}  (push + {HEARTBEAT}s heartbeat, auto-reconnect)")
    import auth
    fails = 0
    while True:
        started = time.time()
        try:
            _stream_session(conn)
        except auth.LoginWait as e:
            # The guard refused an automatic login. Don't touch the network until it allows one again
            # (backoff over, or the owner pressed "try now" / logged in again on the dashboard). Only
            # the local state file is read while waiting, so a blocked account gets zero traffic.
            print(f"{e}; waiting without network")
            while auth.login_status() is not None:
                time.sleep(GUARD_POLL)
            print("login guard clear, reconnecting")
            continue
        except Exception as e:
            _failure("stream failed; reconnecting", e)
        fails = 0 if time.time() - started >= HEALTHY_SESSION else fails + 1
        time.sleep(min(RECONNECT_WAIT * 2 ** max(fails - 1, 0), RECONNECT_MAX))

# ---- car location (opt-in, #23): CarLinko's cached position via POST /maps/deviceLocate ----
# Off by default: a position history is sensitive. The endpoint returns the cloud's last-known fix
# (fast, doesn't wake the car), so reading it faster than the car reports buys nothing. One fix every
# LOC_EVERY s while the car is moving, one as it stops (so "find my car" shows where it was left),
# one at start-up, and optionally one every LOC_PARKED s while parked (0 = off, the default). Runs as a
# thread in this process: it reuses the logger's token.txt, never logs in itself, and goes quiet while
# the login guard holds. Some cars/regions have no position in the cloud and answer 50052
# (查询定位失败, seen on a J5 in Indonesia). Cars that do have a position (a Tiggo 7 in Malaysia) also
# answer 50052 now and then, mid-drive, between good fixes. So 50052 only pauses the thread when this car
# has never produced a fix (no row in positions) and LOC_GIVE_UP reads in a row said 50052; it then asks
# once every LOC_DORMANT s (a day) for LOC_PROBES days, so a car that gains a position soon comes back
# without a restart; if those all say 50052 too the thread closes for good (saved in loc_state, so a restart
# doesn't ask again).
# Once a fix exists, 50052 is "no fix this time" and the normal schedule carries on.
# Each fix is also checked against the last good one (_loc_gate): a jump farther than the car could have
# driven is dropped, unless the same new place comes back LOC_RECOVER times in a row.
# The cloud sometimes sends a coordinate with its decimal point shifted left, all digits still there:
# a longitude / 10 (E 101.77 as 10.177) or / 100 (E 100.36 as 1.0036) and a latitude / 10 (N 6.12 as
# 0.612), all seen on Tiggo 7s in Malaysia; the first two are pins in Africa. After the first fix the jump
# check repairs that.
# The very first fix has nothing to be judged against, so: a shifted longitude is always within +-18 and a
# shifted latitude within +-9; a first fix outside both bands is kept at once, one inside is read again
# LOC_CONFIRM s later, and of two readings where one is the other with a coordinate x 10 or x 100, the
# larger is kept (the cloud only ever shifts the point left). If a shifted value is stored anyway, the next
# reading that is exactly where it lands unshifted corrects it (_loc_repair_stored). See docs/LOCATION.md
# "How a position is checked".
# The switch itself (location_settings.py: location.json, else creds.json's `location`) is read every
# tick, so the dashboard turns it on and off live. The thread always runs and is idle while it is off:
# no table, no request. Switching it off and on again is also how a car that was given up on is asked
# again. The intervals and the retention are creds.json-only, read when the logger starts: restart the
# logger after changing them.
def _loc_int(key, default, lo, hi):
    """A creds.json number, tolerant of typos: a bad value falls back to the default instead of
    raising here at import, which would take telemetry down with it."""
    v = _C.get(key)
    if v is None or v == "":
        return default
    try:
        n = int(float(v))
    except (TypeError, ValueError, OverflowError):
        print(f"location: ignoring {key}={v!r} (not a number), using {default}")
        return default
    m = min(max(n, lo), hi)
    if m != n:
        print(f"location: {key}={n} is {'below the minimum' if n < lo else 'above the maximum'}, using {m}")
    return m

# The car uploads its position to the cloud about every 30 s (measured on a Tiggo 7: reads 25-30 s apart
# often got the same cached fix back), so reading faster only repeats it and loads CarLinko's API.
# A lower location_interval is raised to LOC_MIN_EVERY; parked reads have their own 5-minute floor.
# The default sits a little above the upload rate, so almost every read is a new fix (a Tiggo 7 drive
# at 40 s: 0 repeats in 29 moving reads, against 12-15% at 25-30 s) with a quarter fewer calls than 30.
LOC_MIN_EVERY = 30
LOC_MIN_PARKED = 300
LOC_EVERY  = _loc_int("location_interval", 40, LOC_MIN_EVERY, 86400)
LOC_PARKED = _loc_int("location_parked_interval", 0, 0, 7 * 86400)
if 0 < LOC_PARKED < LOC_MIN_PARKED:
    print(f"location: location_parked_interval={LOC_PARKED} is below the minimum, using {LOC_MIN_PARKED}")
    LOC_PARKED = LOC_MIN_PARKED
LOC_KEEP   = location_settings.keep_days(_C)      # 0 = keep forever; a negative typo is not "forever"
LOC_TICK   = 5
LOC_RETRY  = 60           # a failed start-up/stop fix is retried after this, then twice as long each time...
LOC_PARKED_TRIES = 6      # ...for this many reads in all (~16 min); then nothing until the car moves again
LOC_PROBE_RETRY = 3600    # a daily check that got no answer at all (timeout, network, token) is retried after this
LOC_UNSUPPORTED = ("50052",)
LOC_GIVE_UP = 3           # 50052s in a row, with no fix ever stored, before the thread pauses
LOC_DORMANT = 86400       # while paused for 50052, one read this often (a day) in case the car gains a position
LOC_PROBES = 2            # daily reads while paused; if they all say 50052 too the thread closes for good
LOC_VMAX_KMH = 200        # jump check: no car covers more ground than this between two fixes...
LOC_SLACK_KM = 2.0        # ...plus this much for GPS jitter and the cloud cache's age
LOC_REPAIR_KM = 500       # an unshift is only considered for a jump this big (never for a real drive near lng 0)
LOC_RECOVER = 3           # this many rejected fixes in a row that agree with each other win (the car did move)
LOC_SHIFTS = ((1, 10), (1, 100), (0, 10), (0, 100))   # (coordinate, factor): lng x 10/100, lat x 10/100
LOC_SHORT_LNG = 18.0      # a shifted longitude is the real one / 10 or / 100, so always within +-18...
LOC_SHORT_LAT = 9.0       # ...and a shifted latitude within +-9
LOC_CONFIRM = 45          # s until the read that checks a first fix inside a band (past the ~30 s cloud refresh)
LOC_CONFIRM_TRIES = 3     # empty check reads (50052 / no fix) before the held first fix is kept as it is
LOC_REPAIR_ROWS = 500     # most stored rows one shift correction may touch
LOC_STALE_TOKEN = ("9997", "40001", "40003", "401", "1001", "1002")
LOC_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (   -- only created when location is on
  ts        INTEGER PRIMARY KEY,   -- unix seconds the fix was read
  lat       REAL,
  lng       REAL,
  moving    INTEGER                -- 1 if the car was moving when the fix was read
);
CREATE TABLE IF NOT EXISTS loc_state (    -- what survives a restart for a car with no cloud position
  k TEXT PRIMARY KEY,                     -- 'sn' (the car the rows are from), 'sn_since' (newer than this ts),
                                          -- 'probes' (daily reads done),
                                          -- 'paused_until', 'closed' (device_sn)
  v TEXT
);
"""

def _loc_sn():
    try:
        return str(_cfg().get("device_sn") or SN or "")
    except Exception:
        return ""

def _loc_kv(conn, key):
    row = conn.execute("SELECT v FROM loc_state WHERE k=?", (key,)).fetchone()
    return row[0] if row else None

def _loc_kv_set(conn, **kv):
    for k, v in kv.items():
        if v is None:
            conn.execute("DELETE FROM loc_state WHERE k=?", (k,))
        else:
            conn.execute("INSERT OR REPLACE INTO loc_state(k, v) VALUES (?, ?)", (k, str(v)))
    conn.commit()

def _loc_token():
    try:
        return open(_TOKEN_FILE).read().strip() or TOKEN
    except Exception:
        return TOKEN

def _loc_fix(d):
    """(lat, lng) from the reply's data, or None for anything that isn't a plausible fix."""
    if not isinstance(d, dict):
        return None
    try:
        lat, lng = float(d.get("lat")), float(d.get("lng"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    if abs(lat) < 1e-6 and abs(lng) < 1e-6:          # 0,0 = a "no fix" placeholder
        return None
    return lat, lng

def locate():
    """One cached-position read: (lat, lng), "unsupported" (50052), or None (no fix / transient; the
    caller tries again later). No network at all while the login guard holds, or before setup has
    produced a token and a device serial. A stale token is left for the main loop to refresh."""
    import requests, auth
    if auth.login_status() is not None:
        return None
    sn, tok = _cfg().get("device_sn") or SN, _loc_token()
    if not sn or not tok:
        return None
    try:
        r = requests.post(auth.api_base() + "/maps/deviceLocate",
                          headers=auth.headers_for({}, token=tok),
                          json={"sn": sn, "showAddress": 1}, timeout=20).json()   # int; inverted: 1 = no address (all we need), 0 = address
    except Exception as e:                            # network error, timeout, non-JSON reply
        print("location: request failed:", repr(e)[:120])
        return None
    if not isinstance(r, dict):
        return None
    code = str(r.get("code"))
    if code == "0000":
        return _loc_fix(r.get("data"))
    if code in LOC_UNSUPPORTED:
        return "unsupported"
    if code not in LOC_STALE_TOKEN:
        print(f"location: code {code} {str(r.get('msg'))[:80]}")
    return None

def _loc_moving(conn, now=None):
    """True when the newest frame (< 3 min old) shows speed > 0 or the odometer advanced in the
    last 3 min. Unlocked-but-parked is not motion here (unlike adaptive_loop's "awake")."""
    now = time.time() if now is None else now
    row = conn.execute("SELECT ts, odo_guess, raw FROM telemetry ORDER BY ts DESC LIMIT 1").fetchone()
    if not row or now - row[0] >= 180:
        return False
    ts, odo, raw = row
    try:
        spd = decode(raw).get("speed") if raw else None
    except (ValueError, TypeError):                   # a malformed blob counts as "no speed reading"
        spd = None
    old = conn.execute("SELECT odo_guess FROM telemetry WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                       (ts - 180,)).fetchone()
    moved = bool(old and old[0] is not None and odo is not None and odo > old[0])
    return bool((spd or 0) > 0 or moved)

def _loc_km(a, b):
    """Great-circle (haversine) distance in km between two (lat, lng) points."""
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2)
    return 2 * 6371.0088 * math.asin(min(1.0, math.sqrt(h)))

def _loc_frame(conn, ts):
    """(odometer km, speed km/h) from the newest frame at most 3 min before ts, else (None, None)."""
    row = conn.execute("SELECT ts, odo_guess, raw FROM telemetry WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                       (int(ts),)).fetchone()
    if not row or ts - row[0] >= 180:
        return None, None
    try:
        spd = decode(row[2]).get("speed") if row[2] else None
    except (ValueError, TypeError):
        spd = None
    return row[1], spd

def _loc_allow_km(ref, ts, odo):
    """How far the car can be from ref = (ts, lat, lng, odo) at time ts: 200 km/h for the time between
    them, but never more than the odometer says it drove when both readings exist (a car parked for a
    week may be 3 km off, not 33,000), plus slack. The 50052 gaps just add time, so they can't cause a
    good fix to be dropped."""
    allow = LOC_VMAX_KMH * max(0.0, ts - ref[0]) / 3600
    if odo is not None and ref[3] is not None:
        allow = min(allow, max(0, odo - ref[3]) + 1)  # +1: the odometer counts whole km, it lags up to 1
    return allow + LOC_SLACK_KM

def _loc_unshift(p, axis, m):
    """p with coordinate axis (0 lat, 1 lng) x m, or None when that is off the globe."""
    q = (p[0] * m, p[1]) if axis == 0 else (p[0], p[1] * m)
    return q if abs(q[0]) <= 90 and abs(q[1]) <= 180 else None

def _loc_shift_fix(ref, p, allow):
    """The unshifted reading of p that fits ref, as (axis, m, q), or None. The guards: only for a jump
    over LOC_REPAIR_KM, the unshifted reading must fit the allowance and land 10 times closer than the
    raw one. Of several that fit, the closest wins."""
    d = _loc_km(ref, p)
    if d <= LOC_REPAIR_KM:
        return None
    best = None
    for axis, m in LOC_SHIFTS:
        q = _loc_unshift(p, axis, m)
        if q is None:
            continue
        dq = _loc_km(ref, q)
        if dq <= allow and dq * 10 < d and (best is None or dq < best[0]):
            best = (dq, axis, m, q)
    return best and best[1:]

def _loc_gate(ref, p, ts, odo):
    """Judge fix p against the last good fix ref. Returns ("ok", p), ("repaired", p') or ("drop", None).
    The cloud has been seen sending a coordinate with its decimal point shifted (E 100.36 as 10.036 or
    1.0036, N 6.12 as 0.612; Tiggo 7s in Malaysia), so a fix is also tried with each coordinate x 10 and
    x 100, and that reading is used when it fits. That works in any region. The unshifted reading also wins
    when it is 10 times closer than the raw one, so a long logger outage (no odometer, a huge time
    allowance) can't let the shifted value through. Only jumps over LOC_REPAIR_KM qualify, so a real drive
    near lng 0 (London: -0.12 -> -0.012) is never "repaired"."""
    if ref is None:
        return "ok", p
    allow = _loc_allow_km(ref, ts, odo)
    fix = _loc_shift_fix(ref[1:3], p, allow)
    if fix:
        return "repaired", fix[2]
    if _loc_km(ref[1:3], p) <= allow:
        return "ok", p
    return "drop", None

def _loc_purge(conn):
    """Retention. Also run at start-up with location OFF, so an old history still ages out."""
    if LOC_KEEP > 0 and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='positions'").fetchone():
        conn.execute("DELETE FROM positions WHERE ts < ?", (int(time.time()) - LOC_KEEP * 86400,))
        conn.commit()

def _loc_shifted(small, big, allow):
    """True when big is small with one coordinate x 10 or x 100 (within allow km), i.e. small is the
    shifted reading of the same place. The cloud only ever shifts the point left, so of two such readings
    the larger is real."""
    for axis, m in LOC_SHIFTS:
        q = _loc_unshift(small, axis, m)
        if q is not None and abs(big[axis]) > abs(small[axis]) and _loc_km(q, big) <= allow:
            return True
    return False

def _loc_store(conn, st, ts, p, moving):
    """Keep p as the newest good fix: it becomes the reference the next one is judged against."""
    st.misses, st.has_fix, st.rejected = 0, True, []
    st.ref = (ts, p[0], p[1], _loc_frame(conn, ts)[0])
    conn.execute("INSERT OR REPLACE INTO positions(ts, lat, lng, moving) VALUES (?,?,?,?)",
                 (int(ts), p[0], p[1], 1 if moving else 0))
    conn.commit()
    if not moving:
        st.want_parked, st.parked_tries = False, 0

def _loc_repair_stored(conn, st, p, ts, odo):
    """The safety net. p failed the jump check, but it is where the stored fix would be with a coordinate
    x 10 or x 100: then the stored one was shifted (a first fix whose check read was shifted too). Correct
    it and the rows just before it shifted the same way, so p can be kept. Returns how many rows were
    corrected. Same guards as the forward repair in _loc_gate: only for jumps over LOC_REPAIR_KM, and the
    unshifted reading must fit the allowance and be 10 times closer, so real history near lng 0 is never
    touched."""
    ref = st.ref
    if ref is None:
        return 0
    # the stored fix, unshifted, must land on p: the same test as the gate with the roles swapped
    fix = _loc_shift_fix(p, ref[1:3], _loc_allow_km(ref, ts, odo))
    if not fix:
        return 0
    axis, m = fix[0], fix[1]
    rows = []
    for t, lat, lng in conn.execute("SELECT ts, lat, lng FROM positions WHERE ts <= ? AND ts > ? "
                                    "ORDER BY ts DESC LIMIT ?",
                                    (int(ref[0]), st.since, LOC_REPAIR_ROWS)).fetchall():
        q = _loc_unshift((lat, lng), axis, m)
        if (q is None or _loc_km((lat, lng), p) <= LOC_REPAIR_KM
                or _loc_km(q, p) > LOC_VMAX_KMH * max(0.0, ts - t) / 3600 + LOC_SLACK_KM):
            break                                     # this row was right: the shifted run ends here
        rows.append((q[0], q[1], t))
    conn.executemany("UPDATE positions SET lat = ?, lng = ? WHERE ts = ?", rows)
    conn.commit()
    return len(rows)

def _loc_confirm(conn, st, p, now, moving):
    """The check read for a held first fix. Returns a reading still to be judged by the jump check
    (st.ref is set by then), or None when everything was decided here."""
    h = st.held
    first = (h[1], h[2])
    if not p:                                         # 50052 or no fix: try again, a few times
        st.tries += 1
        if st.tries < LOC_CONFIRM_TRIES:
            return None
        st.held = None
        _loc_store(conn, st, h[0], first, h[4])
        print("location: no second read to check the first position against; keeping it "
              "(a later read corrects it if it was shifted)")
        return None
    st.held = None
    if _loc_shifted(first, p, _loc_allow_km((h[0], h[1], h[2], h[3]), now, _loc_frame(conn, now)[0])):
        print("location: the first position had its decimal point shifted; kept the second read")
        _loc_store(conn, st, now, p, moving)
        return None
    _loc_store(conn, st, h[0], first, h[4])           # the first was right; the check read goes through the jump check
    return p

class _LocState:
    """What the location thread remembers from one tick to the next."""
    def __init__(self, conn):
        self.last_fix, self.last_purge, self.was_moving = 0.0, None, False
        self.want_parked = True       # a parked fix is owed (start-up, or the car just stopped)...
        self.parked_tries = 0         # ...and how many reads it has had (backoff, then given up until the car moves)
        self.misses, self.calls = 0, 0        # 50052s in a row; locate() calls since start (for the 50052 log)
        # positions has no device column: loc_state 'sn' says which car the rows are from, and 'sn_since' the
        # ts after which they are (a car swap). The old car's fixes must not count, neither as proof of
        # support (has_fix) nor as the reference the new car's first fix is judged against.
        sn, since = _loc_sn(), -1
        try:
            owner = _loc_kv(conn, "sn")
            if owner is None or not sn:               # history from before this key: it is this car's
                if sn: _loc_kv_set(conn, sn=sn)
            elif owner != sn:
                last = conn.execute("SELECT max(ts) FROM positions").fetchone()[0]
                _loc_kv_set(conn, sn=sn, sn_since=last, probes=None, paused_until=None)
                print("location: a different car than the stored positions; its own position is read from scratch")
            since = float(_loc_kv(conn, "sn_since") or -1)
        except (sqlite3.Error, ValueError):
            pass
        self.since = since                    # rows at or before this ts are another car's
        row = conn.execute("SELECT ts, lat, lng FROM positions WHERE ts > ? ORDER BY ts DESC LIMIT 1",
                           (since,)).fetchone()
        # A car that has ever produced a fix supports location; its 50052s are gaps, not "unsupported".
        self.has_fix = row is not None
        self.ref = (row[0], row[1], row[2], _loc_frame(conn, row[0])[0]) if row else None   # last good fix + odometer
        self.rejected, self.said = [], set()  # fixes that failed the jump check, in a row; one-off log lines
        self.held, self.tries = None, 0       # a first fix inside a band awaiting its check read: (ts, lat, lng, odo, moving)
        self.dormant_until = None             # paused for 50052 (no position for this car): next daily check
        self.probes, self.closed = 0, False   # daily reads done while paused; closed = given up for good
        try:                                  # a restart must not start the asking over
            if self.has_fix:
                _loc_kv_set(conn, probes=None, paused_until=None, closed=None)
            else:
                self.probes = int(_loc_kv(conn, "probes") or 0)
                pu = _loc_kv(conn, "paused_until")
                self.dormant_until = float(pu) if pu else None
                # closed for this device only: another account/car gets its three tries again
                self.closed = _loc_kv(conn, "closed") not in (None, "") and _loc_kv(conn, "closed") == _loc_sn()
        except (sqlite3.Error, ValueError):
            pass

def _loc_step(conn, st, now):
    """One tick of the location thread (every LOC_TICK s). Returns False if the thread should stop
    (only once a car with no position has been given up on: see LOC_PROBES)."""
    if st.closed:
        return False
    if st.last_purge is None:
        st.last_purge = now
    moving = _loc_moving(conn, now)
    if moving:
        st.want_parked, st.parked_tries = True, 0
    if st.dormant_until is not None:
        due = now >= st.dormant_until                 # paused for 50052: the daily check
    elif st.held is not None:
        due = now - st.last_fix >= LOC_CONFIRM        # the check read for a first fix inside a band
    elif moving:
        due = now - st.last_fix >= LOC_EVERY
    else:
        # The owed parked fix: at once when the car stops, then after 1, 1, 2, 4, 8 min, then given up
        # (below) until the car moves again. Constant 50052s or errors on a parked car cost 6 reads, not 1,440 a day.
        retry = LOC_RETRY << max(0, st.parked_tries - 2)
        due = ((st.want_parked and (st.was_moving or now - st.last_fix >= retry))
               or (LOC_PARKED and now - st.last_fix >= LOC_PARKED))
    if due:
        st.last_fix = now                             # first, so a failure can't turn into a 5 s retry loop
        p = locate()
        st.calls += 1
        if st.dormant_until is not None:
            if p is None:                             # timeout, network, stale token, login guard: no answer,
                st.dormant_until = now + LOC_PROBE_RETRY   # so not a probe; ask again in an hour
                _loc_kv_set(conn, paused_until=st.dormant_until)
                if "probe-retry" not in st.said:
                    print("location: the daily check got no answer; trying again in 1 h")
                    st.said.add("probe-retry")
            elif p == "unsupported":
                st.probes += 1
                if st.probes >= LOC_PROBES:
                    st.closed = True
                    _loc_kv_set(conn, probes=st.probes, paused_until=None, closed=_loc_sn() or "-")
                    print(f"location: CarLinko still has no position for this car after {LOC_PROBES + 1} days of "
                          "asking; location capture is closed and will not ask again, even after a restart "
                          "(see docs/LOCATION.md to turn it back on)")
                    return False
                st.dormant_until = now + LOC_DORMANT
                _loc_kv_set(conn, probes=st.probes, paused_until=st.dormant_until)
                print("location: still no position for this car; checking again in 24 h")
                p = None
            else:
                st.dormant_until, st.misses, st.probes = None, 0, 0
                _loc_kv_set(conn, probes=None, paused_until=None, closed=None)
                print("location: CarLinko has a position for this car now; location capture is back on")
        if p == "unsupported":
            st.misses += 1
            if not st.has_fix and st.misses >= LOC_GIVE_UP:
                print("location: CarLinko has no position for this car (50052); "
                      f"location capture is paused, checking again once a day for {LOC_PROBES} more days")
                st.dormant_until = now + LOC_DORMANT
                _loc_kv_set(conn, paused_until=st.dormant_until, probes=st.probes)
                return True
            if st.has_fix:                            # rare (~1 in 100+ reads); logged in full to spot a pattern
                spd = _loc_frame(conn, now)[1]
                age = f"{int(now - st.ref[0])}s" if st.ref else "?"
                print(f"location: no fix this time (50052): call {st.calls} since start, "
                      f"{'?' if spd is None else spd} km/h, last fix {age} ago; still trying")
            p = None
        if st.held is not None:
            p = _loc_confirm(conn, st, p, now, moving)
        elif p and st.ref is None and (abs(p[1]) <= LOC_SHORT_LNG or abs(p[0]) <= LOC_SHORT_LAT):
            # Nothing stored to judge the very first fix against, and inside a band it could be a shifted
            # reading. Read once more before keeping it (one extra call, once per install).
            st.held, st.tries, st.has_fix = (now, p[0], p[1], _loc_frame(conn, now)[0], moving), 0, True
            print(f"location: checking the first position with a second read in {LOC_CONFIRM}s")
            p = None
        if p:
            odo = _loc_frame(conn, now)[0]
            verdict, q = _loc_gate(st.ref, p, now, odo)
            if verdict == "repaired" and "repaired" not in st.said:
                print("location: CarLinko sent a position with its decimal point shifted; "
                      "using it unshifted (it fits the last fix)")
                st.said.add("repaired")
            if verdict == "drop":
                n = _loc_repair_stored(conn, st, p, now, odo)
                if n:
                    print(f"location: the stored position had its decimal point shifted; corrected {n} "
                          f"row{'' if n == 1 else 's'} and kept the new read")
                else:
                    cand = (now, p[0], p[1], odo)
                    if st.rejected and _loc_gate(st.rejected[-1], p, now, odo)[0] != "ok":
                        st.rejected = []              # the rejects don't agree with each other: start over
                    st.rejected.append(cand)
                    if len(st.rejected) < LOC_RECOVER:
                        d_km, dt_s = _loc_km(st.ref[1:3], p), max(1, int(now - st.ref[0]))
                        print(f"location: dropped a fix {d_km:.0f} km from the last one "
                              f"(allowed {_loc_allow_km(st.ref, now, odo):.1f} km; "
                              f"{dt_s}s after it, {d_km / dt_s * 3600:.0f} km/h implied)")
                        p = None
                    else:
                        print(f"location: {LOC_RECOVER} fixes in a row agree on a new place; "
                              "taking it (the car moved while no fix was read)")
            else:
                p = q
        if p:
            _loc_store(conn, st, now, p, moving)
        if not moving and st.want_parked and st.held is None and st.dormant_until is None:
            st.parked_tries += 1                      # the owed parked fix didn't land this time
            if st.parked_tries >= LOC_PARKED_TRIES:
                st.want_parked, st.parked_tries = False, 0
                print(f"location: no parked position after {LOC_PARKED_TRIES} reads; "
                      "waiting until the car moves again")
    st.was_moving = moving
    if now - st.last_purge >= 86400:
        _loc_purge(conn); st.last_purge = now
    return True

def _loc_say_on():
    print(f"location: on (every {LOC_EVERY}s while moving, "
          f"{str(LOC_PARKED) + 's' if LOC_PARKED else 'only on stop'} while parked, "
          f"keep {LOC_KEEP or 'forever'} days)")
    if not _cfg().get("dash_pw_hash"):
        print("location: WARNING no dashboard_password is set -- anyone who can open this dashboard "
              "can see where the car is. Keep it on LAN/Tailscale or set one.")

def _loc_begin(conn):
    """Location has just been switched on (or the logger started with it on). The tables are made now and
    not before, so a car with location off never gets them; what survived a restart (the daily checks of
    a car with no position) is picked up by _LocState."""
    conn.executescript(LOC_SCHEMA)
    st = _LocState(conn)
    _loc_say_on()
    if st.closed:
        print("location: closed earlier -- CarLinko has no position for this car; not asking again "
              "(switch location off and on again to ask once more)")
    return st

def _loc_end(conn):
    """Location has just been switched off. Forget the daily-check bookkeeping of a car with no position,
    so switching it on again asks CarLinko afresh, as the dashboard says it will."""
    _loc_kv_set(conn, probes=None, paused_until=None, closed=None)
    print("location: off")

def _loc_tick(conn, st, now):
    """One LOC_TICK of the location thread. Returns the state to carry into the next tick: None while
    location is off. A car that was closed for good keeps its (idle) state until the switch goes off."""
    on = location_settings.enabled(_DATA, _cfg())
    if not on:
        if st is not None:
            _loc_end(conn)
        return None
    if st is None:
        st = _loc_begin(conn)
    if not st.closed:
        _loc_step(conn, st, now)
    return st

def _loc_connect():
    """The thread's own database handle (sqlite handles are not shared across threads). Retried while
    the file is locked at boot, rather than letting the thread die. Old fixes age out here even with
    location off."""
    while True:
        c = None
        try:
            c = sqlite3.connect(DB, timeout=15)
            _loc_purge(c)
            return c
        except sqlite3.Error as e:
            print("location: database not ready:", repr(e)[:120])
            if c is not None: c.close()
            time.sleep(30)

def location_loop():
    conn = _loc_connect()
    st, last_purge, last_err, last_err_t = None, time.time(), None, 0.0
    while True:
        now = time.time()
        try:
            st = _loc_tick(conn, st, now)
            if (st is None or st.closed) and now - last_purge >= 86400:   # a running capture purges in _loc_step
                _loc_purge(conn); last_purge = now
        except Exception as e:
            msg = repr(e)[:160]
            if msg != last_err or now - last_err_t >= 600:     # don't print the same error every 5 s
                print("location error:", msg); last_err, last_err_t = msg, now
        time.sleep(LOC_TICK)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="fixed seconds between polls; 0 = single")
    ap.add_argument("--adaptive", action="store_true", help="fast when awake, slow when parked")
    ap.add_argument("--stream", action="store_true", help="persistent WS socket, push-driven (recommended)")
    args = ap.parse_args()
    conn = sqlite3.connect(DB, timeout=15)
    try:                                   # WAL: the dashboard can read while this keeps writing
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    conn.executescript(SCHEMA)
    _init_glitch_guard(conn)
    if args.stream or args.adaptive or args.loop > 0:
        threading.Thread(target=location_loop, name="location", daemon=True).start()
    else:
        try: _loc_purge(conn)                 # a single poll: an old history still ages out
        except sqlite3.Error: pass
    if args.stream:
        stream_loop(conn)
    elif args.adaptive:
        adaptive_loop(conn)
    elif args.loop <= 0:
        poll_once(conn); conn.commit()
    else:
        print(f"logging every {args.loop}s to {os.path.abspath(DB)}  (Ctrl-C to stop)")
        while True:
            try:
                poll_once(conn); conn.commit()
            except Exception as e:
                _failure("poll failed", e)
            time.sleep(args.loop)

if __name__ == "__main__":
    main()
