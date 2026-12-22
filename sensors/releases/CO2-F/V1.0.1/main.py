# Stork Aquatics CO2 Sensor F (Pico W RPI_PICO_W, MicroPython v1.29.0, Sensirion SCD40)
# Firmware V1.0.1 - "gold standard" template for the R2 sensor range.
# Protocol: one command per line "RXnnn[:arg[:arg]]", one reply line "OK[:data]" or "ERR:<code>".
# Commands accepted on TCP 8888 and 8502 (Wi-Fi / AP) and on USB serial (stdin).
# UNTESTED ON A REAL PICO - host-simulated only (see CO2_FW_V1.0.1_Change_Notes.md).
import os
import sys
import time
import machine
import network
import socket
import _thread
try:
    import ujson as json
except ImportError:
    import json
try:
    import ubinascii as binascii
except ImportError:
    import binascii
try:
    import hashlib
except ImportError:
    import uhashlib as hashlib
try:
    import micropython
except ImportError:
    micropython = None
try:
    import uselect as select
except ImportError:
    import select
from machine import Pin, PWM, I2C

FW_VERSION = "1.0.1"
MODEL = "CO2"
VARIANT = "SCD40-I2C"
DEFAULT_ID = "F"

I2C_ID, PIN_SDA, PIN_SCL, I2C_FREQ = 0, 0, 1, 100000
SCD40_ADDR = 0x62
TOFF_DEFAULT = 4.0
ASC_DEFAULT = 0

TCP_PORTS = (8888, 8502)
AP_SSID = "Sensor-F"
AP_PASSWORD = "sensor1234"
AP_IFCONFIG = ("192.168.4.1", "255.255.255.0", "192.168.4.1", "8.8.8.8")

MANIFEST_URL = ("https://raw.githubusercontent.com/Stork-Solutions/"
                "Aquatics-Monitor/main/sensors/latest/sensor_update.json")
REPO_OWNER = "Stork-Solutions"

SETTINGS_FILE = "settings.json"
WIFI_FILE = "wifi.json"
LOCK_FILE = "lock.json"
CAL_FILE = "cal.json"
CAL_BAK = "cal.bak.json"
TIME_FILE = "time.json"
OTA_FILE = "ota.json"
LOG_FILE = "log.bin"
PROTECTED = (SETTINGS_FILE, WIFI_FILE, LOCK_FILE, CAL_FILE, CAL_BAK, TIME_FILE,
             OTA_FILE, LOG_FILE, "boot.py")

LOG_DAYS = 14
LOG_MAX_ROWS = 10080
LOG_REC = 16          # <IIBBHhH: seq, epoch, flag, status, co2, t*100, rh*100
LOG_PAGE_MAX = 50
WDT_MS = 8000
HEALTHY_AFTER_MS = 60000
DEBUG = False

# Time flags per log row / RX501 TIME=
T_INVALID, T_ESTIMATED, T_SYNCED = 0, 1, 2


def dprint(*a):
    if DEBUG:
        print(*a)


# Console (Thonny shell) output. Boot progress is always printed; a live
# reading line follows every CONSOLE_EVERY_MS, but is muted for CONSOLE_QUIET_MS
# after any RX command arrives on USB so it never mixes with Cal Suite replies.
CONSOLE_EVERY_MS = 10000
CONSOLE_QUIET_MS = 60000
_usb_cmd_ms = None
_last_console = 0


def cprint(*a):
    try:
        print("[CO2-F]", *a)
    except Exception:
        pass


# ---------------------------------------------------------------- files
def load_json(path, default=None):
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return default


def save_json_atomic(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f)
        try:
            os.remove(path)
        except OSError:
            pass
        os.rename(tmp, path)
        return True
    except Exception as e:
        dprint("save failed", path, e)
        return False


def exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def copy_file(src, dst):
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            b = fi.read(1024)
            if not b:
                break
            fo.write(b)


def sha256_hex(data):
    h = hashlib.sha256()
    h.update(data)
    return binascii.hexlify(h.digest()).decode()


# ---------------------------------------------------------------- boot.py guard
# Installed by main.py. Runs before main.py on every boot: blocks Ctrl-C when
# locked, counts boots after an OTA swap, starts the watchdog so a crashing
# new main.py resets, and rolls back from backup/ after 3 failed boots.
BOOT_PY = """# Stork sensor boot guard (written by main.py - do not edit)
import os, machine
try:
    import ujson as json
except ImportError:
    import json
def _j(p):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return None
try:
    if (_j('lock.json') or {}).get('locked'):
        import micropython
        micropython.kbd_intr(-1)
except Exception:
    pass
try:
    _o = _j('ota.json') or {}
    if _o.get('pending'):
        _o['boots'] = int(_o.get('boots', 0)) + 1
        if _o['boots'] > 3:
            for _n in _o.get('files', []):
                try:
                    os.remove(_n)
                except OSError:
                    pass
                try:
                    os.rename('backup/' + _n.replace('/', '_'), _n)
                except OSError:
                    pass
            _o['pending'] = False
            _o['rolled_back'] = True
        with open('ota.json.tmp', 'w') as f:
            json.dump(_o, f)
        try:
            os.remove('ota.json')
        except OSError:
            pass
        os.rename('ota.json.tmp', 'ota.json')
        if _o.get('rolled_back') and not _o.get('pending'):
            machine.reset()
        machine.WDT(timeout=8000)
except Exception:
    pass
"""


def install_boot_guard():
    try:
        cur = None
        try:
            with open("boot.py", "r") as f:
                cur = f.read()
        except OSError:
            pass
        if cur != BOOT_PY:
            with open("boot.py.tmp", "w") as f:
                f.write(BOOT_PY)
            remove("boot.py")
            os.rename("boot.py.tmp", "boot.py")
    except Exception as e:
        dprint("boot guard", e)


# ---------------------------------------------------------------- state
settings = {}
lock = {"locked": False, "key_hash": ""}
setup_mode = False
cal_mode = False
cal_points = []
cal_saved_lpm = None
cal_data = None
cal_source = ""
tcp_clients = 0
led_mode = "connecting"
sensor_fault = False
last_co2 = last_temp = last_rh = None
last_sample_ms = None
sample_count = 0
last_frc = None
selftest = {"state": "NONE", "word": None, "pending": False}
time_flag = T_INVALID
boot_ms = 0
ota_state = {}
_wdt = None
_stop = False
_cmd_lock = _thread.allocate_lock()
_i2c_lock = _thread.allocate_lock()

SETTINGS_DEFAULTS = {"id": DEFAULT_ID, "serial": "", "log_interval": 300,
                     "lpm": 0, "asc": ASC_DEFAULT, "toff": TOFF_DEFAULT,
                     "alt": 0, "rhoff": 0.0, "debug": 0}


def load_settings():
    global settings, DEBUG
    s = load_json(SETTINGS_FILE, {}) or {}
    settings = dict(SETTINGS_DEFAULTS)
    if isinstance(s, dict):
        settings.update(s)
    DEBUG = bool(settings.get("debug"))


def save_settings():
    return save_json_atomic(SETTINGS_FILE, settings)


def load_lock():
    global lock
    d = load_json(LOCK_FILE, None)
    lock = {"locked": False, "key_hash": ""}
    if isinstance(d, dict):
        lock["locked"] = bool(d.get("locked"))
        lock["key_hash"] = str(d.get("key_hash", ""))
    apply_kbd_intr()


def apply_kbd_intr():
    if micropython is None:
        return
    try:
        micropython.kbd_intr(-1 if lock["locked"] else 3)
    except Exception:
        pass


def wdt_feed():
    if _wdt is not None:
        try:
            _wdt.feed()
        except Exception:
            pass


def wdt_start():
    global _wdt
    if _wdt is None:
        try:
            _wdt = machine.WDT(timeout=WDT_MS)
        except Exception as e:
            dprint("WDT", e)


def sleep_fed(ms):
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < ms:
        wdt_feed()
        time.sleep_ms(min(100, ms))


def acquire(lk):
    while not lk.acquire(0):
        wdt_feed()
        time.sleep_ms(5)


def chip_id():
    return binascii.hexlify(machine.unique_id()).decode().upper()


def key_hash(key):
    return sha256_hex((key.upper() + ":" + chip_id()).encode())


# ---------------------------------------------------------------- LED
PIN_LED_R, PIN_LED_G, PIN_LED_B = 13, 14, 15
LED_BRIGHTNESS = 0.25
WHITE_RED_TRIM = 0.65
COLOURS = {"off": (0, 0, 0), "red": (1, 0, 0), "green": (0, 1, 0),
           "blue": (0, 0, 1), "white": (WHITE_RED_TRIM, 1, 1),
           "magenta": (1, 0, 1), "amber": (1, 0.45, 0)}
_pwms = []


def led_init():
    for p in (PIN_LED_R, PIN_LED_G, PIN_LED_B):
        pwm = PWM(Pin(p, Pin.OUT, value=1))
        pwm.freq(1000)
        pwm.duty_u16(65535)
        _pwms.append(pwm)


def led_set(name, brightness=LED_BRIGHTNESS):
    if not _pwms:
        return
    for pwm, lvl in zip(_pwms, COLOURS.get(name, (0, 0, 0))):
        lvl = max(0.0, min(1.0, lvl * brightness))
        pwm.duty_u16(int(65535 - lvl * 65535))


def boot_sweep():
    for c in ("red", "green", "blue"):
        led_set(c)
        time.sleep_ms(330)
    led_set("off")


def led_state(now=None):
    """Colour the LED should show now (priority order as in the spec)."""
    now = time.ticks_ms() if now is None else now
    if sensor_fault:
        return "red" if (now // 125) % 2 == 0 else "off"
    if cal_mode or setup_mode:
        return "amber"
    if led_mode == "captive":
        return "magenta" if (now // 1000) % 2 == 0 else "off"
    if led_mode == "connecting":
        return "blue" if (now // 125) % 2 == 0 else "off"
    if led_mode == "lost":
        return "red" if (now // 1000) % 2 == 0 else "off"
    if tcp_clients > 0:
        return "white"
    return "blue"


def led_tick():
    led_set(led_state())


# ---------------------------------------------------------------- SCD40
def crc8(d):
    crc = 0xFF
    for b in d:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class SCD40:
    START_PERIODIC = 0x21B1
    START_LP = 0x21AC
    STOP_PERIODIC = 0x3F86
    DATA_READY = 0xE4B8
    READ_MEAS = 0xEC05
    SET_TOFF, GET_TOFF = 0x241D, 0x2318
    SET_ALT, GET_ALT = 0x2427, 0x2322
    SET_ASC, GET_ASC = 0x2416, 0x2313
    PERSIST = 0x3615
    FRC = 0x362F
    SELF_TEST = 0x3639
    SERIAL = 0x3682
    REINIT = 0x3646

    def __init__(self, i2c, addr=SCD40_ADDR):
        self.i2c, self.addr = i2c, addr
        self.running = False

    def _cmd(self, cmd, words=None):
        buf = bytearray([(cmd >> 8) & 0xFF, cmd & 0xFF])
        for w in (words or ()):
            hi, lo = (w >> 8) & 0xFF, w & 0xFF
            buf.extend((hi, lo, crc8(bytes((hi, lo)))))
        self.i2c.writeto(self.addr, buf)

    def _read(self, count):
        raw = self.i2c.readfrom(self.addr, count * 3)
        out = []
        for i in range(count):
            b0, b1, c = raw[i * 3], raw[i * 3 + 1], raw[i * 3 + 2]
            if crc8(bytes((b0, b1))) != c:
                raise OSError("crc")
            out.append((b0 << 8) | b1)
        return out

    def _get(self, cmd, n=1):
        self._cmd(cmd)
        time.sleep_ms(2)
        return self._read(n)

    def stop(self):
        try:
            self._cmd(self.STOP_PERIODIC)
        except OSError:
            pass
        self.running = False
        sleep_fed(500)

    def start(self, low_power=False):
        self._cmd(self.START_LP if low_power else self.START_PERIODIC)
        self.running = True
        time.sleep_ms(5)

    def reinit(self):
        self._cmd(self.REINIT)
        time.sleep_ms(30)

    def data_ready(self):
        return (self._get(self.DATA_READY)[0] & 0x07FF) != 0

    def read_measurement(self):
        co2, t, rh = self._get(self.READ_MEAS, 3)
        return co2, -45.0 + 175.0 * t / 65535.0, 100.0 * rh / 65535.0

    # Idle-only commands below
    def get_asc(self):
        return 1 if self._get(self.GET_ASC)[0] else 0

    def set_asc(self, on):
        self._cmd(self.SET_ASC, [1 if on else 0])
        time.sleep_ms(2)

    def get_temp_offset(self):
        return 175.0 * self._get(self.GET_TOFF)[0] / 65535.0

    def set_temp_offset(self, c):
        self._cmd(self.SET_TOFF, [int(c * 65535.0 / 175.0 + 0.5) & 0xFFFF])
        time.sleep_ms(2)

    def get_altitude(self):
        return self._get(self.GET_ALT)[0]

    def set_altitude(self, m):
        self._cmd(self.SET_ALT, [int(m) & 0xFFFF])
        time.sleep_ms(2)

    def persist(self):
        self._cmd(self.PERSIST)
        sleep_fed(800)

    def serial_number(self):
        w = self._get(self.SERIAL, 3)
        return "{:04X}{:04X}{:04X}".format(*w)

    def frc(self, ppm):
        self._cmd(self.FRC, [int(ppm) & 0xFFFF])
        sleep_fed(400)
        w = self._read(1)[0]
        if w == 0xFFFF:
            raise OSError("frc_failed")
        return w - 0x8000

    def self_test(self):
        self._cmd(self.SELF_TEST)
        sleep_fed(10000)
        return self._read(1)[0]


i2c = None
scd = None
sensor_serial = ""


def idle_op(fn):
    """Stop periodic measurement, run fn(), restart in the configured mode."""
    acquire(_i2c_lock)
    try:
        scd.stop()
        try:
            return fn()
        finally:
            scd.start(low_power=bool(settings.get("lpm")) and not cal_mode)
    finally:
        _i2c_lock.release()


def sensor_params_wanted():
    """Sensor-held parameters: cal.json wins, then settings, then defaults."""
    src = settings
    co = (cal_data or {}).get("coefficients") if cal_data else None
    if isinstance(co, dict):
        src = {"asc": co.get("asc", settings["asc"]),
               "toff": co.get("temp_offset_c", settings["toff"]),
               "alt": co.get("altitude_m", settings["alt"])}
    return int(src.get("asc", ASC_DEFAULT)), float(src.get("toff", TOFF_DEFAULT)), \
        int(src.get("alt", 0))


def apply_sensor_params(force=False):
    """Make the SCD40 EEPROM match cal.json/settings (the 'live cal' check)."""
    asc, toff, alt = sensor_params_wanted()

    def _do():
        changed = force
        if scd.get_asc() != asc:
            scd.set_asc(asc)
            changed = True
        if abs(scd.get_temp_offset() - toff) > 0.05:
            scd.set_temp_offset(toff)
            changed = True
        if scd.get_altitude() != alt:
            scd.set_altitude(alt)
            changed = True
        if changed:
            scd.persist()
        return changed
    return idle_op(_do)


def scd40_init():
    global i2c, scd, sensor_fault, sensor_serial
    try:
        if i2c is None:
            i2c = I2C(I2C_ID, sda=Pin(PIN_SDA), scl=Pin(PIN_SCL), freq=I2C_FREQ)
            scd = SCD40(i2c)
        if SCD40_ADDR not in i2c.scan():
            sensor_fault = True
            return False
        acquire(_i2c_lock)
        try:
            scd.stop()
            scd.reinit()
            sensor_serial = scd.serial_number()
        finally:
            _i2c_lock.release()
        apply_sensor_params()
        sensor_fault = False
        return True
    except Exception as e:
        dprint("SCD40 init", e)
        sensor_fault = True
        return False


_last_poll = 0


def sensor_poll(force=False):
    global last_co2, last_temp, last_rh, sensor_fault, _last_poll
    global last_sample_ms, sample_count
    if scd is None:
        return
    now = time.ticks_ms()
    if not force and time.ticks_diff(now, _last_poll) < 1000:
        return
    _last_poll = now
    if not _i2c_lock.acquire(0):
        return
    try:
        if not scd.running:
            return
        if scd.data_ready():
            co2, t, rh = scd.read_measurement()
            if co2:
                last_co2, last_temp, last_rh = co2, t, rh
                last_sample_ms = now
                sample_count += 1
                sensor_fault = False
        stale = 95000 if settings.get("lpm") and not cal_mode else 20000
        if time.ticks_diff(now, last_sample_ms if last_sample_ms is not None
                           else boot_ms) > stale:
            sensor_fault = True
    except Exception as e:
        dprint("SCD40 read", e)
        sensor_fault = True
        try:
            scd.stop()
            scd.reinit()
            scd.start(low_power=bool(settings.get("lpm")) and not cal_mode)
        except Exception:
            pass
    finally:
        _i2c_lock.release()


def temp_c():
    return None if last_temp is None else last_temp


def rh_pct():
    if last_rh is None:
        return None
    return max(0.0, min(100.0, last_rh + float(settings.get("rhoff", 0.0))))


def wait_fresh_sample(max_ms=7000):
    """Wait for a new SCD40 sample (polls the sensor itself, any thread)."""
    start = sample_count
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < max_ms:
        sensor_poll(force=True)
        if sample_count != start:
            return True
        sleep_fed(100)
    return False


def run_pending_selftest():
    if not selftest["pending"] or scd is None:
        return
    selftest["pending"] = False
    selftest["state"] = "RUNNING"
    try:
        w = idle_op(scd.self_test)
        selftest["word"] = w
        selftest["state"] = "PASS" if w == 0 else "FAIL"
    except Exception:
        selftest["state"] = "FAIL"


# ---------------------------------------------------------------- time
def now_epoch():
    return int(time.time())


def iso(epoch=None):
    t = time.localtime(now_epoch() if epoch is None else epoch)
    return "{:04d}-{:02d}-{:02d}T{:02d}:{:02d}:{:02d}".format(*t[:6])


def set_clock(y, mo, d, h, mi, s):
    wd = time.localtime(time.mktime((y, mo, d, h, mi, s, 0, 0)))[6]
    machine.RTC().datetime((y, mo, d, wd, h, mi, s, 0))


def parse_iso(text):
    t = text.strip().replace(" ", "T")
    date, _, clock = t.partition("T")
    y, mo, d = [int(x) for x in date.split("-")]
    parts = (clock.split(".")[0] or "0:0:0").split(":")
    h, mi, s = (int(parts[i]) if i < len(parts) else 0 for i in range(3))
    if not (2024 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31
            and 0 <= h < 24 and 0 <= mi < 60 and 0 <= s < 60):
        raise ValueError("range")
    return y, mo, d, h, mi, s


def save_time():
    save_json_atomic(TIME_FILE, {"epoch": now_epoch(), "flag": time_flag})


def time_boot():
    """RTC survives a soft reset; otherwise restore the last saved time."""
    global time_flag
    saved = load_json(TIME_FILE, {}) or {}
    last = int(saved.get("epoch", 0) or 0)
    if now_epoch() >= max(last, 1735689600):   # RTC still holds a plausible time
        time_flag = T_ESTIMATED
    elif last:
        t = time.localtime(last + 60)
        set_clock(*t[:6])
        time_flag = T_ESTIMATED
    else:
        time_flag = T_INVALID


def set_time_synced():
    global time_flag
    time_flag = T_SYNCED
    save_time()


def ntp_sync():
    try:
        import ntptime
        ntptime.settime()
        set_time_synced()
        return True
    except Exception as e:
        dprint("NTP", e)
        return False


# ---------------------------------------------------------------- device log ring
def log_capacity():
    iv = max(60, int(settings.get("log_interval", 300)))
    return min(LOG_MAX_ROWS, (LOG_DAYS * 86400 + iv - 1) // iv)


log_cap = 0
log_next_seq = 1
log_count = 0
_last_log_ms = None


def _pack(seq, epoch, flag, status, co2, t, rh):
    import struct
    return struct.pack("<IIBBHhH", seq, epoch & 0xFFFFFFFF, flag, status,
                       max(0, min(65535, int(co2 or 0))),
                       max(-32768, min(32767, int(round((t or 0) * 100)))),
                       max(0, min(65535, int(round((rh or 0) * 100)))))


def _unpack(b):
    import struct
    return struct.unpack("<IIBBHhH", b)


def _log_slot_seq(f, slot):
    f.seek(slot * LOG_REC)
    b = f.read(LOG_REC)
    return _unpack(b) if len(b) == LOG_REC else None


def _log_scan(cap):
    """Stream the ring once (no big lists): return (rows_used, highest seq)."""
    used = top = 0
    try:
        with open(LOG_FILE, "rb") as f:
            for slot in range(cap):
                b = f.read(LOG_REC)
                if len(b) < LOG_REC:
                    break
                seq = b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)
                if seq:
                    used += 1
                    if seq > top:
                        top = seq
                if slot % 512 == 0:
                    wdt_feed()
    except OSError:
        pass
    return used, top


def log_init(migrate=True):
    """Open/size the ring.  On a capacity change copy the newest rows across
    one at a time (the Pico W cannot hold two weeks of rows in RAM)."""
    global log_cap, log_next_seq, log_count
    cap = log_capacity()
    size = 0
    try:
        size = os.stat(LOG_FILE)[6]
    except OSError:
        pass
    if size and size % LOG_REC == 0 and size // LOG_REC == cap:
        used, top = _log_scan(cap)
        log_cap, log_count, log_next_seq = cap, min(used, cap), top + 1
        return
    old_cap = size // LOG_REC if size % LOG_REC == 0 else 0
    used, top = _log_scan(old_cap) if (migrate and old_cap) else (0, 0)
    keep = min(used, cap)
    tmp = LOG_FILE + ".new"
    blank = bytes(LOG_REC)
    with open(tmp, "wb") as f:
        for i in range(cap):
            f.write(blank)
            if i % 256 == 0:
                wdt_feed()
    if keep:
        with open(LOG_FILE, "rb") as src, open(tmp, "r+b") as dst:
            for seq in range(top - keep + 1, top + 1):
                src.seek(((seq - 1) % old_cap) * LOG_REC)
                b = src.read(LOG_REC)
                if len(b) == LOG_REC and _unpack(b)[0] == seq:
                    dst.seek(((seq - 1) % cap) * LOG_REC)
                    dst.write(b)          # raw copy - no re-scaling
    remove(LOG_FILE)
    os.rename(tmp, LOG_FILE)
    log_cap, log_count, log_next_seq = cap, keep, (top + 1 if keep else 1)


def log_append(epoch, flag, status, co2, t, rh):
    global log_next_seq, log_count
    seq = log_next_seq
    with open(LOG_FILE, "r+b") as f:
        f.seek(((seq - 1) % log_cap) * LOG_REC)
        f.write(_pack(seq, epoch, flag, status, co2, t, rh))
    log_next_seq += 1
    log_count = min(log_cap, log_count + 1)


def log_tick():
    global _last_log_ms
    now = time.ticks_ms()
    iv = max(60, int(settings.get("log_interval", 300))) * 1000
    if _last_log_ms is None:
        _last_log_ms = now
        return
    if time.ticks_diff(now, _last_log_ms) < iv:
        return
    _last_log_ms = now
    status = (1 if sensor_fault else 0) | (2 if cal_mode else 0)
    try:
        log_append(now_epoch(), time_flag, status, last_co2, temp_c(), rh_pct())
    except Exception as e:
        dprint("log", e)


def log_page(start, count):
    """Rows start..start+count-1, oldest first (index 0 = oldest held row)."""
    count = max(0, min(LOG_PAGE_MAX, count))
    oldest = log_next_seq - log_count
    out = []
    try:
        with open(LOG_FILE, "rb") as f:
            for i in range(start, min(start + count, log_count)):
                seq = oldest + i
                r = _log_slot_seq(f, (seq - 1) % log_cap)
                if not r or r[0] != seq:
                    continue
                out.append("{},{},{},{},{:.2f},{:.2f},{}".format(
                    i, r[1], r[2], r[4], r[5] / 100.0, r[6] / 100.0, r[3]))
    except OSError:
        pass
    return "|".join(out)


# ---------------------------------------------------------------- cal.json
def cal_valid(d):
    return isinstance(d, dict) and d.get("type") == MODEL and \
        isinstance(d.get("points"), list) and isinstance(d.get("coefficients"), dict)


def cal_load_boot():
    """Load cal.json, falling back to cal.bak.json if missing/corrupt."""
    global cal_data, cal_source
    for path in (CAL_FILE, CAL_BAK):
        d = load_json(path, None)
        if cal_valid(d):
            cal_data, cal_source = d, path
            return path
    cal_data, cal_source = None, ""
    return None


def co2_band(ref):
    return max(50.0, abs(float(ref)) * 0.05)


def cal_build():
    frc_pts = [p for p in cal_points if p.get("kind") == "FRC"]
    ver_pts = [p for p in cal_points if p.get("kind") == "VERIFY"]
    passed = bool(frc_pts) and all(p.get("ok") for p in frc_pts) and \
        bool(ver_pts) and all(p.get("ok") for p in ver_pts)
    asc, toff, alt = int(settings["asc"]), float(settings["toff"]), int(settings["alt"])
    return {"type": MODEL, "id": settings["id"], "serial": settings["serial"],
            "fw": FW_VERSION, "date": iso(), "time_valid": time_flag,
            "chip_id": chip_id(), "sensor_serial": sensor_serial,
            "points": list(cal_points),
            "coefficients": {"frc_correction_ppm": last_frc, "temp_offset_c": toff,
                             "asc": asc, "altitude_m": alt,
                             "rh_offset": float(settings.get("rhoff", 0.0))},
            "pass": passed, "reference_instruments": [],
            "limits": {"verify_ppm": 50.0, "verify_pct": 5.0}}


def cal_write(data):
    """Back up the previous cal.json, then write atomically (.tmp -> rename)."""
    global cal_data, cal_source
    tmp = CAL_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    if not cal_valid(load_json(tmp, None)):
        remove(tmp)
        raise OSError("verify")
    if exists(CAL_FILE):
        remove(CAL_BAK)
        os.rename(CAL_FILE, CAL_BAK)
    os.rename(tmp, CAL_FILE)
    cal_data, cal_source = data, CAL_FILE


# ---------------------------------------------------------------- OTA
def fix_url(u):
    return (u or "").replace("YOUR-USERNAME", REPO_OWNER)


def version_tuple(v):
    out = []
    for part in str(v or "").strip().lstrip("vV").split("."):
        d = ""
        for ch in part:
            if ch.isdigit():
                d += ch
            else:
                break
        out.append(int(d) if d else 0)
    return tuple(out) or (0,)


def select_co2_pack(manifest):
    """Schema 2 packs['CO2'] or old letter-keyed 'CO2-*' entry -> (version, files)."""
    if not isinstance(manifest, dict):
        return None
    entry = None
    if isinstance(manifest.get("packs"), dict):
        for k, p in manifest["packs"].items():
            if str(k).upper().startswith("CO2") and isinstance(p, dict):
                entry = p
                break
    else:
        for k, p in manifest.items():
            if str(k).upper().startswith("CO2") and isinstance(p, dict) and "files" in p:
                entry = p
                break
    if entry is None:
        return None
    ver = str(entry.get("version") or entry.get("latest_version") or "").strip()
    files = []
    raw = entry.get("files")
    if isinstance(raw, dict):
        raw = [dict(m if isinstance(m, dict) else {"url": str(m)}, name=n)
               for n, m in raw.items()]
    for m in raw or []:
        if isinstance(m, dict) and m.get("name"):
            files.append({"name": str(m["name"]), "url": fix_url(m.get("url")),
                          "sha256": str(m.get("sha256", "")).strip().lower()})
    return ver, files


def ota_name_ok(name):
    if name in PROTECTED or name.startswith("/") or ".." in name:
        return False
    if not (name.endswith(".py") or name.endswith(".mpy")):
        return False
    for ch in name:
        if not (ch.isalpha() or ch.isdigit() or ch in "_-./"):
            return False
    return True


def ota_validate(files):
    if not files:
        return "NO_FILES"
    for f in files:
        if not ota_name_ok(f["name"]):
            return "BAD_NAME"
        if len(f["sha256"]) != 64:
            return "NO_SHA256"
        if not f["url"].startswith("https://"):
            return "BAD_URL"
    return ""


def http_get(url, path=None, timeout=10):
    """HTTP/1.0 GET (no chunked encoding). Returns body bytes, or the
    SHA-256 hex of the body when streaming into *path*."""
    try:
        import ssl
    except ImportError:
        import ussl as ssl
    proto, rest = url.split("://", 1)
    host, _, p = rest.partition("/")
    port = 443 if proto == "https" else 80
    addr = socket.getaddrinfo(host, port)[0][-1]
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect(addr)
        if proto == "https":
            s = ssl.wrap_socket(s, server_hostname=host)
        s.write(("GET /{} HTTP/1.0\r\nHost: {}\r\nUser-Agent: Stork-Sensor\r\n\r\n"
                 .format(p, host)).encode())
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            c = s.read(256)
            if not c:
                break
            hdr += c
            wdt_feed()
        head, _, body = hdr.partition(b"\r\n\r\n")
        if b" 200 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise OSError("HTTP " + head.split(b"\r\n", 1)[0].decode())
        if path is None:
            data = body
            while True:
                c = s.read(1024)
                if not c:
                    break
                data += c
                wdt_feed()
            return data
        h = hashlib.sha256()
        with open(path, "wb") as f:
            while body:
                f.write(body)
                h.update(body)
                wdt_feed()
                body = s.read(1024)
        return binascii.hexlify(h.digest()).decode()
    finally:
        try:
            s.close()
        except Exception:
            pass


def fetch_manifest():
    return json.loads(http_get(MANIFEST_URL))


def ota_check():
    try:
        pk = select_co2_pack(fetch_manifest())
    except Exception:
        return "ERR:NO_MANIFEST"
    if not pk:
        return "ERR:NO_PACK"
    ver, _files = pk
    if version_tuple(ver) > version_tuple(FW_VERSION):
        return "AVAILABLE " + ver
    return "NONE"


def ota_apply(manifest=None, reboot=True):
    """Download to .new (SHA-256 mandatory), back up to backup/, swap,
    set ota.json pending (boot.py rolls back after 3 failed boots)."""
    try:
        pk = select_co2_pack(manifest if manifest is not None else fetch_manifest())
    except Exception:
        return "ERR:NO_MANIFEST"
    if not pk:
        return "ERR:NO_PACK"
    ver, files = pk
    if version_tuple(ver) <= version_tuple(FW_VERSION):
        return "ERR:UP_TO_DATE"
    bad = ota_validate(files)
    if bad:
        return "ERR:" + bad
    for f in files:
        try:
            got = http_get(f["url"], f["name"] + ".new", timeout=15)
        except Exception:
            got = ""
        if got != f["sha256"]:
            for g in files:
                remove(g["name"] + ".new")
            return "ERR:SHA256" if got else "ERR:DOWNLOAD"
    try:
        os.mkdir("backup")
    except OSError:
        pass
    for f in files:
        if exists(f["name"]):
            copy_file(f["name"], "backup/" + f["name"].replace("/", "_"))
    save_json_atomic(OTA_FILE, {"pending": True, "boots": 0, "from": FW_VERSION,
                                "to": ver, "files": [f["name"] for f in files]})
    for f in files:
        remove(f["name"])
        os.rename(f["name"] + ".new", f["name"])
    if reboot:
        time.sleep_ms(300)
        machine.reset()
    return "OK:" + ver


def ota_boot():
    global ota_state
    ota_state = load_json(OTA_FILE, {}) or {}


def ota_mark_healthy():
    if ota_state.get("pending") and time.ticks_diff(time.ticks_ms(), boot_ms) > HEALTHY_AFTER_MS:
        ota_state["pending"] = False
        ota_state["healthy"] = True
        save_json_atomic(OTA_FILE, ota_state)


# ---------------------------------------------------------------- command dispatcher
REBOOT_REPLIES = {}


def schedule_reset(delay_ms=500):
    REBOOT_REPLIES["at"] = time.ticks_add(time.ticks_ms(), delay_ms)


def fmt(v, nd=1):
    return ("{:." + str(nd) + "f}").format(v)


def status_kv():
    last = (cal_data or {}).get("date", "") if cal_data else ""
    res = ("PASS" if cal_data.get("pass") else "FAIL") if cal_data else "NONE"
    return ("LOCK={};TYPE={};ID={};SN={};FW={};SETUP={};CALMODE={};CAL={};LAST={};"
            "RESULT={};TIME={};KEYSET={}").format(
        int(lock["locked"]), MODEL, settings["id"], settings["serial"], FW_VERSION,
        int(setup_mode), int(cal_mode), 1 if cal_data else 0, last, res, time_flag,
        1 if lock["key_hash"] else 0)


def params_kv():
    return ("ASC={};TOFF={};ALT={};LPM={};LOGINT={};RHOFF={};FRC={};SENSOR_SN={};"
            "DEBUG={}").format(settings["asc"], settings["toff"], settings["alt"],
                               settings["lpm"], settings["log_interval"],
                               settings["rhoff"], "" if last_frc is None else last_frc,
                               sensor_serial, settings["debug"])


def _need_reading():
    if last_co2 is None:
        return "ERR:NOT_READY"
    return None


def cmd_set_param(key, val):
    global DEBUG
    try:
        if key == "ASC":
            v = int(val)
            if v not in (0, 1):
                return "ERR:BAD_VAL"
            idle_op(lambda: (scd.set_asc(v), scd.persist()))
            settings["asc"] = v
        elif key == "TOFF":
            v = float(val)
            if not 0.0 <= v <= 20.0:
                return "ERR:BAD_VAL"
            idle_op(lambda: (scd.set_temp_offset(v), scd.persist()))
            settings["toff"] = v
        elif key == "ALT":
            v = int(val)
            if not 0 <= v <= 3000:
                return "ERR:BAD_VAL"
            idle_op(lambda: (scd.set_altitude(v), scd.persist()))
            settings["alt"] = v
        elif key == "LPM":
            v = int(val)
            if v not in (0, 1):
                return "ERR:BAD_VAL"
            settings["lpm"] = v
            if scd is not None:
                idle_op(lambda: None)
        elif key == "LOGINT":
            v = int(val)
            if not 60 <= v <= 3600:
                return "ERR:BAD_VAL"
            settings["log_interval"] = v
            save_settings()
            log_init()
        elif key == "RHOFF":
            v = float(val)
            if not -10.0 <= v <= 10.0:
                return "ERR:BAD_VAL"
            settings["rhoff"] = v
        elif key == "DEBUG":
            v = int(val)
            settings["debug"] = 1 if v else 0
            DEBUG = bool(v)
        else:
            return "ERR:BAD_KEY"
    except ValueError:
        return "ERR:BAD_VAL"
    except Exception:
        return "ERR:NO_SENSOR"
    save_settings()
    return "OK"


def handle_command(line, src="tcp"):
    """Parse one command line and return exactly one reply line (no newline)."""
    global setup_mode, cal_mode, cal_points, cal_saved_lpm, last_frc, cal_data
    cmd = line.strip()
    if not cmd:
        return None
    if cmd.lower() == "r":
        schedule_reset()
        return "OK:REBOOTING"
    if cmd == "UPDATE?":
        return ota_check()
    if cmd == "UPDATE":
        REBOOT_REPLIES["ota"] = True
        return "UPDATING"
    if cmd == "RX245":        # legacy (FW 1.0.0) identity: ID + version
        return settings["id"] + FW_VERSION
    code, _, arg = cmd.partition(":")
    code = code.upper()
    args = arg.split(":") if arg else []
    locked = lock["locked"]
    unlocked_only = ("RX802", "RX809", "RX503", "RX505", "RX510", "RX511", "RX807")
    if locked and code in unlocked_only:
        return "ERR:LOCKED"

    # ---- readings
    if code == "RX201":
        return _need_reading() or "OK:" + fmt(temp_c())
    if code == "RX209":
        return _need_reading() or "OK:" + str(int(last_co2))
    if code == "RX210":
        return _need_reading() or "OK:" + fmt(rh_pct())
    if code in ("RX203", "RX205", "RX206", "RX207", "RX208"):
        return "ERR:NA"
    if code == "RX200":
        if not args:
            return "OK:ROWS={};CAP={};INT={};NEXT={}".format(
                log_count, log_cap, settings["log_interval"], log_next_seq)
        if args[0].upper() == "CLEAR":
            if locked or not setup_mode:
                return "ERR:LOCKED" if locked else "ERR:NOT_SETUP"
            remove(LOG_FILE)
            log_init(migrate=False)
            return "OK"
        try:
            start = int(args[0])
            count = int(args[1]) if len(args) > 1 else LOG_PAGE_MAX
        except ValueError:
            return "ERR:BAD_VAL"
        if start < 0:
            return "ERR:BAD_VAL"
        return "OK:" + log_page(start, count)

    # ---- system
    if code == "RX800":
        return "OK:" + settings["id"]
    if code == "RX801":
        return "OK:" + settings["serial"]
    if code == "RX802":
        if not setup_mode:
            return "ERR:NOT_SETUP"
        sn = arg.strip()
        if not sn or len(sn) > 32 or ";" in sn or "=" in sn:
            return "ERR:BAD_VAL"
        settings["serial"] = sn
        save_settings()
        return "OK"
    if code == "RX803":
        return "OK:" + chip_id()
    if code in ("RX804", "RX805"):
        key = arg.strip().upper()
        if len(key) != 16 or any(c not in "0123456789ABCDEF" for c in key):
            return "ERR:BADKEY"
        h = key_hash(key)
        if code == "RX804":
            if lock["key_hash"] and lock["key_hash"] != h:
                return "ERR:BADKEY"
            if cal_mode:
                return "ERR:IN_CAL"
            lock["key_hash"] = h       # first lock enrols the per-unit key (hash only)
            lock["locked"] = True
        else:
            if not lock["key_hash"] or lock["key_hash"] != h:
                return "ERR:BADKEY"
            lock["locked"] = False
        if not save_json_atomic(LOCK_FILE, lock):
            return "ERR:FS"
        apply_kbd_intr()
        if lock["locked"]:
            wdt_start()
        return "OK"
    if code == "RX806":
        remove(WIFI_FILE)
        schedule_reset()
        return "OK:REBOOTING"
    if code == "RX807":
        remove(SETTINGS_FILE)
        schedule_reset()
        return "OK:REBOOTING"
    if code == "RX808":
        try:
            set_clock(*parse_iso(arg))
        except Exception:
            return "ERR:BAD_VAL"
        set_time_synced()
        return "OK"
    if code == "RX809":
        if not setup_mode:
            return "ERR:NOT_SETUP"
        v = arg.strip().upper()
        if len(v) != 1 or not ("A" <= v <= "Z"):
            return "ERR:BAD_VAL"
        settings["id"] = v
        save_settings()
        return "OK"
    if code == "RX810":
        if arg.strip() not in ("0", "1"):
            return "ERR:BAD_VAL"
        setup_mode = arg.strip() == "1"
        return "OK"
    if code == "RX811":
        return "OK:" + FW_VERSION
    if code == "RX812":
        try:
            free = __import__("gc").mem_free()
        except Exception:
            free = -1
        age = "" if last_sample_ms is None else \
            time.ticks_diff(time.ticks_ms(), last_sample_ms) // 1000
        return ("OK:TYPE={};CO2={};T={};RH={};AGE={};FAULT={};LPM={};UP={};MEM={};"
                "LOG={}/{};TIME={};NOW={};CALSRC={};OTA={};WIFI={}").format(
            MODEL, "" if last_co2 is None else int(last_co2),
            "" if last_temp is None else fmt(temp_c()),
            "" if last_rh is None else fmt(rh_pct()), age, int(sensor_fault),
            settings["lpm"], time.ticks_diff(time.ticks_ms(), boot_ms) // 1000, free,
            log_count, log_cap, time_flag, iso(), cal_source or "NONE",
            "PENDING" if ota_state.get("pending") else
            ("ROLLED_BACK" if ota_state.get("rolled_back") else "OK"), led_mode)

    # ---- calibration
    if code == "RX500":
        if not cal_data:
            return "ERR:NOCAL"
        return "OK:" + json.dumps(cal_data)
    if code == "RX501":
        return "OK:" + status_kv()
    if code == "RX502":
        if last_co2 is None:
            return "ERR:NOT_READY"
        return "OK:CO2={};T={};RH={};SAMPLES={}".format(
            int(last_co2), fmt(last_temp, 2), fmt(last_rh, 2), sample_count)
    if code == "RX503":
        if scd is None or sensor_fault:
            return "ERR:NO_SENSOR"
        cal_points = []
        if not cal_mode:
            cal_saved_lpm = settings.get("lpm")
            cal_mode = True
            if cal_saved_lpm:
                idle_op(lambda: None)       # restart in normal periodic mode
        return "OK"
    if code == "RX504":
        was = cal_mode
        cal_mode = False
        cal_points = []
        if was and cal_saved_lpm and scd is not None:
            idle_op(lambda: None)
        return "OK"
    if code == "RX505":
        if not cal_mode:
            return "ERR:NOT_IN_CAL"
        if not cal_points:
            return "ERR:NO_POINTS"
        try:
            idle_op(scd.persist)
            cal_write(cal_build())
        except Exception:
            return "ERR:FS"
        return "OK"
    if code == "RX506":
        d = load_json(CAL_FILE, None)
        if not cal_valid(d):
            d = load_json(CAL_BAK, None)
            if not cal_valid(d):
                return "ERR:NOCAL"
        cal_data = d
        co = d["coefficients"]
        for k, ck in (("asc", "asc"), ("toff", "temp_offset_c"), ("alt", "altitude_m"),
                      ("rhoff", "rh_offset")):
            if co.get(ck) is not None:
                settings[k] = co[ck]
        save_settings()
        try:
            apply_sensor_params(force=True)
        except Exception:
            return "ERR:NO_SENSOR"
        return "OK:RESTORED=" + str(d.get("date", ""))
    if code in ("RX507", "RX508", "RX514", "RX515", "RX516"):
        return "ERR:NA"
    if code == "RX509":
        kv = params_kv()
        if not args:
            return "OK:" + kv
        want = args[0].upper()
        if want == "SELFTEST":
            return "OK:" + selftest["state"]
        for part in kv.split(";"):
            k, _, v = part.partition("=")
            if k == want:
                return "OK:" + v
        return "ERR:BAD_KEY"
    if code == "RX510":
        if not (setup_mode or cal_mode):
            return "ERR:NOT_SETUP"
        if len(args) < 2:
            return "ERR:BAD_VAL"
        return cmd_set_param(args[0].upper(), args[1])
    if code == "RX511":
        if not cal_mode:
            return "ERR:NOT_IN_CAL"
        try:
            ppm = int(float(args[0])) if args else 400
        except ValueError:
            return "ERR:BAD_VAL"
        if not 350 <= ppm <= 2000:
            return "ERR:BAD_VAL"
        if scd is None:
            return "ERR:NO_SENSOR"
        before = last_co2
        try:
            corr = idle_op(lambda: scd.frc(ppm))
        except Exception:
            cal_points.append({"kind": "FRC", "reference": ppm, "raw": before,
                               "result": None, "ok": False, "time": iso()})
            return "ERR:CAL_FAIL"
        last_frc = corr
        cal_points.append({"kind": "FRC", "reference": ppm, "raw": before,
                           "result": corr, "ok": True, "time": iso()})
        return "OK:CORR={}".format(corr)
    if code == "RX512":
        if args and args[0].upper() == "FULL":
            if selftest["state"] == "RUNNING" or selftest["pending"]:
                return "OK:SELFTEST=RUNNING"
            selftest["pending"] = True
            selftest["state"] = "RUNNING"
            return "OK:SELFTEST=STARTED;ETA=11"
        if scd is None:
            return "ERR:NO_SENSOR"
        try:
            found = SCD40_ADDR in i2c.scan()
        except Exception:
            found = False
        if not found:
            return "ERR:NO_SENSOR"
        return "OK:COMMS=OK;SENSOR_SN={};FAULT={};SELFTEST={}".format(
            sensor_serial, int(sensor_fault), selftest["state"])
    if code == "RX513":
        if len(args) < 2 or args[0].upper() != "CO2":
            return "ERR:BAD_CH"
        try:
            ref = float(args[1])
        except ValueError:
            return "ERR:BAD_VAL"
        if not wait_fresh_sample() and last_co2 is None:
            return "ERR:NOT_READY"
        meas = int(last_co2)
        ok = abs(meas - ref) <= co2_band(ref)
        if cal_mode:
            cal_points.append({"kind": "VERIFY", "reference": ref, "raw": meas,
                               "result": meas - ref, "ok": ok, "time": iso()})
        return "OK:MEASURED={};RESULT={}".format(meas, "PASS" if ok else "FAIL")
    return "ERR:UNKNOWN"


def run_command(line, src):
    """Serialised command execution shared by the TCP thread and USB serial."""
    acquire(_cmd_lock)
    try:
        try:
            return handle_command(line, src)
        except Exception as e:
            dprint("cmd error", e)
            return "ERR:INTERNAL"
    finally:
        _cmd_lock.release()


def after_reply():
    """Act on reboot / OTA requests once the reply has been sent."""
    if REBOOT_REPLIES.pop("ota", False):
        r = ota_apply()
        dprint("OTA", r)
    if "at" in REBOOT_REPLIES:
        time.sleep_ms(300)
        machine.reset()


# ---------------------------------------------------------------- USB serial
_ser_buf = ""
_ser_poll = None


def serial_init():
    global _ser_poll
    try:
        _ser_poll = select.poll()
        _ser_poll.register(sys.stdin, select.POLLIN)
    except Exception:
        _ser_poll = None


def serial_poll():
    global _ser_buf, _usb_cmd_ms
    if _ser_poll is None:
        return
    n = 0
    while n < 256 and _ser_poll.poll(0):
        ch = sys.stdin.read(1)
        n += 1
        if not ch:
            break
        if ch in ("\x03", "\x01"):
            if not lock["locked"]:
                raise KeyboardInterrupt   # hand over to the REPL (raw-REPL upload)
            _ser_buf = ""
            continue
        if ch in ("\r", "\n"):
            line, _ser_buf = _ser_buf, ""
            if line.strip():
                _usb_cmd_ms = time.ticks_ms()
                reply = run_command(line, "usb")
                if reply is not None:
                    sys.stdout.write(reply + "\n")
                after_reply()
            continue
        if len(_ser_buf) < 256:
            _ser_buf += ch


# ---------------------------------------------------------------- TCP server
def tcp_server():
    global tcp_clients
    listeners = []
    for port in TCP_PORTS:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(socket.getaddrinfo("0.0.0.0", port)[0][-1])
            s.listen(2)
            listeners.append(s)
        except Exception as e:
            dprint("bind", port, e)
    poller = select.poll()
    for s in listeners:
        poller.register(s, select.POLLIN)
    clients = {}
    fdmap = {}

    def _track(o):
        try:
            fdmap[o.fileno()] = o
        except Exception:
            pass
    for s in listeners:
        _track(s)
    while not _stop:
        try:
            events = poller.poll(250)
        except Exception:
            events = []
        for sock, ev in events:
            if isinstance(sock, int):          # CPython poll returns fds
                sock = fdmap.get(sock)
            if sock in listeners:
                try:
                    conn, _addr = sock.accept()
                except Exception:
                    continue
                if len(clients) >= 3:
                    old = next(iter(clients))
                    poller.unregister(old)
                    clients.pop(old)
                    try:
                        old.close()
                    except Exception:
                        pass
                conn.setblocking(False)
                clients[conn] = b""
                _track(conn)
                poller.register(conn, select.POLLIN)
                continue
            if sock not in clients:
                continue
            data = b""
            try:
                data = sock.recv(512)
            except Exception:
                data = b""
            if not data or ev & (select.POLLHUP | select.POLLERR):
                poller.unregister(sock)
                clients.pop(sock, None)
                try:
                    sock.close()
                except Exception:
                    pass
                continue
            buf = clients[sock] + data.replace(b"\r", b"\n")
            while b"\n" in buf:
                raw, _, buf = buf.partition(b"\n")
                try:
                    line = raw.decode()
                except Exception:
                    line = ""
                reply = run_command(line, "tcp") if line.strip() else None
                if reply is not None:
                    try:
                        sock.setblocking(True)
                        sock.send((reply + "\n").encode())
                        sock.setblocking(False)
                    except Exception:
                        pass
                    if REBOOT_REPLIES:
                        try:
                            sock.close()
                        except Exception:
                            pass
                        after_reply()
            clients[sock] = buf[-512:]
        tcp_clients = len(clients)
    for s in listeners + list(clients):
        try:
            s.close()
        except Exception:
            pass


def tcp_thread():
    try:
        tcp_server()
    except Exception as e:
        dprint("tcp thread", e)


# ---------------------------------------------------------------- Wi-Fi / HTTP
def _dec(b):
    try:
        return b.decode()
    except Exception:
        return "".join(chr(x) for x in b if x < 128)


def urldecode(s):
    s = s.replace("+", " ")
    out = bytearray()
    bs = s.encode()
    i = 0
    while i < len(bs):
        if bs[i] == 37 and i + 2 < len(bs):
            try:
                out.append(int(bs[i + 1:i + 3].decode(), 16))
                i += 3
                continue
            except Exception:
                pass
        out.append(bs[i])
        i += 1
    return _dec(bytes(out))


def parse_form(body):
    out = {}
    for pair in _dec(body).split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip()] = urldecode(v.strip())
    return out


def page_html(configured):
    if not configured:
        return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Sensor F - Wi-Fi Setup</title></head><body style='font-family:sans-serif'>"
                "<h2>Sensor F - Wi-Fi Setup</h2><form method='POST' action='/'>"
                "<p><input name='ssid' placeholder='SSID'></p>"
                "<p><input name='password' type='password' placeholder='Password'></p>"
                "<p>Log interval (minutes): <input name='logmin' value='{}' size='4'></p>"
                "<button type='submit'>Connect</button></form>"
                "<p>The sensor reboots after saving.</p></body></html>"
                ).format(int(settings.get("log_interval", 300)) // 60)
    sta = network.WLAN(network.STA_IF)
    ip = sta.ifconfig()[0] if sta.isconnected() else "0.0.0.0"
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Sensor F</title></head><body style='font-family:sans-serif'>"
            "<h2>Sensor {} - CO2</h2><p>FW {} | IP {}</p><p>CO2: {} ppm</p>"
            "<p>Temperature: {} &deg;C</p><p>Humidity: {} %RH</p>"
            "<form method='POST' action='/factory_reset' onsubmit=\"return confirm('Reset Wi-Fi?');\">"
            "<button>Reset to Captive Mode</button></form></body></html>").format(
        settings["id"], FW_VERSION, ip, "--" if last_co2 is None else int(last_co2),
        "--" if last_temp is None else fmt(temp_c()),
        "--" if last_rh is None else fmt(rh_pct()))


def http_open():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(socket.getaddrinfo("0.0.0.0", 80)[0][-1])
    s.listen(3)
    s.settimeout(0)
    return s


def http_service(s):
    try:
        cl, _addr = s.accept()
    except OSError:
        return
    try:
        cl.settimeout(3)
        req = b""
        while b"\r\n\r\n" not in req and len(req) < 4096:
            c = cl.recv(256)
            if not c:
                break
            req += c
        head, _, body = req.partition(b"\r\n\r\n")
        first = _dec(head.split(b"\r\n", 1)[0]).split()
        method = first[0] if first else ""
        path = first[1] if len(first) > 1 else "/"
        low = head.lower()
        i = low.find(b"content-length:")
        if i >= 0:
            n = int(low[i:].split(b"\r\n", 1)[0].split(b":", 1)[1].strip() or 0)
            while len(body) < min(n, 2048):
                c = cl.recv(256)
                if not c:
                    break
                body += c
        configured = exists(WIFI_FILE)
        if method == "POST" and path == "/factory_reset":
            cl.send(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nResetting to setup mode...\n")
            remove(WIFI_FILE)
            schedule_reset()
        elif method == "POST" and path == "/" and not configured:
            f = parse_form(body)
            ssid = f.get("ssid", "").strip()
            if ssid:
                save_json_atomic(WIFI_FILE, {"ssid": ssid, "password": f.get("password", "")})
                try:
                    m = int(f.get("logmin", "5"))
                    if 1 <= m <= 60:
                        settings["log_interval"] = m * 60
                        save_settings()
                except ValueError:
                    pass
                cl.send(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nSaved - rebooting.\n")
                schedule_reset(1500)
            else:
                cl.send(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n")
                cl.send(page_html(False).encode())
        else:
            cl.send(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                    b"Connection: close\r\n\r\n")
            cl.send(page_html(configured).encode())
    except Exception as e:
        dprint("http", e)
    finally:
        try:
            cl.close()
        except Exception:
            pass


def ap_up():
    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    ap.config(essid=AP_SSID, password=AP_PASSWORD)
    try:
        ap.ifconfig(AP_IFCONFIG)
    except Exception:
        pass
    return ap


def sta_connect(cfg, wait_s=10):
    global led_mode
    sta = network.WLAN(network.STA_IF)
    sta.active(True)
    if cfg.get("lock_ip") and all(cfg.get(k) for k in ("assigned_ip", "netmask", "gateway", "dns")):
        try:
            sta.ifconfig((cfg["assigned_ip"], cfg["netmask"], cfg["gateway"], cfg["dns"]))
        except Exception:
            pass
    led_mode = "connecting"
    try:
        sta.connect(cfg.get("ssid", ""), cfg.get("password", ""))
    except Exception:
        return False
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < wait_s * 1000:
        if sta.isconnected():
            break
        housekeeping()
        time.sleep_ms(50)
    if not sta.isconnected():
        led_mode = "lost"
        return False
    led_mode = "up"
    try:
        ip, mask, gw, dns = sta.ifconfig()
        if not ip.startswith("192.168.4.") and not cfg.get("lock_ip"):
            cfg.update({"assigned_ip": ip, "netmask": mask, "gateway": gw,
                        "dns": dns, "lock_ip": True})
            save_json_atomic(WIFI_FILE, cfg)
    except Exception:
        pass
    return True


# ---------------------------------------------------------------- main loop
_last_wifi_chk = 0
_last_ntp = None
_last_time_save = 0


def _ip_text():
    try:
        sta = network.WLAN(network.STA_IF)
        if sta.isconnected():
            return "Wi-Fi " + sta.ifconfig()[0]
    except Exception:
        pass
    return "AP " + AP_SSID + " 192.168.4.1"


def console_tick():
    """Live reading line in the Thonny shell (muted while USB RX is in use)."""
    global _last_console
    now = time.ticks_ms()
    if time.ticks_diff(now, _last_console) < CONSOLE_EVERY_MS:
        return
    _last_console = now
    if _usb_cmd_ms is not None and time.ticks_diff(now, _usb_cmd_ms) < CONSOLE_QUIET_MS:
        return
    if sensor_fault:
        cprint("SCD40 FAULT - check wiring SDA GP0 / SCL GP1, 3V3, GND |", _ip_text())
    elif last_co2 is None:
        cprint("waiting for first SCD40 sample (up to 5 s, 30 s in low power) |", _ip_text())
    else:
        cprint("CO2 {} ppm | {:.1f} C | {:.1f} %RH | {} | clients {}".format(
            last_co2, last_temp, last_rh, _ip_text(), tcp_clients))


def housekeeping():
    wdt_feed()
    serial_poll()
    sensor_poll()
    led_tick()
    console_tick()


def periodic(wifi_cfg):
    """Slow jobs: Wi-Fi watch/reconnect, NTP, time save, log, self-test, OTA health."""
    global _last_wifi_chk, _last_ntp, _last_time_save, led_mode
    now = time.ticks_ms()
    if wifi_cfg and time.ticks_diff(now, _last_wifi_chk) > 30000:
        _last_wifi_chk = now
        sta = network.WLAN(network.STA_IF)
        if sta.isconnected():
            led_mode = "up"
        else:
            led_mode = "lost"
            sta_connect(wifi_cfg, wait_s=5)
        if sta.isconnected() and (_last_ntp is None or
                                  time.ticks_diff(now, _last_ntp) > 6 * 3600000):
            _last_ntp = now
            ntp_sync()
    if time.ticks_diff(now, _last_time_save) > 3600000:
        _last_time_save = now
        if time_flag != T_INVALID:
            save_time()
    log_tick()
    run_pending_selftest()
    ota_mark_healthy()
    if "at" in REBOOT_REPLIES and time.ticks_diff(now, REBOOT_REPLIES["at"]) >= 0:
        machine.reset()


def main():
    global boot_ms, _stop
    boot_ms = time.ticks_ms()
    load_lock()                       # blocks Ctrl-C first if locked
    load_settings()
    cprint("Stork CO2 Sensor {} FW {} | chip {} | {}".format(
        settings.get("id", DEFAULT_ID), FW_VERSION, chip_id(),
        "LOCKED" if lock["locked"] else "unlocked"))
    led_init()
    boot_sweep()
    install_boot_guard()
    ota_boot()
    if lock["locked"] or ota_state.get("pending"):
        wdt_start()
    serial_init()
    time_boot()
    cal_load_boot()
    cprint("cal.json:", cal_source or "none")
    try:
        log_init()
        cprint("log: {} of {} rows".format(log_count, log_cap))
    except Exception as e:
        cprint("log init failed:", e)
    if scd40_init():
        cprint("SCD40 found, serial", sensor_serial)
    else:
        cprint("SCD40 NOT FOUND at 0x62 (SDA GP0 / SCL GP1) - LED will flash red")
    wifi_cfg = load_json(WIFI_FILE, None)
    if not (isinstance(wifi_cfg, dict) and wifi_cfg.get("ssid")):
        wifi_cfg = None
    global led_mode
    ap_up()
    if wifi_cfg is None:
        led_mode = "captive"
        cprint("no wifi.json - join AP", AP_SSID, "and browse to 192.168.4.1")
    else:
        cprint("connecting to Wi-Fi", wifi_cfg.get("ssid", ""))
        sta_connect(wifi_cfg)
        cprint("Wi-Fi", "up" if led_mode == "up" else "not connected - AP still on")
        if led_mode == "up":
            ntp_sync()
    try:
        _thread.start_new_thread(tcp_thread, ())
    except Exception as e:
        dprint("tcp start", e)
    http = None
    try:
        http = http_open()
    except Exception as e:
        cprint("web page bind failed:", e)
    cprint("ready |", _ip_text(), "| TCP", TCP_PORTS,
           "| send RX commands here or over TCP")
    try:
        while True:
            housekeeping()
            if http is not None:
                http_service(http)
            periodic(wifi_cfg)
            time.sleep_ms(20)
    except KeyboardInterrupt:
        _stop = True                  # unlocked: leave to the REPL for raw-REPL upload
        led_set("off")
        raise


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        if lock["locked"]:
            machine.reset()
        raise
    except Exception as _e:
        try:
            print("[CO2-F] FATAL - firmware stopped:")
            sys.print_exception(_e)
        except Exception:
            pass
        _stop = True
        if lock["locked"]:
            time.sleep_ms(5000)
            machine.reset()       # field unit: recover by resetting
        # unlocked (bench): stay at the REPL so the error stays on screen
