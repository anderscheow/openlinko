"""Is this dashboard behind a password? The answer must not depend on creds.json being readable.

creds.json holds the password as a salted hash. What it says is copied to a second file in the data
directory, so that a creds.json that gets lost or damaged later does not open the dashboard:
  gate.json    {"dash_salt": "...", "dash_pw_hash": "..."}    a dashboard with a password
               {"dash_pw_hash": ""}                           a dashboard without one

Who decides, in this order:
  1. creds.json, when it has the key `dash_pw_hash`.
  2. gate.json. A password stays in force and still unlocks; a dashboard without one stays open.
  3. Neither says anything. No creds.json at all is a first install: open, so that its setup can be
     reached. A readable creds.json is an owner who never set a password: open. A file that is there
     but cannot be read may have held a password: locked, until creds.json is fixed.

So taking the password off is `"dash_pw_hash": ""` in creds.json; only removing the key does not.
Both files are read on every use, so a repaired creds.json counts at once."""
import json
import logging
import os
import threading
from collections import namedtuple

import location_settings

GATE_FILE = "gate.json"
LOG = logging.getLogger("carlinko.gate")

# pw_hash is None on a locked dashboard whose password nobody knows: nothing unlocks it then
Gate = namedtuple("Gate", "locked salt pw_hash")
OPEN = Gate(False, None, None)
UNKNOWN = Gate(True, None, None)

MISSING, DAMAGED = "missing", "damaged"
_NO_PASSWORD = {"dash_pw_hash": ""}
_KEPT_NOTE = ("creds.json is lost, damaged or without its dash_pw_hash: the dashboard stays locked with its "
              "last password")
_LOCKED_NOTE = ("the dashboard is locked: creds.json and gate.json do not say whether it has a password. Fix "
                "creds.json in the data directory; for a dashboard without a password, put "
                '"dash_pw_hash": "" in it')
_lock = threading.Lock()
_said = None


def _load(path):
    """The file's JSON object, or MISSING, or DAMAGED for one that is there but cannot be used."""
    try:
        with open(path) as f:
            d = json.load(f)
    except FileNotFoundError:
        return MISSING
    except Exception:
        return DAMAGED
    return d if isinstance(d, dict) else DAMAGED


def _password(d):
    """What a loaded file says about the password, as gate.json keeps it; None when it says nothing."""
    if not isinstance(d, dict) or "dash_pw_hash" not in d:
        return None
    if not d["dash_pw_hash"]:
        return _NO_PASSWORD
    return {"dash_salt": d.get("dash_salt"), "dash_pw_hash": d["dash_pw_hash"]}


def _decide(creds, saved):
    """(the password as gate.json keeps it, a note for the log). The password is None when it is unknown."""
    if _password(creds):
        return _password(creds), None
    kept = _password(saved)
    if kept:
        return kept, _KEPT_NOTE if kept["dash_pw_hash"] else None
    if DAMAGED in (creds, saved):
        return None, _LOCKED_NOTE
    return _NO_PASSWORD, None


def _say(note):
    """Log a note when it changes: this runs on every request."""
    global _said
    if note and note != _said:
        LOG.warning(note)
    _said = note


def read(data_dir, remember=True):
    """The Gate as it is now. `remember` keeps gate.json in step with creds.json."""
    path = os.path.join(data_dir, GATE_FILE)
    with _lock:
        creds, saved = _load(os.path.join(data_dir, "creds.json")), _load(path)
        password, note = _decide(creds, saved)
        first_install = creds is MISSING and saved is MISSING          # nothing to remember yet
        if remember and password and password != _password(saved) and not first_install:
            try:
                location_settings.write_private(path, password)
            except OSError as e:
                note = "gate.json cannot be written (%s): only creds.json knows the password" % type(e).__name__
        _say(note)
    if not password:
        return UNKNOWN
    return Gate(True, password["dash_salt"], password["dash_pw_hash"]) if password["dash_pw_hash"] else OPEN
