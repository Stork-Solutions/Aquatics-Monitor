"""Host-side fakes for MicroPython modules so the REAL main.py logic can run
under CPython.  Install with install(); then import main.py via importlib."""
import calendar
import sys
import time as _rt
import types

CHIP_BYTES = bytes.fromhex("E66141040F2B5A28")


# ---------------------------------------------------------------- virtual clock
class Clock:
    ms = 0
    epoch_base = 1609459200.0     # RTC power-on default (2021-01-01)


def _ticks_ms():
    return int(Clock.ms)


def _sleep_ms(ms):
    Clock.ms += ms


def make_time():
    t = types.ModuleType("time")
    t.ticks_ms = _ticks_ms
    t.ticks_diff = lambda a, b: a - b
    t.ticks_add = lambda a, b: a + b
    t.sleep_ms = _sleep_ms
    t.sleep = lambda s: _sleep_ms(s * 1000)
    t.time = lambda: int(Clock.epoch_base + Clock.ms / 1000.0)
    t.localtime = lambda e=None: _rt.gmtime(t.time() if e is None else e)
    t.mktime = lambda tt: calendar.timegm(tuple(tt[:6]) + (0, 0, 0))
    return t


# ---------------------------------------------------------------- fake ME782
class FakeME782:
    """0x78: plain 6-byte read P(2) T(2) P-mirror(2), bit 15 = status flag.
    15-bit quantisation as the real part (about 0.17 mmWG per count)."""

    def __init__(self):
        self.present = True
        self.mmwg = 500.0
        self.temp = 18.5
        self.fail_reads = False
        self.bad_mirror = 0          # number of next reads with a corrupt mirror
        self.status_bit = True       # set bit 15 so the firmware must mask it
        self.reads = 0

    def set_mmwg(self, mmwg):
        self.mmwg = mmwg

    def counts(self):
        bar = self.mmwg / 10197.16
        p = int(round((bar / 0.5 * 0.9 + 0.05) * 32767))
        t = int(round(((self.temp + 40.0) / 165.0 * 0.8 + 0.1) * 32767))
        return max(0, min(32767, p)), max(0, min(32767, t))

    def read(self, n):
        if self.fail_reads:
            raise OSError("EIO")
        self.reads += 1
        p, t = self.counts()
        flag = 0x8000 if self.status_bit else 0
        pw, tw = p | flag, t | flag
        b = [pw >> 8, pw & 0xFF, tw >> 8, tw & 0xFF, pw >> 8, pw & 0xFF]
        if self.bad_mirror:
            self.bad_mirror -= 1
            b[5] ^= 0x01
        return bytes(b)[:n]


SENSOR = FakeME782()


# ---------------------------------------------------------------- machine
class Reset(BaseException):
    pass


def make_machine():
    m = types.ModuleType("machine")

    class Pin:
        OUT = 1
        IN = 0

        def __init__(self, n, mode=None, value=None):
            self.n, self.v = n, value

        def value(self, v=None):
            if v is None:
                return self.v
            self.v = v

    class PWM:
        def __init__(self, pin):
            self.pin, self.duty = pin, 65535

        def freq(self, f):
            pass

        def duty_u16(self, d):
            self.duty = d

    class I2C:
        def __init__(self, *a, **k):
            pass

        def scan(self):
            return [0x78] if SENSOR.present else []

        def writeto(self, addr, buf):
            if not SENSOR.present:
                raise OSError("ENODEV")

        def readfrom(self, addr, n):
            if not SENSOR.present or addr != 0x78:
                raise OSError("ENODEV")
            return SENSOR.read(n)

    class RTC:
        def datetime(self, dt=None):
            if dt is not None:
                y, mo, d, _wd, h, mi, s, _ = dt
                Clock.epoch_base = calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)) - Clock.ms / 1000.0

    class WDT:
        created = 0

        def __init__(self, timeout=8000):
            WDT.created += 1

        def feed(self):
            pass

    m.Pin, m.PWM, m.I2C, m.RTC, m.WDT = Pin, PWM, I2C, RTC, WDT
    m.unique_id = lambda: CHIP_BYTES
    m.resets = []

    def reset():
        m.resets.append(Clock.ms)
        raise Reset()
    m.reset = reset
    m.bootloader = reset
    return m


def make_network():
    n = types.ModuleType("network")
    n.STA_IF, n.AP_IF = 0, 1

    class WLAN:
        def __init__(self, i):
            self.i = i

        def active(self, *a):
            return True

        def config(self, *a, **k):
            return None

        def ifconfig(self, *a):
            return ("192.168.1.50", "255.255.255.0", "192.168.1.1", "8.8.8.8")

        def connect(self, *a):
            pass

        def isconnected(self):
            return False

        def status(self):
            return 0
    n.WLAN = WLAN
    return n


def install():
    upy = types.ModuleType("micropython")
    upy.kbd_intr_calls = []
    upy.kbd_intr = lambda c: upy.kbd_intr_calls.append(c)
    sys.modules["micropython"] = upy
    sys.modules["machine"] = make_machine()
    sys.modules["network"] = make_network()
    sys.modules["time"] = make_time()
    return upy
