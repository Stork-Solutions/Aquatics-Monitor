"""Host-side test harness for the R3 Level & Temp (ME782) firmware 1.0.1.

Runs the REAL main.py logic with faked MicroPython modules, replays the Cal
Suite V1.2.8 Setup / Level-tab command sequences and checks the replies with
the Cal Suite's own helper functions.  Also drives the firmware over a real
localhost TCP socket with the Cal Suite's ModbusLink._ascii_cmd, and checks
the SAM-Max 1.4.7 reply parser.  NOT a hardware test.  Master key never printed.

    python3 test/test_fw.py
"""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import threading
import time as real_time

HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.path.join(os.path.dirname(HERE), "main.py")
APP = os.environ.get("STORK_APP_PATH", "/home/ubuntu/Stork_Calibration_Tool_V1.2.8.py")
WORK = os.path.join(os.environ.get("TMPDIR", "/home/ubuntu/.tmp"), "me782fw_test")

# Cal Suite first (it must get the real time module)
_spec = importlib.util.spec_from_file_location("calsuite", APP)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

sys.path.insert(0, HERE)
import fakes  # noqa: E402

upy = fakes.install()
S = fakes.SENSOR
machine = sys.modules["machine"]

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def load_fw(fresh=True):
    if fresh:
        shutil.rmtree(WORK, ignore_errors=True)
        os.makedirs(WORK)
    os.chdir(WORK)
    spec = importlib.util.spec_from_file_location("fwmain", FW)
    fw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fw)
    return fw


def settle(fw, n=6):
    for _ in range(n):
        fakes.Clock.ms += 510
        fw.sensor_poll()


def boot(fw):
    """The non-network part of main(): what runs before Wi-Fi."""
    fw.boot_ms = fw.time.ticks_ms()
    fw.load_lock()
    fw.load_settings()
    fw.install_boot_guard()
    fw.ota_boot()
    if fw.lock["locked"] or fw.ota_state.get("pending"):
        fw.wdt_start()
    fw.time_boot()
    fw.cal_load_boot()
    fw.log_init()
    fw.sensor_init()
    settle(fw)


def one_line(r):
    return isinstance(r, str) and "\n" not in r and "\r" not in r and \
        len(r) > 0


def near(r, x, tol=0.15):
    """Level replies: the ME782 is 15-bit (about 0.17 mmWG per count)."""
    try:
        return abs(float(r) - x) <= tol
    except (TypeError, ValueError):
        return False


def val(r):
    return cs.parse_rx_reply(r)[1]


KEY = cs.derive_unit_key(cs.cal_master_key(), fakes.CHIP_BYTES.hex())

# ============================================================ 1. basics
S.set_mmwg(500.0)
S.temp = 18.5
fw = load_fw()
check("FW_VERSION 1.0.1 / MODEL LEVEL / pack key LEVEL-ME782",
      fw.FW_VERSION == "1.0.1" and fw.MODEL == "LEVEL" and fw.OTA_PACK_KEY == "LEVEL-ME782")
boot(fw)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
replies = []


def rxl(c):
    r = rx(c)
    replies.append((c, r))
    return r


check("boot.py guard installed", os.path.isfile("boot.py"))
check("ME782 found, no fault", not fw.sensor_fault and fw.sample_count >= 4)
check("status bit 15 masked (pressure not 32768+)", fw.last_p_counts < 32768 and fw.last_t_counts < 32768)
check("RX800 -> A (default ID, as R2 ME782)", rxl("RX800") == "A")
ok, ver, _ = cs.parse_rx_reply(rxl("RX811"))
check("RX811 version_tuple == (1,0,1)", ok and cs.version_tuple(ver) == (1, 0, 1))
check("RX245 legacy ID+FW for SAM-Max", rxl("RX245") == "A1.0.1")
r203 = rxl("RX203")
check("RX203 level 500 mmWG (no cal = identity) " + r203, near(r203, 500.0))
check("RX201 temperature 18.5", rxl("RX201") == "18.5")
ok, d, _ = cs.parse_rx_reply(rxl("RX501"))
kv = cs.parse_kv(d)
check("RX501 TYPE=LEVEL HEAD=ME782, unlocked",
      kv.get("TYPE") == "LEVEL" and kv.get("HEAD") == "ME782" and cs.status_is_locked(d) is False)
check("Cal Suite normalises TYPE to LEVEL", cs.normalise_sensor_type(kv.get("TYPE")) == "LEVEL")
check("RX501 RESULT=NONE with no cal", kv.get("RESULT") == "NONE")
check("RX803 chip ID normalises like the Cal Suite",
      cs.normalise_chip_id(val(rxl("RX803"))) == "E66141040F2B5A28")
k812 = cs.parse_kv(val(rxl("RX812")))
check("RX812 diagnostic TYPE=LEVEL FAULT=0", k812.get("TYPE") == "LEVEL" and k812.get("FAULT") == "0")
k502 = cs.parse_kv(val(rxl("RX502")))
check("RX502 raw counts + mbar " + str(k502), abs(float(k502["MBAR"]) - 500 / 10.19716) < 0.02
      and 1638 < int(k502["P_COUNTS"]) < 32768)
check("RX512 comms check", cs.parse_kv(val(rxl("RX512"))).get("COMMS") == "OK")
for c in ("RX204", "RX205", "RX209", "RX210", "RX215", "RX507:L", "RX508:L", "RX511:1", "RX514:1", "RX515:1:1"):
    check(c + " -> ERR:NA", rxl(c) == "ERR:NA")
check("unknown command", rxl("RX999") == "ERR:UNKNOWN")
check("RX500 with no cal -> ERR:NOCAL", rxl("RX500") == "ERR:NOCAL")
check("RX802 needs setup mode", rxl("RX802:SN-1") == "ERR:NOT_SETUP")
check("RX510 needs setup/cal mode", rxl("RX510:LCAL:1,0") == "ERR:NOT_SETUP")
check("RX505 outside cal mode", rxl("RX505") == "ERR:NOT_IN_CAL")
check("RX808 bad time rejected", rxl("RX808:2026-13-40T99:00:00") == "ERR:BAD_VAL")
check("LED blue (wifi up, no client)", (setattr(fw, "led_mode", "up") or fw.led_state()) == "blue")

# Cal Suite _level_read_all style parse: RX201 / RX203 / RX800
ok_t, t_s, _ = cs.parse_rx_reply(rxl("RX201"))
ok_l, l_s, _ = cs.parse_rx_reply(rxl("RX203"))
check("Cal Suite parse: level mWG and temp", ok_t and ok_l and abs(float(l_s) / 1000 - 0.5) < 0.00015
      and float(t_s) == 18.5)

# ============================================================ 2. Setup sequence (as Cal Suite Setup tab)
check("RX810:1", rxl("RX810:1") == "OK" and fw.setup_mode)
check("LED amber in setup", fw.led_state() == "amber")
check("RX808 time push", rxl("RX808:2026-12-23T10:15:30") == "OK" and fw.time_flag == 2)
check("clock set by RX808", fw.iso().startswith("2026-12-23T10:15"))
check("RX809:D rejected (level = A/B/C)", rxl("RX809:D") == "ERR:BAD_VAL")
check("RX809:B", rxl("RX809:B") == "OK" and rxl("RX800") == "B")
check("RX809:C", rxl("RX809:C") == "OK" and rxl("RX800") == "C")
check("RX809:A", rxl("RX809:A") == "OK")
check("RX802:SN-L0001", rxl("RX802:SN-L0001") == "OK")
check("RX801 read back", rxl("RX801") == "SN-L0001")
check("RX510:LCAL refused outside cal mode", rxl("RX510:LCAL:1.0,0.0") == "ERR:NOT_IN_CAL")
check("RX503 enter cal", rxl("RX503") == "OK" and fw.cal_mode)
# Sensor reads 2 % low with +3 mmWG offset error: true 1000 -> sensor 983
S.set_mmwg(983.0)
settle(fw)
check("RX203 in cal mode is UNCORRECTED (raw)", near(rxl("RX203"), 983.0))
GAIN, OFF = 1.0, 17.0      # simple offset fit for the test
check("RX510 LCAL bad gain", rxl("RX510:LCAL:3.0,0") == "ERR:BAD_VAL")
check("RX510 LCAL bad format", rxl("RX510:LCAL:1.0") == "ERR:BAD_VAL")
check("RX510:LCAL:<g:.6f>,<o:.4f> (Cal Suite format)",
      rxl("RX510:LCAL:%.6f,%.4f" % (GAIN, OFF)) == "OK")
check("RX203 still raw in cal mode after RX510", near(rxl("RX203"), 983.0))
check("RX509:LCAL read-back shows pending value", val(rxl("RX509:LCAL")) == "1.000000,17.0000")
check("RX509 full kv PENDING=1", cs.parse_kv(val(rxl("RX509"))).get("PENDING") == "1")
kv513 = cs.parse_kv(val(rxl("RX513:LEVEL:1000")))
check("RX513 verify with pending coeffs -> PASS", kv513.get("RESULT") == "PASS"
      and near(kv513.get("MEASURED"), 1000.0))
check("RX505 save", rxl("RX505") == "OK" and os.path.isfile("cal.json"))
check("RX504 exit", rxl("RX504") == "OK" and not fw.cal_mode)
check("RX203 now corrected (983 + 17)", near(rxl("RX203"), 1000.0))
check("RX509:LCAL read-back after save", val(rxl("RX509:LCAL")) == "1.000000,17.0000")
ok, data, _ = cs.parse_rx_reply(rxl("RX500"))
recorded = {"type": "LEVEL", "id": "A", "serial": "SN-L0001",
            "coefficients": {"LCAL_GAIN": GAIN, "LCAL_OFFSET_MMWG": OFF},
            "points": [], "passed": True}
match, issues = cs.compare_caljson(recorded, data)
check("RX500 cal.json matches Cal Suite record (compare_caljson) " + str(issues), ok and match)
cal = json.loads(data)
check("cal.json holds fw/date/chip/head/coefficients/pass",
      cal["fw"] == "1.0.1" and cal["date"].startswith("2026-12-23") and cal["head"] == "ME782"
      and cal["chip_id"] == "E66141040F2B5A28" and cal["coefficients"]["lcal_offset_mmwg"] == 17.0
      and cal["pass"] is True)
check("RX501 CAL=1 RESULT=PASS", cs.parse_kv(val(rxl("RX501"))).get("RESULT") == "PASS")
summary = cs.summarise_stored_cal(cal) if hasattr(cs, "summarise_stored_cal") else "n/a"
check("Cal Suite summarise_stored_cal accepts cal.json", bool(summary))

# Cal Suite store path without RX513: pass must be null, compare still matches
rx("RX503")
rx("RX510:LCAL:1.000000,17.0000")
rx("RX505")
rx("RX504")
ok, data2, _ = cs.parse_rx_reply(rx("RX500"))
check("no verify points -> pass null, RESULT=NA, compare_caljson still matches",
      json.loads(data2)["pass"] is None and cs.parse_kv(val(rx("RX501"))).get("RESULT") == "NA"
      and cs.compare_caljson(recorded, data2)[0])

# ============================================================ 3. lock / unlock
check("RX804 bad format", rxl("RX804:XYZ") == "ERR:BADKEY")
rx("RX503")
check("RX804 refused in cal mode", rx("RX804:" + KEY) == "ERR:IN_CAL")
rx("RX504")
check("RX804:<derived key> locks", rxl("RX804:" + KEY) == "OK")
ok, d, _ = cs.parse_rx_reply(rxl("RX501"))
check("RX501 LOCK=1 (status_is_locked True)", cs.status_is_locked(d) is True)
check("Ctrl-C disabled when locked", upy.kbd_intr_calls[-1] == -1)
check("watchdog started when locked", machine.WDT.created >= 1)
lockfile = open("lock.json").read()
check("lock.json holds a hash, not the key", KEY not in lockfile and "key_hash" in lockfile)
for c in ("RX802:X", "RX809:A", "RX503", "RX505", "RX510:LCAL:1,0", "RX807", "RX200:CLEAR"):
    check(c + " refused when locked", rxl(c) == "ERR:LOCKED")
check("RX808 allowed when locked", rxl("RX808:2026-12-23T10:20:00") == "OK")
check("RX203 allowed when locked", near(rxl("RX203"), 1000.0))
check("RX805 wrong key", rxl("RX805:0000000000000000") == "ERR:BADKEY")
check("RX804 different key cannot re-lock", rxl("RX804:0000000000000000") == "ERR:BADKEY")
check("RX810:0", rxl("RX810:0") == "OK" and not fw.setup_mode)

# ============================================================ 4. reboot keeps lock + cal; restore
fw = load_fw(fresh=False)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
boot(fw)
check("lock persists across reboot", fw.lock["locked"] and upy.kbd_intr_calls[-1] == -1)
check("correction re-applied from cal.json at boot", near(rx("RX203"), 1000.0))
check("RX805 unlocks", rx("RX805:" + KEY.lower()) == "OK" and not fw.lock["locked"])
check("Ctrl-C re-enabled when unlocked", upy.kbd_intr_calls[-1] == 3)
rx("RX810:1")
rx("RX503")
rx("RX510:LCAL:1.010000,-2.5000")
check("RX504 discards unsaved RX510", rx("RX504") == "OK" and val(rx("RX509:LCAL")) == "1.000000,17.0000")
rx("RX503")
rx("RX510:LCAL:1.010000,-2.5000")
check("second RX505", rx("RX505") == "OK")
rx("RX504")
check("previous cal.json kept as cal.bak.json",
      json.load(open("cal.bak.json"))["coefficients"]["lcal_offset_mmwg"] == 17.0)
check("new correction active (983*1.01-2.5=990.33)", near(rx("RX203"), 990.3))
open("cal.json", "w").write("{corrupt")
fw = load_fw(fresh=False)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
boot(fw)
check("boot falls back to cal.bak.json", fw.cal_source == "cal.bak.json" and near(rx("RX203"), 1000.0))
r = rx("RX506")
check("RX506 restores (from backup when cal.json corrupt)", r.startswith("RESTORED="))

# ============================================================ 4a. density RX516 read / RX517 set (SG)
check("RX516 default SG 1.000 (fresh)", rx("RX516") == "1.000")
check("RX517 needs setup/cal mode", rx("RX517:1.025") == "ERR:NOT_SETUP")
rx("RX810:1")
for bad in ("RX517:abc", "RX517:", "RX517:0.5", "RX517:1.2"):
    check(bad + " -> ERR:BAD_VAL", rx(bad) == "ERR:BAD_VAL")
check("RX517:1.025 -> OK", rx("RX517:1.025") == "OK")
check("RX516 bare 1.025", rx("RX516") == "1.025")
check("RX203 = corrected / SG (1000 / 1.025 = 975.6)", near(rx("RX203"), 1000.0 / 1.025))
check("RX502 MMWG stays pressure (1000)", abs(float(cs.parse_kv(val(rx("RX502")))["MMWG"]) - 1000.0) < 0.2)
check("RX513 verify stays pressure", cs.parse_kv(val(rx("RX513:LEVEL:1000"))).get("RESULT") == "PASS")
check("RX509:SG and RX812 SG", val(rx("RX509:SG")) == "1.025"
      and cs.parse_kv(val(rx("RX812"))).get("SG") == "1.025")
rx("RX503")
check("RX203 raw in cal mode, no SG (983)", near(rx("RX203"), 983.0))
rx("RX510:LCAL:1.000000,17.0000")
rx("RX505")
rx("RX504")
check("cal.json records sg 1.025", json.load(open("cal.json")).get("sg") == 1.025)
check("SG saved in settings.json", json.load(open("settings.json")).get("sg") == 1.025)
fw = load_fw(fresh=False)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
boot(fw)
check("SG persists across reboot", rx("RX516") == "1.025")
rx("RX804:" + KEY)
check("RX517 refused when locked", rx("RX517:1.000") == "ERR:LOCKED")
check("RX516 allowed when locked", rx("RX516") == "1.025")
rx("RX805:" + KEY)
rx("RX810:1")
check("RX517:1.000 back to fresh", rx("RX517:1.000") == "OK" and near(rx("RX203"), 1000.0))
rx("RX810:0")

# ============================================================ 4b. ME782 integrity mirror
S.bad_mirror = 2
n0 = S.reads
fakes.Clock.ms += 510
fw.sensor_poll()
check("bad mirror retried (2 bad + 1 good read), sample kept", S.reads - n0 == 3 and not fw.sensor_fault)
S.bad_mirror = 3
c0 = fw.sample_count
fakes.Clock.ms += 510
fw.sensor_poll()
check("3 bad mirrors -> sample rejected (no new value)", fw.sample_count == c0)
settle(fw)
check("transfer function: 0 mmWG count 1638 -> about 0", abs(fw.counts_to_mbar(1638)) < 0.02
      and abs(fw.counts_to_mbar(int(0.95 * 32767)) - 500.0) < 0.02)
check("temperature transfer: -40 C at 10 %, +125 C at 90 %",
      abs(fw.counts_to_temp(0.1 * 32767) + 40) < 1e-6 and abs(fw.counts_to_temp(0.9 * 32767) - 125) < 1e-6)
k509 = cs.parse_kv(val(rx("RX509")))
check("RX509 ADDR=0x78 FS_MMWG=5098.6", k509.get("ADDR") == "0x78" and k509.get("FS_MMWG") == "5098.6")
check("RX512 ADDR=0x78", cs.parse_kv(val(rx("RX512"))).get("ADDR") == "0x78")

# ============================================================ 5. sensor fault
S.present = False
for _ in range(14):
    fakes.Clock.ms += 510
    fw.sensor_poll()
check("sensor removed -> fault", fw.sensor_fault)
check("RX203 -> ERR", rx("RX203") == "ERR")
check("RX201 -> ERR", rx("RX201") == "ERR")
check("RX512 -> ERR:NO_SENSOR", rx("RX512") == "ERR:NO_SENSOR")
check("LED fast red on fault", fw.led_state(0) == "red" and fw.led_state(125) == "off")
check("RX503 refused while faulted", rx("RX503") == "ERR:NO_SENSOR")
S.present = True
for _ in range(14):
    fakes.Clock.ms += 510
    fw.sensor_poll()
check("sensor re-init recovers", not fw.sensor_fault and near(rx("RX203"), 1000.0))

# ============================================================ 6. device log ring + RX200
rx("RX810:1")
rx("RX510:LOGINT:60")
check("log capacity 2 weeks at 60 s (capped 10080)", fw.log_cap == 10080)
rx("RX510:LOGINT:300")
check("log capacity 2 weeks at 300 s = 4032", fw.log_cap == 4032)
check("RX510 LOGINT out of range", rx("RX510:LOGINT:5") == "ERR:BAD_VAL")
for i in range(4100):
    fw.log_append(1766400000 + i * 300, 2 if i % 2 else 1, 0, 1234.56 + i % 50, 18.25)
check("ring wraps at capacity", fw.log_count == 4032 and os.path.getsize("log.bin") == 4032 * 16)
check("RX200 header", cs.parse_kv(val(rx("RX200"))).get("ROWS") == "4032")
rows = val(rx("RX200:0:50")).split("|")
f0 = rows[0].split(",")
check("RX200 page of 50, oldest first after wrap",
      len(rows) == 50 and f0[1] == str(1766400000 + 68 * 300))
check("log row 7 fields idx,epoch,flag,level,temp,,status (SAM download layout) " + rows[0],
      len(f0) == 7 and f0[2] in ("1", "2") and abs(float(f0[3]) - (1234.56 + 68 % 50)) < 0.01
      and float(f0[4]) == 18.25 and f0[5] == "")
check("RX200 page capped at 50", len(val(rx("RX200:0:500")).split("|")) == 50)
rx("RX510:LOGINT:600")
check("interval change keeps newest rows", fw.log_count == 2016 and
      fw.log_page(fw.log_count - 1, 1).split(",")[1] == str(1766400000 + 4099 * 300))
check("RX200:CLEAR in setup", rx("RX200:CLEAR") == "OK" and fw.log_count == 0)
rx("RX810:0")
check("RX200:CLEAR outside setup refused", rx("RX200:CLEAR") == "ERR:NOT_SETUP")
fw.log_append(1766400000, 1, 0, -12.34, -1.5)
f = fw.log_page(0, 1).split(",")
check("negative level/temp stored", float(f[3]) == -12.34 and float(f[4]) == -1.5)

# ============================================================ 7. OTA (exact LEVEL-ME782 key)
body = b"print('new fw')\n"
good = hashlib.sha256(body).hexdigest()
fl = [{"name": "main.py", "url": "https://raw.githubusercontent.com/Stork-Solutions/x/main.py",
       "sha256": good}]
m2 = {"schema": 2, "packs": {
    "LEVELTEMP-C-ME782": {"version": "2.0.0", "files": fl},
    "LEVEL-ME782": {"version": "1.0.2", "files": fl},
    "CO2": {"version": "1.0.2", "files": fl}}}
check("schema-2 LEVEL-ME782 pack selected, R2 pack ignored", fw.select_level_pack(m2)[0] == "1.0.2")
r2only = {"schema": 2, "packs": {"LEVELTEMP-C-ME782": {"version": "2.0.0", "files": fl}}}
check("R2-only manifest -> no pack", fw.select_level_pack(r2only) is None)
old = {"LEVEL-ME782": {"latest_version": "1.0.2", "files": {"main.py": {
    "url": "https://raw.githubusercontent.com/YOUR-USERNAME/x/main.py", "sha256": good}}}}
v, files = fw.select_level_pack(old)
check("old-style manifest fallback + URL repair", v == "1.0.2" and "Stork-Solutions" in files[0]["url"])
blank = json.loads(json.dumps(m2))
blank["packs"]["LEVEL-ME782"]["files"][0]["sha256"] = ""
check("blank SHA-256 refused", fw.ota_apply(blank, reboot=False) == "ERR:NO_SHA256")
evil = json.loads(json.dumps(m2))
evil["packs"]["LEVEL-ME782"]["files"][0]["name"] = "cal.json"
check("OTA cannot write cal.json", fw.ota_apply(evil, reboot=False) == "ERR:BAD_NAME")


def fake_get(url, path=None, timeout=10):
    data = served[0]
    if path is None:
        return data
    open(path, "wb").write(data)
    return hashlib.sha256(data).hexdigest()


fw.http_get = fake_get
open("main.py", "w").write("print('old fw')\n")
served = [b"tampered"]
check("SHA-256 mismatch refused, main.py untouched",
      fw.ota_apply(m2, reboot=False) == "ERR:SHA256" and open("main.py").read() == "print('old fw')\n")
served = [body]
check("OTA apply OK", fw.ota_apply(m2, reboot=False) == "1.0.2")
check("new main.py in place, old in backup/", open("main.py", "rb").read() == body and
      open("backup/main.py").read() == "print('old fw')\n")
check("ota.json pending", json.load(open("ota.json"))["pending"] is True)
bootpy = open("boot.py").read()
for i in range(4):
    try:
        exec(compile(bootpy, "boot.py", "exec"), {"__name__": "boot"})
    except fakes.Reset:
        pass
st = json.load(open("ota.json"))
check("boot.py rolled back after 3 failed boots",
      st.get("rolled_back") and not st["pending"] and open("main.py").read() == "print('old fw')\n")
check("UPDATE? offline -> one line", one_line(fw.handle_command("UPDATE?")))

# ============================================================ 8. USB serial path + REPL hand-over
out = io.StringIO()


class FakeStdin:
    def __init__(self, s):
        self.s = s

    def read(self, n):
        c, self.s = self.s[:n], self.s[n:]
        return c


class FakePoll:
    def poll(self, t):
        return [1] if fw.sys.stdin.s else []


class FakeSys:
    stdout = out


fw.sys = FakeSys
fw._ser_poll = FakePoll()
FakeSys.stdin = FakeStdin("RX800\r\nRX811\n\nRX203\n")
fw.serial_poll()
lines = out.getvalue().split("\n")
check("serial: one reply line per command " + repr(lines[:3]),
      lines[:2] == ["A", "1.0.1"] and near(lines[2], 1000.0) and lines[3] == "")
FakeSys.stdin = FakeStdin("\r\x03\x03")
try:
    fw.serial_poll()
    handed = False
except KeyboardInterrupt:
    handed = True
check("unlocked: Ctrl-C hands over to the REPL", handed)
fw.handle_command("RX804:" + KEY)
FakeSys.stdin = FakeStdin("\x03\x01RX800\n")
try:
    fw.serial_poll()
    handed = False
except KeyboardInterrupt:
    handed = True
check("locked: Ctrl-C/Ctrl-A ignored, commands still served", not handed and out.getvalue().endswith("A\n"))
fw.handle_command("RX805:" + KEY)

# ============================================================ 9. real TCP on two ports + Cal Suite ModbusLink
ports = []
for _ in range(2):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    ports.append(s.getsockname()[1])
    s.close()
fw.TCP_PORTS = tuple(ports)
fw.led_mode = "up"
threading.Thread(target=fw.tcp_server, daemon=True).start()
real_time.sleep(0.3)
for p in ports:
    link = cs.ModbusLink()
    okc = link.connect_tcp("127.0.0.1", p, 1)
    r1 = link._ascii_cmd("RX800")
    r2 = link._ascii_cmd("RX501")
    r3 = link._ascii_cmd("RX203")
    r4 = link._ascii_cmd("RX201")
    check("TCP %d via Cal Suite ModbusLink: RX800/RX501/RX203/RX201" % (8888 if p == ports[0] else 8502),
          bool(okc) and r1 == "A" and cs.parse_kv(val(r2)).get("TYPE") == "LEVEL"
          and near(r3, 1000.0) and r4 == "18.5")
    check("TCP client counted for white LED", fw.tcp_clients >= 1 and fw.led_state() == "white")
    link.disconnect()
fw._stop = True

# ============================================================ 10. SAM-Max 1.4.7 parsing (copied helper)
SAM = "/home/ubuntu/github_repos/Aquatics-Monitor/gui/latest/SAM-Max.py"
src = open(SAM).read()
i = src.index("def safe_parse_float")
j = src.index("\ndef ", i + 10)
ns = {}
exec(src[i:j], ns)
check("SAM-Max safe_parse_float(1000.0) == 1000.0", ns["safe_parse_float"]("1000.0") == 1000.0)

check("every reply in the Cal Suite sequence is one line", all(one_line(r) for _c, r in replies))

failed = [n for n, ok in results if not ok]
print("\n%d/%d checks passed" % (len(results) - len(failed), len(results)))
sys.exit(1 if failed else 0)
