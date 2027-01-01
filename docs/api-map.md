# CarLinko Cloud API — Map (Jaecoo J5 EV)

Captured 2026-06-21 via reFlutter-patched app + emulator `-http-proxy` + mitmproxy.
Raw capture: `capture/flows.mitm`; dumps: `capture/api_dump.txt`, `capture/ws_dump.txt`.

> Contains the owner's live data (token, VIN, vehicle/device ids). Keep local; do not share unsanitised.

## Hosts

- **REST API:** `https://cqr-api-{region}.hzhjcl.com` — this account = **`sea`** (Indonesia).
  Resolved IPs seen: `47.131.252.2`, `54.255.41.185`.
- **Realtime WebSocket:** `ws://wss-cqr-{region}.hzhjcl.com:4002/` (URL handed out by
  `/netty/getConnect/...`). Plain WS over port 4002 (not 443).
- Static assets: `cqr-prod.oss-cn-beijing.aliyuncs.com` (Aliyun OSS, vehicle images).

## Auth / request signing

Vehicle was identified, user logged in. Every authenticated REST request carries headers:

| Header | Example | Meaning |
|---|---|---|
| `token` | `<TOKEN>` | Session token (from login). Constant for session. |
| `timestamp` | `1782017645767` | Epoch ms. Server validates clock skew (app has `VerifyTimestampUtils` correction). |
| `signature` | `sbw3BSLR2fxbUtK4xBXnGesN69AL4TnaD9SUhu5vkf0=` | base64, 32 bytes → **HMAC-SHA256**. Differs per request (depends on path/body/timestamp). |
| `v-data` | `<VDATA>` | base64 device/app blob the app sends. **NOT validated by the server** — login + signed requests succeed with it absent/empty/garbage (tested 2026-06-27), so we omit it entirely. |

Notes:
- **Responses are plaintext JSON** (not encrypted). The request `v-data` blob is ignored by the server (not validated), so the only thing gating signed requests is the HMAC signature (app-global key).
- Envelope: `{"data": ..., "code": "0000", "msg": "请求成功"/"OK"}`. `code != "0000"` = error.
- Crypto lib = pointycastle (AES + HMAC-SHA256). Signing key (appSecret) still to be recovered → see "Remaining".

## Endpoint catalog (observed)

| Method | Path | Purpose | Notes |
|---|---|---|---|
| GET | `/pub/timestamp` | Server time | No auth. `data` = epoch ms. |
| GET | `/pub/checkAppUpdate?platform=2&type=1&version=1.12.0` | App update check | |
| GET | `/user/info` | User profile | id 88504, email, nickname Jay, areaCode IDN |
| GET | `/user/vehicle` | **Vehicle list + full config** | VIN, model, deviceSn, control config, TPMS formulas, images. Also `brand` (`OMODA\|JAECOO`), `modelId`, `oldModel` (platform code, e.g. `T13J BEV`), `year`, `areaCode`. `vehicleImgConfig` is a **JSON string** holding `{Front, Side, Top}` CDN URLs for this exact car, and `vehicleImgConfigs` repeats them per `vehicleColor` — so the correct render is available for any CarLinko car, no bundled art needed |
| GET | `/user/vehicle/terminal/{vehicleId}` | Terminal feature flags | |
| GET | `/user/device/manage/terminalNoticeConfig/{vehicleId}` | Alert toggles | lowVoltage, illegalOpened, forgetToLock, targetSoc=100... |
| PUT | `/user/jPush/{regId}` | Register push id | |
| GET | `/netty/getConnect/2/{deviceSn}` | Get WS URL | returns `ws://wss-cqr-sea.hzhjcl.com:4002` |
| POST | `/system/record/getResearch` | Survey check | body `{vehicleId,userId,clientType}` |
| POST | `/pub/file/appLog` | **Uploads internal debug logs** (multipart) | Leaks Dart logs w/ VIN, email, decoded beans. Useful + a privacy smell. |
| GET | `/user/notice/unReadCount?vehicleId=` | Notification counts | |
| GET | **`/user/vehicle/state/{vehicleId}`** | **Telemetry over REST** | Returns the exact same 73-byte hex blob as WS `action:6` — one signed GET per poll is enough for reads, no persistent WS needed. Verified live 2026-08-13 (byte-for-byte match with the WS frame, incl. battery/range). Reported by [@jebentancour](https://github.com/jebentancour) in [#5](https://github.com/GodrezJr2/openlinko/issues/5) |
| GET | **`/user/vehicle/isOnline/{vehicleId}`** | Car reachable (bool) | `{"data":true}` / `false`; same signing. Also [#5](https://github.com/GodrezJr2/openlinko/issues/5) |
| POST | **`/user/vehicle/remoteControl`** | **CONTROL the car** | body `{vehicleId, deviceSn, data:"<hexcmd>", timeOut:20}`. See control. |

## Remote control

`POST /user/vehicle/remoteControl`  body:
```json
{"vehicleId":"<VEHICLE_ID>","deviceSn":"<DEVICE_SN>","data":"2301","timeOut":20}
```
- `data` = hex command code (e.g. `2301`). Observed response when car asleep/unreachable:
  `{"code":"50043","msg":"设备网络不佳，请使用蓝牙控车"}` (“device network poor, use Bluetooth control”).
- Command set comes from `/user/vehicle` → `remoteControls.commandList`
  `[{name:1},{name:2},{name:3},{name:4},{name:5},{name:6}]` and `vehicleControlConfig`
  (Lock, Windows Open/Close/Vent, Sunroof, PowerLiftgate, A/C with temp 15.5–30.5°C,
  ChargingManagement, ScheduledCharging, ScheduledTravel, Search/find-car…).
- Control results / live status come back over the **WebSocket**, not the HTTP response.

## Car position — `/maps/deviceLocate`

`POST {api_base}/maps/deviceLocate`, signed like any other call, body
`{"sn": "<DEVICE_SN>", "showAddress": 1}`. Found in the app as `getVehiclePositioningData`. Reply:
`{"code":"0000","data":{"lat":..,"lng":..,"address":..}}`. Used by the opt-in location feature,
see [LOCATION.md](LOCATION.md).

- It is CarLinko's **cached** last fix: it doesn't wake the car. The car uploads a new position
  about **every 30 s** while driving (Tiggo 7 CSH, Malaysia: reads 25–30 s apart got the same fix back
  12–15% of the time; at 40 s, none of 29). That's why `location_interval` has a 30 s floor and
  defaults to 40 s.
- `showAddress` must be the integer `0` or `1` (JSON `true` answers `1000`, a `GET` answers `1003`). The flag reads **inverted**: `1` gives
  `address: null`, `0` gives the reverse-geocoded address (observed by
  [@anderscheow](https://github.com/anderscheow) and confirmed on a second Tiggo 7, 2026-11-19).
  OpenLinko sends `1` and doesn't use the address.
- The telemetry blob (WS `action:6`) carries **no position**. Searched for every common integer and
  float encoding of the coordinates; none matched. This call is the only source.

| Code | Meaning | What the logger does |
|---|---|---|
| `0000` | Fix in `data` | First-position check or jump check, then stores it |
| `50052` `查询定位失败` | No position this time. Either the car has none in the cloud (J5, Indonesia) or a one-off gap mid-drive on a car that has one (Tiggo 7: about 1 in 100–150 reads, the next read fine, on two different accounts, so not a rate limit) | Pauses only if the car never had a fix and 3 reads in a row say it, then asks once a day for 2 more days and closes for good (saved, survives restarts); otherwise logs and carries on |
| `50008` `车辆不在线` | Vehicle not online (asleep, no network) | Logs the code, tries again later |

- **A coordinate can arrive with its decimal point shifted.** On a Tiggo 7 CSH in Malaysia (region
  `sea`) the cloud sent `lng` 10.177 for a car at E 101.77 (the real value ÷ 10), still with `0000`,
  and geocoded it to Cameroon ([#23](https://github.com/GodrezJr2/openlinko/issues/23), @anderscheow).
  A second Tiggo 7 in the same region had none in its first 681 fixes, then three in one night:
  `lng` ÷ 10, `lng` ÷ 100 (like 1.0036 for 100.36) and `lat` ÷ 10 (like 0.612 for 6.12), every digit
  kept. The logger handles it in any region, with no region table: a shifted longitude is within ±18
  and a shifted latitude within ±9, and a first position inside a band is read again before it is
  kept (the larger of a × 10 / × 100 pair wins); after that, the jump check repairs a > 500 km jump
  whose unshifted position fits, and corrects a stored shifted position when a later one is exactly
  where it lands unshifted. See
  [LOCATION.md → How a position is checked](LOCATION.md#how-a-position-is-checked).

## Realtime WebSocket protocol (`:4002`)

```
>> {"action":1,"data":{"token":"<token>","vehicleId":"<VEHICLE_ID>"}}   # login
<< {"action":1,"code":"0000","msg":"登录成功"}                     # ok
>> {"action":6}                                                   # request telemetry
<< {"action":6,"code":"0000","data":"7700....F802","msg":"成功"}  # telemetry hex blob
>> {"action":0,"data":{"sn":"<DEVICE_SN>"}}                  # poll/keepalive
<< {"action":0,"code":"0000","data":0,"msg":"成功"}
```

### Telemetry blob (action 6 `data`, hex)
Example (car parked/asleep):
```
77000000000200000000FF7F056800600000000372000101B80201003100F8B8
000000000000000000000000FFFFFFFFFFFFFFFF00000071000003FF00000000
000000FF00E000F802
```
This is the packed vehicle state (battery, range, lock, windows, **tyres**…). Field byte
offsets are decoded by the Dart parser in `libapp.so` — still to be fully mapped.
The `FFFFFFFFFFFFFFFF` run = invalid markers (`tirePressureInvalid:["FF"]`,
`tireTempInvalid:["FF"]`) because the car is asleep → no live tyre data right now.

## TPMS — ANSWERED ✅ (INDIRECT, no real PSI)

The J5 EV uses **indirect TPMS** (inferred from ABS wheel-speed differences, **no pressure
sensor per wheel**) — so **no real PSI exists** anywhere to read. Proven by driving: the tyre
block (bytes ~44–51) stayed **`FF` through a full road drive** (slow laps *and* road speed),
not just while parked. The official CarLinko app confirms it too — it shows tyres as "-.- bar".

The blob *has* pressure/temp fields and the app's `vehicleControlConfig` even ships conversion
formulas, but the platform **never populates them on this car** — they're permanently `FF`:

```
appPsiFormula : data * 1.373 * 0.145   ->  PSI   (formula exists…)
appKpaFormula : data * 1.373           ->  kPa
appBarFormula : data * 1.373 * 0.01    ->  bar
tireTempFormula: data * 0.65 - 40      ->  °C
invalid: pressure byte == FF, temp byte == FF    (…but the bytes are always FF here)
```

So the dashboard shows tyre **status** (Normal / Check tyres), **not** PSI. The decoder + formula
are kept so that a car which *does* report real values would display them, but on this vehicle
the only honest output is status. Since the Nov 2026 OTA the blob is 79 bytes and **bytes 75–78
are the car's own per-wheel tyre state** (FL, FR, RL, RR). Decoded from CarLinko 1.14.10
(`tirePressure{Lq,Rq,Lh,Rh}Analysis` read list index 73–76 = blob offset +2;
`_applyIndirectTirePressure` maps the value): 0/3/5/6/7 Normal, 1 Insufficient, 2 Incompatible,
4 Under-inflated, anything else "--". Live-verified 2026-11-18: b77 went 0 → 1 at 17:10 as the app
and the head unit flagged the rear-left tyre "Insufficient".

## This server's own contract — `/api/summary` versioning

Everything above describes CarLinko's API. This section describes **ours**: the JSON this repo's
`tools/server.py` serves to its own front ends and to any third-party client.

Every `/api/summary` response carries an integer `api_version`. It is stamped in one place, the
`summary()` wrapper, so none of the four return paths inside `_summary()` can ship a payload
without it.

| Version | Since | Change |
|---|---|---|
| *(absent)* | — | Any build before 2026-09-11. Treat a missing `api_version` as version 0. |
| `1` | 2026-09-11 | First versioned payload. No field changes; the existing shape is what v1 means. |
| `2` | 2026-11-02 | `history[].kwh` and `history[].eff` are **net of regen** (what driving took out of the pack). In v1 they counted SoC drops only, the way the head unit does; that figure is now `kwh_hu` / `eff_hu`, and `regen` is the kWh put back. `energy.week_consumption` is net of regen too, and so is `energy.consumption` when the car reports no figure of its own (the car's own figure, `energy.source: "car"`, is unchanged); `insights` follow. `/api/history` days and month totals changed the same way. |

**Rules for bumping:**

- **Adding** a field is backwards compatible. **Do not bump** — clients must ignore keys they do
  not know.
- **Removing** a field, **renaming** one, or changing its **units, type or meaning** is breaking.
  Bump the number and add a row above saying what changed.

**For clients:** treat an `api_version` higher than the one you were written against as "newer
than me" and degrade gracefully rather than guessing at the new shape.

This exists because there are now clients this repo does not control — see issue #12 — so a
careless field rename becomes somebody else's outage rather than just ours.

### The 12V watch — `volt12`, `volt12_min7d`, `volt12_status`

`volt12` is the car's reading right now. While the car is awake the DC-DC converter holds the 12V
at 13.4–14.3 V, so a high `volt12` says nothing about the battery's charge. `volt12_min7d` is the
lowest level the 12V **held for at least five minutes** over the last seven days, and
`volt12_status` is that number judged against two lines (`VOLT12_LOW`, `VOLT12_CRITICAL` in
`tools/server.py`): `low` under 12.2 V (about half charged), `critical` under 11.9 V (flat enough
that the car may not wake). Both fields are absent until some reading has held that long.

Calibrated on 2026-10-29 against nine weeks of one car's telemetry. The car reports in steps of about
0.21 V (12.15, 12.36, 12.57 …), and a healthy battery parked overnight rests at 12.36–12.57 V. The
original rule took the plain 7-day minimum and called anything under 12.5 V `low`, so one ordinary
night kept the status `low` for a week. The minimum also picked up the under-a-minute sag when the
car wakes (12.15 V at unlock on a battery resting at 12.36). The five-minute hold drops the sag. A
reading flickering between two steps counts as the higher of the two. The field names, types,
units and meaning — the week's 12V low and a verdict on it — are unchanged, so this did not bump
`api_version`.

A client that alerts on `volt12_status` must not quote `volt12` beside it unless `volt12` is itself
under the `low` line: "It reads 13.4 V. The car may not wake up." is what that produced. The push
evaluator sends the event with no value in that case (`push_evaluator.VOLT12_LOW`).

### Public status and capabilities — `/api/status`

`GET /api/status` is public, including when the dashboard password gate is locked. Its existing
`configured`, `gated` and `authed` booleans remain unchanged. It also returns:

```json
{
  "api_version": 2,
  "capabilities": ["settings_read", "target_soc", "charge_schedule", "scheduled_travel", "vehicle_alerts", "climate_settings", "climate_seats", "maintenance_guide", "service_centres", "maintenance_records", "price_book", "car_location"]
}
```

`api_version` is the same integer contract stamped on `/api/summary`. It changes only for
breaking summary payload changes. A new route or operation adds a capability ID without bumping
that number. Git `release-X.Y.Z` tags identify source releases, not another HTTP version.

`authed` follows the `sid` cookie `POST /api/unlock` sets. A cookie is valid for 30 days from that
unlock (using it does not extend it) and outlives a restart or a redeploy. It ends earlier only when the
dashboard password changes or the server's `session.json` is lost; the client then gets a 401 and
unlocks again.

`gated` stays true when the server's settings file cannot be read, and `configured` is then false. A client
should therefore look at `gated` and `authed` first: while they say locked, `POST /api/login` answers 401
and only `POST /api/unlock` helps. That route answers 503 with `ok: false` when the server cannot tell
whether a password is right; it says nothing about the password that was sent.

Answers of the two sign-in routes, all JSON with `ok`. Only a 200 with `ok: false` is about what was typed:

| Status | `POST /api/unlock` | `POST /api/login` |
|---|---|---|
| 200, `ok: true` | unlocked, sets `sid` | car connected, sets `sid` |
| 200, `ok: false` | wrong password | CarLinko refused the login or could not be reached, or the region is not valid; `error` says which |
| 400 | the body is not a JSON object with text fields | the same, or the email or password is missing |
| 401 | never | the dashboard is locked: unlock first |
| 500 | the server failed, for example because it cannot write to its disk | the same |
| 503 | the server cannot read its settings | never |

A client must keep a saved password on everything but the 200 with `ok: false`.

Capability IDs are stable, lowercase strings. A claim means the **server implements** the route
and its documented read/write behavior. It does not mean this owner's car exposes the control,
that their CarLinko account has permission, or that a vendor request will succeed. Clients must
still inspect vehicle control caps and operation results. Demo mode reports only
`maintenance_guide`, `service_centres` and `maintenance_records`, which it
implements (the log in a scratch directory that goes with the process); its
account settings remain unavailable, and so is the price book (its routes answer 404).

| ID | Server behavior |
|---|---|
| `settings_read` | `GET /api/settings` parses current target SoC, charge schedule, scheduled travel, and alert switches from the vendor notice config. |
| `target_soc` | `POST /api/targetsoc` writes charge limit; current value reads back through `/api/settings`. |
| `charge_schedule` | `POST /api/chargeschedule` writes scheduled charging; current schedule reads back through `/api/settings`. |
| `scheduled_travel` | `POST /api/scheduledtravel` writes advance travel; current schedule reads back through `/api/settings`. |
| `vehicle_alerts` | `GET /api/alertconfig` and `POST /api/alertconfig` read/write the two supported alert switches; `/api/settings` also exposes them. |
| `push_alerts` | `GET /api/push/status`, `PUT /api/push/installations/{installation_id}`, and `DELETE /api/push/installations/{installation_id}` manage Voltmoss remote-alert bindings. Advertised only when the dashboard is configured, password-gated, and explicitly configured for a HTTPS relay and HTTPS public access. This is separate from CarLinko's `vehicle_alerts`. |
| `push_charge_started` | The push binding accepts and the dispatcher evaluates the `charge_started` rule. Advertised exactly when `push_alerts` is: the kind arrived after the binding contract shipped, and a dashboard without it answers 400 to a binding that names it, so a phone names it only when this is listed. |
| `push_charge_activity` | The push binding accepts the optional `charge_activity` field and the dispatcher keeps the phone's charging Live Activity current through the relay. Advertised exactly when `push_alerts` is; a dashboard without it answers 400 to a binding that names the field. |
| `push_charge_reminders` | The push binding accepts the optional `charge_reminders` field, the dispatcher reminds the phone to unplug after a charge, and `POST /api/chargereminders` answers the notification's buttons. Advertised exactly when `push_alerts` is; a dashboard without it answers 400 to a binding that names the field. |
| `climate_settings` | `POST /api/actemp` sets a supported A/C temperature and `POST /api/airduration` sets 5, 10 or 15 minutes; current duration reads back through `/api/controls`. |
| `climate_seats` | `POST /api/seat` applies a supported seat heat/vent level after checking the car's capabilities. |
| `maintenance_guide` | `GET /api/maintenance-guide` returns the country and model timetable, completed milestones, and next due service. |
| `service_centres` | `GET /api/service-centres` returns nearby brand service centres and an official locator link for the supplied coordinates. |
| `maintenance_records` | The owner's maintenance log, kept by the dashboard rather than any one client — see *Maintenance log* below. |
| `price_book` | Dated charging and fuel prices and per-session price overrides, which price every session, summary and insight — see *Price book* below. |
| `car_location` | Find my car and per-trip routes from the position the logger stores: `GET /api/location`, `GET /api/route`, `POST /api/location/settings` and `POST /api/location/erase` — see *Car position* below. Advertised whether or not the owner has switched location on; `/api/location`'s `status` says which. Never in demo. |

### Maintenance log — `maintenance_records`

What the owner recorded against the maintenance timetable lives on the dashboard, in
`maintenance.db` beside the telemetry database, so every client sees the same log. Every
route needs a session when the dashboard is gated. A milestone is **done when it has a
record**; there is no separate tick.

| Route | Behavior |
|---|---|
| `GET /api/maintenance/records` | `{country, model, records: [...]}`. `country` (`MY`/`ID`) and `model` (the catalogue model chosen for a car whose own name matched none) are the guide preferences, null when never set. Each record carries its `model` and `km`. |
| `PUT /api/maintenance/records/{km}?model=` | Stores one record (JSON, ≤ 64 KB) and answers it as stored. `at` (ISO date-time) is required; `odo`, `items` (`name`, `qty`, `price` — the unit price), `discount`, `tax`, `total` (the receipt's own bottom line, tax included), `currency` (ISO code), `receipts` (IDs, ≤ 20) and `notes` are optional. Every receipt named must already be uploaded; one the previous version named and this one does not is deleted. |
| `DELETE /api/maintenance/records/{km}?model=` | The milestone is no longer done; its receipts are deleted with it. |
| `PUT /api/maintenance/preferences` | `{country?, model?}`; a null `model` clears the choice. |
| `POST /api/maintenance/receipts` | One image as the raw body (JPEG, PNG, WebP or HEIC by magic bytes, ≤ 10 MB) → `{id, bytes}`. An upload no record claims within a day is collected. |
| `GET /api/maintenance/receipts/{id}` | The image, with its sniffed content type. IDs are unguessable and never written to the request log. |

Bad input is a 400 with `{error}` before anything is written. `GET /api/maintenance-guide`
still takes its `completed` list from the client, which sends the milestones that have
records; the timetable route is unchanged.

For older servers, either field can be absent. Clients should treat an absent or malformed
capability list as **unknown**, not proof that the server is obsolete. A missing `api_version`
means version 0, as on `/api/summary`. Clients should ignore IDs
they do not know and use feature-specific errors if a claimed operation fails. Adding a new
capability ID is additive and does not bump `api_version`; a breaking `/api/summary` shape change
does. A release must record any new IDs in this table.

### Price book — `price_book`

One `tariff` and one `petrol_price` in `creds.json` used to price every session ever logged, so a
price change rewrote history and a pump price that moves weekly was right for one week at most.
The price book dates them. It lives in `prices.db` beside the telemetry database (`tools/pricing.py`),
so every client sees the same prices; `creds.json` still prices whatever it does not cover, and a
dashboard nobody has priced reports exactly what it did before. Every route needs a session when
the dashboard is gated; demo mode answers 404.

| Route | Behavior |
|---|---|
| `GET /api/prices` | `{charge, fuel, fuel_kml, currency, defaults}`. `charge`: `[{scope, start, price, label}]`, `scope` `all`/`ac`/`dc`. `fuel`: `[{start, price, label}]`. `start` is a `YYYY-MM-DD` the price took effect (local midnight); `price` is per billed kWh or per litre in `currency`. `fuel_kml` is the petrol car savings are measured against, null when unset. `defaults` are the `creds.json` `tariff`, `fuel` and `fuel_kml` used where the book is silent. |
| `PUT /api/prices` | Any of `charge`, `fuel` (each **replaces that whole list**; `[]` clears it) and `fuel_kml` (null clears). A part left out is untouched. Answers what `GET` would. |
| `GET /api/charges?month=YYYY-MM` | Every charge session that month, drawn exactly as `/api/history` draws them: `{month, currency, sessions, orphans, totals}`. A session: `id`, `start`/`end` (local `YYYY-MM-DD HH:MM`), `type` (`ac`/`dc`), `kwh` (into the pack), `kwh_billed`, `soc0`, `soc1`, `dur_min`, `avg_kw`, `price` (per billed kWh), `price_source` (`override`/`period`/`default`), `period` (`{scope, start, label}` or null), `override` (or null), `cost`. `orphans`: `[{id, start, override}]` — overrides keyed this month that no session carries. |
| `PUT /api/charges/{id}/price` | Pins one session: `{mode, value?, metered_kwh?, note?}`. `mode` `rate` (`value` per billed kWh), `total` (`value` is the receipt's bottom line) or `free`. `metered_kwh` is the receipt's kWh, which replaces the estimate. Replaces anything the session carried. 404 when no session covers `id`. |
| `DELETE /api/charges/{id}/price` | The session goes back to its period or the tariff. An orphan is cleared by its own `id`. |
| `POST /api/charges/prices` | `{ids, price}` pins up to 500 sessions to one price, `{ids, clear: true}` clears them. Every ID must find its session, or nothing is written (404). |

Bad input is a 400 with `{error}` before anything is written.

**How a session is priced.** A charge session takes its own override; else the newest period of
its own type (`ac`/`dc`) that had started by its day; else the newest `all` period; else the
`creds.json` tariff. The type comes from the connector byte the car reported while the SoC rose
(b56: 1 = AC, 16 = DC), or, where the car reported none, from the session's average power (above
12 kW is DC). Billed kWh is the receipt's when an override gave it, else the kWh into the pack
over the charge efficiency, as before.

**Fuel** has one track, and its earliest price also covers the days before it: `creds.json`'s
`petrol_price` (16250 in any currency unless someone set it, which neither client ever asked an
owner to do) prices fuel only while the book has no fuel price at all. One dated fuel price
therefore reprices the whole history at that price, exactly as the clients' single on-device
price did.

**Session IDs.** Sessions are not stored; the server re-derives them from telemetry on every
request. A session's `id` is the unix second it reported the session starting, and an override is
matched back to the session whose window — from 10 minutes before its start to its last SoC rise
— holds that key, nearest the start. A detector change that shifts a start by a frame keeps its
override; one that no longer lands anywhere is listed in `orphans` instead of pricing nothing.

**What it changes elsewhere.** No `api_version` bump: every existing field keeps its type, units
and meaning, and a dashboard with no price book reports the same costs as before.

| Field | Now |
|---|---|
| `charging.month_cost`, `charging.history[].cost`, `charging.session.cost`, `lifetime.cost`, `/api/history` `chg_cost` and `charges[].cost` | Each session priced as above. |
| `charging.history[]`, `charging.session`, `/api/history` `charges[]` | Also carry `id`, `type`, `price` and `price_source` (additive). |
| `kwh_billed`, `lifetime.kwh_billed`, `health.charged_kwh`, `health.avg_eff` | Use the receipt's kWh where an override gave one. |
| `tariff` | Still what an unpriced DC charge costs today — now from the book's DC (then `all`) period before `creds.json`. |
| `insights.rp_per_km`, `month_cost_est` | Consumption × what charging actually cost per kWh into the pack over the last 90 days (at least 20 kWh of it); without that much, today's DC price over the average efficiency, as before. `insights.price_basis` (additive) says which: `{basis: "paid", per_kwh, sessions, days}` or `{basis: "tariff", per_kwh}`. |
| `insights.save_per_km`, `month_save_est` | Against today's fuel price and the book's `fuel_kml`. |
| `lifetime.saved` | The petrol those km would have cost — each stretch of odometer at the fuel price of its day — **less what charging actually cost**. Before the first logged charge, the running cost per km stands in for that spend. It used to be km × (petrol per km − running cost per km), so an existing install's figure moves even with no price book. |
| `lifetime.petrol_cost`, `fuel_price` (`{per_l, kml, source}`) | New (additive): the petrol-car cost above, and today's fuel price and economy. |
| `lifetime.liters_saved`, `co2_saved` | Over the book's `fuel_kml`. |
| `/api/trip` stop `cost` | Today's DC price. |

### Voltmoss push binding (optional)

The relay itself lives in the [Voltmoss app repository](https://github.com/anderscheow/j5_ev_app/tree/main/push_relay), with its setup, deployment and HTTP contract. The app sends its FCM installation ID and selected dashboard HTTPS URL to that relay during registration. The relay stores the URL as registration metadata and never fetches it.

The app and dispatcher use the fixed publisher relay
`https://push-relay-production-149c.up.railway.app`. No relay URL variable is
needed on a dashboard. Set `VOLTMOSS_PUSH_HTTPS=1` only when the dashboard's
public address is HTTPS.
Set `VOLTMOSS_PUSH_DISPATCHER=1` only after the dispatcher is deployed and
running; the status capability checks the dispatcher's live lease and is absent
when the worker is stopped. The dispatcher watches committed telemetry rows,
persists per-phone alert memory and a retry outbox in `push_alerts.db`, and
sends only event kind/value/ID/timestamp to the relay. It never sends a push
from `GET /api/summary`. A frame older than two minutes is not announced.
The relay rejects events more than fifteen minutes old. Every value is the
evaluator's own except `charge_started`'s: the relay keeps no time zone, so the
car's time-to-done goes out as the estimated finish in minutes past midnight on
the phone's clock (the binding's `time_zone`), which the relay prints as
`HH:MM`; null when the car gave no estimate.

On Railway, `tools/railway_start.sh` starts one dispatcher beside the logger
and web server when the flag is `1`; keep a persistent `/data` volume for
`push_alerts.db`. With Docker Compose, set the two flags on the web and
dispatcher services, then start `docker compose --profile push up -d` so the
single `push-dispatcher` service runs. A plain `tools/run.py` launch also starts
it when enabled. Do not start two dispatchers against the same data volume;
the SQLite lease is a recovery guard, not an instruction to scale it out.
Configure a dashboard password. Without the HTTPS and dispatcher flags,
the running worker, and the password gate, `/api/status` omits
`push_alerts`, `GET /api/push/status` answers `enabled:false`, and writes are
unavailable. The client must also refuse a non-HTTPS dashboard URL. The relay
and dispatcher are separate components; enabling the capability requires both
to be deployed and working. Do not distribute the relay's Firebase send
credential to dashboard installations.

`GET /api/push/status` returns `{"enabled":true,"registered_count":N}` to an
unlocked session. `PUT /api/push/installations/{installation_id}` is an
idempotent registration; `DELETE` removes it and answers `{"ok":true}` even
when already absent. The ID is an opaque relay-issued 16–64 character URL-safe
string. The body is at most 4096 bytes:

```json
{
  "sender_secret": "64 lowercase or uppercase hex characters",
  "rules": {"v": 1, "rules": {"soc_below": {"on": true, "t": 20}}},
  "locale": "en",
  "service": {"last_odo": null, "last_date": null, "interval_km": null, "interval_months": null},
  "plus": true,
  "time_zone": "Asia/Kuala_Lumpur"
}
```

`sender_secret` is the relay-issued, per-installation event credential. The
dashboard stores it on its own data volume but never echoes or logs it. Rule
keys are `charge_started`, `charge_complete`, `charge_stopped`, `soc_below`,
`left_unlocked`, `panel_open`, `tyre_pressure`, `volt12_low`, and
`service_due`; only enabled rules appear, and `charge_started` only when
`/api/status` lists `push_charge_started`. The only threshold presets are 80/90/100 for charge completion
and 10/20/30 for low SoC. Supported locales are `en`, `ms`, `id`, `zh`.
`plus` is client-reported, matching the current widget gate; it is not receipt
verification. Writes require a valid password-gated `sid` session and return
401 when locked, 400 for malformed data, or 404 when the push capability is
disabled. No FCM installation ID, car identifier, or Firebase credential is
sent to this endpoint. The sender secret must travel only over HTTPS.
`service.last_date` is a real calendar date in `YYYY-MM-DD` form, not a
timestamp; the app must serialize its service date without UTC conversion so
the day does not shift at a timezone boundary. `time_zone` is the phone's IANA
zone ID (for example `Asia/Kuala_Lumpur`, never an offset or abbreviation). The
service reminder counts days to the due date on the phone's calendar, so the
dispatcher evaluates it in that zone rather than the dashboard's; a Railway
container runs on UTC and would otherwise move the reminder by a day near
midnight. All six fields are required.

`charge_reminders` is an eighth, optional field, sent only when `/api/status` lists
`push_charge_reminders`, and omitted -- never `null` -- when the phone wants none:
`{"offsets_min": [0, 10, 20], "before_eta_min": null}`. `offsets_min` is a strictly increasing list of
at most three from 0, 5, 10, 20, 30 and 60; `before_eta_min` is 5, 10, 15 or `null`; they are never both
empty. The car reports a charge ending the same way whether or not the cable comes out, so a reminder
cannot know it is still plugged in: it is a schedule measured from the moment a charge ended
*complete* (a charge that stopped short is a breaker or an owner who unplugged, and never a reminder).
The dispatcher queues one `charge_unplug` event per offset in the same outbox as the alerts, due at
`end + offset` minutes, with `value` the offset. It skips offset 0 when the `charge_complete` alert
goes out on that same frame, so the two do not buzz together. Every pending reminder of a phone is
cancelled by a frame with `moving` true or a new charge; **unlocking is not a cancel**, since owners open
the door with the cable still in. `before_eta_min` sends one `charge_ending_soon` per charge (`value`
the minutes left) once the car's estimate has settled. Plus only, as every alert. Registering again
keeps the pending reminders when the schedule is unchanged, because the app registers whenever it
opens -- which is when an owner at a charger looks at it -- and drops them when it changed or was
removed. `POST /api/chargereminders` takes `{"action": "unplugged"}` (drop every pending reminder of
every phone on this dashboard, the cable being the car's) or `{"action": "snooze", "minutes": 10}` (drop
them and queue one more per phone whose charge ended in the last three hours, at most six reminders per
charge) and answers `{"ok": true, "cancelled": N, "queued": M}`; it needs the session cookie like
`/api/forcerefresh`. `tools/charge_reminders.py` holds the rules; the app's `ChargeReminders` shares its
offsets.

`charge_activity` is a seventh, optional field, sent only when `/api/status`
lists `push_charge_activity`: `true`, and nothing else is accepted. While it is
present the dispatcher plans the phone's charging
Live Activity from every fresh frame -- start when a charge begins, an update
when the battery, the finish estimate, the rate or the connector changes (at
most one every two minutes, one a minute on a DC charge, at least one every
ten), and an end with the
outcome (`complete` when the car says so or the battery reached the
charge-target rule's threshold, `stopped` otherwise). It posts the activity's
content to the relay's `POST /v1/installations/{id}/activity`; the shape is the
app's `ChargeActivityContent.toJson` (`phase`, `soc`, `updated_at`,
`target_pct`, `rate_kw`, `mode`, `finish_at`, `estimating`) and nothing that
identifies the car -- no model, plate or VIN reaches the relay; a start adds
only the settled finish as minutes past midnight on the phone's clock
(`alert_minute`) for its banner. `finish_at` appears only once the car's
estimate has settled (`elapsed_min` ≥ 5). The activity is not gated on `plus`:
it is free on the phone. Omitting the field stops it and forgets what was
shown. `tools/charge_activity.py` mirrors the app's planner and
`push_dispatcher_selftest.py` pins it.

The dispatcher judges each fresh frame from the frame itself plus the seven
days before it (the 12V watch's span; no charge still in progress started
earlier), not by recomputing `summary()` over the whole history. It derives
moving, charging, tyre and 12V state through the same helpers `summary()` uses,
so the two cannot disagree about an alert condition. A relay send that is slow
cannot leave two dispatchers running: the lease is checked before every frame
and every send (and renewed once 10 of its 15 seconds are gone, longer than a
send's 8 s timeout), and a worker that finds it taken stops. The dispatcher
keeps one connection to `push_alerts.db`, which is in WAL mode, for its whole
life: reopening it every tick made SQLite create and delete its sidecar files
every 2 s, which a Railway volume reported as growing by ~0.4 GB a day.

A phone revokes its binding at the relay, which it can always reach, when it
signs out, switches server, or turns alerts or notifications off. The next event
for that installation then gets a 401 or 404 from the relay, and the dispatcher
deletes the binding and its queued events rather than retrying. Time-zone
validation uses Python's `zoneinfo`; the image installs the `tzdata` package so
it does not depend on the base image shipping a system time-zone database.

### `/api/stream` — realtime summary (Server-Sent Events, since 2026-11-03)

`GET /api/stream` answers `text/event-stream`. Each `data:` event is a complete `/api/summary`
payload (same shape, same `api_version`), so a client can swap it in exactly as it would a polled
summary. Same auth gate as `/api/summary`.

- One watcher thread in `server.py` checks the newest `telemetry` row every **1 s** and publishes a
  new summary only when the stored frame (`raw`) changed. The logger stores each frame the car
  pushes the moment it lands, so a lock/unlock or A/C change reaches every open tab about a second
  after the car reports it.
- An unchanged summary is re-sent every **30 s** (keeps "updated x ago" honest) and an SSE comment
  `: ping` every **15 s** keeps proxies (tailscale serve / funnel) from closing an idle stream.
- N open tabs cost one DB check per second, not N polls. `retry: 3000` tells the browser to
  reconnect after 3 s.
- v2 uses it and falls back to polling (15 s home, 4 s Doors / Climate) only while the stream is
  down; it closes the stream when the tab is hidden and reopens it on return.

### `/api/control` — the car's own verdict (since 2026-11-03)

`POST /api/control {data, timeOut}` returns `{ok, code, msg, result, reason}`.

CarLinko's `code: "0000"` only means the command **reached the T-Box**. The car's answer is in the
reply's `data`, as `<deviceSn>__74<CMD><STATE><RESULT>`:

| `RESULT` | Meaning |
|---|---|
| `00` | done |
| anything else | the car refused; `ok` is `false` |

So `ok` is now `true` only when the cloud accepted **and** the car answered `00`; before this,
`ok` was `true` on `0000` alone and a refused A/C still toasted "A/C is on". `result` is the raw
byte, `reason` a human text where one is known. For A/C (`CMD 0x10`) the codes come from the app's
`vehicle_control_response_handle.dart`, texts from its `assets/i18n/module_en.json`:

| Code | Reason | Code | Reason |
|---|---|---|---|
| `2A` | vehicle in motion | `96` | key detected inside the car |
| `93` | not in remote mode | `22` | a door is unlocked |
| `23` | vehicle is started | `99` | T-Box authentication failed |
| `94` | high-voltage fault | `9A` | not in P |
| `95` | battery too low | `9B` | hazard lights are on |

Other commands report `Car refused (code 0x..)` until their branches are mapped. Seen live
2026-11-03: `741001` → `…__74100196` (key inside, owner at the car), `740100` → `…__74010000`.

**In this fork** the same reply also carries the names it had before the upstream sync, so one
client can speak to either server: `status` is the same byte as `result` (and is also read off a
`78xx` echo, which upstream reports no verdict for), and `error` is the fork's own sentence for a
refusal beside upstream's `reason`. `ok` is decided as before (`control_result` in
`tools/server.py`). `confirmed: true` is added when the car answered `00`; it is left out
otherwise, because `confirm: true` calls already use `confirmed` for the body-state read-back.
`/api/actemp` and `/api/seat` answer with the same fields. Nothing was removed or renamed, so
`api_version` stays 2.

**`44` on an old session (since 2026-12-08; upstream `3c5e8ce`, #26).** `44` is the app's
`sub_permission_error`, and it has two causes: the T-Box's allow-list of account ids (#18), and a
session days old, which keeps reading telemetry while the T-Box refuses every command until the
account logs in again. The server cannot tell them apart from the reply, so `send_control()` goes by
the age of the token (`token.txt`'s mtime):

- A `44` from a token **over an hour old**: one `auth.login()` through the login guard (at most 6 an
  hour, with backoff; a guard that says wait leaves the first reply as it was), then the **same
  frame** once more. `44` is a full verdict with nothing actuated, so the resend cannot double a
  command, and a reply that is not a `44` (a bare `74RR`, an init command, a gateway error) never
  triggers it. Two commands refused on the same old token share one login.
- A `44` from a token **under an hour old** is the allow-list at once, with no login.
- A resend carries **`relogged: true`**, left out otherwise like `confirmed`. A `44` that survives
  it has `reason` "No operation permission, even after refreshing the session: this CarLinko account
  isn't authorised on the car's T-Box"; one that never relogged keeps the shorter allow-list text.
  `ok`, `status`, `error` and `result` are as for any `44`.

Additive: no `api_version` bump and no capability ID, so a client tells by the field. A command that
relogs takes a CarLinko login longer than one that does not: the reply waits on the first POST (two
when it falls back to the plain frame), the login (20 s at most) and the resend, each POST allowed
`timeOut` + 8 s, so a client's timeout for these routes has to allow for it. A login from the
dashboard signs the official app out when they share an account (see the README's second account).

**`unanswered`: no answer is not a refusal (since 2026-12-30; this fork only).** `POST /api/control`
answers `ok: false` with **`unanswered: true`** when the command may have reached CarLinko and CarLinko's
own answer did not come back, so the car may have done it. A client should say "no reply" and let the
owner look at the car, not say "failed". The field is left out in every other answer: `ok: false`
without it means that CarLinko answered or that the command was not sent. It counts before every other
field: after a `44` that was sent again without an answer it stands beside `status: "44"`.

The other routes that change something follow the same rule, for their command or their setting: `POST
/api/forcerefresh`, `/api/actemp`, `/api/seat`, `/api/targetsoc`, `/api/airduration`, `/api/alertconfig`,
`/api/chargeschedule` and `/api/scheduledtravel`. The first build with the field had it on `/api/control`
only.

| How the command ended | Answer |
|---|---|
| CarLinko answered: done, refused (`status`, `reason`), car unreachable (`50043`), any other `code` | as before |
| Bad opcode, missing ids, login failed, or a request that cannot be built | `ok: false` |
| No connection: refused, timed out while connecting, no route, unknown host, certificate not trusted | `ok: false` |
| No answer in time (see below), or the connection broke | `ok: false`, `unanswered: true` |
| Something else answered: not JSON, or JSON without a `code` | `ok: false`, `unanswered: true` |
| A server error: any HTTP 5xx, whatever `code` its JSON has, `50043` included | `ok: false`, `unanswered: true` |
| A second POST (after a login, a rejected frame or a `44`) ended in one of the last three ways | `ok: false`, `unanswered: true` |

- It is about the owner's command or setting only. The wake-up (`77`), a login, the authorisation-time
  frame (`7801`) and the read of the car's equipment before `/api/actemp` and `/api/seat` can go unanswered
  without it.
- A settings route writes once per call, and once more only after CarLinko called the token stale. The
  first of the two was not taken then, so the mark is about the second, except after a server error.
- A server error proves nothing about the command, so its JSON does not count as CarLinko's answer. The mark
  is all that changes: the rest of the answer, and whether a second POST follows, still come from the JSON,
  as with HTTP 200. After a server error that led to a second POST only a success goes without the mark; a
  refusal of the second says nothing about the first. JSON that reads as a success stays `ok: true`, without
  the mark. A 4xx counts as CarLinko's answer. The first two builds with the field took a 5xx for one too.
- The wait for one answer is `timeOut` + 8 s on `/api/control`, `/api/actemp` and `/api/seat` (28 s without a
  `timeOut`), 23 s on `/api/forcerefresh` and 20 s on the settings routes. A stale token adds a login (20 s at
  most) and the same wait again; the climate routes read the car's equipment first when the last read is over
  an hour old (20 s).
- When the server cannot tell, it says `unanswered`. A connection lost during the TLS handshake, before
  the command was sent, looks the same as a lost answer and is marked too.
- A redirect shows that the POST arrived. An error at the address it points to is marked, also one that
  is left unmarked on a first connection (refused, unknown host, certificate not trusted).
- The server never sends a command again because an answer is missing.
- `50043` is CarLinko's own answer, so it is not marked (unless it comes with an HTTP 5xx). Whether CarLinko can send it after it has passed
  the command on to the car is not known.
- With `confirm: true`, an error while the car's state is read back no longer turns an accepted command
  into `ok: false`. The answer stays `ok: true`, with `confirmed` and `changed` judged by the last state
  that was read, as when the read-back runs out of time.
- After an unanswered setting its value is not known. `/api/settings` reads CarLinko on every call;
  `/api/controls` keeps `airDuration` for an hour and reads it again after an unanswered `/api/airduration`,
  as it does after a successful one; a read that was still under way when the change ended is not used again.
  CarLinko may store an unanswered change late, so the first read after it is kept for one minute only. If the
  second one fails, the first stays until its hour is up, and the server does not log in for it. The short
  minute and a read that is not used again cost at most one more `/user/vehicle` read each per change, and
  only when somebody looks. As after every change, there are no `caps` when the first read fails, and an empty
  answer to it costs a login and a second read.

Additive: no `api_version` bump and no capability ID. A build without the field cannot tell the two
cases apart, and neither can its client. Checked by `tools/control_unanswered_selftest.py`.

### Per-wheel tyre state (since the 2026-12 upstream sync; upstream `25d79a6`, `7c0a851`)
On an indirect-TPMS car whose frames are 79 bytes (the J5 after its Nov 2026 OTA), `/api/summary`
carries the car's own state for each wheel. No capability ID: a client tells by the field.
- `tpms[i].state` is `"Normal"`, `"Insufficient"`, `"Incompatible"` or `"Under-inflated"`, or `null`
  for a byte CarLinko's app shows as `--`; `tpms[i].warn` is a boolean. `psi` and `temp` stay `null`.
  Both are written only when `tyre_states` is.
- `tyre_states` is the four raw bytes `[FL, FR, RL, RR]`. `null` on an older frame, and absent in demo
  (absent is unknown, not normal).
- `tyre_status` is `"Check tyres"` while any wheel warns. On an indirect car it stayed `"Normal"`
  before, so a client that treats any other value as a warning now sees one. `alert_summary()` shares
  the helper (`_tyre_state_fields`), so the push dispatcher judges the same wheels.
- Which byte maps to which wheel is upstream's reading of CarLinko 1.14.10 and one live sample
  (rear-left, 2026-11-18); a second car has not confirmed it.
Additive: no `api_version` bump.
### `login_guard` and `POST /api/relogin` (since 2026-11-10)

`/api/summary` carries `login_guard`: `null` while automatic CarLinko logins are allowed, else
`{"blocked": bool, "wait": seconds or null, "reason": text}` — why the car stopped updating
(`auth.login_status()`). It is stamped on every answer, outside the fork's shared summary cache,
and is `null` in demo. `POST /api/relogin` (JSON body, dashboard session required) makes one
guarded login attempt on the owner's behalf — it skips the backoff and a block but still counts
against the hourly cap — and answers `{ok, error, login_guard}`. Neither has a capability ID:
a client tells by the field being present and by the route answering.

---

### Car position — `car_location`

Everything here needs a session when the dashboard is gated, and is off until the owner switches it on.
No `api_version` bump: the routes and fields are additive.

`GET /api/location` returns `{enabled, status, gated, keep_days, lat, lng, ts, age_s, moving, since}`.
`lat`, `lng`, `ts`, `age_s`, `moving` and `since` are null until there is a fix. `status` is `off`
(switched off, or demo), `unsupported` (CarLinko has no position for this car: `50052` on three reads in a
a row with no fix ever stored; the logger then checks once a day, and this clears by itself if a check finds
one), `waiting` (on, nothing recorded yet) or `ok` (there is a fix: a car that has had one supports it, its
`50052`s are gaps). `gated` is whether a dashboard password is set; `keep_days`
is the retention (0 = forever).

`moving` is how the car was when that fix was read. If the fix read as the car stopped never landed, the
newest fix can be an old moving one: both web UIs and the Voltmoss app treat `moving` with an `age_s` over
300 as stale and show only how long ago it was seen. After the car changes (`device_sn`, the logger's
`loc_state` `sn_since`), the previous car's fixes are not returned here until the new car has one of its own
(`status` is then `waiting`); they still count in `since`, so the old trips keep their routes.

`GET /api/route?from=<ts>&to=<ts>` returns `{points: [[lat, lng, ts], ...]}` for that range padded by
300 s, at most 3 days; a route of more than 2000 points is thinned evenly (first and last kept). A
reversed or oversized range gives `{points: []}` and a non-integer `from`/`to` gives 400.

`POST /api/location/settings` with `{"enabled": true|false, "allow_open": true}` (`allow_open` is optional)
switches it. It answers 200 `{"ok": true, ...}` plus every field `GET /api/location` returns, so a client
can show the new state without another read. Errors: 401 `{"error":"auth"}`; 400 `{"error":"bad_request"}`
when the body is not a small JSON object with a boolean `enabled`, or was not sent as `application/json`;
409 `{"error":"demo"}`; 409 `{"error":"not_gated"}` when switching **on** while no dashboard password is set
and `allow_open` is not exactly `true`, so the client can explain that anyone who can open the dashboard
would see the car, and send it again. Switching off never deletes anything.

`POST /api/location/erase` with `{}` (sent as `application/json`) deletes every stored position and answers
`{"ok": true, "deleted": N}`, whether or not location is on. 401, 400 and 409 `demo` as above; 503
`{"error":"busy"}` if the logger's write lock outlasts 15 s (it never reports 0 for a failure).

Where the switch lives: `location.json` (`{"enabled": true}`) in the data directory, else creds.json's
`location` as the default, else off. It is not in creds.json because `railway_start.sh` rewrites that file
from `CREDS_JSON` on every boot, which would undo a toggle at the next deploy. The logger reads it every
5 s, so a switch takes effect without a restart: off, it records nothing and creates no table. When a car
that has never produced a fix (no row in `positions`) gets `50052` on three reads in a row, the logger
pauses and asks once a day for two more days (`loc_state` in `carlinko.db`: `probes`, `paused_until`; the
dashboard reads it for `status`); if those say `50052` too it closes for good (`closed` = the `device_sn`),
and a restart does not ask again. Switching location off clears that bookkeeping, so switching it on again
asks afresh. A car that has had a fix never pauses for a `50052`. `location_interval`, `location_parked_interval` and
`location_keep_days` stay creds.json-only and are read when the logger starts.

### Place search and chargers — `/api/geocode`, `/api/spklu` (worldwide since 2026-11-19)

Both were Indonesia-only: Google Places ran with `regionCode: "ID"`, Nominatim with `countrycodes=id`, and
Photon's answers were filtered to `ID`, so a Malaysian owner typing "Pavilion Bukit Jalil" got nothing and
"Kuala Lumpur" got a village in Gorontalo. Nothing here changes `api_version` or adds a capability ID: the
route and its answer have the shape they always had, and a client that sends no point gets an unranked search.

- `GET /api/geocode?q=&lat=&lon=` returns up to six `{name, lat, lon}` — places, businesses, streets and
  addresses anywhere, labelled `name, street, district, city, state, country` without repeats (the country is
  there to tell two "Starbucks" apart). Photon answers first (it is the one built for typeahead); the public
  Nominatim instance, whose policy forbids typeahead, is asked only to top up a short list; Google Places
  answers instead when a key is configured. `lat`/`lon` are optional and say where to rank around — a
  preference, never a fence (Photon `lat`/`lon`, Nominatim `viewbox` with `bounded` off, Google
  `locationBias`, 50 km). A missing, half-sent or out-of-range point is no point. Voltmoss sends one decimal of
  a degree (about 11 km): a search needs the town, not the street.
- `GEOCODE_COUNTRIES="id,my"` (ISO codes) keeps results to those countries again, for a dashboard that wants
  the old behaviour; `GEOCODE_REGION="MY"` sets Google's `regionCode`. Neither is set by default.
- `GET /api/spklu?lat=&lon=&r=` lists charging stations as before, now including the ones mapped as areas
  (Overpass `nwr` with `out center`: 4 of the 55 within 12 km of Kuala Lumpur), named `name`, else `operator`,
  `brand` or `network`, else `SPKLU`.
  The public Overpass instances are slow (30 s is common) and answer 502 for minutes at a time, so they are asked
  in turn (the next once the one before has failed or had 6 s) and the first real answer wins; a `remark` of
  `runtime error` is a failure, not an answer. **An outage is `{"error": …}`, never `[]`**, and an empty list
  is not cached (a failure used to be remembered for five minutes as "no stations here").
- The trip planner's own lookups (`_spklu_list` without `strict`, `_nearest_spklu`) keep their old contract:
  a lookup that failed is no candidates, and the plan is made without them.

## Standalone access — VALIDATED ✅

`research/ws_client.py`: a host-side Python client connects to the WS with **only the token**
(WS login takes `{action:1,data:{token,vehicleId}}` — **no signature**), requests
`{action:6}`, and decodes the blob. Confirmed against the app dashboard:

| Field | Blob offset | Value |
|---|---|---|
| `doors` | byte 2 | bitmask: `1`=driver, `2`=passenger, `4`=rear-driver, `8`=rear-passenger (live per-door test, E5, #5) |
| `unlocked` | byte 3 | **LOCK state: `0`=locked, `!=0`=unlocked.** VERIFIED ✅ — live lock/unlock test on the Omoda E5 (#5) *and* J5 data: 217 parked 0→1 flips, and the byte lingers at 1 for a median 105 s after driving stops (the walk-away-and-lock delay). Previously mistaken for ignition |
| `trunk_open` | byte 4 | 0 = closed (E5-verified, #5) |
| `windows` / `window_state` | byte 8 | 2 bits per window, MSB → LSB: driver, passenger, rear-driver, rear-passenger. `00` = closed, `01` = open, `10` = partially open (`11` never seen). `0x00` = all closed, `0x55` = all open, `0xAA` = all half-open. Live-verified window by window on the E5 ([#15](https://github.com/GodrezJr2/openlinko/issues/15)); `window_state` is the decoded list |
| `sunroof_open` / `sunroof` | byte 9 | enum: `0x00` = closed, `0x08` = open (slid back), `0x0B` = tilted/vent (E5 live, #15). Other values are passed through raw |
| `volt12` | bytes 12–13 (BE u16 ×0.01) | 13.84 V |
| `speed_kmh` | bytes 14–15 (BE u16 ÷16) | raw 320 = 20 km/h |
| `odometer` | bytes 18–20 (BE u24) | 882 |
| `fuel_pct` **(PHEV)** | byte 21 | 58 % — `0` on every BEV frame |
| `ac_on` | byte 23 | `0`=off, `!=0`=on (climate). **Live-verified on the E5**: a manual A/C toggle moved exactly this byte; fan/temp/seat/defrost changes leave it alone |
| `ac_temp_c` | byte 24 | A/C **set-point**, passed through as the raw byte: **°C = (byte & 0x7F) ÷ 2** — the same byte the `7411` set-point opcode writes, whose top bit some firmware also sets (`44` and `172` are both 22 °C). Clients decode it, and treat anything outside 15–32 °C as no reading. **Live-verified on a Tiggo 7 CSH**: the 22.5 °C and 23 °C commands of 2026-10-22 read back as `45` and `46` within the minute, the car's lowest setting reads `31` (15.5 °C, its reported minimum), and the same car sent `172` for 22 °C until 2026-09-10. It is not cabin air, which is why the J5's `159–169` and near-static `47–51` looked implausible: they decode to 15.5–25.5 °C set-points, and a set-point does not move with A/C on/off or the time of day. Across the J5's own history, 170–181 (Jun–Aug 2026, flag `0x80` set) and 38–53 (since the early-Sep OTA) both decode to 19–26.5 °C, odd values being the 0.5 steps. v2 shows it as "Car is set to …". The E5 owner (#5) read it as plain °C; nothing confirmed that, and a plain `23` (the Tiggo 8 frame) decodes to 11.5 °C, which a client refuses. **No cabin-air-temperature byte is known**: a scan of all 73 bytes on the J5 (3,000 frames, A/C on vs off) found none |
| `battery_pct` | byte 28 | 49 |
| `range_km` (EV) | bytes 29–30 (BE u16) | 248 |
| `seat_heat` | bytes 32–33 | L, R (0 = off) |
| `seat_vent` | bytes 37–38 | L, R (0 = off) |
| `seat_heat_rear` | bytes 34, 36 | L, R, 0–3 — from #15, **untested live** (0 on every J5 frame) |
| `seat_vent_rear` | bytes 39, 41 | L, R, 0–3 — from #15, **untested live** |
| `windshield_heat` / `wheel_heat` / `air_purifier` | bytes 64 / 65 / 66 | 0 = off, 1 = on — from #15, **untested live** (0 on every J5 frame) |
| `defrost_front` | byte 42 | 0 = off |
| tyre block (4 pressure + 4 temp) | bytes 44–51 | `FF` on indirect TPMS (J5); real values on direct TPMS. temp = `raw × 0.65 − 40` |
| `tyre_state` | bytes 75–78 (79-byte frames only) | indirect-TPMS state per wheel FL, FR, RL, RR: 0/3/5/6/7 Normal, 1 Insufficient, 2 Incompatible, 4 Under-inflated (CarLinko 1.14.10). Live-verified: b77 = 1 while the app showed rear-left "Insufficient" (J5, 2026-11-18) |
| `fuel_l_100` **(PHEV)** | byte 53 (×0.1) | 0.8 L/100 km — `0` on every BEV frame |
| `consumption` | bytes 54–55 | signed 12-bit: `mode = b54 >> 4`, `mag = (b54 & 0x0F) << 8 \| b55`, value = `mag × 0.1 − (100 if mode == 1)`. On a BEV b54 = 0, so it is `b55 × 0.1` (12.4 kWh/100 km, matches the J5 dash). Decoded in #15; it reproduces both Tiggo 8 PHEV dash readings exactly |
| `charge_mode` | byte 56 | connector: `0`=none, `1`=AC, `16`=DC fast. [#5](https://github.com/GodrezJr2/openlinko/issues/5) |
| `charge_state` | byte 57 | `0`=idle, `1`=charging, `2`=complete, `3`=canceled, `4`=hot, `5`=stop-charging |
| `charge_remain_min` | bytes 58–59 (BE u16) | minutes to done; exactly `0x3FE`/`0x3FF`/`0x7FE`/`0x7FF` = invalid (CarLinko's own `chargingTimeInvalidValue`). Not `>= 0x3FE`: a slow AC charge can need 1022+ min (#15) |
| `charge_power_kw` | bytes 62–63 (BE u16 ×0.1) | instant power; 62 is the overflow byte past 25.5 kW. `0` when idle. ⚠️ **Bidirectional**: the same pair carries **regen power while braking** — gate on b57 (`!= idle`) before calling it charge power (E5-verified, #5). J5 too: 5–30 kW on every SoC tick-up down the Puncak descent (1 Nov 2026) with b56 = b57 = 0. The daily regen figure (`day_regen`) therefore tells charging apart by b56/b57, never by this pair |
| `wltc_range_km` | bytes 68–69 (BE u16) | **rated (WLTC) range** — *not* a mirror of EV range. See below |
| headline range | bytes 70–71 (BE u16) | EV range on a BEV (mirrors `range_km`); **fuel range** on a PHEV (652 km) |
| `hv_state` | byte 5 | HV/motor state per [#5](https://github.com/GodrezJr2/openlinko/issues/5) (`>=2` = on). E5 live data: **0=off, 1=low-voltage (15–90 s power on/off transition), 2=high-voltage/ready** — `2` in 100 % of driving samples. On the J5 the byte takes 0–3 with `2` dominant even parked, so treat as model-specific. The E5 owner reads it simply as `!=0` = car active |

### The platform hands you the per-model constants

`/user/vehicle` → `vehicleControlConfig` publishes what this app used to hard-code, so a new car
can configure itself:

| Key | J5 value | Use |
|---|---|---|
| `appKpaFormula` / `webTirePressureFormula` | `data * 1.373` | the tyre raw→kPa scale, per model — this is where `tpms_scale` comes from |
| `appPsiFormula` / `appBarFormula` / `webConversionFormula1/2` | `… * 0.145` / `… * 0.01` | the same scale expressed in other units |
| `tirePressureInvalid` | `["FF"]` | the "sensor asleep" sentinel |
| `powerConsumption` / `fuelConsumption` | `true` / `false` | powertrain: both true = PHEV, power only = BEV |
| `Engine` | `false` | BEV confirmation |
| `chargingTimeInvalidValue` | `["3FE","3FF","7FE","7FF"]` | sentinels for charge-time fields |
| `A/C`, `WindowsOpen`, `Sunroof`, `Lock`, `Search`, … | | remote-control capability flags |

`setup.py` reads the tyre scale and powertrain from here automatically.

PHEV offsets come from three Chery Tiggo 8 PHEV frames contributed by
[@wbrocker](https://github.com/wbrocker) in
[#2](https://github.com/GodrezJr2/openlinko/issues/2), cross-checked against 13,018+ logged
J5 (BEV) frames where bytes 21, 53 and 54 are `0` in every single one.

### Charging block + rated range — VERIFIED ✅ (bytes 5, 23, 56–59, 62–63, 68–69)

Contributed by [@jebentancour](https://github.com/jebentancour) (Omoda E5 BEV, Uruguay) in
[#5](https://github.com/GodrezJr2/openlinko/issues/5) and verified here against three other
cars' data before shipping:

- **J5 EV (ID)** — 72,507 logged frames, including 1,392 DC-charging frames.
- **Tiggo 8 PHEV (ZA)** — three captured frames from #2, one of which turns out to be **AC
  charging**: `b56=1`, `b57=1`, `b58–59=178` min, `b62–63=39` → 3.9 kW — a typical home charge,
  and the AC enum confirmed on a second car without anyone noticing at the time.
- **Tiggo 7 PHEV (MY)** — one idle frame from #3 (`b56=0`, `b57=0`, `b58–59=0x3FF` sentinel).

What held up:

| Byte | Claim | Verified how |
|---|---|---|
| 56 | `16` = DC fast | every J5 DC session reads 16; `0` on all idle frames; `1` (AC) on the Tiggo 8's home charge |
| 57 | `0` idle / `1` charging / `2` complete / `5` stop | exactly the 1,392 charging frames read 1, `2` appears right after each session, `5` seen in a 14-frame burst after a session start (stop/replug); `3`/`4` never seen |
| 58–59 | minutes to done | counts 37 → 10 → 1 min through a real session; idle reads `0x3FF` = CarLinko's own `chargingTimeInvalidValue` sentinel |
| 62–63 | instant power ×0.1 kW | 29.5–63.7 kW on DC, 3.9 kW on the Tiggo 8's AC charge, taper to 6.0 kW at 99 %, `0` when idle; consistent with the SoC-derived rate (51.8 kW avg vs 63.7 kW instant) |
| 68–69 | **WLTC rated range, historically not an EV-range mirror** | on the J5 it differed from EV range in **137,553 of 183,885 logged frames** — e.g. EV 334 vs WLTC 302 at 66 %, and 302/0.66 = 457.6 ≈ the car's 461 km NEDC rating. The Omoda owner cross-checked live against the app (304 vs 329, digit-for-digit). The Tiggo 8's 90/81/38 coincidences were exactly that — a PHEV's EV estimate *is* the rated one. **Update 2026-09-20:** on this J5 the two fields have read identical on every frame since 2026-09-04 (0 diffs across 4,000+ recent frames, 100%→28% SoC), live-verified against the dash (455 km at 99 %) — likely an OTA made b68–69 track b29–30. The dashboard still surfaces both separately and uses `range_km` (b29–30) for the hero display, which has tracked the dash correctly throughout |
| 5 | HV state `>=2` = on | only provable on the Omoda E5 (live-verified by its owner). On the J5 the byte takes 0–3 without tracking ignition — kept raw, treated as model-specific |
| 23 | A/C `!=0` = on | `{0,1}` on the J5; 1 in 98.8 % of driving frames, toggles while parked. Consistent, not contradicted |

The dashboard now surfaces `charging.mode` (`ac`/`dc`), `charging.state`, `charging.remaining_min`
(the car's own time-to-done — the field the Tiggo 7 owner asked about in #3) and prefers the car's
own `charge_power_kw` for `charging.rate_kw` over the SoC-derived estimate. `wltc_range_km` is
exposed at the API level.

**The car's flag ends a charge it flagged (2026-10-28).** `charging.active` used to be "the car
says charging *or* the SoC-rise detector has a session open", and the detector holds a session
open for 30 minutes after its last rise — so a Tiggo 7 charge the car reported complete at 100 %
(`b57=2`, 16:49:57) read as charging until ~17:20, unplugged at 16:58 and all. A session the car
flagged (`b57=1`) at any point now ends the moment the flag drops, and `charging.session.ongoing`
with it. A session it never flagged keeps the detector, because the flag is not always live: on
2026-08-25 the same car charged 62 → 100 % with `b57` at 0 throughout. The meaning of the field is
unchanged, so `api_version` is not.

**`charging.elapsed_min` (additive).** Whole minutes since the car's flag turned on for the charge
in progress, as of the newest frame; null when the car's flag is not on (including a charge only
the SoC detector saw). It exists because `remaining_min`'s first reading is not a forecast: the car
takes it before the charger has ramped up — 351 min at plug-in and 146 min a minute later for a
152-minute charge (2026-10-28), and 306 walking down to ~230 over the first ten minutes of a 3.2 kW
charge (2026-10-24). Voltmoss quotes a finish time only from five minutes in.

**Meter kWh beside every charge total (additive, 2026-11-02).** Every charging cost is priced on the
kWh the meter charged for (`kwh_billed`: the receipt's where the owner entered one, else the pack
kWh over the charging efficiency), but the summary's totals and the calendar only carried the kWh
that went into the pack. They now carry the meter's figure beside it, so a client can show the kWh
a cost was priced on: `charging.session_kwh_billed`, `charging.week_kwh_billed` and
`charging.month_kwh_billed` beside `session_kwh` / `week_kwh` / `month_kwh`, and in
`/api/history` `days[].chg_kwh_billed`, `days[].charges[].kwh_billed` and
`totals.chg_kwh_billed` beside `chg_kwh` / `kwh`. Nothing existing changed, so `api_version` is not
bumped; a client reading an older dashboard finds these absent and has only the pack's kWh.

**`charging.session.cost_exact` (additive, 2026-11-18).** `cost` is rounded to whole currency
units, which is exact for rupiah and up to half a unit out for a currency with cents (a RM8.72
charge reads `9`). `cost_exact` is the same cost to two decimals. A client that quotes a cost
beside a currency with decimals should read `cost_exact` and, where it is absent (an older
dashboard), treat `cost` as an estimate. `charging.session.price_source` (`override`, `period` or
`default`) says what priced it; `default` is creds.json's flat tariff, which a car outside the
dashboard's home currency may never have had configured. `api_version` is not bumped.

### Fuel range — RESOLVED ✅ (bytes 70–71)

Three captures settle what one couldn't. The pair is **the car's headline range**: a BEV writes its
EV range there, a PHEV writes its *fuel* range.

| | 19 Jul | 20 Jul | 28 Jul | |
|---|---|---|---|---|
| battery | 100 % | 89 % | 44 % | |
| EV range (b29–30) | 90 | 81 | 38 | |
| b68–69 | 90 | 81 | 38 | equal on a PHEV (its EV estimate is the rated one); see above |
| fuel % (b21) | 58 | 58 | 56 | tank dropped |
| **b70–71** | **652** | **652** | **649** | held while EV range fell, then moved with the tank |
| dash fuel range | 652 | — | 649 | ✅ exact match |

The 20 Jul frame is an EV-only drive: EV range fell 9 km and b70–71 did not move, which rules out
"EV range". The 28 Jul frame burnt fuel: the tank went 58 % → 56 % and b70–71 went 652 → 649, which
rules out "a constant". Surfaced as `fuel.range_km`, PHEV only.

**Combined range is not transmitted.** The app's own total is exactly EV + fuel on every capture
(742 = 90 + 652, 687 = 38 + 649), so `fuel.total_range_km` is computed here and labelled as such.

**Still unidentified:**
- ~~byte 55 on a PHEV reads `dash − 2.4`; byte 54 unknown~~ — **solved in #15.** Bytes 54–55 are
  one signed 12-bit value: b54 = 20 = `0x14` is mode 1 plus a high nibble of 4, so
  `(4 << 8 | 98) × 0.1 − 100 = 12.2` and `(4 << 8 | 145) × 0.1 − 100 = 16.9`, both exactly the
  dash. Still worth a third PHEV capture, ideally one where the dash shows a negative value.

**Negative results worth keeping** (so nobody re-runs the experiment):
- **b56 = 2 ("connected, not charging")** — hypothesized in #5, but never observed: AC left
  plugged past the charge limit, scheduled-session completion, and DC all transition
  `1 → 0` directly, on both the E5 and the J5. Treat the enum as `0`/`1`/`16` only until a
  real frame shows otherwise.
- **V2L (vehicle-to-load)** — tested live on the Omoda E5 (#5): no flag, byte, or state change
  in the telemetry blob (or in the CarLinko app itself) when V2L is active.

So the whole product can run off the WebSocket + token, no REST signing needed for reads.

**Caveats:**
- Token expires eventually; re-login (REST) needs the `signature` algo (still TODO). MVP
  logger uses the current token; add auto-refresh once signing is cracked.
- Odometer, charge-state flag, and exact tyre offsets need frames captured while
  **driving** / **charging** — log the RAW blob every poll and back-decode later.

## Remaining to finish Sub-project 1

1. **Recover the `signature` algorithm + key** (HMAC-SHA256 input string + appSecret) so we
   can forge fresh requests, not just replay. → Frida-hook pointycastle `HMac`/the dio
   interceptor, or Blutter on `libapp.so`.
2. **Map the telemetry blob byte offsets** (battery%, range, lock, 4× tyre pressure, 4×
   tyre temp). → Blutter on the Dart parser, or empirically diff blob vs app display.
3. **Capture an awake-car telemetry frame** (real tyre bytes) to validate the PSI formula.
4. ~~Confirm whether `v-data` can be replayed~~ — RESOLVED: `v-data` is not validated at all (omitted).
