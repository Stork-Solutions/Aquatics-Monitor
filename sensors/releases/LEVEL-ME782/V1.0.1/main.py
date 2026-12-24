# Stork Aquatics R3 Level & Temperature sensor - Metallux ME782 head
# (ME782-R-0P5-0-9-1-0-0: 0-0.5 bar gauge, -40..+125 C, 15-bit I2C P/T at 0x78)
# (Pico W RPI_PICO_W, MicroPython v1.29.0).  One firmware for Sensor A/B/C:
# the ID letter is set with RX809 in Setup mode (default A, as the R2 ME782 build).
# Built from the CO2 Sensor F FW 1.0.1 "gold standard" template.
# Protocol: one command per line "RXnnn[:arg[:arg]]", one reply line: the bare value (no "OK:"
# prefix, as R2 firmware / SAM-Max), "OK" for a command with no data, or "ERR[:<code>]".
# RX201/RX203 reply bare "ERR" on a sensor fault, exactly as the R2 level firmware.
# Commands accepted on TCP 8888 and 8502 (Wi-Fi / AP) and on USB serial (stdin).
# UNTESTED ON A REAL PICO - host-simulated only (see LEVEL_ME782_FW_Change_Notes.md).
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
MODEL = "LEVEL"
HEAD = "ME782"
VARIANT = "ME782-I2C"
OTA_PACK_KEY = "LEVEL-ME782"         # exact manifest key - never the R2 LEVELTEMP-* packs
DEFAULT_ID = "A"
VALID_IDS = "ABC"

I2C_ID, PIN_SDA, PIN_SCL, I2C_FREQ = 0, 0, 1, 100000
ME_ADDR = 0x78                       # 7-bit (0xF0 write / 0xF1 read), fixed by hardware
ADDR_TEXT = "0x78"
FS_MBAR = 500.0                      # ME782-R-0P5: 0-0.5 bar gauge
P_MIN_MBAR = 0.0
AP, BP = 0.05, 0.95                  # pressure output 5..95 % of the 15-bit span (datasheet Rev. J)
AT, BT = 0.10, 0.90                  # temperature output 10..90 % of the 15-bit span
T_MIN_C, T_MAX_C = -40.0, 125.0
READ_TRIES = 3                       # retries on a bad integrity mirror (as ME782 I2C Reader)
MBAR_TO_MMWG = 10.19716
FS_MMWG = FS_MBAR * MBAR_TO_MMWG     # 5098.6 mmWG
SG_FRESH = 1.0                       # RX516/RX517 density (specific gravity)
SG_MIN, SG_MAX = 0.990, 1.050        # fresh 1.000, marine about 1.020-1.030
VERIFY_BAND_MMWG = 12.7              # RX513 band: 0.25 % FS (Cal Suite level pass limit)
AVG_SAMPLES = 4                      # moving average of the 0.5 s polls (2 s window)
POLL_MS = 500
STALE_MS = 5000

TCP_PORTS = (8888, 8502)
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
LOG_FMT = "<IIBBih"   # seq, epoch, flag, status, level*100 (mmWG), t*100 (C)
LOG_REC = 16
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
        print("[LVL-" + str(settings.get("id", DEFAULT_ID)) + "]", *a)
    except Exception:
        pass


def ap_ssid():
    return "Sensor-" + str(settings.get("id", DEFAULT_ID))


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
cal_pending = None          # (gain, offset_mmwg) sent with RX510 LCAL, not yet saved
cal_data = None
cal_source = ""
tcp_clients = 0
led_mode = "connecting"
sensor_fault = False
last_p_counts = last_t_counts = None
last_mmwg_raw = last_temp = None     # averaged, uncorrected level / temperature
last_sample_ms = None
sample_count = 0
_err_count = 0
time_flag = T_INVALID
boot_ms = 0
ota_state = {}
_wdt = None
_stop = False
_cmd_lock = _thread.allocate_lock()
_i2c_lock = _thread.allocate_lock()

SETTINGS_DEFAULTS = {"id": DEFAULT_ID, "serial": "", "log_interval": 300, "debug": 0,
                     "sg": SG_FRESH}


def load_settings():
    global settings, DEBUG
    s = load_json(SETTINGS_FILE, {}) or {}
    settings = dict(SETTINGS_DEFAULTS)
    if isinstance(s, dict):
        settings.update(s)
    if str(settings.get("id", "")).upper() not in VALID_IDS or len(str(settings["id"])) != 1:
        settings["id"] = DEFAULT_ID
    try:
        sg = float(settings.get("sg", SG_FRESH))
    except (TypeError, ValueError):
        sg = SG_FRESH
    settings["sg"] = sg if SG_MIN <= sg <= SG_MAX else SG_FRESH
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


# ---------------------------------------------------------------- ME782
def counts_to_mbar(raw):
    """15-bit pressure count -> mbar (ME782 transfer function, as the ME782 I2C Reader)."""
    span = (FS_MBAR - P_MIN_MBAR) / (BP - AP)
    return (raw / 32767.0) * span + (P_MIN_MBAR - AP * span)


def counts_to_temp(raw):
    span = (T_MAX_C - T_MIN_C) / (BT - AT)
    return (raw / 32767.0) * span + (T_MIN_C - AT * span)


class ME782:
    """Plain 6-byte read: P (2), T (2), P mirror (2).  Bit 15 of P/T is a status
    flag and is masked off.  A read whose mirror does not match is retried."""

    def __init__(self, i2c, addr=ME_ADDR):
        self.i2c, self.addr = i2c, addr

    def read(self):
        for _ in range(READ_TRIES):
            b = self.i2c.readfrom(self.addr, 6)
            if len(b) == 6 and b[4] == b[0] and b[5] == b[1]:
                return ((b[0] << 8) | b[1]) & 0x7FFF, ((b[2] << 8) | b[3]) & 0x7FFF
            time.sleep_ms(5)
        raise OSError("ME782 integrity mirror mismatch")


i2c = None
me = None
_p_hist = []
_t_hist = []


def sensor_init():
    global i2c, me, sensor_fault
    try:
        if i2c is None:
            i2c = I2C(I2C_ID, sda=Pin(PIN_SDA), scl=Pin(PIN_SCL), freq=I2C_FREQ)
            me = ME782(i2c)
        if ME_ADDR not in i2c.scan():
            sensor_fault = True
            return False
        acquire(_i2c_lock)
        try:
            me.read()
        finally:
            _i2c_lock.release()
        sensor_fault = False
        return True
    except Exception as e:
        dprint("ME782 init", e)
        sensor_fault = True
        return False


_last_poll = 0
_last_reinit = 0


def sensor_poll(force=False):
    """Read pressure + temperature every POLL_MS into a short moving average."""
    global last_p_counts, last_t_counts, last_mmwg_raw, last_temp, sensor_fault
    global last_sample_ms, sample_count, _last_poll, _err_count, _last_reinit
    if me is None:
        return
    now = time.ticks_ms()
    if not force and time.ticks_diff(now, _last_poll) < POLL_MS:
        return
    _last_poll = now
    if not _i2c_lock.acquire(0):
        return
    try:
        p, t = me.read()
        last_p_counts, last_t_counts = p, t
        _p_hist.append(counts_to_mbar(p) * MBAR_TO_MMWG)
        _t_hist.append(counts_to_temp(t))
        while len(_p_hist) > AVG_SAMPLES:
            _p_hist.pop(0)
        while len(_t_hist) > AVG_SAMPLES:
            _t_hist.pop(0)
        last_mmwg_raw = sum(_p_hist) / len(_p_hist)
        last_temp = sum(_t_hist) / len(_t_hist)
        last_sample_ms = now
        sample_count += 1
        _err_count = 0
        sensor_fault = False
    except Exception as e:
        dprint("ME782 read", e)
        _err_count += 1
    finally:
        _i2c_lock.release()
    if time.ticks_diff(now, last_sample_ms if last_sample_ms is not None
                       else boot_ms) > STALE_MS or _err_count >= 3:
        sensor_fault = True
        del _p_hist[:]
        del _t_hist[:]
        if time.ticks_diff(now, _last_reinit) > 5000:
            _last_reinit = now
            sensor_init()


def wait_fresh_sample(n=AVG_SAMPLES, max_ms=4000):
    """Wait until *n* new samples have been taken (fills the average window)."""
    start = sample_count
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < max_ms:
        sensor_poll()
        if sample_count - start >= n:
            return True
        sleep_fed(50)
    return False


# ---------------------------------------------------------------- level correction
def lcal_active():
    """Saved correction: cal.json coefficients, else identity."""
    co = (cal_data or {}).get("coefficients") if cal_data else None
    if isinstance(co, dict):
        try:
            return float(co.get("lcal_gain", 1.0)), float(co.get("lcal_offset_mmwg", 0.0))
        except (TypeError, ValueError):
            pass
    return 1.0, 0.0


def lcal_effective():
    """Correction RX509/RX513 work with: an unsaved RX510 value wins in cal mode."""
    return cal_pending if cal_pending is not None else lcal_active()


def level_corrected(raw=None, coeffs=None):
    raw = last_mmwg_raw if raw is None else raw
    g, o = coeffs or lcal_active()
    return raw * g + o


def level_depth():
    """Corrected pressure head (mmWG) / density (RX517 SG): water depth in mm."""
    return level_corrected() / settings.get("sg", SG_FRESH)


def level_reported():
    """RX203: depth (corrected / SG); in calibration mode the UNCORRECTED
    pressure level, so the Cal Suite fit is made against raw (no SG)."""
    return last_mmwg_raw if cal_mode else level_depth()


def temp_c():
    return last_temp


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


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _pack(seq, epoch, flag, status, level, t):
    import struct
    return struct.pack(LOG_FMT, seq, epoch & 0xFFFFFFFF, flag, status,
                       _clamp(int(round((level or 0) * 100)), -2147483648, 2147483647),
                       _clamp(int(round((t or 0) * 100)), -32768, 32767))


def _unpack(b):
    import struct
    return struct.unpack(LOG_FMT, b)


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


def log_append(epoch, flag, status, level, t):
    global log_next_seq, log_count
    seq = log_next_seq
    with open(LOG_FILE, "r+b") as f:
        f.seek(((seq - 1) % log_cap) * LOG_REC)
        f.write(_pack(seq, epoch, flag, status, level, t))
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
    lvl = None if last_mmwg_raw is None else level_depth()
    try:
        log_append(now_epoch(), time_flag, status, lvl, temp_c())
    except Exception as e:
        dprint("log", e)


def log_page(start, count):
    """Rows start..start+count-1, oldest first (index 0 = oldest held row).
    Row: index,epoch,time_flag,level_mmwg,temp_c,,status (7 fields as Sensor F;
    the humidity column is empty)."""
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
                out.append("{},{},{},{:.2f},{:.2f},,{}".format(
                    i, r[1], r[2], r[4] / 100.0, r[5] / 100.0, r[3]))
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


def cal_build():
    g, o = lcal_effective()
    ver_pts = [p for p in cal_points if p.get("kind") == "VERIFY"]
    # The Cal Suite judges the Mensor run itself; the firmware only reports a
    # pass/fail when it verified points (RX513), otherwise "pass" is null.
    passed = all(p.get("ok") for p in ver_pts) if ver_pts else None
    return {"type": MODEL, "id": settings["id"], "serial": settings["serial"],
            "fw": FW_VERSION, "date": iso(), "time_valid": time_flag,
            "chip_id": chip_id(), "head": HEAD, "i2c_addr": ADDR_TEXT,
            "points": list(cal_points),
            "coefficients": {"lcal_gain": round(g, 6), "lcal_offset_mmwg": round(o, 4)},
            "pass": passed, "units": "mmWG", "sg": settings["sg"],
            "limits": {"verify_mmwg": VERIFY_BAND_MMWG, "full_scale_mmwg": round(FS_MMWG, 1)}}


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


def select_level_pack(manifest):
    """Schema 2 packs[OTA_PACK_KEY] or old letter-keyed entry with exactly that
    key -> (version, files).  Exact match only: the R2 LEVELTEMP-<L>-ME782
    packs (latest_version 2.0.0) must never be pulled onto an R3 board."""
    if not isinstance(manifest, dict):
        return None
    entry = None
    pool = manifest.get("packs") if isinstance(manifest.get("packs"), dict) else manifest
    for k, p in pool.items():
        if str(k).upper() == OTA_PACK_KEY and isinstance(p, dict) and "files" in p:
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
        pk = select_level_pack(fetch_manifest())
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
        pk = select_level_pack(manifest if manifest is not None else fetch_manifest())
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
    return ver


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


def lcal_text(c):
    return "{:.6f},{:.4f}".format(c[0], c[1])


def status_kv():
    last = (cal_data or {}).get("date", "") if cal_data else ""
    if not cal_data:
        res = "NONE"
    elif cal_data.get("pass") is None:
        res = "NA"
    else:
        res = "PASS" if cal_data.get("pass") else "FAIL"
    return ("LOCK={};TYPE={};HEAD={};ID={};SN={};FW={};SETUP={};CALMODE={};CAL={};LAST={};"
            "RESULT={};TIME={};KEYSET={}").format(
        int(lock["locked"]), MODEL, HEAD, settings["id"], settings["serial"], FW_VERSION,
        int(setup_mode), int(cal_mode), 1 if cal_data else 0, last, res, time_flag,
        1 if lock["key_hash"] else 0)


def params_kv():
    g, o = lcal_effective()
    return ("LCAL={};GAIN={:.6f};OFFSET={:.4f};PENDING={};LOGINT={};ADDR={};"
            "FS_MMWG={:.1f};DEBUG={};SG={:.3f}").format(
        lcal_text((g, o)), g, o, 1 if cal_pending is not None else 0,
        settings["log_interval"], ADDR_TEXT, FS_MMWG, settings["debug"], settings["sg"])


def _need_reading():
    if last_mmwg_raw is None or sensor_fault:
        return "ERR"          # bare "ERR", as the R2 level firmware (SAM-Max reads it as no value)
    return None


def cmd_set_param(key, args):
    """RX510:<key>:<value>.  LCAL value is "<gain>,<offset_mmwg>"."""
    global DEBUG, cal_pending
    val = args[1] if len(args) > 1 else ""
    try:
        if key == "LCAL":
            if not cal_mode:
                return "ERR:NOT_IN_CAL"
            parts = val.split(",")
            if len(parts) != 2:
                return "ERR:BAD_VAL"
            g, o = float(parts[0]), float(parts[1])
            if not (0.5 <= g <= 2.0 and -1000.0 <= o <= 1000.0):
                return "ERR:BAD_VAL"
            cal_pending = (g, o)
            cal_points.append({"kind": "LCAL", "gain": round(g, 6),
                               "offset_mmwg": round(o, 4), "time": iso()})
            return "OK"
        if key == "LOGINT":
            v = int(val)
            if not 60 <= v <= 3600:
                return "ERR:BAD_VAL"
            settings["log_interval"] = v
            save_settings()
            log_init()
        elif key == "DEBUG":
            v = int(val)
            settings["debug"] = 1 if v else 0
            DEBUG = bool(v)
        else:
            return "ERR:BAD_KEY"
    except ValueError:
        return "ERR:BAD_VAL"
    save_settings()
    return "OK"


def handle_command(line, src="tcp"):
    """Parse one command line and return exactly one reply line (no newline)."""
    global setup_mode, cal_mode, cal_points, cal_pending, cal_data, cal_source
    cmd = line.strip()
    if not cmd:
        return None
    if cmd.lower() == "r":
        schedule_reset()
        return "REBOOTING"
    if cmd == "UPDATE?":
        return ota_check()
    if cmd == "UPDATE":
        REBOOT_REPLIES["ota"] = True
        return "UPDATING"
    if cmd == "RX245":        # legacy identity (SAM-Max firmware display): ID + version
        return settings["id"] + FW_VERSION
    code, _, arg = cmd.partition(":")
    code = code.upper()
    args = arg.split(":") if arg else []
    locked = lock["locked"]
    unlocked_only = ("RX802", "RX809", "RX503", "RX505", "RX506", "RX510", "RX517", "RX807")
    if locked and code in unlocked_only:
        return "ERR:LOCKED"

    # ---- readings
    if code == "RX201":
        return _need_reading() or fmt(temp_c())
    if code == "RX203":
        return _need_reading() or fmt(level_reported())
    if code in ("RX204", "RX205", "RX206", "RX207", "RX208", "RX209", "RX210",
                "RX211", "RX212", "RX213", "RX214", "RX215"):
        return "ERR:NA"
    if code == "RX200":
        if not args:
            return "ROWS={};CAP={};INT={};NEXT={}".format(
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
        return log_page(start, count)

    # ---- system
    if code == "RX800":
        return settings["id"]
    if code == "RX801":
        return settings["serial"]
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
        return chip_id()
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
        return "REBOOTING"
    if code == "RX807":
        remove(SETTINGS_FILE)
        schedule_reset()
        return "REBOOTING"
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
        if len(v) != 1 or v not in VALID_IDS:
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
        return FW_VERSION
    if code == "RX812":
        try:
            free = __import__("gc").mem_free()
        except Exception:
            free = -1
        age = "" if last_sample_ms is None else \
            time.ticks_diff(time.ticks_ms(), last_sample_ms) // 1000
        g, o = lcal_active()
        return ("TYPE={};HEAD={};LEVEL={};RAW={};T={};AGE={};FAULT={};GAIN={:.6f};"
                "OFFSET={:.4f};SG={:.3f};UP={};MEM={};LOG={}/{};TIME={};NOW={};CALSRC={};"
                "OTA={};WIFI={}").format(
            MODEL, HEAD, "" if last_mmwg_raw is None else fmt(level_depth()),
            "" if last_mmwg_raw is None else fmt(last_mmwg_raw, 2),
            "" if last_temp is None else fmt(temp_c()), age, int(sensor_fault), g, o,
            settings["sg"], time.ticks_diff(time.ticks_ms(), boot_ms) // 1000, free,
            log_count, log_cap, time_flag, iso(), cal_source or "NONE",
            "PENDING" if ota_state.get("pending") else
            ("ROLLED_BACK" if ota_state.get("rolled_back") else "OK"), led_mode)

    # ---- calibration
    if code == "RX500":
        if not cal_data:
            return "ERR:NOCAL"
        return json.dumps(cal_data)
    if code == "RX501":
        return status_kv()
    if code == "RX502":
        if last_p_counts is None:
            return "ERR:NOT_READY"
        return "P_COUNTS={};T_COUNTS={};MBAR={:.3f};MMWG_RAW={:.2f};MMWG={:.2f};T={:.2f};" \
               "SAMPLES={}".format(last_p_counts, last_t_counts,
                                   last_mmwg_raw / MBAR_TO_MMWG, last_mmwg_raw,
                                   level_corrected(), last_temp, sample_count)
    if code == "RX503":
        if me is None or sensor_fault:
            return "ERR:NO_SENSOR"
        cal_points = []
        cal_pending = None
        cal_mode = True
        return "OK"
    if code == "RX504":
        cal_mode = False
        cal_points = []
        cal_pending = None                  # unsaved RX510 value is discarded
        return "OK"
    if code == "RX505":
        if not cal_mode:
            return "ERR:NOT_IN_CAL"
        if not cal_points:
            return "ERR:NO_POINTS"
        try:
            cal_write(cal_build())
        except Exception:
            return "ERR:FS"
        cal_pending = None                  # now the saved (active) correction
        return "OK"
    if code == "RX506":
        d = load_json(CAL_FILE, None)
        src_file = CAL_FILE
        if not cal_valid(d):
            d, src_file = load_json(CAL_BAK, None), CAL_BAK
            if not cal_valid(d):
                return "ERR:NOCAL"
        cal_data, cal_source = d, src_file
        cal_pending = None
        return "RESTORED=" + str(d.get("date", ""))
    if code in ("RX507", "RX508", "RX511", "RX514", "RX515"):
        return "ERR:NA"
    if code == "RX516":                 # read density (SG), bare value
        return "{:.3f}".format(settings["sg"])
    if code == "RX517":                 # set density RX517:<sg>
        if not (setup_mode or cal_mode):
            return "ERR:NOT_SETUP"
        try:
            sg = float(arg.strip())
        except ValueError:
            return "ERR:BAD_VAL"
        if not SG_MIN <= sg <= SG_MAX:
            return "ERR:BAD_VAL"
        settings["sg"] = round(sg, 3)
        if not save_settings():
            return "ERR:FS"
        return "OK"
    if code == "RX509":
        kv = params_kv()
        if not args:
            return kv
        want = args[0].upper()
        for part in kv.split(";"):
            k, _, v = part.partition("=")
            if k == want:
                return v
        return "ERR:BAD_KEY"
    if code == "RX510":
        if not (setup_mode or cal_mode):
            return "ERR:NOT_SETUP"
        if len(args) < 2:
            return "ERR:BAD_VAL"
        return cmd_set_param(args[0].upper(), args)
    if code == "RX512":
        if me is None:
            return "ERR:NO_SENSOR"
        acquire(_i2c_lock)
        try:
            found = ME_ADDR in i2c.scan()
            if found:
                me.read()
        except Exception:
            found = False
        finally:
            _i2c_lock.release()
        if not found:
            return "ERR:NO_SENSOR"
        return "COMMS=OK;HEAD={};ADDR={};FAULT={};SAMPLES={}".format(
            HEAD, ADDR_TEXT, int(sensor_fault), sample_count)
    if code == "RX513":
        if len(args) < 2 or args[0].upper() not in ("LEVEL", "L", "MMWG"):
            return "ERR:BAD_CH"
        try:
            ref = float(args[1])
        except ValueError:
            return "ERR:BAD_VAL"
        if not wait_fresh_sample() and last_mmwg_raw is None:
            return "ERR:NOT_READY"
        if sensor_fault:
            return "ERR:NO_SENSOR"
        meas = level_corrected(coeffs=lcal_effective())
        ok = abs(meas - ref) <= VERIFY_BAND_MMWG
        if cal_mode:
            cal_points.append({"kind": "VERIFY", "reference": ref, "raw": round(last_mmwg_raw, 2),
                               "result": round(meas - ref, 2), "ok": ok, "time": iso()})
        return "MEASURED={:.1f};RESULT={}".format(meas, "PASS" if ok else "FAIL")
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
    sid = settings["id"]
    if not configured:
        return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Sensor {0} - Wi-Fi Setup</title></head><body style='font-family:sans-serif'>"
                "<h2>Sensor {0} - Wi-Fi Setup</h2><form method='POST' action='/'>"
                "<p><input name='ssid' placeholder='SSID'></p>"
                "<p><input name='password' type='password' placeholder='Password'></p>"
                "<p>Log interval (minutes): <input name='logmin' value='{1}' size='4'></p>"
                "<button type='submit'>Connect</button></form>"
                "<p>The sensor reboots after saving.</p></body></html>"
                ).format(sid, int(settings.get("log_interval", 300)) // 60)
    sta = network.WLAN(network.STA_IF)
    ip = sta.ifconfig()[0] if sta.isconnected() else "0.0.0.0"
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Sensor {0}</title></head><body style='font-family:sans-serif'>"
            "<h2>Sensor {0} - Level &amp; Temperature ({1})</h2><p>FW {2} | IP {3}</p>"
            "<p>Level: {4} mmWG</p><p>Temperature: {5} &deg;C</p>"
            "<form method='POST' action='/factory_reset' onsubmit=\"return confirm('Reset Wi-Fi?');\">"
            "<button>Reset to Captive Mode</button></form></body></html>").format(
        sid, HEAD, FW_VERSION, ip,
        "--" if last_mmwg_raw is None else fmt(level_depth()),
        "--" if last_temp is None else fmt(temp_c()))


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
    ap.config(essid=ap_ssid(), password=AP_PASSWORD)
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
    return "AP " + ap_ssid() + " 192.168.4.1"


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
        cprint("ME782 FAULT - check wiring SDA GP0 / SCL GP1, 3V3, GND |", _ip_text())
    elif last_mmwg_raw is None:
        cprint("waiting for first ME782 sample |", _ip_text())
    else:
        cprint("Level {:.1f} mmWG | {:.1f} C | {} | clients {}".format(
            level_depth(), last_temp, _ip_text(), tcp_clients))


def housekeeping():
    wdt_feed()
    serial_poll()
    sensor_poll()
    led_tick()
    console_tick()


def periodic(wifi_cfg):
    """Slow jobs: Wi-Fi watch/reconnect, NTP, time save, log, OTA health."""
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
    ota_mark_healthy()
    if "at" in REBOOT_REPLIES and time.ticks_diff(now, REBOOT_REPLIES["at"]) >= 0:
        machine.reset()


def main():
    global boot_ms, _stop
    boot_ms = time.ticks_ms()
    load_lock()                       # blocks Ctrl-C first if locked
    load_settings()
    cprint("Stork Level & Temp Sensor {} ({}) FW {} | chip {} | {}".format(
        settings.get("id", DEFAULT_ID), HEAD, FW_VERSION, chip_id(),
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
    cprint("cal.json:", cal_source or "none", "| LCAL gain {:.6f} offset {:.4f} mmWG".format(
        *lcal_active()))
    try:
        log_init()
        cprint("log: {} of {} rows".format(log_count, log_cap))
    except Exception as e:
        cprint("log init failed:", e)
    if sensor_init():
        cprint("ME782 found at 0x78")
    else:
        cprint("ME782 NOT FOUND at 0x78 (SDA GP0 / SCL GP1) - LED will flash red")
    wifi_cfg = load_json(WIFI_FILE, None)
    if not (isinstance(wifi_cfg, dict) and wifi_cfg.get("ssid")):
        wifi_cfg = None
    global led_mode
    ap_up()
    if wifi_cfg is None:
        led_mode = "captive"
        cprint("no wifi.json - join AP", ap_ssid(), "and browse to 192.168.4.1")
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
            print("[LVL] FATAL - firmware stopped:")
            sys.print_exception(_e)
        except Exception:
            pass
        _stop = True
        if lock["locked"]:
            time.sleep_ms(5000)
            machine.reset()       # field unit: recover by resetting
        # unlocked (bench): stay at the REPL so the error stays on screen
