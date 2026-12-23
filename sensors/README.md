# Sensor firmware

| Folder | Purpose |
|---|---|
| `latest/` | Live firmware. `latest/sensor_update.json` is the OTA manifest read by the sensors and by the Calibration Suite (Setup step 0). Keys are `<TYPE>-<ID>` (e.g. `PH-D`, `CO2-F`). R3 level packs are keyed by head, not ID letter: `LEVEL-MPM288DI`, `LEVEL-ME782` (one firmware for Sensor A/B/C; the R3 firmware only accepts its exact key, so it never pulls an R2 `LEVELTEMP-*` pack); every file listed has a SHA-256 that must match the file byte-for-byte. |
| `releases/` | Archived copies per sensor/version. Not used by OTA. |
| `dev/` | Host-side test harnesses (e.g. `dev/CO2-F/test/test_fw.py`, `dev/LEVEL-ME782/test/test_fw.py`). Not used by OTA. |

When publishing a new firmware: replace the file in `latest/`, update its
`latest_version` and `sha256` in `sensor_update.json` in the same commit, and
copy it to `releases/<SENSOR>/<VERSION>/`.
