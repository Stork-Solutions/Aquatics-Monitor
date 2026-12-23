# R3 Level & Temp Sensor – ME782 – Firmware 1.0.0

**Status:** for bench test only. Simulated on a host PC (136/136 firmware checks passed; 21/21 against the real SAM-Max 1.4.7) and compiled with `mpy-cross` for MicroPython 1.29.0. **Not yet run on a real Pico W.** Nothing has been pushed or published for OTA.

Based on: R3 Level MPM288DI FW 1.0.0, which was built from CO2 Sensor F FW 1.0.1, the template. Protocol, commands, lock, log, OTA, Wi-Fi, LED and cal flow are identical to the MPM288DI build. Only the sensor driver and its constants differ.
Sensor: Metallux ME782-R-0P5-0-9-1-0-0, 0–0.5 bar gauge, −40…+125 °C, I²C.
Target: Pico W, MicroPython 1.29.0, RGB LED.

---

## 1. Hardware / wiring

| Signal | Pico W pin |
|---|---|
| ME782 SDA | GP0 (I2C0) |
| ME782 SCL | GP1 (I2C0) |
| LED red / green / blue (common anode) | GP13 / GP14 / GP15 |
| Sensor I²C address | 0x78, 100 kHz |

There is no KEY pin on the ME782 (the MPM288DI GP2 drive has been removed).

---

## 2. Identity

- `TYPE=LEVEL`, `HEAD=ME782`, FW `1.0.0`.
- Default ID is **A** (the R2 ME782 build was Sensor A). Set A, B or C with `RX809` in Setup mode; D, E and F are rejected.
- AP SSID is `Sensor-<ID>`, password `sensor1234`, address 192.168.4.1.
- The OTA pack key is exactly `LEVEL-ME782`. It will never pull the R2 `LEVELTEMP-<L>-ME782` packs.

---

## 3. Commands

Same table and protocol as the MPM288DI build (see `LEVEL_MPM288DI_FW_Change_Notes.md` §3). In short:

- Data replies are the **bare value**, with no `OK:` prefix: e.g. `RX203` → `1000.0`, `RX201` → `18.5`, `RX800` → `A`.
- Commands with no data reply `OK`. Errors reply `ERR:<code>`; RX201/RX203 on a sensor fault reply bare `ERR`.
- RX203 is corrected with the cal.json LCAL, and **uncorrected while in cal mode** (RX503) for the Cal Suite fit.

ME782-specific values:

| Item | ME782 | MPM288DI |
|---|---|---|
| Full scale | 500 mbar = **5098.6 mmWG** | about 3569 mmWG |
| RX513 verify band | **±12.7 mmWG** (0.25 % FS, the Cal Suite level pass limit) | ±9 mmWG |
| RX509 / RX512 | `ADDR=0x78`, `FS_MMWG=5098.6` | `ADDR=0x6D` |
| RX502 `P_COUNTS` / `T_COUNTS` | 15-bit (0–32767) | MPM288DI counts |
| Resolution | about 0.17 mmWG per count, so RX203 steps slightly (e.g. 1000 reads 999.9) | finer |

---

## 4. Sensor driver (design choice)

- Each read is **6 bytes**: pressure (2), temperature (2), pressure mirror (2), as in the ME782 I²C Reader v1.2.5.
- The mirror must match the pressure bytes. If it does not, the read is retried up to 3 times, then counted as a sensor fault (RX203 → `ERR`, fast red LED).
- Bit 15 (status flag) is masked off before scaling.
- Scaling uses the datasheet transfer functions:
  - P[bar] = (Pdec / 32767) · (0.5 / 0.9) − 0.05 · (0.5 / 0.9)
  - T[°C] = (Tdec / 32767) · (165 / 0.8) − 40 − 0.1 · (165 / 0.8)
- **Difference from R2:** the R2 ME782 firmware (V1.0.6) read only 4 bytes with no mirror check. The scaling is the same.

---

## 5. Bench test checklist

1. In Thonny, copy `main.py` to the Pico and reset it. The boot sweep should run red, then green, then blue.
2. Check the console shows:
   - `[LVL-A] Stork Level & Temp Sensor A (ME782) FW 1.0.0 | chip … | unlocked`
   - `ME782 found at 0x78`. If you see `NOT FOUND` instead, the LED flashes red quickly; check the wiring.
   - `no wifi.json - join AP Sensor-A …`
   - Every 10 s: `Level … mmWG | … C`. This line stops after 60 s if USB commands are being used.
3. LED states are the same as the MPM288DI build (slow magenta portal, fast blue connecting, steady blue Wi-Fi up, white client, amber setup/cal, fast red sensor fault, slow red Wi-Fi lost).
4. Over USB (Thonny shell), send: `RX800`, `RX811`, `RX203`, `RX201`, `RX502`, `RX512`, `RX812`, `RX501`.
   - Out of water, RX203 should be close to 0 mmWG.
   - Press the probe or dip it: RX203 should rise.
5. Join `Sensor-A` (password `sensor1234`), browse to 192.168.4.1 and enter your Wi-Fi details. The unit reboots and the LED goes steady blue.
6. Cal Suite V1.2.8, Setup tab, choosing LEVEL and **ME782**, Mensor range **5 mWG**: run Setup → Level cal (Mensor) → Save → compare cal.json → Lock. Works over Wi-Fi TCP or USB serial.
7. Cal Suite Level tab: run Read / Restore.
8. Download the log with `RX200`. Each row is `idx,epoch,flag,level,temp,,status`.

**Testing alongside the MPM288DI:** the defaults already differ (ME782 = A, MPM288DI = C), so both can sit on the same network without an ID change.

---

## 6. Issues to know about (no changes made to these)

1. **Cal Suite USB hint text.** `_refresh_level_info` looks for `"ascii_serial"` in the transports, but `LEVEL_SENSOR_TYPES["ME782"]` lists `"serial"`. The USB hint wording may not appear for the ME782. Wording only; check on the bench.
2. **Cal Suite `select_pack` and the new manifest key.** When publishing `LEVEL-ME782`, the Cal Suite's letter filter (`-A`) may prefer the R2 `LEVELTEMP-A-ME782` pack. This needs looking at before the first OTA publish.
3. **`pass` in cal.json.** It is `true`/`false` only if RX513 verify points were taken; otherwise it is `null`, and RX501 shows `RESULT=NA`.
4. **FW version.** 1.0.0 is my assumption for the first R3 ME782 build; change it if you want a different number.
5. **R2 repo (pre-existing).** Only `LEVELTEMP-ME782/A` has a `main.py` (B, C and `new` are empty READMEs), and the R2 OTA pack URLs contain `YOUR-USERNAME`.

---

## 7. Change history

- **1.0.0** – first R3 ME782 build, from the R3 MPM288DI build: ME782 driver (0x78, 6-byte read with mirror check and 3 retries, datasheet scaling), FS 5098.6 mmWG, verify band ±12.7 mmWG, KEY pin removed, default ID A, OTA key `LEVEL-ME782`. Bare-value replies throughout.
