#!/usr/bin/env python3
"""FanBridge - runs your Windows "Fan Control" setup on Linux.

It reads the same userConfig.json that Fan Control (the Windows app) saves,
follows the same curves, and can save curve changes back into that file.

Commands (run with sudo):
  detect    find fans/sensors on this PC and write map.json
  status    show temperatures and what each fan would be set to (changes nothing)
  test NAME run one fan at 100% for 8 seconds so you can spot it
  run       take over the fans and serve the web page (the service runs this)
  restore   hand every fan back to the motherboard / card

Only the Python standard library is used.
"""
import argparse, ctypes, glob, json, os, re, shutil, signal, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0.2"
DEFAULT_DIR = "/mnt/shared/FanBridge"
PORT = 8203
HWMON_ROOT = os.environ.get("FANBRIDGE_HWMON", "/sys/class/hwmon")
STATE_FILE = os.environ.get("FANBRIDGE_STATE", "/run/fanbridge-state.json")
SAFE_PERCENT = 100          # used when a temperature cannot be read


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


# ----------------------------------------------------------------- hwmon ---
def hwmon_dir(chip):
    """Folder of the hwmon chip with this name (numbers change between boots)."""
    for d in sorted(glob.glob(os.path.join(HWMON_ROOT, "hwmon*"))):
        try:
            with open(os.path.join(d, "name")) as f:
                if f.read().strip() == chip:
                    return d
        except OSError:
            pass
    return None


def hwmon_chips():
    out = {}
    for d in sorted(glob.glob(os.path.join(HWMON_ROOT, "hwmon*"))):
        try:
            with open(os.path.join(d, "name")) as f:
                out[f.read().strip()] = d
        except OSError:
            pass
    return out


def read_int(path):
    with open(path) as f:
        return int(f.read().strip())


def write_int(path, value):
    with open(path, "w") as f:
        f.write(str(int(value)))


# ------------------------------------------------------------------ NVML ---
class Nvml:
    """Small ctypes wrapper around the NVIDIA management library."""

    def __init__(self):
        self.lib = None
        self.handles = {}
        self.error = None
        try:
            self.lib = ctypes.CDLL("libnvidia-ml.so.1")
            rc = self.lib.nvmlInit_v2()
            if rc != 0:
                self.error = "nvmlInit failed (code %d)" % rc
                self.lib = None
        except OSError as e:
            self.error = "NVIDIA library not found (%s)" % e

    def ok(self):
        return self.lib is not None

    def handle(self, uuid):
        if uuid in self.handles:
            return self.handles[uuid]
        h = ctypes.c_void_p()
        rc = self.lib.nvmlDeviceGetHandleByUUID(uuid.encode(), ctypes.byref(h))
        if rc != 0:
            raise RuntimeError("GPU %s not found (code %d)" % (uuid, rc))
        self.handles[uuid] = h
        return h

    def temp(self, uuid):
        v = ctypes.c_uint()
        rc = self.lib.nvmlDeviceGetTemperature(self.handle(uuid), 0, ctypes.byref(v))
        if rc != 0:
            raise RuntimeError("temperature read failed (code %d)" % rc)
        return float(v.value)

    def num_fans(self, uuid):
        v = ctypes.c_uint()
        rc = self.lib.nvmlDeviceGetNumFans(self.handle(uuid), ctypes.byref(v))
        return v.value if rc == 0 else 0

    def fan_percent(self, uuid, fan):
        v = ctypes.c_uint()
        rc = self.lib.nvmlDeviceGetFanSpeed_v2(self.handle(uuid), ctypes.c_uint(fan), ctypes.byref(v))
        if rc != 0:
            raise RuntimeError("fan read failed (code %d)" % rc)
        return v.value

    def set_fan(self, uuid, fan, percent):
        rc = self.lib.nvmlDeviceSetFanSpeed_v2(self.handle(uuid), ctypes.c_uint(fan), ctypes.c_uint(int(percent)))
        if rc != 0:
            raise RuntimeError("fan set failed (code %d)" % rc)

    def set_default(self, uuid, fan):
        rc = self.lib.nvmlDeviceSetDefaultFanSpeed_v2(self.handle(uuid), ctypes.c_uint(fan))
        if rc != 0:
            raise RuntimeError("fan reset failed (code %d)" % rc)


def nvidia_inventory():
    """List NVIDIA cards the proprietary driver sees: uuid, name, PCI ids."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,uuid,name,pci.device_id,pci.sub_device_id",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return []
    gpus = []
    for line in out.stdout.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 5:
            continue
        try:
            dev = int(p[3], 16) >> 16
            subvendor = int(p[4], 16) & 0xFFFF
        except ValueError:
            dev, subvendor = 0, 0
        gpus.append({"index": p[0], "uuid": p[1], "name": p[2], "device": dev, "subvendor": subvendor})
    return gpus


CHIP_RANGES = {            # Fan Control chip code -> PCI device id ranges
    "GA106": [(0x2500, 0x25FF)],
    "GA104": [(0x2480, 0x24FF), (0x2414, 0x2414)],
    "GA102": [(0x2200, 0x223F)],
    "GP107": [(0x1C80, 0x1CFF)],
}
VENDORS = {0x3842: "evga", 0x1458: "gigabyte", 0x1462: "msi", 0x1043: "asus",
           0x19DA: "zotac", 0x196E: "pny", 0x10DE: "nvidia"}


# ---------------------------------------------------------- config (JSON) ---
class ConfigFile:
    """Fan Control's userConfig.json. Saved back exactly as it was found
    (same key order, CRLF line endings) with only the edited numbers changed."""

    def __init__(self, path):
        self.path = path
        self.mtime = 0
        self.data = None
        self.crlf = True
        self.trailing_newline = False

    def load(self):
        with open(self.path, "rb") as f:
            raw = f.read()
        self.bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
        self.crlf = "\r\n" in text
        self.trailing_newline = text.endswith("\n")
        self.data = json.loads(text)
        self.mtime = os.path.getmtime(self.path)
        return self.data

    def changed(self):
        try:
            return os.path.getmtime(self.path) != self.mtime
        except OSError:
            return False

    def save(self):
        folder = os.path.dirname(self.path)
        bdir = os.path.join(folder, "backups")
        os.makedirs(bdir, exist_ok=True)
        backup = os.path.join(bdir, "userConfig_" + time.strftime("%Y%m%d-%H%M%S") + ".json")
        shutil.copy2(self.path, backup)
        text = json.dumps(self.data, indent=2, ensure_ascii=False)
        if self.trailing_newline:
            text += "\n"
        if self.crlf:
            text = text.replace("\n", "\r\n")
        raw = text.encode("utf-8")
        if self.bom:
            raw = b"\xef\xbb\xbf" + raw
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.mtime = os.path.getmtime(self.path)
        return backup

    def fc(self):
        return self.data.get("FanControl", {})


def parse_points(curve):
    pts = []
    for p in curve.get("Points") or []:
        a, b = str(p).split(",")
        pts.append((float(a), float(b)))
    pts.sort()
    return pts


def curve_kind(curve):
    if "Points" in curve and curve.get("Points"):
        return "graph"
    if "Percent" in curve and "SelectedTempSource" not in curve:
        return "flat"
    return "unsupported"


def interp(points, t):
    if t <= points[0][0]:
        return points[0][1]
    if t >= points[-1][0]:
        return points[-1][1]
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        if t0 <= t <= t1:
            if t1 == t0:
                return p1
            return p0 + (p1 - p0) * (t - t0) / (t1 - t0)
    return points[-1][1]


def friendly_source(fc, ident):
    """Readable name for a temperature source id from the Fan Control config."""
    if not ident:
        return ""
    if ident.startswith("Mix/"):
        cs = next((s for s in fc.get("CustomSensors", []) if s.get("Identifier") == ident), None)
        return (cs or {}).get("NickName") or ident[4:]
    for t in fc.get("TemperatureSensors", []):
        if t.get("Identifier") == ident and t.get("NickName"):
            return t["NickName"]
    g = gpu_key(ident)
    if g:
        for c in fc.get("Controls", []):
            k = gpu_key(c.get("Identifier"))
            if k and k[0] == g[0] and c.get("NickName"):
                name = re.sub(r"^\s*Control\s*\d+\s*-\s*", "", c["NickName"])
                return re.sub(r"\s+", " ", name).strip() + " temperature"
        return "GPU %s temperature" % g[0]
    if ident.startswith("/amdcpu/") or ident.startswith("/intelcpu/"):
        return "CPU temperature"
    l = lpc_key(ident)
    if l:
        return "Motherboard temperature %d" % (l[2] + 1)
    return ident


# ----------------------------------------------------------------- detect ---
def gpu_key(identifier):
    m = re.match(r"NVApiWrapper/(\d+-[A-Za-z0-9]+-[A-Za-z0-9]+)/(control|sensor|fan)/(\d+)", identifier or "")
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def lpc_key(identifier):
    m = re.match(r"/lpc/([a-z0-9]+)/(control|fan|temperature)/(\d+)", identifier or "")
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def linux_chip(name, chips):
    """Fan Control says 'nct6798d'; Linux calls the same chip 'nct6798'."""
    for cand in (name, name.rstrip("d"), name.upper(), name.rstrip("d").upper()):
        if cand in chips:
            return cand
    return None


def detect(cfg, map_path, force=False):
    fc = cfg.fc()
    chips = hwmon_chips()
    gpus = nvidia_inventory()
    old = {}
    if os.path.exists(map_path) and not force:
        with open(map_path) as f:
            old = json.load(f)
    newmap = {"_note": "Written by 'fanbridge detect'. Entries with \"manual\": true are never overwritten.",
              "controls": {}, "sensors": {}, "fans": {}}
    notes = []

    def keep(section, ident):
        e = old.get(section, {}).get(ident)
        return e if e and e.get("manual") else None

    # which Fan Control GPU is which Linux GPU
    gpu_names = {}
    for c in fc.get("Controls", []):
        k = gpu_key(c.get("Identifier"))
        if k:
            gpu_names.setdefault(k[0], []).append((c.get("NickName") or "").lower())
    gpu_ids = set(gpu_names)
    for s in fc.get("CustomSensors", []):
        for x in s.get("SelectedSensors", []):
            k = gpu_key(x.get("Identifier"))
            if k:
                gpu_ids.add(k[0])
    for cur in fc.get("FanCurves", []):
        k = gpu_key((cur.get("SelectedTempSource") or {}).get("Identifier"))
        if k:
            gpu_ids.add(k[0])
    gpu_map, used = {}, set()
    for gid in sorted(gpu_ids):
        chip = gid.split("-")[1].upper()
        cands = [g for g in gpus if g["uuid"] not in used and any(
            lo <= g["device"] <= hi for lo, hi in CHIP_RANGES.get(chip, []))]
        if len(cands) > 1:      # same chip twice: use the brand in the card's nickname
            names = " ".join(gpu_names.get(gid, []))
            byname = [g for g in cands if VENDORS.get(g["subvendor"], "~") in names]
            if len(byname) == 1:
                cands = byname
        if len(cands) == 1:
            gpu_map[gid] = cands[0]
            used.add(cands[0]["uuid"])
        elif cands:
            gpu_map[gid] = cands[0]
            used.add(cands[0]["uuid"])
            notes.append("GUESS: %s matched to GPU %s (%s) - more than one candidate, verify with 'test'."
                         % (gid, cands[0]["index"], cands[0]["name"]))
        else:
            notes.append("%s: no matching card under the NVIDIA driver." % gid)

    def map_sensor(ident):
        if not ident or ident in newmap["sensors"]:
            return
        k = keep("sensors", ident)
        if k:
            newmap["sensors"][ident] = k
            return
        g = gpu_key(ident)
        if g:
            if g[0] in gpu_map:
                newmap["sensors"][ident] = {"type": "nvml", "uuid": gpu_map[g[0]]["uuid"]}
            else:
                newmap["sensors"][ident] = {"type": "none"}
            return
        if ident.startswith("/amdcpu/"):
            if "k10temp" in chips:
                newmap["sensors"][ident] = {"type": "hwmon", "chip": "k10temp", "label": "Tctl"}
            else:
                newmap["sensors"][ident] = {"type": "none"}
                notes.append("CPU temperature: k10temp driver not found.")
            return
        if ident.startswith("/intelcpu/"):
            if "coretemp" in chips:
                newmap["sensors"][ident] = {"type": "hwmon", "chip": "coretemp", "label": "Package id 0"}
            else:
                newmap["sensors"][ident] = {"type": "none"}
            return
        l = lpc_key(ident)
        if l and l[1] == "temperature" and linux_chip(l[0], chips):
            newmap["sensors"][ident] = {"type": "hwmon", "chip": linux_chip(l[0], chips), "temp": l[2] + 1}
            return
        newmap["sensors"][ident] = {"type": "none"}
        notes.append("Sensor %s: no Linux match found." % ident)

    for cur in fc.get("FanCurves", []):
        src = (cur.get("SelectedTempSource") or {}).get("Identifier")
        if src and not src.startswith("Mix/"):
            map_sensor(src)
    for s in fc.get("CustomSensors", []):
        for x in s.get("SelectedSensors", []):
            map_sensor(x.get("Identifier"))

    for c in fc.get("Controls", []):
        ident = c.get("Identifier")
        if not ident:
            continue
        k = keep("controls", ident)
        if k:
            newmap["controls"][ident] = k
        else:
            entry = {"type": "none"}
            l, g = lpc_key(ident), gpu_key(ident)
            if l:
                lc = linux_chip(l[0], chips)
                d = chips.get(lc)
                n = l[2] + 1
                if d and os.path.exists(os.path.join(d, "pwm%d" % n)):
                    entry = {"type": "hwmon", "chip": lc, "pwm": n, "scale": 255}
                elif not d:
                    msg = "Motherboard fan chip '%s' not visible to Linux (try: sudo modprobe nct6775)." % l[0]
                    if msg not in notes:
                        notes.append(msg)
            elif g:
                if g[0] in gpu_map:
                    entry = {"type": "nvml", "uuid": gpu_map[g[0]]["uuid"], "fan": g[2]}
                elif g[0].split("-")[1].upper().startswith("GP") and "nouveau" in chips \
                        and os.path.exists(os.path.join(chips["nouveau"], "pwm1")):
                    entry = {"type": "hwmon", "chip": "nouveau", "pwm": 1, "scale": 100}
            newmap["controls"][ident] = entry
        fan = (c.get("PairedFanSensor") or {}).get("Identifier")
        if fan:
            k = keep("fans", fan)
            l = lpc_key(fan)
            if k:
                newmap["fans"][fan] = k
            elif l and linux_chip(l[0], chips) and os.path.exists(
                    os.path.join(chips[linux_chip(l[0], chips)], "fan%d_input" % (l[2] + 1))):
                newmap["fans"][fan] = {"type": "hwmon", "chip": linux_chip(l[0], chips), "fan": l[2] + 1}

    os.makedirs(os.path.dirname(os.path.abspath(map_path)), exist_ok=True)
    with open(map_path, "w") as f:
        json.dump(newmap, f, indent=2)
    return newmap, notes, gpus, chips


# ----------------------------------------------------------------- engine ---
class Engine:
    def __init__(self, cfg, map_path, dry=False):
        self.cfg = cfg
        self.map_path = map_path
        self.dry = dry
        self.map = {"controls": {}, "sensors": {}, "fans": {}}
        self.nvml = None
        self.lock = threading.RLock()
        self.hyst = {}          # curve name -> {"used": temp, "since": time}
        self.current = {}       # control id -> percent last commanded
        self.taken = {}         # control id -> saved original state
        self.status = {"sensors": {}, "curves": {}, "controls": [], "notes": [], "time": 0}
        self.load_map()

    def load_map(self):
        if os.path.exists(self.map_path):
            with open(self.map_path) as f:
                self.map = json.load(f)
        for k in ("controls", "sensors", "fans"):
            self.map.setdefault(k, {})
        need_nvml = any(e.get("type") == "nvml" for sec in ("controls", "sensors")
                        for e in self.map[sec].values())
        if need_nvml and self.nvml is None:
            self.nvml = Nvml()
            if not self.nvml.ok():
                log("NVIDIA: " + str(self.nvml.error))

    # -- reading
    def read_sensor(self, ident):
        e = self.map["sensors"].get(ident)
        if not e or e.get("type") == "none":
            raise RuntimeError("not mapped")
        if e["type"] == "nvml":
            if not self.nvml or not self.nvml.ok():
                raise RuntimeError("NVIDIA library unavailable")
            return self.nvml.temp(e["uuid"])
        if e["type"] == "file":
            return read_int(e["path"]) / float(e.get("div", 1000))
        d = hwmon_dir(e["chip"])
        if not d:
            raise RuntimeError("chip %s missing" % e["chip"])
        if "label" in e:
            for lab in glob.glob(os.path.join(d, "temp*_label")):
                with open(lab) as f:
                    if f.read().strip() == e["label"]:
                        return read_int(lab.replace("_label", "_input")) / 1000.0
            return read_int(os.path.join(d, "temp1_input")) / 1000.0
        return read_int(os.path.join(d, "temp%d_input" % e["temp"])) / 1000.0

    def read_rpm(self, ident):
        e = self.map["fans"].get(ident)
        try:
            if e and e.get("type") == "hwmon":
                return read_int(os.path.join(hwmon_dir(e["chip"]), "fan%d_input" % e["fan"]))
            if e and e.get("type") == "file":
                return read_int(e["path"])
        except (OSError, TypeError, ValueError):
            pass
        return None

    def source_temp(self, ident, temps):
        """Temperature for a curve source, including 'Mix/...' custom sensors."""
        if ident in temps:
            return temps[ident]
        if ident.startswith("Mix/"):
            cs = next((s for s in self.cfg.fc().get("CustomSensors", []) if s.get("Identifier") == ident), None)
            if not cs:
                raise RuntimeError("custom sensor missing")
            vals = [self.source_temp(x["Identifier"], temps) for x in cs.get("SelectedSensors", [])]
            if not vals:
                raise RuntimeError("custom sensor empty")
            fn = cs.get("SelectedMixFunction")
            # 1 = Max in Fan Control. Anything else is treated as Max too:
            # following the hottest sensor can only mean more cooling.
            if fn != 1 and ident not in self._warned:
                self._warned.add(ident)
                log("Custom sensor %s uses a mix function FanBridge does not know; using Max." % ident)
            v = max(vals)
        else:
            v = self.read_sensor(ident)
        temps[ident] = v
        return v

    _warned = set()

    # -- curves
    def curve_percent(self, curve, temps, now):
        name = curve.get("Name")
        kind = curve_kind(curve)
        if kind == "flat":
            return float(curve.get("Percent", SAFE_PERCENT)), None, "flat"
        if kind != "graph":
            return None, None, "unsupported"
        src = (curve.get("SelectedTempSource") or {}).get("Identifier")
        try:
            t = self.source_temp(src, temps)
        except Exception as e:                      # no temperature -> be safe
            return float(SAFE_PERCENT), None, "NO TEMPERATURE (%s) - running %d%%" % (e, SAFE_PERCENT)
        pts = parse_points(curve)
        h = curve.get("HysteresisConfig") or {}
        st = self.hyst.get(name)
        if st is None:
            st = self.hyst[name] = {"used": t, "pending": None}
        up, down = float(h.get("HysteresisValueUp", 0)), float(h.get("HysteresisValueDown", 0))
        at_limit = h.get("IgnoreHysteresisAtLimits") and (t <= pts[0][0] or t >= pts[-1][0])
        if at_limit:
            st["used"], st["pending"] = t, None
        elif t >= st["used"] + up or t <= st["used"] - down:
            wait = float(h.get("ResponseTimeUp" if t > st["used"] else "ResponseTimeDown", 0))
            if st["pending"] is None:
                st["pending"] = now
            if now - st["pending"] >= wait:
                st["used"], st["pending"] = t, None
        else:
            st["pending"] = None
        pct = interp(pts, st["used"])
        pct = min(pct, float(curve.get("MaximumCommand", 100)))
        return pct, t, "ok"

    # -- writing
    def take(self, ident, e):
        if ident in self.taken or self.dry:
            return
        saved = {"type": e["type"]}
        if e["type"] == "hwmon":
            d = hwmon_dir(e["chip"])
            en = os.path.join(d, "pwm%d_enable" % e["pwm"])
            saved.update(chip=e["chip"], pwm=e["pwm"], enable=read_int(en) if os.path.exists(en) else None)
            if os.path.exists(en):
                write_int(en, 1)
        elif e["type"] == "nvml":
            saved.update(uuid=e["uuid"], fan=e["fan"])
        self.taken[ident] = saved
        try:
            with open(STATE_FILE, "w") as f:
                json.dump(self.taken, f)
        except OSError:
            pass

    def write(self, ident, e, percent):
        if self.dry:
            return
        self.take(ident, e)
        if e["type"] == "hwmon":
            d = hwmon_dir(e["chip"])
            write_int(os.path.join(d, "pwm%d" % e["pwm"]), round(percent * e.get("scale", 255) / 100.0))
        elif e["type"] == "nvml":
            self.nvml.set_fan(e["uuid"], e["fan"], round(percent))
        elif e["type"] == "file":
            write_int(e["path"], round(percent))

    def tick(self, dt=1.0):
        with self.lock:
            now = time.monotonic()
            fc = self.cfg.fc()
            temps, curves, rows, notes = {}, {}, [], []
            for cur in fc.get("FanCurves", []):
                pct, t, state = self.curve_percent(cur, temps, now)
                curves[cur.get("Name")] = {"percent": pct, "temp": t, "state": state}
            for c in fc.get("Controls", []):
                ident = c.get("Identifier")
                row = {"name": c.get("NickName"), "id": ident, "percent": None, "rpm": None, "state": "",
                       "level": "ok"}
                e = self.map["controls"].get(ident, {"type": "none"})
                row["rpm"] = self.read_rpm((c.get("PairedFanSensor") or {}).get("Identifier"))
                if c.get("IsHidden"):
                    continue
                rows.append(row)
                if not c.get("Enable"):
                    row["state"] = "off in Fan Control - left to the motherboard"
                    row["level"] = "info"
                    continue
                if c.get("ManualControl"):
                    target, row["curve"] = float(c.get("ManualControlValue", SAFE_PERCENT)), "manual"
                else:
                    cname = (c.get("SelectedFanCurve") or {}).get("Name")
                    row["curve"] = cname
                    cv = curves.get(cname)
                    if not cv or cv["percent"] is None:
                        row["state"] = "curve type not supported - left to the motherboard"
                        row["level"] = "warn"
                        continue
                    target = cv["percent"] + float(c.get("SelectedOffset", 0) or 0)
                    if cv["state"] not in ("ok", "flat"):
                        row["state"] = cv["state"]
                        row["level"] = "warn"
                target = max(float(c.get("MinimumPercent", 0)), min(float(c.get("MaximumPercent", 100)), target))
                target = max(0.0, min(100.0, target))
                if e.get("type", "none") == "none":
                    row["state"] = "not controlled on Linux - left to the motherboard/card"
                    row["level"] = "info"
                    continue
                prev = self.current.get(ident)
                if prev is None:
                    new = target
                else:
                    upstep = float(c.get("SelectedCommandStepUp", 100) or 100) * dt
                    dnstep = float(c.get("SelectedCommandStepDown", 100) or 100) * dt
                    new = min(target, prev + upstep) if target > prev else max(target, prev - dnstep)
                try:
                    if prev is None or round(new) != round(prev):
                        self.write(ident, e, new)
                    self.current[ident] = new
                    row["percent"] = round(new)
                    row["state"] = row["state"] or ("dry run" if self.dry else "ok")
                except Exception as ex:
                    row["state"] = "WRITE FAILED: %s" % ex
                    row["level"] = "warn"
                    key = "w" + ident
                    if key not in self._warned:
                        self._warned.add(key)
                        log("%s: write failed: %s" % (c.get("NickName"), ex))
            self.status = {"sensors": {k: round(v, 1) for k, v in temps.items()}, "curves": curves,
                           "controls": rows, "notes": notes, "time": time.time(), "dry": self.dry,
                           "config": self.cfg.path}

    def restore(self, saved=None):
        """Give every fan back. Used on exit and by the 'restore' command."""
        saved = saved if saved is not None else self.taken
        for ident, s in list(saved.items()):
            try:
                if s["type"] == "hwmon":
                    d = hwmon_dir(s["chip"])
                    en = os.path.join(d, "pwm%d_enable" % s["pwm"])
                    if s.get("enable") not in (None, 1) and os.path.exists(en):
                        write_int(en, s["enable"])          # back to the board's own curve
                    else:
                        write_int(os.path.join(d, "pwm%d" % s["pwm"]), 255)   # unknown: full speed
                elif s["type"] == "nvml":
                    if self.nvml is None:
                        self.nvml = Nvml()
                    self.nvml.set_default(s["uuid"], s["fan"])
            except Exception as ex:
                log("restore %s failed: %s" % (ident, ex))
        self.taken = {}
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass


# -------------------------------------------------------------------- web ---
PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>FanBridge</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{background:#0b1a33;color:#d8f6ff;font-family:Segoe UI,Ubuntu,sans-serif;margin:0;padding:18px}
h1{font-size:22px;letter-spacing:2px;color:#fff;margin:0 0 2px}
.sub{color:#35e0f2;font-size:12px;letter-spacing:1px;margin-bottom:16px}
h2{font-size:14px;color:#35e0f2;letter-spacing:1px;margin:20px 0 8px;text-transform:uppercase}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}
.card{border:1px solid #2aa9c9;border-radius:6px;padding:12px;background:#10284d;box-shadow:0 0 10px #0af3}
.name{font-weight:600;color:#fff}.big{font-size:26px;color:#35e0f2}.dim{color:#8fb4c9;font-size:12px}
.warn{color:#ff6b8a;font-size:12px}
input{width:64px;background:#0b1a33;color:#fff;border:1px solid #2aa9c9;border-radius:4px;padding:4px;font-size:14px}
button{background:#12b5cb;color:#00212b;border:0;border-radius:4px;padding:8px 16px;font-weight:700;cursor:pointer}
button.small{padding:3px 8px;background:#1d4b78;color:#d8f6ff}
table{border-collapse:collapse}td{padding:2px 6px 2px 0}
#msg{margin-left:12px;color:#aeea00}
</style></head><body>
<h1>FANBRIDGE</h1><div class="sub" id="sub">LOADING</div>
<h2>Fans</h2><div class="grid" id="controls"></div>
<h2>Curves</h2><div class="grid" id="curves"></div>
<p><button onclick="save()">Save to Fan Control file</button><span id="msg"></span></p>
<p class="dim">Saving keeps a dated backup in the config folder's "backups" folder. Windows Fan Control picks the change up the next time it starts.</p>
<script>
let cfg=null,dirty=false;
async function j(u,o){const r=await fetch(u,o);return r.json()}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function status(){
  const s=await j('/api/status');
  document.getElementById('sub').textContent=(s.dry?'DRY RUN - NOT CONTROLLING FANS':'CONTROLLING FANS')+'  /  '+s.config;
  document.getElementById('controls').innerHTML=s.controls.map(c=>`<div class="card"><div class="name">${esc(c.name)}</div>
   <div class="big">${c.percent==null?'--':c.percent+' %'}</div>
   <div class="dim">${c.rpm==null?'':c.rpm+' RPM &nbsp; '}${c.curve?'curve: '+esc(c.curve):''}</div>
   <div class="${c.level=='warn'?'warn':'dim'}">${esc(c.state)}</div></div>`).join('');
  for(const n in s.curves){const e=document.getElementById('live-'+n);
    if(e){const c=s.curves[n];e.textContent=(c.temp==null?'':c.temp.toFixed(1)+' °C → ')+(c.percent==null?'not supported':Math.round(c.percent)+' %')}}
}
function draw(){
  document.getElementById('curves').innerHTML=cfg.map((c,i)=>{
    let body='';
    if(c.kind=='flat')body=`<table><tr><td>Speed</td><td><input type=number min=0 max=100 value="${c.percent}" onchange="cfg[${i}].percent=+this.value;dirty=true"> %</td></tr></table>`;
    else if(c.kind=='graph')body='<table>'+c.points.map((p,k)=>`<tr><td><input type=number step=0.1 value="${p[0]}" onchange="cfg[${i}].points[${k}][0]=+this.value;dirty=true"> °C</td>
      <td><input type=number min=0 max=100 value="${p[1]}" onchange="cfg[${i}].points[${k}][1]=+this.value;dirty=true"> %</td>
      <td>${c.points.length>2?`<button class=small onclick="cfg[${i}].points.splice(${k},1);dirty=true;draw()">x</button>`:''}</td></tr>`).join('')+
      `</table><button class=small onclick="cfg[${i}].points.push([cfg[${i}].points.at(-1)[0]+5,100]);dirty=true;draw()">+ point</button>`;
    else body='<div class=warn>This curve type is not supported by FanBridge.</div>';
    return `<div class="card"><div class="name">${esc(c.name)}</div><div class="dim">${esc(c.source_name||'')}</div>
      <div class="big" style="font-size:18px" id="live-${esc(c.name)}"></div>${body}</div>`}).join('');
}
async function load(){cfg=await j('/api/curves');draw()}
async function save(){
  const r=await j('/api/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});
  document.getElementById('msg').textContent=r.ok?'Saved. Backup: '+r.backup:'NOT saved: '+r.error;
  if(r.ok){dirty=false;load()}
}
load();status();setInterval(status,2000);
</script></body></html>"""


def make_handler(engine):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self.send(200, PAGE, "text/html; charset=utf-8")
            elif self.path == "/api/status":
                with engine.lock:
                    self.send(200, json.dumps(engine.status))
            elif self.path == "/api/curves":
                with engine.lock:
                    out = []
                    for c in engine.cfg.fc().get("FanCurves", []):
                        k = curve_kind(c)
                        src = (c.get("SelectedTempSource") or {}).get("Identifier")
                        item = {"name": c.get("Name"), "kind": k, "source": src,
                                "source_name": friendly_source(engine.cfg.fc(), src)}
                        if k == "graph":
                            item["points"] = [list(p) for p in parse_points(c)]
                        elif k == "flat":
                            item["percent"] = c.get("Percent")
                        out.append(item)
                    self.send(200, json.dumps(out))
            else:
                self.send(404, "{}")

        def do_POST(self):
            if self.path != "/api/save":
                return self.send(404, "{}")
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if origin and origin.split("//")[-1] != host:        # only our own page may save
                return self.send(403, json.dumps({"ok": False, "error": "wrong origin"}))
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                with engine.lock:
                    if engine.cfg.changed():
                        engine.cfg.load()
                    curves = {c.get("Name"): c for c in engine.cfg.fc().get("FanCurves", [])}
                    for item in body:
                        c = curves.get(item.get("name"))
                        if not c:
                            continue
                        k = curve_kind(c)
                        if k == "flat":
                            p = float(item["percent"])
                            if not 0 <= p <= 100:
                                raise ValueError("speed must be 0-100")
                            c["Percent"] = int(p) if p == int(p) else p
                        elif k == "graph":
                            pts = sorted((float(a), float(b)) for a, b in item["points"])
                            if len(pts) < 2:
                                raise ValueError("a curve needs at least two points")
                            if any(not 0 <= b <= 100 for _, b in pts):
                                raise ValueError("speed must be 0-100")
                            c["Points"] = ["%s,%s" % (fmt(a), fmt(b)) for a, b in pts]
                    backup = engine.cfg.save()
                    engine.hyst = {}
                self.send(200, json.dumps({"ok": True, "backup": os.path.basename(backup)}))
            except Exception as ex:
                self.send(200, json.dumps({"ok": False, "error": str(ex)}))
    return H


def fmt(x):
    return str(int(x)) if float(x) == int(x) else ("%.1f" % x).rstrip("0").rstrip(".")


# ------------------------------------------------------------------- main ---
def print_status(engine):
    s = engine.status
    print("\nTemperatures:")
    for k, v in s["sensors"].items():
        print("  %-42s %5.1f C" % (friendly_source(engine.cfg.fc(), k), v))
    print("\nFans:")
    for c in s["controls"]:
        print("  %-30s %5s  %9s  %s" % (c["name"], "--" if c["percent"] is None else "%d%%" % c["percent"],
                                        "" if c["rpm"] is None else "%d RPM" % c["rpm"], c["state"]))
    print()


def main():
    ap = argparse.ArgumentParser(description="FanBridge %s" % VERSION)
    ap.add_argument("command", choices=["detect", "status", "test", "run", "restore"])
    ap.add_argument("name", nargs="?", help="fan name for 'test'")
    ap.add_argument("--dir", default=DEFAULT_DIR, help="FanBridge folder (default %s)" % DEFAULT_DIR)
    ap.add_argument("--config", help="path to userConfig.json (default <dir>/config/userConfig.json)")
    ap.add_argument("--map", help="path to map.json (default /etc/fanbridge/map.json)")
    ap.add_argument("--dry-run", action="store_true", help="calculate but never touch a fan")
    ap.add_argument("--force", action="store_true", help="detect: rebuild map.json from scratch")
    ap.add_argument("--port", type=int, default=PORT)
    a = ap.parse_args()
    cfg_path = a.config or os.path.join(a.dir, "config", "userConfig.json")
    # The fan map belongs to one operating system install, so it lives on that
    # system's own drive, not on the shared one.
    map_path = a.map or os.environ.get("FANBRIDGE_MAP") or "/etc/fanbridge/map.json"

    if a.command == "restore":
        saved = {}
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as f:
                saved = json.load(f)
        eng = Engine(ConfigFile(cfg_path), map_path)
        eng.restore(saved)
        print("Fans handed back (%d)." % len(saved))
        return

    cfg = ConfigFile(cfg_path)
    try:
        cfg.load()
    except Exception as ex:
        sys.exit("Cannot read %s: %s" % (cfg_path, ex))

    if a.command == "detect":
        m, notes, gpus, chips = detect(cfg, map_path, a.force)
        print("\nSensor chips Linux sees: " + (", ".join(chips) or "none"))
        print("NVIDIA cards (NVIDIA driver): " + (", ".join("%s %s" % (g["index"], g["name"]) for g in gpus) or "none"))
        print("\n%-32s %s" % ("Fan Control name", "Linux control"))
        for c in cfg.fc().get("Controls", []):
            if c.get("IsHidden"):
                continue
            e = m["controls"].get(c.get("Identifier"), {})
            if e.get("type") == "hwmon":
                d = "%s pwm%d" % (e["chip"], e["pwm"])
            elif e.get("type") == "nvml":
                d = "NVIDIA %s fan %d" % (e["uuid"][:12], e["fan"])
            else:
                d = "-- NOT FOUND --"
            print("%-32s %s" % (c.get("NickName"), d))
        print("\nTemperature sources:")
        for k, e in m["sensors"].items():
            print("  %-42s %s" % (k, "-- NOT FOUND --" if e.get("type") == "none" else
                                  (e.get("chip") or "NVIDIA " + e.get("uuid", "")[:12])))
        for n in notes:
            print("NOTE: " + n)
        print("\nSaved %s\n" % map_path)
        return

    if a.command == "status":
        eng = Engine(cfg, map_path, dry=True)
        eng.tick()
        print_status(eng)
        return

    if a.command == "test":
        if not a.name:
            sys.exit("Give the fan's name, e.g.: test \"Back Fan\"")
        eng = Engine(cfg, map_path)
        c = next((c for c in cfg.fc().get("Controls", [])
                  if a.name.lower() in (c.get("NickName") or "").lower() and not c.get("IsHidden")), None)
        e = eng.map["controls"].get(c.get("Identifier")) if c else None
        if not c or not e or e.get("type") == "none":
            sys.exit("No controllable fan matches '%s'." % a.name)
        print("%s -> 100%% for 8 seconds..." % c.get("NickName"))
        try:
            eng.write(c["Identifier"], e, 100)
            time.sleep(8)
        finally:
            eng.restore()
        print("Handed back.")
        return

    # run
    eng = Engine(cfg, map_path, dry=a.dry_run)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *x: stop.set())
    signal.signal(signal.SIGINT, lambda *x: stop.set())
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(eng))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log("FanBridge %s running%s. Page: http://127.0.0.1:%d  Config: %s"
        % (VERSION, " (DRY RUN)" if a.dry_run else "", a.port, cfg_path))
    last = time.monotonic()
    try:
        while not stop.is_set():
            try:
                if cfg.changed():
                    with eng.lock:
                        cfg.load()
                        eng.hyst = {}
                    log("Config file changed - reloaded.")
            except Exception as ex:
                log("Config reload failed (keeping the last good one): %s" % ex)
            now = time.monotonic()
            try:
                eng.tick(max(0.2, now - last))
            except Exception as ex:
                log("tick error: %s" % ex)
            last = now
            stop.wait(1.0)
    finally:
        eng.restore()
        log("Stopped - fans handed back.")


if __name__ == "__main__":
    main()
