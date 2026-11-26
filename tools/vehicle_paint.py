"""The paint colour CarLinko records for the owner's car.

`/user/vehicle` describes the car twice. `vehicleImgConfig` (a JSON string) is the render of
THIS car: `{Front, Side, Top}` CDN URLs. `vehicleImgConfigs` lists every colour the model is
sold in, each as `{"vehicleColor": "F8F8F8", "vehicleImgConfig": {Front, Side, Top}}`, so the
hex of the owner's colour is the one whose renders are the car's own.

Pure functions, no I/O: server.py, setup.py and the selftest all call these, so the three
agree on what "the car's colour" is. A colour the vendor did not state is None, never a guess.
"""
import json
import re

_HEX = re.compile(r"^#?([0-9A-Fa-f]{6})$")
_VIEWS = ("Front", "Side", "Top")


def hex_colour(value):
    """'#RRGGBB' (upper case) for a six-digit hex string, with or without '#', else None.
    Eight digits are refused too: the vendor never sends alpha, so its position is unknown."""
    match = _HEX.match(value.strip()) if isinstance(value, str) else None
    return "#" + match.group(1).upper() if match else None


def _decoded(value):
    """The vendor sends some of these as JSON strings and some as objects."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _render_urls(config):
    """The render URLs inside a vehicleImgConfig, in either of its two shapes."""
    config = _decoded(config)
    if not isinstance(config, dict):
        return set()
    return {url for url in (config.get(view) for view in _VIEWS) if isinstance(url, str) and url}


def paint(vehicle):
    """'#RRGGBB' for the car in a `/user/vehicle` object, or None when it cannot be told.

    One listed colour is the car's. Several are told apart by the renders: the owner's colour
    is the entry that shares a render URL with `vehicleImgConfig`. Several with no match, or
    none valid, is None rather than the first one: a wrong colour reads as a true one."""
    entries = _decoded(vehicle.get("vehicleImgConfigs"))
    if not isinstance(entries, list):
        return None
    listed = [e for e in entries if isinstance(e, dict) and hex_colour(e.get("vehicleColor"))]
    if len(listed) == 1:
        return hex_colour(listed[0]["vehicleColor"])
    own = _render_urls(vehicle.get("vehicleImgConfig"))
    if own:
        for entry in listed:
            if own & _render_urls(entry.get("vehicleImgConfig")):
                return hex_colour(entry["vehicleColor"])
    return None
