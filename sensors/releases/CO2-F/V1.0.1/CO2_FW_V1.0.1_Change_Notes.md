# CO2 Sensor F Firmware V1.0.1 – Change Notes

**Target:** Pico W (RPI_PICO_W), MicroPython v1.29.0, Sensirion SCD40 at I²C 0x62 (SDA GP0, SCL GP1).
**File:** `main.py` (writes its own `boot.py` guard on first run). `FW_VERSION = "1.0.1"`.

> **UNTESTED ON A REAL PICO.** The firmware has only been run on a PC, with fake MicroPython modules and a simulated SCD40 (`test/`). The harness passed 104/104 checks. Nothing has been checked on hardware yet, including Wi-Fi, TLS/OTA downloads, USB CDC behaviour, the watchdog, `kbd_intr` and the real SCD40 timings. Use the bench checklist below before release.

### 1. Changes from 1.0.0 (BETA)
- **New RX protocol.** Every reply is one line: `OK[:data]` or `ERR:<code>`. This matches the Cal Suite V1.2.8 `parse_rx_reply`. Commands are taken on **TCP 8888 and 8502** (the Cal Suite defaults to 8502) and on **USB serial**, so Setup works before Wi-Fi is set up. Up to 3 TCP clients can connect at once.
- **Removed commands:** RX900/910/911/920/921, RX890, RX246 and RX247. RX245 (ID + version) is kept for older SAM software.
- **No debug output on USB by default.** Stray prints would corrupt replies, because the Cal Suite reads the first line after each command. Turn debug on with `RX510:DEBUG:1`.
- **Setup mode, calibration mode, lock/unlock and the Thonny/REPL lockout**: see section 3.
- **cal.json**: written only by RX505, with a backup, an atomic write and a boot fallback. RX506 restores it.
- **SCD40**: low-power periodic mode is available (`RX510:LPM:1`); calibration mode forces normal periodic. Also added: altitude, serial number, persist, and the full self-test (run in the background).
- **Device log**: a 2-week ring buffer in `log.bin`, downloaded with RX200.
- **Time**: from NTP, the RTC, the last saved time or RX808, with a flag on each log row.
- **OTA**: uses the schema-2 manifest, falling back to the old manifest. SHA-256 is mandatory. Files are backed up, swapped, and rolled back automatically.
- **Watchdog** (8 s) and an LED scheme that follows the spec.
- **Captive page** now has a log-interval field. The Wi-Fi status page is kept.
- **Main loop** no longer blocks: the captive page, status page, USB serial, LED, logging and Wi-Fi reconnects all run from one loop.

### 2. RX commands implemented
| Command | Reply | Notes |
|---|---|---|
| `RX200` | `OK:ROWS=n;CAP=c;INT=s;NEXT=seq` | Log summary |
| `RX200:<start>[:<count>]` | `OK:row\|row…` | Up to 50 rows per page, oldest first. Row = `index,epoch,timeflag,co2,t,rh,status` |
| `RX200:CLEAR` | `OK` | Unlocked and setup mode only |
| `RX201` / `RX209` / `RX210` | `OK:21.3` / `OK:437` / `OK:45.0` | Before the first reading: `ERR:NOT_READY` |
| `RX203/205/206/207/208` | `ERR:NA` | Not a CO2 measurement |
| `r` | `OK:REBOOTING` | |
| `RX800` | `OK:F` | ID letter |
| `RX801` / `RX802:<sn>` | `OK:<sn>` / `OK` | RX802 needs setup mode and the unit unlocked |
| `RX803` | `OK:<chip hex>` | `machine.unique_id()` in upper-case hex |
| `RX804:<key>` / `RX805:<key>` | `OK` / `ERR:BADKEY` | See section 3 |
| `RX806` / `RX807` | `OK:REBOOTING` | Deletes wifi.json / settings.json. RX807 is refused when locked |
| `RX808:YYYY-MM-DDTHH:MM:SS` | `OK` | Sets the RTC and marks the time as synced. Allowed when locked |
| `RX809:<letter>` | `OK` | Needs setup mode and the unit unlocked |
| `RX810:1` / `RX810:0` | `OK` | Setup mode (amber LED). Lost on reboot |
| `RX811` | `OK:1.0.1` | |
| `RX812` | `OK:TYPE=CO2;CO2=…;T=…;RH=…;AGE;FAULT;LPM;UP;MEM;LOG;TIME;NOW;CALSRC;OTA;WIFI` | Diagnostics |
| `RX500` | `OK:<one-line cal.json>` / `ERR:NOCAL` | |
| `RX501` | `OK:LOCK=;TYPE=CO2;ID=;SN=;FW=;SETUP=;CALMODE=;CAL=;LAST=;RESULT=;TIME=;KEYSET=` | |
| `RX502` | `OK:CO2=;T=;RH=;SAMPLES=` | Raw sensor values, without the software RH offset |
| `RX503` / `RX504` | `OK` | Enter calibration (clears points) / exit (discards unsaved points) |
| `RX505` | `OK` / `ERR:NOT_IN_CAL` / `ERR:NO_POINTS` | Persists sensor settings, then writes cal.json |
| `RX506` | `OK:RESTORED=<date>` | Reloads cal.json (or cal.bak.json) and re-applies ASC, TOFF, ALT and the RH offset |
| `RX507/508/514/515/516` | `ERR:NA` | Not applicable to CO2 |
| `RX509[:<key>]` | `OK:ASC=;TOFF=;ALT=;LPM=;LOGINT=;RHOFF=;FRC=;SENSOR_SN=;DEBUG=` or one value | `RX509:SELFTEST` gives the self-test result |
| `RX510:<key>:<value>` | `OK` / `ERR:BAD_VAL` / `ERR:BAD_KEY` | Unlocked, and setup or calibration mode. Keys: ASC 0/1, TOFF 0–20, ALT 0–3000, LPM 0/1, LOGINT 60–3600 s, RHOFF ±10, DEBUG |
| `RX511[:<ppm>]` | `OK:CORR=<n>` / `ERR:CAL_FAIL` | Needs calibration mode. Range 350–2000 ppm, default 400. Sensor reply 0xFFFF = fail |
| `RX512` | `OK:COMMS=OK;SENSOR_SN=;FAULT=;SELFTEST=` | Quick check |
| `RX512:FULL` | `OK:SELFTEST=STARTED;ETA=11` | The 10 s SCD40 self-test runs in the background |
| `RX513:CO2:<ref>` | `OK:MEASURED=<ppm>;RESULT=PASS/FAIL` | Waits up to 7 s for a fresh sample. In calibration mode it also adds a verify point |
| `UPDATE?` / `UPDATE` | `NONE` / `AVAILABLE x` / `ERR:…` ; `UPDATING` | Kept from 1.0.0 |

**Commands refused when locked (`ERR:LOCKED`):** RX802, RX809, RX503, RX505, RX510, RX511 and RX807. Readings, RX808, RX500/501, RX506 and RX513 (without calibration mode) still work.

### 3. Design decisions (please review)
- **How the lock key is held.** The firmware cannot hold the master key. On the first RX804 the unit stores only `SHA-256(KEY + ":" + chipID)` in `lock.json`. Later RX804/RX805 commands must give the same key. The Cal Suite always sends the per-unit HMAC key, so this works in practice. However, the firmware does not check that the first key really is the HMAC of the chip ID, so whoever locks the unit first sets its key. RX807 does not touch `lock.json`.
- **REPL lockout (best effort).**
  - When locked, `micropython.kbd_intr(-1)` is set by `boot.py` and again by `main.py`. Ctrl-C and Ctrl-A are ignored, and `main.py` resets rather than dropping to the REPL.
  - When unlocked, Ctrl-C (or Ctrl-A seen by the serial reader) breaks to the REPL, so the Cal Suite's raw-REPL upload works.
  - Holding BOOTSEL plus flash_nuke still wipes the unit.
  - The Cal Suite exe can be decompiled to recover the master key.
- **Watchdog.** It runs only when the unit is locked or an OTA is pending. On the RP2040 the watchdog cannot be stopped. If it ran while unlocked, it would reset the Pico in the middle of a raw-REPL upload.
- **cal.json is the master copy of the sensor-held parameters** (ASC, temperature offset, altitude). At boot, if the SCD40's EEPROM values differ from cal.json (or from settings.json when there is no cal.json), they are re-applied. A change made with RX510 therefore only lasts if it is followed by RX505.
  - The FRC correction itself cannot be re-applied, because it needs reference gas. RX506 restores the parameters and the record, not the FRC.
  - Each SCD40 EEPROM persist has a limited write life. Persist is only issued when a value changes.
- **cal.json contents:**
  - `type, id, serial, fw, date, time_valid, chip_id, sensor_serial, points[{kind, reference, raw, result, ok, time}], coefficients{frc_correction_ppm, temp_offset_c, asc, altitude_m, rh_offset}, pass, reference_instruments, limits`.
  - Points are stored in command order (FRC first, then verify), which `compare_caljson` needs.
  - `pass` = FRC succeeded AND every verify point is within max(50 ppm, 5 % of reference), the same band as the Cal Suite defaults.
  - Writing: the file is written to `.tmp` and read back to check it, the old file is renamed to `cal.bak.json`, then the new one is renamed into place.
  - OTA refuses any file name that is not `.py`/`.mpy`, and always refuses cal/settings/lock/wifi/log/time/ota/boot.py.
- **OTA rollback** lives in `boot.py`, so a broken new `main.py` can still be rolled back.
  - `boot.py` counts boots while `ota.json` is pending and starts the watchdog. A new `main.py` that crashes to the REPL is therefore reset.
  - After 3 failed boots, `boot.py` restores from `backup/`.
  - `main.py` marks the update healthy after 60 s of running.
  - Downloads use HTTP/1.0 and are streamed to `.new` with the SHA-256 worked out as the data arrives. HTTP redirects are not followed.
- **Device log.**
  - Fixed 16-byte records: seq, epoch, time flag, status, CO2, T×100, RH×100.
  - Capacity = 14 days ÷ interval, capped at 10 080 rows (4032 rows at the default 5 min).
  - Changing the interval resizes the ring and keeps the newest rows.
  - Time flag: 2 = synced (NTP or RX808 since boot), 1 = estimated (RTC or restored saved time), 0 = no valid time. The time is saved to flash every hour.

### 4. Points where the spec, BOM sheet and Cal Suite were unclear or disagreed
1. **RX200** has no defined format. I chose a paged single-line reply (section 2) to keep the one-line rule. SAM-Max must use the same format.
2. **RX506**: the BOM sheet says "Restore factory calibration"; the spec and Cal Suite say "restore the last cal.json". I followed the spec.
3. **RX209** means CO2 here. The other meaning on the sheet does not apply to Sensor F.
4. **Ports**: the spec says TCP 8888, but the Cal Suite defaults to 8502. The firmware listens on both.
5. **RX512**: the Cal Suite waits 8 s, but the SCD40 self-test takes about 10 s. A late reply would corrupt the next command on TCP, so RX512 is a quick check and `RX512:FULL` runs the self-test in the background.
6. **RX505 with no FRC point.** The sheet does not say what happens. The firmware refuses with `ERR:NO_POINTS` when there are no points at all, and records `pass:false` when there are points but no successful FRC.
7. **Error-code wording.** The Cal Suite simulator used `ERR:NOTCAL`; the firmware uses `ERR:NOT_IN_CAL`. The Cal Suite only checks OK/ERR, so either works.
8. **RX802/RX809 need setup mode.** This is my choice; the Cal Suite always sends RX810:1 first. RX503 does not need setup mode, because the CO2 tab can calibrate outside Setup.
9. **Not listed by the BOM sheet:** argument formats, RX810 "Set Mode" (taken to mean setup mode), RX514/515 (pH/TDS only), and ESP32 (excluded).
10. **Humidity offset.** The SCD40 has no humidity offset of its own, so `RHOFF` is a software offset.

### 5. Test harness (host only)
`python3 test/test_fw.py` (needs `/home/ubuntu/Stork_Calibration_Tool_V1.2.8.py`). Result: **104/104 checks passed**. The harness:
- loads the real `main.py` with fake `machine`/`network`/`micropython`/`time` modules and an emulated SCD40 (CRC, idle-only commands, FRC, self-test);
- replays the Cal Suite Setup, CO2 FRC, save and lock flows, and checks the replies with the Cal Suite's own `parse_rx_reply`, `parse_kv`, `status_is_locked`, `derive_unit_key`, `co2_within_limit`, `compare_caljson`, `parse_firmware_manifest`/`select_pack` and `version_tuple`;
- covers cal.json backup and corrupt-file fallback, RX506, lock persistence, the log ring wrap and RX200 paging, OTA (schema 2 and the old format, blank or wrong SHA-256, name whitelist, `boot.py` rollback), USB serial framing and Ctrl-C hand-over;
- sends commands over real localhost TCP on two ports using the Cal Suite's `ModbusLink._ascii_cmd`.

The full Tk GUI simulation (`sim_setup_co2.py` style) was **not** run against this firmware. It remains an optional extra step.

### 6. Bench-test checklist (real Pico W + SCD40)
1. Flash MicroPython v1.29.0 RPI_PICO_W, then upload `main.py` with Cal Suite Step 0. After the reset, RX811 should give `1.0.1` and `boot.py` should be created.
2. Boot: LED sweep, then magenta (no wifi.json) or blinking blue then solid blue. AP `Sensor-F` should be visible.
3. With no Wi-Fi set up, run Cal Suite Setup over **USB serial**. Check there is no stray output, and that every reply arrives within the timeouts.
4. Captive page: save the SSID and log interval, then the unit reboots and joins. Check the status page at 192.168.4.1.
5. TCP on 8888 and 8502: the LED turns white while connected. Try two clients at once.
6. CO2 tab FRC at 400 ppm after 3 min in fresh air: check the `CORR` value, RX513 PASS, then RX505/RX500 and that the Cal Suite reports "cal.json matched".
7. Lock with RX804: Thonny Stop/Ctrl-C must be ignored, and the unit must not fall to the REPL. Power-cycle and check it is still locked. Unlock with RX805, then Thonny should work again.
8. Watchdog: check that a locked unit recovers from a forced hang. Check that an unlocked unit lets a raw-REPL upload run past 8 s without resetting.
9. Corrupt cal.json via the REPL (unlocked), reboot, and check RX812 shows `CALSRC=cal.bak.json`. Then RX506.
10. Pull the SCD40 connector: fast red blink and `ERR` readings. Refit: it recovers.
11. Drop the Wi-Fi: slow red blink, and it reconnects within about 30 s. Check NTP sets `TIME=2`.
12. Logging: set `RX510:LOGINT:60` and leave for an hour, then download with RX200. Power off, then on again without Wi-Fi: rows should be flagged estimated (1).
13. OTA: publish a test pack. `UPDATE?` then `UPDATE`, and check the SHA-256. Publish a deliberately broken `main.py` and check it rolls back after 3 boots.
14. Low-power mode: `RX510:LPM:1` gives readings about every 30 s. RX503 switches to normal mode, and RX504 switches back.
15. Over 48 h: check RX812 `MEM` stays steady (no memory leak) and the unit does not reset unexpectedly.

### 7. Manifest entry
`sensor_update_CO2_entry.json` holds the `"CO2"` pack (version 1.0.1, micropython 1.29.0, board RPI_PICO_W, `main.py` URL, SHA-256 and size). It is regenerated from the final `main.py`. Merge it into `packs` in `sensors/latest/sensor_update.json` and upload `main.py` to `sensors/latest/CO2/main.py`. The Cal Suite's `select_pack` and `sha256_ok` both accept it. `size` is an extra field; the readers ignore it.

## 7. Bench fix, 22 Dec 2026 (still FW 1.0.1, not version-bumped)
Reported: the Thonny shell showed only `MPY: soft reboot` and the unit looked dead.
- **Cause:** the firmware was silent by design (`DEBUG = False`), so nothing was printed even when it was running. It has not been confirmed on hardware whether it was also stuck.
- **Boot progress is now printed:** FW/chip/lock, cal.json, log, whether the SCD40 was found and its serial, Wi-Fi/AP and `ready`.
- **Live line every 10 s:** `[CO2-F] CO2 … ppm | … C | … %RH | IP | clients`. It is muted for 60 s after any RX command arrives on USB, so it doesn't mix with Cal Suite replies.
- **Crash handling:** a fatal error now prints `[CO2-F] FATAL` plus the traceback. An unlocked unit then stays at the REPL; a locked unit resets after 5 s. Previously it reset after 1 s, which wiped the error.
- **Log RAM fix:** the 14-day log is now streamed from flash, never loaded into RAM. The old code built 4,032 to 10,080 row tuples in RAM on RX200 and on interval changes, which would have run a Pico W out of memory. Interval-change migration copies raw rows.
- **Sockets:** they now bind using `getaddrinfo` (works on all MicroPython ports).
- **Verified:** the PC test harness passes 104/104. It was also run on **real MicroPython v1.29.0 (unix port)** with stub machine/network modules: it boots, RX commands work over stdin, TCP 8888/8502 works with the real `_thread`/sockets, and a 5,000-row log wraps, pages and migrates correctly. **Still not run on a Pico W.**
