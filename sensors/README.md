# Sensor firmware

| Folder | Purpose |
|---|---|
| `latest/` | Live firmware. `latest/sensor_update.json` is the OTA manifest read by the sensors and by the Calibration Suite (Setup step 0). Keys are `<TYPE>-<ID>` (e.g. `PH-D`, `CO2-F`); every file listed has a SHA-256 that must match the file byte-for-byte. |
| `releases/` | Archived copies per sensor/version. Not used by OTA. |
| `dev/` | Host-side test harnesses (e.g. `dev/CO2-F/test/test_fw.py`). Not used by OTA. |

When publishing a new firmware: replace the file in `latest/`, update its
`latest_version` and `sha256` in `sensor_update.json` in the same commit, and
copy it to `releases/<SENSOR>/<VERSION>/`.
