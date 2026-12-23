# R3 Level & Temp Sensor – MPM288DI – Firmware 1.0.0

**Status:** for bench test only. Simulated on a host PC (129/129 firmware checks passed; 21/21 against the real SAM-Max 1.4.7) and compiled with `mpy-cross` for MicroPython 1.29.0. **Not yet run on a real Pico W.** Nothing has been pushed or published for OTA.

Based on: CO2 Sensor F FW 1.0.1, the template.
Target: Pico W, MicroPython 1.29.0, RGB LED.

---

## 1. Hardware / wiring (same as the R2 MPM288DI build)

| Signal | Pico W pin |
|---|---|
| MPM288DI SDA | GP0 (I2C0) |
| MPM288DI SCL | GP1 (I2C0) |
| MPM288DI KEY | GP2 (driven low) |
| LED red / green / blue (common anode) | GP13 / GP14 / GP15 |
| Sensor I²C address | 0x6D, 100 kHz |

---

## 2. Identity

- `TYPE=LEVEL`, `HEAD=MPM288DI`, FW `1.0.0`.
- Default ID is **C**. Set A, B or C with `RX809` in Setup mode; D, E and F are rejected.
- AP SSID is `Sensor-<ID>`, password `sensor1234`, address 192.168.4.1.
- The OTA pack key is exactly `LEVEL-MPM288DI`. It will never pull the R2 `LEVELTEMP-<L>-MPM288DI` packs.

---

## 3. Commands (reply is always one line)

- Data replies are the **bare value**, with no `OK:` prefix, as in the R2 level firmware: e.g. `RX203` → `1000.0`, `RX201` → `18.5`, `RX800` → `C`.
- Commands with no data reply `OK`.
- Errors reply `ERR:<code>`. The exception is RX201/RX203 on a sensor fault, which reply bare `ERR`, as R2 does.

#### Readings

| Cmd | Reply |
|---|---|
| RX203 | Level in mmWG, 1 dp. Corrected with the cal.json LCAL; **uncorrected while in cal mode** (RX503), for the Cal Suite fit |
| RX201 | Temperature °C, 1 dp (from the MPM288DI) |
| RX200 | Log: `ROWS;CAP;INT;NEXT`, `RX200:<start>:<n>` (max 50 rows), `RX200:CLEAR` (setup and unlocked only) |
| RX204–215 | `ERR:NA` |

#### System

| Cmd | What it does |
|---|---|
| RX800 | ID |
| RX801 / RX802 | Read / write serial number |
| RX803 | Chip ID |
| RX804 / RX805 | Lock / unlock |
| RX806 | Forget Wi-Fi |
| RX807 | Reset settings |
| RX808 | Set time |
| RX809 | Set ID |
| RX810 | Setup mode on/off |
| RX811 | FW version |
| RX812 | Diagnostics |
| RX245 | Legacy `C1.0.0`, for SAM-Max |
| `UPDATE?` / `UPDATE` | OTA check / apply |

#### Calibration

| Cmd | What it does |
|---|---|
| RX500 | Read cal.json |
| RX501 | Status |
| RX502 | Raw counts, mbar, raw and corrected mmWG |
| RX503 / RX504 | Enter / exit cal mode |
| RX505 | Save cal.json; the old file is kept as cal.bak.json |
| RX506 | Restore |
| RX509 / RX510 | Read / set a parameter: `LCAL` = `<gain>,<offset_mmwg>`, `LOGINT` = 60–3600 s, `DEBUG` |
| RX512 | Comms check |
| RX513 | Verify: `RX513:LEVEL:<ref mmWG>`, band ±9 mmWG |
| RX507/508/511/514/515/516 | `ERR:NA` |

When locked, these are refused with `ERR:LOCKED`: RX802, 809, 503, 505, 506, 510, 807 and RX200:CLEAR.

---

## 4. Bench test checklist

1. In Thonny, copy `main.py` to the Pico and reset it. The boot sweep should run red, then green, then blue.
2. Check the console shows:
   - `[LVL-C] Stork Level & Temp Sensor C (MPM288DI) FW 1.0.0 | chip … | unlocked`
   - `MPM288DI found at 0x6D`. If you see `NOT FOUND` instead, the LED flashes red quickly; check the wiring.
   - `no wifi.json - join AP Sensor-C …`
   - Every 10 s: `Level … mmWG | … C`. This line stops after 60 s if USB commands are being used.
3. LED states:

   | LED | Meaning |
   |---|---|
   | Slow magenta | Captive portal |
   | Fast blue | Connecting |
   | Steady blue | Wi-Fi up |
   | White | TCP client connected |
   | Amber | Setup or cal mode |
   | Fast red | Sensor fault |
   | Slow red | Wi-Fi lost |

4. Over USB (Thonny shell), send: `RX800`, `RX811`, `RX203`, `RX201`, `RX502`, `RX512`, `RX812`, `RX501`.
   - Out of water, RX203 should be close to 0 mmWG.
   - Press the probe or dip it: RX203 should rise.
5. Join `Sensor-C` (password `sensor1234`), browse to 192.168.4.1 and enter your Wi-Fi details. The unit reboots and the LED goes steady blue.
6. Cal Suite V1.2.8, Setup tab, choosing LEVEL and MPM288DI: run Setup → Level cal (Mensor) → Save → compare cal.json → Lock.
7. Cal Suite Level tab: run Read / Restore.
8. Download the log with `RX200`. Each row is `idx,epoch,flag,level,temp,,status`.

---

## 5. Issues to know about (no changes made to these)

1. **Cal Suite `LEVEL_SENSOR_TYPES["MPM288DI"]` says TCP only.** The new firmware also works over USB serial. This only affects the Cal Suite's wording and transport list.
2. **Cal Suite `select_pack` and the new manifest key.** When publishing `LEVEL-MPM288DI`, the Cal Suite's letter filter (`-C`) may prefer the R2 `LEVELTEMP-C-MPM288DI` pack. This needs looking at before the first OTA publish.
3. **`pass` in cal.json.** It is `true`/`false` only if RX513 verify points were taken; otherwise it is `null`, and RX501 shows `RESULT=NA`. The Cal Suite judges the Mensor run itself; `compare_caljson` ignores a null pass.
4. **FW version.** The version is 1.0.0. I assumed this for the first R3 level build; change it if you want a different number.

---

## 6. Change history

- **Bare-value replies.** The `OK:` prefix has been removed from every data reply (RX201, RX203, RX800, RX811, RX200, RX500, RX501, RX502, RX506, RX509, RX512, RX513, RX812). RX201/RX203 now reply `ERR` on a sensor fault.
  - Tested against the real SAM-Max 1.4.7 (A/B/C path, TCP): 7/21 checks passed with the old `OK:` replies, 21/21 with bare values. That covers the labels, litres display, tare, pump and water-change logic, temperature alarm, logging, fault display and recovery.
  - Cal Suite V1.2.8 accepts bare values (`parse_rx_reply`); 129/129 firmware checks still pass.
