"""CarLinko auth: request signing + self-login (token auto-refresh).
Signing recovered from libapp.so (Blutter): see research/decompiled/secure_*_utils.dart.
  signature = base64(HMAC-SHA256(SIGN_KEY,
              jsonEncode(sortByKeyAsc({...params, timestamp}))))   # Dart jsonEncode = no spaces
Login = POST /user/login with a plaintext password body. The `v-data` header the app sends is
NOT validated by the server (tested: login succeeds with it absent/empty/garbage), so we omit it.

Credentials come from creds.json next to this file (NOT committed):
  {"email": "...", "password": "...", "region": "sea"}
"""
import os, json, time, hmac, hashlib, base64, socket, ssl

# Force IPv4 (same reason as logger: some hosts resolve AAAA and hang).
_orig_gai = socket.getaddrinfo
def _gai_v4(host, port, family=0, *a, **k):
    return _orig_gai(host, port, socket.AF_INET, *a, **k) or _orig_gai(host, port, family, *a, **k)
socket.getaddrinfo = _gai_v4

import requests, urllib3

HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("CARLINKO_DATA") or HERE   # Docker mounts a data dir here; else alongside the code
CREDS = os.path.join(_DATA, "creds.json")
TOKEN_FILE = os.path.join(_DATA, "token.txt")

def cfg():
    """All instance-specific values live in creds.json (gitignored). See creds.example.json."""
    try:
        return json.load(open(CREDS))
    except Exception:
        return {}

_C = cfg()
# App-global request-signing key: the same string in every CarLinko install (recovered from the
# app binary). Override via creds.json "sign_key" only if the vendor ever rotates it.
SIGN_KEY = (_C.get("sign_key") or "mYj3fzMpn77bir66").encode()
VEHICLE_ID = str(_C.get("vehicle_id") or "")
DEVICE_SN = _C.get("device_sn") or ""

def _require(val, name):
    if not val:
        raise RuntimeError(f"{name} missing from creds.json — see creds.example.json / README")
    return val

def _region():
    try:
        return json.load(open(CREDS)).get("region", "sea")
    except Exception:
        return "sea"

def api_base():
    return f"https://cqr-api-{_region()}.hzhjcl.com"

def now_ms():
    return str(int(time.time() * 1000))

def sign(params):
    _require(SIGN_KEY, "sign_key")
    m = {k: ("" if v is None else str(v)) for k, v in params.items()}
    ordered = {k: m[k] for k in sorted(m.keys())}
    msg = json.dumps(ordered, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.b64encode(hmac.new(SIGN_KEY, msg, hashlib.sha256).digest()).decode()

def headers_for(params, token=None):
    ts = now_ms()
    h = {
        "timestamp": ts,
        "signature": sign({**params, "timestamp": ts}),
        "user-agent": "Dart/3.10 (dart:io)",
        "language": "en",
    }
    if token:
        h["token"] = token
    return h

# ---- a request that changes something: a command to the car, a setting ----
def never_left(e):
    """True when exception `e` out of requests proves that the request it is about was not sent: no
    connection, a certificate that does not verify, or a header or time limit Python refuses first.
    Anything else may have come after the send, a connection lost during the TLS handshake included:
    requests reports that one exactly like a lost answer."""
    if isinstance(e, (requests.exceptions.ConnectTimeout, UnicodeEncodeError, OverflowError)):
        return True
    cause = getattr(e.args[0] if e.args else None, "reason", None)     # urllib3's MaxRetryError
    # Through a proxy the cause is one level down. ProxyError alone proves nothing: urllib3 1.26 uses it
    # for a connection lost after the send as well.
    cause = getattr(cause, "original_error", cause)
    return isinstance(cause, urllib3.exceptions.NewConnectionError) or (
        isinstance(cause, urllib3.exceptions.SSLError) and bool(cause.args)
        and isinstance(cause.args[0], ssl.SSLCertVerificationError))

def send(method, url, payload, headers, timeout):
    """One POST or PUT of `payload` that changes something. Returns the JSON that came back: pass the
    one that decides through own_answer().

    When the request may have reached CarLinko and no answer of CarLinko's came back, the exception has
    `unanswered` = True, and so has the JSON of an HTTP 5xx, whatever its `code` says. Decided here and
    not by the callers, because a login and a read before the request fail with the same exceptions and
    say nothing about it."""
    # Built once without sending: a bad URL, header or time limit fails here, before the `try`.
    requests.Session().prepare_request(requests.Request(method, url, data=payload, headers=headers))
    urllib3.Timeout(connect=timeout, read=timeout)
    got = []           # the status of every response, redirects too: the request is out, whatever fails then
    try:
        d = getattr(requests, method.lower())(
            url, data=payload, headers=headers, timeout=timeout,
            hooks={"response": lambda r, **k: got.append(r.status_code)}).json()
    except Exception as e:
        if got or not never_left(e):
            e.unanswered = True
        raise
    if got and got[-1] >= 500 and isinstance(d, dict):
        d["unanswered"] = True
    return d

def second_try(first, again):
    """again(), which sends once more what `first` was the reply to. Its end says nothing about the first
    send: when `first` is `unanswered`, so is the reply (alone or first in a tuple) or the exception."""
    lost = first.get("unanswered")
    try:
        got = again()
    except Exception as e:
        if lost:
            e.unanswered = True
        raise
    d = got[0] if isinstance(got, tuple) else got
    if lost and isinstance(d, dict):
        d["unanswered"] = True
    return got

def own_answer(d):
    """`d`, the JSON send() returned, marked `unanswered` when its form shows that it is not CarLinko's:
    every answer of CarLinko's is an object with a `code`, other JSON is a proxy's or a gateway's."""
    try:
        if d.get("code") in (None, ""):
            d["unanswered"] = True
    except AttributeError as e:                        # not even an object
        e.unanswered = True
        raise
    return d

# ---- login guard ----
# Every automatic re-login (logger on a 9997, the server on a stale token) goes through here. Without
# it a rejected login was retried every ~3 s forever: ~28k POST /user/login a day against the account,
# exactly the kind of pattern that gets an account disabled. State lives in a file next to token.txt
# so the logger and the web server (separate processes) and restarts all share one budget.
LOGIN_STATE = os.path.join(_DATA, "login_state.json")
MAX_PER_HOUR = 6            # hard cap on automatic logins in any rolling hour
BACKOFF_BASE = 60           # first wait after a failed login; doubles per consecutive failure
BACKOFF_MAX = 30 * 60
REJECTS_TO_BLOCK = 3        # explicit server rejections in a row -> stop until a manual login
# Rejections that will never fix themselves by retrying. 10012 = 用户不存在 (no such user).
_FATAL_CODES = {"10012"}
_FATAL_WORDS = ("disabled", "disable", "禁用", "冻结", "locked", "password")

class LoginWait(RuntimeError):
    """Automatic login refused by the guard. `wait` = seconds until it may be tried again,
    or None when blocked until the owner logs in by hand (web login page / setup.py)."""
    def __init__(self, msg, wait=None):
        super().__init__(msg)
        self.wait = wait

def _state():
    try:
        s = json.load(open(LOGIN_STATE))
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}

def _save_state(s):
    tmp = LOGIN_STATE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, LOGIN_STATE)
    except Exception:
        pass

def login_status():
    """None when automatic login is allowed right now, else {"blocked": bool, "wait": s, "reason"}.
    Read by the dashboard to show why the car stopped updating."""
    s = _state()
    if s.get("blocked"):
        return {"blocked": True, "wait": None, "reason": s["blocked"].get("reason", "")}
    now = time.time()
    if s.get("next_ok", 0) > now:
        return {"blocked": False, "wait": int(s["next_ok"] - now), "reason": s.get("last_error", "")}
    recent = [t for t in s.get("attempts", []) if now - t < 3600]
    if len(recent) >= MAX_PER_HOUR:
        return {"blocked": False, "wait": int(3600 - (now - min(recent))) + 1,
                "reason": f"{MAX_PER_HOUR} logins in the last hour"}
    return None

def _hour_cap_wait():
    now = time.time()
    recent = [t for t in _state().get("attempts", []) if now - t < 3600]
    return int(3600 - (now - min(recent))) + 1 if len(recent) >= MAX_PER_HOUR else 0

def _check_guard(retry=False):
    if retry:                       # a person pressed "try now": skip the backoff/block, keep the cap
        w = _hour_cap_wait()
        if w:
            raise LoginWait(f"{MAX_PER_HOUR} logins in the last hour, try again in {w // 60 + 1} min", w)
        return
    st = login_status()
    if st:
        if st["blocked"]:
            raise LoginWait("login blocked until a manual login: " + st["reason"], None)
        raise LoginWait(f"login backoff {st['wait']}s: {st['reason']}", st["wait"])

def _record(ok, reason="", fatal=False, rejected=False):
    s = _state()
    now = time.time()
    s["attempts"] = [t for t in s.get("attempts", []) if now - t < 3600] + [now]
    if ok:
        for k in ("fails", "rejects", "next_ok", "last_error", "blocked"):
            s.pop(k, None)
    else:
        s["fails"] = s.get("fails", 0) + 1
        s["rejects"] = s.get("rejects", 0) + 1 if rejected else 0
        s["last_error"] = reason[:200]
        s["next_ok"] = now + min(BACKOFF_BASE * 2 ** (s["fails"] - 1), BACKOFF_MAX)
        if fatal or s["rejects"] >= REJECTS_TO_BLOCK:
            s["blocked"] = {"reason": reason[:200], "t": int(now)}
    _save_state(s)

def login(manual=False, retry=False):
    """Log in with stored creds, return the new token (and save it to token.txt).

    manual=True is a person logging in on purpose (web login page, setup.py): it skips the guard
    and clears a block. retry=True is a person pressing "try now" on the dashboard banner: it skips
    the backoff and the block but still counts against the hourly cap. Everything else is automatic
    and is rate-limited / backed off."""
    if not manual:
        _check_guard(retry)
    try:
        token = _do_login()
    except _Rejected as e:
        fatal = e.code in _FATAL_CODES or any(w in e.msg.lower() for w in _FATAL_WORDS)
        _record(False, f"code {e.code}: {e.msg}", fatal=fatal, rejected=True)
        raise RuntimeError(f"login failed: {e.raw}")
    except Exception as e:
        _record(False, f"network: {e!r}")
        raise
    _record(True)
    return token

# ---- per-install device profile ----
# Every install used to log in as the same "Google Pixel 7 Pro / Android 13", so CarLinko could
# pick out every dashboard user with one query. Each install now picks one realistic phone once and
# keeps it in device.json (next to token.txt), so it looks like one steady phone per account.
DEVICE_FILE = os.path.join(_DATA, "device.json")
_PHONES = [
    ("samsung", "SM-S918B", ("13", "14")), ("samsung", "SM-S911B", ("13", "14")),
    ("samsung", "SM-A546E", ("13", "14")), ("samsung", "SM-A356E", ("14",)),
    ("samsung", "SM-S928B", ("14",)), ("Xiaomi", "23078PND5G", ("13", "14")),
    ("Xiaomi", "2201116SG", ("12", "13")), ("Redmi", "23090RA98G", ("13", "14")),
    ("OPPO", "CPH2581", ("13", "14")), ("OPPO", "CPH2523", ("13",)),
    ("vivo", "V2250", ("13", "14")), ("vivo", "V2312", ("13", "14")),
    ("Google", "Pixel 8", ("14",)), ("Google", "Pixel 7", ("13", "14")),
    ("OnePlus", "CPH2449", ("13", "14")), ("realme", "RMX3771", ("13", "14")),
    ("HUAWEI", "ANA-NX9", ("12",)), ("motorola", "moto g84 5G", ("13", "14")),
]

def device_profile():
    """This install's phone identity: {"phoneBrand", "phoneModel", "osVersion"}. creds.json
    "device" overrides it; otherwise one is picked at random once and stored in device.json."""
    over = cfg().get("device")
    if isinstance(over, dict) and over.get("phoneModel"):
        return over
    try:
        d = json.load(open(DEVICE_FILE))
        if d.get("phoneModel"):
            return d
    except Exception:
        pass
    import random
    brand, model, oses = random.SystemRandom().choice(_PHONES)
    d = {"phoneBrand": brand, "phoneModel": model, "osVersion": random.SystemRandom().choice(oses)}
    try:
        with open(DEVICE_FILE, "w") as f:
            json.dump(d, f)
    except Exception:
        pass
    return d

class _Rejected(Exception):
    def __init__(self, d):
        self.raw = d
        self.code = str(d.get("code")) if isinstance(d, dict) else "?"
        self.msg = str(d.get("msg") or d.get("message") or "") if isinstance(d, dict) else str(d)

def _do_login():
    c = json.load(open(CREDS))
    dev = device_profile()
    body = {
        "account": c["email"],
        "password": c["password"],
        "method": "PASSWORD",
        "appType": "APP",
        "osType": "ANDROID",
        "appName": "CarLinko",
        "appVersion": "1.12.0",
        "osVersion": str(dev.get("osVersion", "14")),
        "language": "en",
        "timeZone": c.get("time_zone") or os.environ.get("TZ") or "Asia/Jakarta",
        "phoneBrand": dev["phoneBrand"],
        "phoneModel": dev["phoneModel"],
        "md5": "",
        "verifyCode": "",
        "dateTime": now_ms(),
    }
    ts = now_ms()
    h = {
        "timestamp": ts,
        "signature": sign({**body, "timestamp": ts}),
        "user-agent": "Dart/3.10 (dart:io)",
        "content-type": "application/json",
        "language": "en",
    }
    r = requests.post(api_base() + "/user/login", json=body, headers=h, timeout=20)
    d = r.json()
    if str(d.get("code")) != "0000":
        raise _Rejected(d)
    # token location confirmed from a real login response (adjust if needed)
    data = d.get("data") or {}
    token = data.get("token") if isinstance(data, dict) else data
    if not token:
        raise _Rejected({"code": "notoken", "msg": f"login ok but no token in response: {d}"})
    with open(TOKEN_FILE, "w") as f:
        f.write(token)
    return token

if __name__ == "__main__":
    print("logging in...")
    print("new token:", login(manual=True))
