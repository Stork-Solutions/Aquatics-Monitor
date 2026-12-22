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


# ---------------------------------------------------------------- fake SCD40
def crc8(d):
    crc = 0xFF
    for b in d:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class FakeSCD40:
    def __init__(self):
        self.present = True
        self.running = False
        self.lp = False
        self.co2 = 437
        self.t_ticks = int((22.0 + 45) * 65535 / 175)
        self.rh_ticks = int(45.0 * 65535 / 100)
        self.asc = 1
        self.toff = int(4.0 * 65535 / 175)
        self.alt = 0
        self.persists = 0
        self.frc_fail = False
        self.selftest_word = 0
        self.out = []
        self.log = []

    def write(self, buf):
        cmd = (buf[0] << 8) | buf[1]
        arg = (buf[2] << 8) | buf[3] if len(buf) >= 5 else None
        if len(buf) >= 5:
            assert crc8(buf[2:4]) == buf[4], "bad CRC from firmware"
        self.log.append(cmd)
        idle_only = cmd not in (0x21B1, 0x21AC, 0x3F86, 0xE4B8, 0xEC05)
        if idle_only and self.running:
            raise OSError("EIO: command not allowed while measuring")
        if cmd in (0x21B1, 0x21AC):
            self.running, self.lp = True, cmd == 0x21AC
        elif cmd == 0x3F86:
            self.running = False
        elif cmd == 0xE4B8:
            self.out = [0x8006 if self.running else 0x8000]
        elif cmd == 0xEC05:
            self.out = [self.co2, self.t_ticks, self.rh_ticks]
        elif cmd == 0x2313:
            self.out = [self.asc]
        elif cmd == 0x2416:
            self.asc = arg
        elif cmd == 0x2318:
            self.out = [self.toff]
        elif cmd == 0x241D:
            self.toff = arg
        elif cmd == 0x2322:
            self.out = [self.alt]
        elif cmd == 0x2427:
            self.alt = arg
        elif cmd == 0x3615:
            self.persists += 1
        elif cmd == 0x3682:
            self.out = [0x1234, 0x5678, 0x9ABC]
        elif cmd == 0x362F:
            if self.frc_fail:
                self.out = [0xFFFF]
            else:
                corr = arg - self.co2
                self.out = [(corr + 0x8000) & 0xFFFF]
                self.co2 = arg + 3
        elif cmd == 0x3639:
            self.out = [self.selftest_word]

    def read(self, n):
        words = self.out[:n // 3]
        b = bytearray()
        for w in words:
            hi, lo = (w >> 8) & 0xFF, w & 0xFF
            b.extend((hi, lo, crc8(bytes((hi, lo)))))
        return bytes(b)


SENSOR = FakeSCD40()


# ---------------------------------------------------------------- machine
class Reset(BaseException):
    pass


def make_machine():
    m = types.ModuleType("machine")

    class Pin:
        OUT = 1
        IN = 0

        def __init__(self, n, mode=None, value=None):
            self.n = n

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
            return [0x62] if SENSOR.present else []

        def writeto(self, addr, buf):
            if not SENSOR.present:
                raise OSError("ENODEV")
            SENSOR.write(bytes(buf))

        def readfrom(self, addr, n):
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
