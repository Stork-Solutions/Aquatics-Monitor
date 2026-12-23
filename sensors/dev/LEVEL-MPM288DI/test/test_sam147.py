"""Headless SAM-Max 1.4.7 (the live gui/latest/SAM-Max.py) against the REAL level
firmware main.py, run twice under host fakes: as Sensor A on TCP 18881 and as
Sensor C on TCP 18883.  Checks the A/C labels, tare, pump/water-change input,
temperature alarm input and fault behaviour.  NOT a hardware test.

    DISPLAY=:1 python3 test/test_sam147.py
"""
import importlib.util
import json
import os
import shutil
import sys
import threading
import time as real_time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.environ.get("FW_PATH", os.path.join(os.path.dirname(HERE), "main.py"))
SAM_SRC = os.environ.get("SAM_PATH", "/home/ubuntu/github_repos/Aquatics-Monitor/gui/latest/SAM-Max.py")
TMP = os.environ.get("TMPDIR", "/home/ubuntu/.tmp")
APP = os.path.join(TMP, "sam147_level_app")
PORTS = {"A": 18881, "C": 18883}

sys.path.insert(0, "/home/ubuntu/sam_test/stubs")      # RPi.GPIO / serial stubs
sys.path.insert(0, HERE)
real_time_mod = sys.modules.get("time") or __import__("time")
import fakes  # noqa: E402

RESULTS = []


def check(name, cond, info=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("  [" + str(info) + "]" if info else ""))


# ------------------------------------------------------------ firmware instances
fakes.install()
S = fakes.SENSOR
S.set_mmwg(1000.0)
S.temp = 18.5
fakes.Clock.ms = 1000
FWS = {}
for sid, port in PORTS.items():
    work = os.path.join(TMP, "levelfw_sam_" + sid)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    json.dump({"id": sid, "serial": "SN-" + sid, "log_interval": 300, "debug": 0},
              open(os.path.join(work, "settings.json"), "w"))
    cwd = os.getcwd()
    os.chdir(work)
    spec = importlib.util.spec_from_file_location("fw_" + sid, FW)
    fw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fw)
    for n in ("SETTINGS_FILE", "WIFI_FILE", "LOCK_FILE", "CAL_FILE", "CAL_BAK", "TIME_FILE",
              "OTA_FILE", "LOG_FILE"):
        setattr(fw, n, os.path.join(work, getattr(fw, n)))
    fw.boot_ms = fw.time.ticks_ms()
    fw.load_lock()
    fw.load_settings()
    fw.time_boot()
    fw.cal_load_boot()
    fw.log_init()
    fw.sensor_init()
    os.chdir(cwd)
    fw.TCP_PORTS = (port,)
    FWS[sid] = fw
sys.modules["time"] = real_time_mod                    # SAM keeps the real clock
t0 = real_time.monotonic()


def ticker():                                          # firmware main-loop stand-in
    while True:
        fakes.Clock.ms = 1000 + int((real_time.monotonic() - t0) * 1000)
        for f in FWS.values():
            try:
                f.sensor_poll()
            except Exception as e:
                print("FW poll error", e)
        real_time.sleep(0.1)


threading.Thread(target=ticker, daemon=True).start()
real_time.sleep(3)
for f in FWS.values():
    threading.Thread(target=f.tcp_server, daemon=True).start()
real_time.sleep(0.5)
check("firmware A/C serving, ID replies bare",
      FWS["A"].run_command("RX800", "tcp") == "A" and FWS["C"].run_command("RX800", "tcp") == "C")

# ------------------------------------------------------------ SAM-Max 1.4.7
shutil.rmtree(APP, ignore_errors=True)
os.makedirs(APP)
shutil.copy(SAM_SRC, os.path.join(APP, "SAM-Max.py"))
os.chdir(APP)
import tkinter as tk  # noqa: E402
spec = importlib.util.spec_from_file_location("sam", os.path.join(APP, "SAM-Max.py"))
sam = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sam)
check("SAM-Max under test is 1.4.7", sam.__version__ == "1.4.7", sam.__version__)

errors = []
sam.SensorGUI.show_error = lambda self, t, m, ok_text="OK": errors.append((t, m))
sam.SensorGUI.show_success_popup = lambda self, m: None
sam.SensorGUI.show_confirm = lambda self, *a, **k: True
orig_load = sam.SensorGUI.load_threshold_settings


def patched_load(self):
    orig_load(self)
    for sid in ("A", "B", "C", "D", "E", "F"):
        self.endpoints[sid] = {"type": "serial"}
    for sid, port in PORTS.items():
        self.endpoints[sid] = {"type": "tcp", "host": "127.0.0.1", "port": port}


sam.SensorGUI.load_threshold_settings = patched_load
pump_in, wc_in, talarm_in = [], [], []
orig_cp, orig_wc, orig_ta = (sam.SensorGUI.control_pumps, sam.SensorGUI.water_change_tick,
                             sam.SensorGUI.check_temp_alarm)


def rec_cp(self, sid, v):
    pump_in.append((sid, v))
    return orig_cp(self, sid, v)


def rec_wc(self, sid, v):
    wc_in.append((sid, v))
    return orig_wc(self, sid, v)


def rec_ta(self, sid, t, frame):
    talarm_in.append((sid, t, self._num(t)))
    return orig_ta(self, sid, t, frame)


sam.SensorGUI.control_pumps = rec_cp
sam.SensorGUI.water_change_tick = rec_wc
sam.SensorGUI.check_temp_alarm = rec_ta

root = tk.Tk()
g = sam.SensorGUI(root)


def lbl(frame, key):
    w = frame.get(key)
    return w.cget("text") if w else None


def steps():
    yield 10
    fa, fc = g.aquarium_frame_1, g.ro_tank_frame
    check("A connected over TCP", g.sensors["A"]["is_running"])
    check("C connected over TCP", g.sensors["C"]["is_running"])
    check("A firmware shown as 1.0.0", str(g.sensor_firmware.get("A")).endswith("1.0.0"),
          g.sensor_firmware.get("A"))
    check("A level label 'Level: 1000.0 mmWG'", lbl(fa, "water_gauge_label") == "Level: 1000.0 mmWG",
          lbl(fa, "water_gauge_label"))
    check("A temperature label 18.5 C", lbl(fa, "temperature_label") == "Temperature: 18.5 °C",
          lbl(fa, "temperature_label"))
    check("C level label 'Level: 1000.0 mmWG'", lbl(fc, "water_gauge_label") == "Level: 1000.0 mmWG",
          lbl(fc, "water_gauge_label"))
    rd = g.cached_readings.get("A", {})
    check("A logging cache 1000.0 / 18.5", rd.get("water_mmwg") == 1000.0 and rd.get("temp_c") == 18.5,
          rd)
    check("pump control gets the level as a number",
          any(s == "A" and v == 1000.0 for s, v in pump_in), pump_in[-1:] if pump_in else "never called")
    check("water-change logic gets the level as a number",
          any(s == "A" and v == 1000.0 for s, v in wc_in), wc_in[-1:] if wc_in else "never called")
    check("temperature alarm parses the temperature",
          any(s == "A" and n == 18.5 for s, _t, n in talarm_in), talarm_in[-1:] if talarm_in else "never called")

    # Liters display
    g.display_units["A"].update({"use_liters": True, "width": 30, "depth": 20})
    yield 3
    check("A litres display (1000 mmWG x 30 x 20 cm = 60.00 L)",
          lbl(fa, "water_gauge_label") == "Level: 60.00 Liters", lbl(fa, "water_gauge_label"))
    g.display_units["A"].update({"use_liters": False})

    # Tare
    S.set_mmwg(12.0)
    yield 4
    g.tare_sensor("A")
    check("tare works (offset -12.0)", abs(float(g.tare_offsets.get("A", 0)) + 12.0) < 0.05,
          g.tare_offsets.get("A"))
    yield 3
    check("tared label 'Level: 0.0 mmWG'", lbl(fa, "water_gauge_label") == "Level: 0.0 mmWG",
          lbl(fa, "water_gauge_label"))
    g.tare_offsets["A"] = 0.0
    S.set_mmwg(1000.0)

    # Sensor fault: R2 behaviour (bare ERR) -> SAM shows ERR, stays connected
    S.present = False
    yield 12
    check("fault: A level label shows ERR (as R2)", lbl(fa, "water_gauge_label") == "Level: ERR",
          lbl(fa, "water_gauge_label"))
    check("fault: A temperature label shows ERR (as R2)", lbl(fa, "temperature_label") == "Temperature: ERR",
          lbl(fa, "temperature_label"))
    check("fault: logging cache has no value", g.cached_readings.get("A", {}).get("water_mmwg") is None,
          g.cached_readings.get("A"))
    check("fault: sensor stays connected", g.sensors["A"]["is_running"])
    S.present = True
    yield 12
    check("recovered: A level label back", lbl(fa, "water_gauge_label") == "Level: 1000.0 mmWG",
          lbl(fa, "water_gauge_label"))

    check("no error popups", not errors, errors)
    try:
        g.cleanup_on_exit()
    except Exception as e:
        print("cleanup", e)
    fails = [n for n, ok in RESULTS if not ok]
    print("\n%d/%d checks passed" % (len(RESULTS) - len(fails), len(RESULTS)))
    os._exit(1 if fails else 0)


_gen = steps()


def _drive():
    try:
        root.after(int(float(next(_gen)) * 1000), _drive)
    except StopIteration:
        pass
    except Exception:
        traceback.print_exc()
        os._exit(2)


root.after(100, _drive)
root.mainloop()
