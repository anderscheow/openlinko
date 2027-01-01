# Unreleased

- Added Malaysia maintenance timetables and nearby service centre lookups through
  `GET /api/maintenance-guide` and `GET /api/service-centres`.
- Added the `maintenance_guide` and `service_centres` capability IDs to public
  `/api/status`. Demo mode advertises these two implemented reads.
- `/api/summary` moves to `api_version: 2`: `history[].kwh` and `.eff` are net of regen; the
  drops-only (head-unit) figures are now `kwh_hu` / `eff_hu`. `energy.week_consumption` (and
  `energy.consumption` when the car reports none) is net of regen too. `/api/history` changed the same way.
  See the version table in `docs/api-map.md`.
- `/api/controls` keeps `seatHeat` / `seatVent` beside the new `seats`, for clients that read them.
- Voltmoss can open the maintenance guide from the Vehicle tab. Older clients
  can ignore the new capability IDs and routes.
- Maintenance lookup recognizes Chery Super Hybrid (CSH) as PHEV and selects
  the specific Tiggo 7 or Tiggo 8 PHEV schedule.
- Added the maintenance log behind the new `maintenance_records` capability:
  `GET /api/maintenance/records`, `PUT`/`DELETE /api/maintenance/records/{km}`,
  `PUT /api/maintenance/preferences`, and `POST`/`GET /api/maintenance/receipts`.
  Service records, receipt images and the guide's market and model choice are
  kept in `maintenance.db` in the data directory, so a reinstalled or second
  client sees the same log. Demo mode keeps a scratch copy per process.
- Added the price book behind the new `price_book` capability: dated charging
  prices (all, AC or DC) and fuel prices, and per-session overrides (a price per
  kWh, a receipt's total with its metered kWh, or free). `GET`/`PUT /api/prices`,
  `GET /api/charges?month=`, `PUT`/`DELETE /api/charges/{id}/price` and
  `POST /api/charges/prices`; stored in `prices.db` in the data directory.
  Every session, `charging.month_cost`, `lifetime.cost`, `/api/history` cost and
  trip-planner stop is priced from it, falling back to `creds.json`. Sessions now
  carry `id`, `type`, `price` and `price_source`; the summary adds
  `insights.price_basis`, `lifetime.petrol_cost` and `fuel_price`. No
  `api_version` bump: with no price book every cost is unchanged.
- `insights.rp_per_km` (and `month_cost_est`) now uses what charging actually
  cost over the last 90 days when at least 20 kWh went in, and `lifetime.saved`
  is the petrol those km would have cost less the actual charging spend. Both
  move on existing installs even with no price book; see `docs/api-map.md`.
  Demo mode does not offer the price book.
- The summary and `/api/history` now carry the meter's kWh beside the pack's wherever charging is
  totalled: `charging.session_kwh_billed`, `week_kwh_billed`, `month_kwh_billed`, and
  `chg_kwh_billed` / `charges[].kwh_billed` per day and for the month. Costs were already priced on
  it; the web dashboard now shows it first. Additive, no `api_version` bump.
- Added the `car_location` capability: Find my car and per-trip routes from CarLinko's cached position
  (`/maps/deviceLocate`). `GET /api/location` (now with `status`, `gated` and `keep_days`), `GET /api/route`,
  `POST /api/location/settings` and `POST /api/location/erase`; additive, no `api_version` bump. Off until the
  owner switches it on in the dashboard (Vehicle tab → Location) or a client calls the settings route; the
  switch is stored in `location.json`, so it takes effect without a restart and survives a Railway redeploy.
  creds.json's `location` still works as the default. The logger checks every position (a first fix, a jump no
  car could drive, a longitude CarLinko sends a digit short, in any region) and handles `50052` on a car that has
  never had a fix: three reads, then one a day for two more days, then it closes; the dashboard reports
  `status: "unsupported"` meanwhile, and switching location off and on again asks once more. Position logic is
  pirates-killer's (upstream #25), the switch is this fork's.
- `POST /api/control` adds `unanswered: true` beside `ok: false` when the command may have reached CarLinko
  and no answer of CarLinko's came back (time ran out, connection broke, unreadable answer), so a client can
  say "no reply" instead of "failed". Left out in every other answer; nothing is sent again. Additive, no
  `api_version` bump and no capability ID.
- With `confirm: true`, an error while reading the car's state back no longer reports an accepted command as
  `ok: false`: the answer stays `ok: true`, with `confirmed` judged by the last state that was read.
- `POST /api/forcerefresh`, `/api/actemp`, `/api/seat`, `/api/targetsoc`, `/api/airduration`,
  `/api/alertconfig`, `/api/chargeschedule` and `/api/scheduledtravel` add the same `unanswered: true` by the
  same rule. After an unanswered `/api/airduration`, `/api/controls` reads the run time again instead of
  showing the old one for up to an hour. Additive, no `api_version` bump and no capability ID.
- A server error (HTTP 5xx) is no longer taken for CarLinko's own answer, whatever `code` its JSON has:
  `/api/control` and the eight routes above add `unanswered: true` to it. Which requests go out and every other
  field stay the same.
- After a change of the A/C run time, `/api/controls` no longer keeps minutes it was already reading when the
  change ended, and after an unanswered change it reads them once more after a minute.
- A phone or browser that unlocked the dashboard stays signed in when the server restarts or is redeployed.
  The secret that signs sessions was kept in `creds.json`, which `railway_start.sh` rewrites from `CREDS_JSON`
  on every boot; it now has its own file, `session.json`, in the data directory. Changing the dashboard
  password now ends every older session. The 30-day lifetime, the cookie and every route stay the same: no
  `api_version` bump and no capability ID. Updating to this version asks every client to unlock once more.
- A dashboard with a password stays locked when `creds.json` is missing, damaged or without its password hash,
  and unlocks with the same password; it returns to normal once a good file is back. The hash is kept in a second
  file, `gate.json`, in the data directory. A first install and a dashboard without a password work as before.
  Changed: removing `dash_pw_hash` from `creds.json` no longer takes the password off, `"dash_pw_hash": ""` does;
  a `creds.json` that is damaged before this version has read a good one locks the dashboard until it is fixed;
  `POST /api/unlock` can answer 503. Additive, no `api_version` bump and no capability ID. Nobody has to unlock
  again after this update.
- `POST /api/unlock` and `POST /api/login` answer 500 when the server itself fails, for example on a full disk,
  and 400 for a body they cannot read. Both used to be a 200 with `ok: false`, which a client takes for a wrong
  password. The text no longer carries the server's own error message. A wrong password and CarLinko's refusals
  are answered as before. No `api_version` bump and no capability ID.
