# CarLinko remote-control opcodes — decoded (static, Blutter)

Recovered 2026-07-28 from the Dart AOT disassembly of `libapp.so`
(`asm/carlinko/tools/send_vehicle_control_data_utils.dart::assembledSendData`). These are the
`data` values for `POST /user/vehicle/remoteControl` — the actual actuation commands, distinct
from the init handshake.

## Format
```
74 <CMD> <STATE>        (6 hex chars, ASCII string in the app)
  74      = control-command prefix
  <CMD>   = command id (0x01..0x27)
  <STATE> = 00 off/close · 01 on/open · 02/03 extra mode/position
```
`assembledSendData(int controlType)` is a jump-table switch: `controlType` (an int enum) indexes
to the opcode. The CMD byte is NOT the controlType — the mapping is via the jump table, so the exact
CMD↔button label still needs a 1-tap runtime confirm (fire it, watch the car).

## Init (sent first — the app's "initializing car")
Raw (not 74-prefixed): `2301` (0x23), `24` (0x24), `77` (0x77) — recovered from symbols
`_sendInitCmd0x23Data / 0x24 / 0x77`. Send before an actuation command.

## Confirmed
- **`742701` = STOP CHARGING** — app log string `当前执行停止充电操作---->742701`.

## Full opcode set (from the constant pool)
```
740100 740200 740300 740400 740500 740600 740700 740800 740A00 740E00
740F00 740F01 740F02
741000 741001
741200 741201
741500 741501 741502 741503     \
741600 741601 741602 741603      |
741700 741701 741702 741703      |  4-state groups (00/01/02/03) =
741900 741901 741902 741903      |  windows (close/open/vent/…) + sunroof
741A00 741A01 741A02 741A03      |
741B00 741B01 741B02 741B03      |
741C00 741C01 741C02 741C03      |
741E00 741E01 741E02 741E03     /
741F00 741F01
742000 742001
742300 742301
742400 742401
742500 742501
742600 742602
742701   (stop charge)
```
Control set (from `vehicle_control_response_handle.dart` result labels): Lock, Unlock, TrunkOpen,
Window open/close/vent, Sunroof, FindCar, A/C on/off + cool/heat + temperature, AirPurifier,
DefrostFront, SeatHeat, SteeringHeat, EngineStart, QuickCool/QuickHeat, Charge start/stop.

## Label map — jump-table decode (runtime verification in progress)
Contributed by [@elad-bar](https://github.com/elad-bar) in
[#11](https://github.com/GodrezJr2/openlinko/issues/11): the `assembledSendData` jump table
cross-read with the `vcLoadingMessage` labels — the authoritative source the section above said was
missing. Replaces the earlier structure-only guesses (which were wrong on almost every label: our
"Lock" `741000` is really A/C off, our "Find car" `740100` is really Lock, etc.).
Runtime-confirmed so far: `742701` (app log) plus lock/unlock, trunk open/close and windows
open/close (J5 EV, ID, 2026-08-30) — the rest are a static decode awaiting one-tap verification
on a live car (that's what the Control tab tester is for).

**Reading the result:** the reply to a `74xxyy` command is `<deviceSn>__74xxyyRR`. `RR` = `00` means the car did it; any other byte is the car refusing (for A/C: `96` key inside, `2A` moving, `95` low battery, ...). Full table and how `/api/control` reports it: [api-map.md](api-map.md#apicontrol--the-cars-own-verdict-since-2026-11-03).

| Action | Opcode | Status |
|---|---|---|
| Lock / unlock | `740100` / `740200` | ✅ runtime-confirmed (J5 EV, ID, 2026-08-30) |
| Windows close / vent / open | `740500` / `740E00` / `740600` | close/open ✅ (J5, 2026-08-30); vent pending |
| Trunk open / close | `740300` / `740A00` | ✅ runtime-confirmed (J5 EV, ID, 2026-08-30) |
| Find car | `740400` | ✅ runtime-confirmed, acked `74040000` (Tiggo 7 CSH, 2026-10-22). It is the app's **Search** button (`vehicle_locate`), not a map lookup |
| Sunroof close / open / tilt | `740F00` / `740F01` / `740F02` | static decode (no sunroof on J5 — needs Omoda 9 / Noble) |
| Engine on / off | `740700` / `740800` | static decode, pending |
| A/C on / off | `741001` / `741000` | ✅ runtime-confirmed (J5 EV Noble, IL, 2026-09-04 — @idoeilon, [#6](https://github.com/GodrezJr2/openlinko/issues/6)) |
| A/C set temperature | `7411` + one byte = `0x80 + 2×°C` (`7411AC` = 22.0, `7411AD` = 22.5, `7411AE` = 23.0) | ✅ app capture + plain-opcode replay acked `7411AC00` (Tiggo 7 CSH, 2026-10-22). The app's first try was acked `7411AD44`; it then sent `7801` and retried to get `…00`, so a non-`00` trailing byte means "not applied". Range/step come from `vehicleControlConfig` (J5: 15.5–30.5, 0.5). The J5 status byte 24 uses the same half-degree encoding |
| Front defog on / off | `741201` / `741200` | static decode, pending |
| Seat heat L1–L3 / off — left, right, left-rear, right-rear | `741501–03`/`00`, `741601–03`/`00`, `741701–03`/`00`, `741901–03`/`00` | `741501` (left, level I) + `741500` (off) ✅ app capture + replay (Tiggo 7 CSH, 2026-10-22); rest static decode (no seat heat on J5: `DriverHeater`/`AssistantHeater` false) |
| Seat vent L1–L3 / off — left, right, left-rear, right-rear | `741A01–03`/`00`, `741B01–03`/`00`, `741C01–03`/`00`, `741E01–03`/`00` | static decode. **The J5's own config offers front vent, both sides, 3 levels** (`DriverVent`/`AssistantVent` true, `LeftVentList`/`RightVentList` all true) — wired in v2's Climate page, pending one-tap |
| Quick heat on / off | `741F01` / `741F00` | static decode, pending |
| Quick cool on / off | `742001` / `742000` | static decode, pending |
| Windshield heat on / off | `742301` / `742300` | static decode, pending |
| Steering-wheel heat on / off | `742401` / `742400` | static decode (no steering heat on J5) |
| Air purify on / off | `742501` / `742500` | static decode, pending |
| Gear low / high | `742600` / `742602` | static decode, pending |
| **Stop charging** | **`742701`** | ✅ runtime-confirmed (app log) |

First runtime confirmations beyond `742701` came 2026-08-30 from a Jaecoo J5 EV (ID): lock,
unlock, trunk open/close and windows open/close all actuated exactly as the table says — on a
different brand than the Omoda 9 the decode came from, so the map is no longer single-car static.

Known oddities in the decode (see #11):
- Steering-wheel heat appears twice in the jump table ("left"/"right", indices 24–25 and 36–37) with
  the **same** opcode — likely one physical heater listed twice, not yet confirmed.
- Jump-table gaps: indices 28–35 are empty stubs that send nothing; 38–45 and 94 are absent.
- `7801` is not a `74xx` actuation: it is the **authorisation-time handshake** for a shared
  (non-owner) account, see below.
- Indices 98–99 reuse the lock/unlock opcodes via the BLE-key path (Bluetooth proximity — not
  implemented here; this dashboard is cloud-only).

## `7801` — the authorisation-time handshake (0x44 on a shared account)
An account the owner shared the car with (CarLinko "sub-permission") has an authorisation window,
`beginTime` / `endTime` on the `/user/vehicle` object (`"YYYY-MM-DD HH:MM:SS"`, UTC). The T-Box answers
every `74xx` with `…44` until the app has told it how long that window still has to run. Captured from
the real app (1.14.10, patched, emulator, 2026-12-22):

    A/C on   741001…  → 74100144     refused, nothing actuated
    7801…             → 780100       time accepted
    A/C on   741001…  → 74100100     done (the same command, sent again)

`7801` is encrypted exactly like a `74xx` frame (AES-128-ECB, key `A0F47CB6677BE6A3` + the 8 random
bytes, `66` + random + ciphertext) — **but, unlike a `74xx` actuation, its plaintext carries no VIN or
userId.** Its plaintext is just

    7801 | 00 | seconds left (4 bytes, big-endian)

zero-padded to a 16-byte multiple. Seconds left is `endTime` (UTC) minus the request time.

This was wrong in an earlier version of this doc and of `carlinko_crypto.build_control_payload()`,
which built the `7801` frame the same way as a `74xx` frame — `7801 | VIN (17 ASCII) | userId (ASCII)
| 00 | seconds left` — on the mistaken assumption that `7801` followed the `74xx` layout. That extra
VIN/userId made the frame longer than the T-Box expects for opcode `7801`; the T-Box reads it as
malformed and refuses it, replying with the time-accepted check's 3rd byte as `01` instead of `00`
(confirmed on production, 2026-12-29: `control 741001 -> 74100144`, `7801 -> 780101000000` three times
running — note the 3rd byte, `01`, not `00` — so `_auth_time_accepted()` never sees acceptance and the
original `74xx` command is never resent; the account was a shared, non-owner one, exactly where this
handshake is needed). This was the actual cause of persistent 0x44 ("no operation permission") on
shared accounts even after the `7801` handshake had been added.

Corrected 2026-12-29 by decompiling app **1.15.0** (arm64-v8a) with [Blutter](https://github.com/worawit/blutter):
`SendVehicleControlDataUtils.assembledSendData()` computes the seconds-left hex and calls
`sendAssembledCmd(opcode: "7801", addTerminator: true, splicingHex: "00" + secondsLeftHex)`
(`tools/send_vehicle_control_data_utils.dart` in the decompiled Dart, function at native offset
`0x896b58`–`0x896ba0`); `sendAssembledCmd()` (offset `0x897a6c`) builds the plaintext as exactly
`opcode + hexSplice + terminator` — no VIN/userId field anywhere in that path. The vin/userId/
controlType/ownerId values logged earlier in the same function (`"发送车控数据--->vin:..."`) feed only a
debug log call, never the encrypted payload. The app's own accept-check,
`VehicleControlResponseHandle.getSubPermissionResult()` (offset `0x896068`), is `hexList[0]=="78" &&
hexList[1]=="01" && hexList[2]=="00"` — the same strict 3-byte check as `server.py`'s
`_auth_time_accepted()`; the two were never in disagreement, only the request each one validates was.
`carlinko_crypto.build_control_payload()` now takes `include_identity=False` for the `7801` case so
the frame matches: `7801 | 00 | seconds left`, nothing else.

`server.send_control()` does the same on a 0x44 (`_resend_after_auth_time`): it sends `7801`, and on
`780100` sends the refused command once more. If the car reports no usable `endTime`, or answers
anything but `780100`, the 0x44 stands. It runs before the #26 re-login, which on a shared account
signs the phone app out.

## To finish the map
Fire each button at an **awake** car via the dashboard Control tab (it inits `77` first, then
fires), watch which control moves, and report mismatches. Suggested order, harmless first:
find car → windows vent → A/C on/off → lock/unlock → (engine on/off last, PHEV only).
`742701` is already known.
Full runtime capture (all labels at once) = mitm the app tapping each control — see
`D:\android-mitm\README.md` (emulator + mitmproxy stack is built; the last mile is a TUN redirect
because Flutter ignores the system proxy).

## Live confirmation (automated, since 2026-10) — the server reads the result back
The dashboard polls over REST, so it never saw CarLinko's async control-result frame (the app gets
that over its WebSocket). `server.control_and_confirm()` closes the loop a different way: it
snapshots the car's own **body-state** (`decode()`: `unlocked`, `trunk_open`, `windows`,
`sunroof_open`, `ac_on`, `defrost_front`, `charge_state`) *before* the command, fires (wake `77` →
op), then polls `/user/vehicle/state` for up to ~18 s and reports **what actually moved**.

`POST /api/control {data, timeOut, confirm:true, wake:true}` →
`{ok, code, state_before, state_after, changed:[fields], expect:{field,to}, confirmed}`.
The Control tab now sends `confirm:true`, so a button says *"Locked ✓"* / *"A/C on ✓"* instead of
just *"ok"* — which answers "did it actually lock?" directly.

**This doubles as the opcode-label confirmation.** `server._OPCODE_EFFECT` maps each *confirmed*
opcode above to the body-state field it should move; firing `740100` and seeing `unlocked`
flip `true→false` both confirms the car locked **and** re-proves `740100 = Lock`. Opcodes whose
effect isn't visible in telemetry (seat heat/vent on a J5, steering heat, A/C set-temp) report the
raw `changed` set, and a mapped no-state action (find car) is confirmed by the ack alone. Work
through the Control tab once, watch `changed`, and flip the remaining **static decode, pending**
rows to confirmed.

Status at wiring time: opcode CONSTANT POOL re-checked against CarLinko **v1.14.0** (versionCode
178) — unchanged from 1.12.0, so the table above is still complete; only the **pending** labels
await the one-tap confirmation this mechanism now automates. (See
`docs/feature-parity-carlinko-v1.14.0.md`.)
