# SAM-Max GUI V1.4.7 – Change Notes

**Release date:** 22 December 2026
**Previous version:** 1.4.6
**OTA manifest:** `gui/latest/gui_update.json` → `latest_version` 1.4.7 (min supported 1.4.0)

## Summary
Adds **Sensor F – the R2 CO2 sensor (Sensirion SCD40)** to every part of the GUI where Sensors A–E appear, and fixes several existing bugs. Requires CO2 sensor firmware **1.0.1** (replies use `OK:<value>` / `ERR:<code>`).

## New: Sensor F (CO2 Sensor)
| Area | Change |
|---|---|
| Main screen | New **CO2 Sensor** tile: status, CO2 (ppm), Temperature, Humidity (%RH), settings cog. Default position row 3, col 0. |
| Connection | Connects over TCP (Wi-Fi) or serial, like A–E. ID check `RX800` accepts `F` or `OK:F`; probe `RX209`. Reconnect via watchdog. |
| Polling | Reads `RX201` (temp °C), `RX209` (CO2 ppm), `RX210` (humidity %RH) every ~2.4 s. `ERR:NOT_READY` shows `--`. Three polls in a row with no reply → Disconnected, then watchdog reconnect. |
| Time sync | Pushes the Pi's local time to the sensor (`RX808:YYYY-MM-DDTHH:MM:SS`) on connect and every 6 hours. A manual **Sync Sensor Time** button is in CO2 settings. |
| CO2 settings popup | Firmware version, Serial/TCP + IP, show CO2 / show Humidity, °F option, alarms for Temperature, CO2 and Humidity, Submit/Cancel, **Sensor Tools** (Sync Sensor Time, Download Sensor Log), Reset Sensor, Data Logging / Graphics links, Exit & Restart / Reboot, Lockout / Reset PIN. |
| Alarms | CO2 (approaching margin 100 ppm), Humidity (5 %RH), Temperature (0.5 °C / 1.0 °F). APPROACHING LIMIT / LEVEL CRITICAL flashing and sounds, as for other sensors. CO2/Humidity alarms only apply when that reading is shown. |
| Data logging | Sensor F tick box ("Sensor F (CO2)"). The CSV gets two new columns at the end: `co2_ppm`, `humidity_pct`. |
| Sensor log download | **Download Sensor Log** reads the sensor's own log (`RX200`, 50-row pages, 3 retries per page) into `logs/SENSOR_F_LOG_<date_time>.csv` with columns `index, epoch, datetime_local, time_flag (synced/estimated/invalid), co2_ppm, temp_c, rh_pct, status`. These files are listed in **Manage Log Files** (copy to USB / email). |
| Graphics | CO2 and Humidity reading colour pickers; CO2 Sensor in Frame Layout (position + enabled); Set Default includes the new colours. |
| Frame visibility / layout | CO2 Sensor included in visibility, reflow and custom position layouts. |

## Compatibility
- **settings.json:** older files load without changes. Sensor F defaults (endpoint, alarms, colours, frame visibility/position, logging flag) are added automatically and saved on the next Submit.
- **Daily log CSV:** if today's log file has the old 9-column header, it is upgraded in place to 11 columns (old rows padded) so columns stay aligned.
- **Sensors A–E:** bare replies (no `OK:` prefix) are still accepted.
- **Screen space:** the extra tile adds a 4th row with the default layout. On small screens, hide or move frames via Graphics → Frame Layout if tiles look cramped.

## Bug fixes
- Manage Log Files: **Copy to drive** and **Email** called methods that did not exist (`_copy_log_to_mount`, `_email_log_file`) – now added.
- `reconnect_sensor`: an undefined variable (`sid`) broke serial reconnects – fixed.
- TCP transport: added `is_open`, so `cleanup_on_exit` no longer raises on Wi-Fi sensors.
- `apply_reading_colors`: TDS default colour was missing its `#`.
- Firmware read: if `RX245` returns empty/ERR, falls back to `RX811`.

## Sensor F commands used
`RX800`, `RX245`, `RX811`, `RX201`, `RX209`, `RX210`, `RX808:<ISO time>`, `RX200`, `RX200:<start>:<count>`.

## Testing
- `python3 -m py_compile` passes.
- Headless test on a Linux VM with a TCP emulator of CO2 FW 1.0.1 and a legacy Sensor D emulator: **42/42 checks passed** (old settings upgrade, connect, readings, alarms, show/hide fields, log header upgrade, logging, time sync, 120-row log download, Manage Logs copy, popups open, colours, frame visibility, save/reload, disconnect/reconnect, cleanup).
- **Not yet tested** on a Raspberry Pi, a real touchscreen, GPIO, or a real Sensor F.

## Archive note
`gui/releases/V1.4.7/SAM-Max.py` is identical to `gui/latest/SAM-Max.py` (same SHA-256), with no `#BETA` tag on the version line.
