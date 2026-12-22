"""Host-side test harness for CO2 Sensor F firmware V1.0.1.

Runs the REAL main.py logic with faked MicroPython modules, replays the Cal
Suite V1.2.8 command sequences (mirroring sim_setup_co2.py) and checks the
replies with the Cal Suite's own helper functions.  Also drives the firmware
over a real localhost TCP socket with the Cal Suite's ModbusLink._ascii_cmd.
NOT a hardware test.  The master key is never printed.

    python3 test_fw.py   (from this folder)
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
FW = os.environ.get("STORK_CO2_FW", os.path.join(HERE, "..", "..", "..", "latest", "CO2-F", "main.py"))
APP = os.environ.get("STORK_APP_PATH", os.path.join(HERE, "..", "..", "..", "..", "..", "Aquatics-Calibration-Suite", "gui", "latest", "Stork_Calibration_Tool.py"))
WORK = os.path.join(os.environ.get("TMPDIR") or __import__("tempfile").gettempdir(), "co2fw_test")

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
    fw.scd40_init()
    for _ in range(3):
        fakes.Clock.ms += 1100
        fw.sensor_poll()


def one_line(r):
    return isinstance(r, str) and "\n" not in r and "\r" not in r and \
        (r.startswith("OK") or r.startswith("ERR:") or r in ("NONE", "UPDATING")
         or r.startswith("AVAILABLE") or r.startswith("F"))


KEY = cs.derive_unit_key(cs.cal_master_key(), fakes.CHIP_BYTES.hex())

# ============================================================ 1. basics
fw = load_fw()
check("FW_VERSION is exactly 1.0.1", fw.FW_VERSION == "1.0.1")
boot(fw)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
replies = []


def rxl(c):
    r = rx(c)
    replies.append((c, r))
    return r


check("boot.py guard installed", os.path.isfile("boot.py"))
check("SCD40 found, no fault", not fw.sensor_fault and fw.sensor_serial == "123456789ABC")
check("boot applied ASC=0, TOFF=4.0 and persisted", S.asc == 0 and S.persists >= 1)
check("SCD40 restarted in periodic mode", S.running and not S.lp)
check("RX800 -> OK:F", rxl("RX800") == "OK:F")
ok, ver, _ = cs.parse_rx_reply(rxl("RX811"))
check("RX811 version_tuple == (1,0,1)", ok and cs.version_tuple(ver) == (1, 0, 1))
check("RX209 CO2 integer", rxl("RX209") == "OK:437")
check("RX201 temperature", rxl("RX201") == "OK:22.0")
check("RX210 humidity", rxl("RX210") == "OK:45.0")
ok, d, _ = cs.parse_rx_reply(rxl("RX501"))
kv = cs.parse_kv(d)
check("RX501 TYPE=CO2 and unlocked (status_is_locked False)",
      kv.get("TYPE") == "CO2" and cs.status_is_locked(d) is False)
check("RX803 chip ID normalises like the Cal Suite",
      cs.normalise_chip_id(cs.parse_rx_reply(rxl("RX803"))[1]) == "E66141040F2B5A28")
check("RX812 diagnostic key=value", cs.parse_kv(cs.parse_rx_reply(rxl("RX812"))[1]).get("TYPE") == "CO2")
check("RX205 not applicable", rxl("RX205") == "ERR:NA")
check("RX507 not applicable for CO2", rxl("RX507:CO2") == "ERR:NA")
check("RX514 not applicable", rxl("RX514:1") == "ERR:NA")
check("unknown command", rxl("RX999") == "ERR:UNKNOWN")
check("RX500 with no cal -> ERR:NOCAL", rxl("RX500") == "ERR:NOCAL")
check("RX802 needs setup mode", rxl("RX802:SN-1") == "ERR:NOT_SETUP")
check("RX511 outside cal mode", rxl("RX511:400") == "ERR:NOT_IN_CAL")
check("RX505 outside cal mode", rxl("RX505") == "ERR:NOT_IN_CAL")
check("RX808 bad time rejected", rxl("RX808:2026-13-40T99:00:00") == "ERR:BAD_VAL")

# ============================================================ 2. Setup worker sequence (as Cal Suite)
check("RX810:1", rxl("RX810:1") == "OK" and fw.setup_mode)
check("LED amber in setup", fw.led_state() == "amber")
check("RX808 time push", rxl("RX808:2026-12-22T10:15:30") == "OK" and fw.time_flag == 2)
check("clock set by RX808", fw.iso().startswith("2026-12-22T10:15"))
check("RX809:F", rxl("RX809:F") == "OK")
check("RX802:SN-0001", rxl("RX802:SN-0001") == "OK")
check("RX801 read back", rxl("RX801") == "OK:SN-0001")
check("RX503 enter cal", rxl("RX503") == "OK" and fw.cal_mode)
check("RX509 params", cs.parse_kv(cs.parse_rx_reply(rxl("RX509"))[1]).get("ASC") == "0")
check("RX510:TOFF:4.5", rxl("RX510:TOFF:4.5") == "OK" and abs(S.toff * 175 / 65535 - 4.5) < 0.01)
check("RX510 bad value", rxl("RX510:TOFF:99") == "ERR:BAD_VAL")
r = rxl("RX511:400")
check("RX511:400 -> OK:CORR=-37", r == "OK:CORR=-37")
fakes.Clock.ms += 10000
r = rxl("RX513:CO2:400")
kv = cs.parse_kv(cs.parse_rx_reply(r)[1])
check("RX513:CO2:400 -> MEASURED=403", kv.get("MEASURED") == "403")
avg = [cs.parse_rx_reply(rxl("RX209"))[1] for _ in range(5)]
check("RX209 after FRC within CO2 limit", all(cs.co2_within_limit(float(v), 400, cs.PASS_FAIL_DEFAULTS["CO2"]) for v in avg))
check("RX505 save", rxl("RX505") == "OK" and os.path.isfile("cal.json"))
check("RX504 exit", rxl("RX504") == "OK" and not fw.cal_mode)
ok, data, _ = cs.parse_rx_reply(rxl("RX500"))
recorded = {"type": "CO2", "id": "F", "serial": "SN-0001", "coefficients": {},
            "points": [{"reference": 400.0}, {"reference": 400.0}], "passed": True}
match, issues = cs.compare_caljson(recorded, data)
check("RX500 cal.json matches Cal Suite record (compare_caljson)", ok and match)
cal = json.loads(data)
check("cal.json point order FRC then VERIFY",
      [p["kind"] for p in cal["points"]] == ["FRC", "VERIFY"])
check("cal.json holds fw/date/chip/coefficients",
      cal["fw"] == "1.0.1" and cal["date"].startswith("2026-12-22") and
      cal["coefficients"]["frc_correction_ppm"] == -37 and cal["coefficients"]["temp_offset_c"] == 4.5)
check("RX501 CAL=1 RESULT=PASS", cs.parse_kv(cs.parse_rx_reply(rxl("RX501"))[1]).get("RESULT") == "PASS")

# ============================================================ 3. lock / unlock
check("RX804 bad format", rxl("RX804:XYZ") == "ERR:BADKEY")
check("RX804:<derived key> locks", rxl("RX804:" + KEY) == "OK")
ok, d, _ = cs.parse_rx_reply(rxl("RX501"))
check("RX501 LOCK=1 (status_is_locked True)", cs.status_is_locked(d) is True)
check("Ctrl-C disabled when locked", upy.kbd_intr_calls[-1] == -1)
check("watchdog started when locked", machine.WDT.created >= 1)
lockfile = open("lock.json").read()
check("lock.json holds a hash, not the key", KEY not in lockfile and "key_hash" in lockfile)
for c in ("RX802:X", "RX809:G", "RX503", "RX505", "RX511:400", "RX510:ASC:1", "RX807"):
    check(c + " refused when locked", rxl(c) == "ERR:LOCKED")
check("RX808 allowed when locked", rxl("RX808:2026-12-22T10:20:00") == "OK")
check("RX209 allowed when locked", rxl("RX209").startswith("OK:"))
check("RX805 wrong key", rxl("RX805:0000000000000000") == "ERR:BADKEY")
check("RX804 different key cannot re-lock", rxl("RX804:0000000000000000") == "ERR:BADKEY")
check("RX810:0", rxl("RX810:0") == "OK" and not fw.setup_mode)

# ============================================================ 4. reboot keeps lock + cal; corrupt cal.json fallback
S.toff = int(9.0 * 65535 / 175)          # simulate sensor EEPROM drift
fw = load_fw(fresh=False)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
boot(fw)
check("lock persists across reboot", fw.lock["locked"] and upy.kbd_intr_calls[-1] == -1)
check("boot re-applied TOFF from cal.json", abs(S.toff * 175 / 65535 - 4.5) < 0.01)
check("RX805 unlocks", rx("RX805:" + KEY.lower()) == "OK" and not fw.lock["locked"])
check("Ctrl-C re-enabled when unlocked", upy.kbd_intr_calls[-1] == 3)
rx("RX810:1")
rx("RX503")
rx("RX511:420")
fakes.Clock.ms += 6000
rx("RX513:CO2:420")
check("second RX505", rx("RX505") == "OK")
check("previous cal.json kept as cal.bak.json",
      json.load(open("cal.bak.json"))["points"][0]["reference"] == 400)
rx("RX504")
open("cal.json", "w").write("{corrupt")
fw = load_fw(fresh=False)
rx = lambda c: fw.run_command(c, "tcp")  # noqa: E731
boot(fw)
check("boot falls back to cal.bak.json", fw.cal_source == "cal.bak.json")
S.toff = 0
r = rx("RX506")
check("RX506 restores and re-applies TOFF", r.startswith("OK:RESTORED=") and abs(S.toff * 175 / 65535 - 4.5) < 0.01)

# ============================================================ 5. FRC failure, self-test, cal-mode LPM handling
rx("RX810:1")
rx("RX510:LPM:1")
check("low-power periodic selectable", S.lp)
rx("RX503")
check("cal mode forces normal periodic", not S.lp)
S.frc_fail = True
check("FRC 0xFFFF -> ERR:CAL_FAIL", rx("RX511:400") == "ERR:CAL_FAIL")
S.frc_fail = False
rx("RX504")
check("LPM restored after cal mode", S.lp)
rx("RX510:LPM:0")
check("RX512 comms check", cs.parse_kv(cs.parse_rx_reply(rx("RX512"))[1]).get("COMMS") == "OK")
check("RX512:FULL starts asynchronously", rx("RX512:FULL") == "OK:SELFTEST=STARTED;ETA=11")
fw.run_pending_selftest()
check("self-test result PASS", rx("RX509:SELFTEST") == "OK:PASS")

# ============================================================ 6. device log ring + RX200
rx("RX510:LOGINT:60")
check("log capacity 2 weeks at 60 s (capped 10080)", fw.log_cap == 10080)
rx("RX510:LOGINT:300")
check("log capacity 2 weeks at 300 s = 4032", fw.log_cap == 4032)
for i in range(4100):
    fw.log_append(1766400000 + i * 300, 2 if i % 2 else 1, 0, 400 + i % 50, 21.5, 45.25)
check("ring wraps at capacity", fw.log_count == 4032 and os.path.getsize("log.bin") == 4032 * 16)
r = rx("RX200")
check("RX200 header", cs.parse_kv(cs.parse_rx_reply(r)[1]).get("ROWS") == "4032")
r = rx("RX200:0:50")
rows = cs.parse_rx_reply(r)[1].split("|")
check("RX200 page of 50, oldest first after wrap",
      len(rows) == 50 and rows[0].split(",")[1] == str(1766400000 + 68 * 300))
check("RX200 page capped at 50", len(cs.parse_rx_reply(rx("RX200:0:500"))[1].split("|")) == 50)
check("log row carries synced/estimated flag", rows[0].split(",")[2] in ("1", "2"))
rx("RX510:LOGINT:600")
check("interval change keeps newest rows", fw.log_count == 2016 and
      fw.log_page(fw.log_count - 1, 1).split(",")[1] == str(1766400000 + 4099 * 300))

# ============================================================ 7. OTA
body = b"print('new fw')\n"
good = hashlib.sha256(body).hexdigest()
m2 = {"schema": 2, "packs": {"CO2": {"version": "1.0.2", "files": [
    {"name": "main.py", "url": "https://raw.githubusercontent.com/Stork-Solutions/x/main.py", "sha256": good}]}}}
old = {"CO2-F": {"latest_version": "1.0.2", "files": {"main.py": {
    "url": "https://raw.githubusercontent.com/YOUR-USERNAME/x/main.py", "sha256": good}}}}
check("schema-2 CO2 pack selected", fw.select_co2_pack(m2)[0] == "1.0.2")
v, files = fw.select_co2_pack(old)
check("old letter-keyed manifest fallback + URL repair",
      v == "1.0.2" and "Stork-Solutions" in files[0]["url"])
check("Cal Suite parses the same manifest the same way",
      cs.select_pack(cs.parse_firmware_manifest(m2), "CO2")[0]["version"] == "1.0.2")
check("missing pack reported", fw.select_co2_pack({"PH-D": {"files": {}}}) is None)
blank = json.loads(json.dumps(m2))
blank["packs"]["CO2"]["files"][0]["sha256"] = ""
check("blank SHA-256 refused", fw.ota_apply(blank, reboot=False) == "ERR:NO_SHA256")
evil = json.loads(json.dumps(m2))
evil["packs"]["CO2"]["files"][0]["name"] = "cal.json"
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
      fw.ota_apply(m2, reboot=False) == "ERR:SHA256" and open("main.py").read() == "print('old fw')\n"
      and not os.path.exists("main.py.new"))
served = [body]
check("OTA apply OK", fw.ota_apply(m2, reboot=False) == "OK:1.0.2")
check("new main.py in place, old in backup/", open("main.py", "rb").read() == body and
      open("backup/main.py").read() == "print('old fw')\n")
check("ota.json pending", json.load(open("ota.json"))["pending"] is True)
# run the installed boot.py guard 4 times (failed boots) -> rollback
bootpy = open("boot.py").read()
for i in range(4):
    try:
        exec(compile(bootpy, "boot.py", "exec"), {"__name__": "boot"})
    except fakes.Reset:
        pass
st = json.load(open("ota.json"))
check("boot.py rolled back after 3 failed boots",
      st.get("rolled_back") and not st["pending"] and open("main.py").read() == "print('old fw')\n")
fw.ota_state = {"pending": True}
fakes.Clock.ms += 61000
fw.boot_ms = 0
fw.ota_mark_healthy()
check("healthy run clears pending", json.load(open("ota.json"))["healthy"] is True)
check("UPDATE? offline -> ERR:NO_MANIFEST (one line)", fw.handle_command("UPDATE?") == "ERR:NO_MANIFEST")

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
FakeSys.stdin = FakeStdin("RX800\r\nRX811\n\nRX209\n")
fw.serial_poll()
lines = out.getvalue().split("\n")
check("serial: one reply line per command, no blank lines",
      lines[:3] == ["OK:F", "OK:1.0.1", "OK:" + str(fw.last_co2)] and lines[3] == "")
FakeSys.stdin = FakeStdin("\r\x03\x03")
try:
    fw.serial_poll()
    handed = False
except KeyboardInterrupt:
    handed = True
check("unlocked: Ctrl-C hands over to the REPL (raw-REPL upload)", handed)
fw.handle_command("RX804:" + KEY)
FakeSys.stdin = FakeStdin("\x03\x01RX800\n")
try:
    fw.serial_poll()
    handed = False
except KeyboardInterrupt:
    handed = True
check("locked: Ctrl-C/Ctrl-A ignored, commands still served", not handed and out.getvalue().endswith("OK:F\n"))
fw.handle_command("RX805:" + KEY)

# ============================================================ 9. real TCP socket on two ports + Cal Suite ModbusLink
ports = []
for _ in range(2):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    ports.append(s.getsockname()[1])
    s.close()
fw.TCP_PORTS = tuple(ports)
threading.Thread(target=fw.tcp_server, daemon=True).start()
real_time.sleep(0.3)
for p in ports:
    link = cs.ModbusLink()
    okc = link.connect_tcp("127.0.0.1", p, 1)
    r1 = link._ascii_cmd("RX800")
    r2 = link._ascii_cmd("RX501")
    r3 = link._ascii_cmd("RX209")
    check("TCP %d via Cal Suite ModbusLink: RX800/RX501/RX209" % (8888 if p == ports[0] else 8502),
          bool(okc) and r1 == "OK:F" and cs.parse_kv(cs.parse_rx_reply(r2)[1]).get("TYPE") == "CO2"
          and r3.startswith("OK:"))
    check("TCP client counted for white LED", fw.tcp_clients >= 1 and fw.led_state() in ("white", "amber"))
    link.disconnect()
fw._stop = True

check("every reply in the Cal Suite sequence is one line", all(one_line(r) for _c, r in replies))

failed = [n for n, ok in results if not ok]
print("\n%d/%d checks passed" % (len(results) - len(failed), len(results)))
sys.exit(1 if failed else 0)
