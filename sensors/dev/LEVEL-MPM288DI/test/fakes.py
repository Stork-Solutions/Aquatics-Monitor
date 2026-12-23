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


# ---------------------------------------------------------------- fake MPM288DI
class FakeMPM288DI:
    """0x6D: write one register byte (0x06 pressure / 0x09 temp), read 3 bytes."""

    def __init__(self):
        self.present = True
        self.mbar = 98.0665 * 0.5      # 500 mmWG
        self.temp = 18.5
        self.reg = None
        self.fail_reads = False

    def set_mmwg(self, mmwg):
        self.mbar = mmwg / 10.19716

    def counts(self, reg):
        if reg == 0x06:
            v = int(round((self.mbar / 350.0 * 0.8 + 0.1) * 8388608))
        elif reg == 0x09:
            v = int(round((self.temp - 25.0) * 65536))
        else:
            v = 0
        return v & 0xFFFFFF

    def read(self, n):
        if self.fail_reads:
            raise OSError("EIO")
        v = self.counts(self.reg)
        return bytes(((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF))[:n]


SENSOR = FakeMPM288DI()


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
            return [0x6D] if SENSOR.present else []

        def writeto(self, addr, buf):
            if not SENSOR.present:
                raise OSError("ENODEV")
            SENSOR.reg = bytes(buf)[0]

        def readfrom(self, addr, n):
            if not SENSOR.present:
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
