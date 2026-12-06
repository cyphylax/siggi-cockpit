#!/usr/bin/env python3
"""Siggi-Cockpit v2 – Backend auf CT 400 (hermes-engine).

Nur Python-Standardbibliothek. Liefert die Oberfläche aus und stellt
Live-Daten bereit: Telemetrie (CT 400 + pve), Proxmox-Gäste, Wächter,
Layout-Speicher und einen Chat-Proxy zur Hermes Engine (API-Server 127.0.0.1:8642).
Alle /api/*-Pfade brauchen "Authorization: Bearer <COCKPIT_TOKEN>".
"""
import hmac, json, os, re, socket, sqlite3, ssl, tarfile, tempfile, threading, time, subprocess, urllib.request, urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
LAYOUT_FILE = BASE / "data" / "layout.json"
GUARD_FILE = BASE / "guard.json"
HOME = Path.home()

# Kanban Board
KANBAN_DB = HOME / ".hermes" / "kanban.db"



def read_env(path):
    out = {}
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


CFG = read_env(BASE / "cockpit.env")
PVE = read_env(HOME / ".config/hermes/proxmox.env")
HERMES_ENV = read_env(HOME / ".hermes/.env")

BIND = CFG.get("COCKPIT_BIND", "127.0.0.1")
PORT = int(CFG.get("COCKPIT_PORT", "9120"))
TOKEN = CFG.get("COCKPIT_TOKEN", "")
HERMES_URL = CFG.get("HERMES_API_URL", "http://127.0.0.1:8642")
# Spracheingabe: Wyoming-STT (Parakeet) auf CT 301, wie bei den Satelliten. Audio bleibt im Haus.
STT_HOST = CFG.get("STT_HOST", "siggi.mais.home")
STT_PORT = int(CFG.get("STT_PORT", "10300"))
STT_LANG = CFG.get("STT_LANG", "de")
STT_MAX_BYTES = 16000 * 2 * 30  # höchstens 30 s PCM 16 kHz mono s16le
# Sprachausgabe: Wyoming-TTS (TTS-Normalisierer -> Piper thorsten) auf CT 301, wie bei den Satelliten.
TTS_HOST = CFG.get("TTS_HOST", STT_HOST)
TTS_PORT = int(CFG.get("TTS_PORT", "10200"))
TTS_VOICE = CFG.get("TTS_VOICE", "")
HERMES_KEY = HERMES_ENV.get("API_SERVER_KEY", "")
HERMES_MODEL = CFG.get("HERMES_MODEL", "hermes-agent")
HERMES_DASH = CFG.get("HERMES_DASHBOARD_URL", "http://hermes-engine.mais.home:9119")
NB_URL = CFG.get("NOTEBOOK_MCP_URL", "http://127.0.0.1:9130/mcp")
NB_KEY = HERMES_ENV.get("NOTEBOOK_MCP_TOKEN", "")

UNVERIFIED = ssl._create_unverified_context()


# ---------------------------------------------------------------- Telemetrie
class Telemetry:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}
        self._cpu_prev = None
        self._net_prev = None

    @staticmethod
    def _cpu_times():
        with open("/proc/stat") as f:
            parts = [int(x) for x in f.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return sum(parts), idle

    @staticmethod
    def _net():
        rx = tx = 0
        with open("/proc/net/dev") as f:
            for line in f.readlines()[2:]:
                name, rest = line.split(":", 1)
                if name.strip() == "lo":
                    continue
                v = rest.split()
                rx += int(v[0]); tx += int(v[8])
        return rx, tx

    def sample(self):
        now = time.time()
        total, idle = self._cpu_times()
        cpu = 0.0
        if self._cpu_prev:
            dt, di = total - self._cpu_prev[0], idle - self._cpu_prev[1]
            cpu = 0.0 if dt <= 0 else max(0.0, min(100.0, 100.0 * (1 - di / dt)))
        self._cpu_prev = (total, idle)
        rx, tx = self._net()
        rx_rate = tx_rate = 0.0
        if self._net_prev:
            dt = now - self._net_prev[0]
            if dt > 0:
                rx_rate = max(0.0, (rx - self._net_prev[1]) / dt)
                tx_rate = max(0.0, (tx - self._net_prev[2]) / dt)
        self._net_prev = (now, rx, tx)
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) * 1024
        st = os.statvfs("/")
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        with self.lock:
            self.data = {
                "host": socket.gethostname(),
                "ts": int(now),
                "cpu": round(cpu, 1),
                "cores": os.cpu_count(),
                "load": list(os.getloadavg()),
                "mem_total": mem.get("MemTotal", 0),
                "mem_used": mem.get("MemTotal", 0) - mem.get("MemAvailable", 0),
                "swap_total": mem.get("SwapTotal", 0),
                "swap_used": mem.get("SwapTotal", 0) - mem.get("SwapFree", 0),
                "disk_total": st.f_blocks * st.f_frsize,
                "disk_used": (st.f_blocks - st.f_bfree) * st.f_frsize,
                "net_rx": round(rx_rate), "net_tx": round(tx_rate),
                "uptime": int(up),
            }

    def get(self):
        with self.lock:
            return dict(self.data)


TELE = Telemetry()


# ---------------------------------------------------------------- Proxmox
def pve_get(path):
    host = PVE.get("PROXMOX_HOST", "")
    base = host if host.startswith("http") else f"https://{host}:8006"
    name = PVE.get("PROXMOX_TOKEN_NAME", "")
    user = PVE.get("PROXMOX_USER", "")
    tokid = name if "!" in name else f"{user}!{name}"
    req = urllib.request.Request(base + "/api2/json" + path,
                                 headers={"Authorization": f"PVEAPIToken={tokid}={PVE.get('PROXMOX_TOKEN_VALUE', '')}"})
    verify = PVE.get("PROXMOX_VERIFY_SSL", "true").lower() in ("1", "true", "yes")
    ctx = None if verify else UNVERIFIED
    with urllib.request.urlopen(req, timeout=6, context=ctx) as r:
        return json.loads(r.read().decode())["data"]


class Proxmox:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"ok": False, "error": "noch keine Daten"}

    def refresh(self):
        try:
            nodes, guests = [], []
            for n in pve_get("/nodes"):
                nn = n["node"]
                s = pve_get(f"/nodes/{nn}/status")
                storages = []
                try:
                    for st in pve_get(f"/nodes/{nn}/storage"):
                        if not st.get("active") or not st.get("enabled", 1):
                            continue
                        storages.append({
                            "name": st.get("storage", "?"), "type": st.get("type", ""),
                            "used": st.get("used", 0), "total": st.get("total", 0),
                        })
                except Exception:
                    pass
                nodes.append({
                    "name": nn, "status": n.get("status"),
                    "cpu": round(100 * s.get("cpu", 0), 1), "cores": s.get("cpuinfo", {}).get("cpus"),
                    "load": s.get("loadavg"),
                    "mem_used": s.get("memory", {}).get("used", 0), "mem_total": s.get("memory", {}).get("total", 0),
                    "disk_used": s.get("rootfs", {}).get("used", 0), "disk_total": s.get("rootfs", {}).get("total", 0),
                    "uptime": s.get("uptime", 0), "pveversion": s.get("pveversion", ""),
                    "storages": storages,
                })
                for typ in ("lxc", "qemu"):
                    for g in pve_get(f"/nodes/{nn}/{typ}"):
                        guests.append({
                            "vmid": int(g.get("vmid", 0)), "name": g.get("name", ""), "type": typ,
                            "node": nn, "status": g.get("status", "?"),
                            "cpu": round(100 * float(g.get("cpu", 0) or 0), 1), "cpus": g.get("cpus"),
                            "mem": g.get("mem", 0), "maxmem": g.get("maxmem", 0),
                            "disk": g.get("disk", 0), "maxdisk": g.get("maxdisk", 0),
                            "uptime": g.get("uptime", 0),
                        })
            guests.sort(key=lambda g: g["vmid"])
            tasks = []
            try:
                since = time.time() - 86400
                for t in pve_get("/cluster/tasks"):
                    st = t.get("status")
                    if st and st != "OK" and t.get("endtime", 0) >= since:
                        tasks.append({"type": t.get("type"), "id": t.get("id"), "status": st,
                                      "end": t.get("endtime"), "node": t.get("node")})
            except Exception:
                pass
            d = {"ok": True, "ts": int(time.time()), "nodes": nodes, "guests": guests, "failed_tasks": tasks[:20]}
        except Exception as e:
            d = {"ok": False, "ts": int(time.time()), "error": f"{type(e).__name__}: {e}"[:300]}
        with self.lock:
            self.data = d

    def get(self):
        with self.lock:
            return dict(self.data)


PROX = Proxmox()


# ---------------------------------------------------------------- CVE-Scan (debsecan)
# pve schiebt täglich dpkg-Statusdateien aller Container (+ pve) als tar.gz nach data/cve-inventar.tar.gz.
# Abgleich lokal mit debsecan (Debian Security Tracker), Paketlisten verlassen das Haus nicht.
CVE_INV = BASE / "data" / "cve-inventar.tar.gz"
CVE_OUT = BASE / "data" / "cve.json"
CVE_SUITE = CFG.get("CVE_SUITE", "trixie")
CVE_EVERY = int(CFG.get("CVE_RESCAN_SECONDS", "21600"))  # Tracker-Daten alle 6 h neu abgleichen
CVE_LINE = re.compile(r"^((?:CVE|TEMP)-\S+)\s+(\S+)(?:\s+\((.*)\))?\s*$")
# Container nutzen den Kernel von pve: Kernel-Pakete (v. a. linux-libc-dev) zählen dort nicht. VMs und pve haben eigene Kernel.
CVE_KERNEL_PKG = re.compile(r"^linux-(libc-dev|image|headers|kbuild|tools|modules)")
CVE_OWN_KERNEL = {x.strip() for x in CFG.get("CVE_VM_IDS", "100,116,150,202").split(",") if x.strip()} | {"pve"}


def wyoming_stt(pcm):
    """PCM s16le 16 kHz mono -> Text über das Wyoming-Protokoll (transcribe, audio-start/chunk/stop, transcript)."""
    fmt = {"rate": 16000, "width": 2, "channels": 1}
    with socket.create_connection((STT_HOST, STT_PORT), timeout=10) as so:
        so.settimeout(60)
        def ev(typ, data=None, payload=b""):
            d = json.dumps(data or {}).encode()
            hdr = {"type": typ, "data_length": len(d)}
            if payload:
                hdr["payload_length"] = len(payload)
            so.sendall(json.dumps(hdr).encode() + b"\n" + d + payload)
        ev("transcribe", {"language": STT_LANG})
        ev("audio-start", dict(fmt, timestamp=0))
        step = 16000 * 2  # 1-s-Blöcke
        for i in range(0, len(pcm), step):
            ev("audio-chunk", dict(fmt, timestamp=i // 32), pcm[i:i + step])
        ev("audio-stop", {"timestamp": len(pcm) // 32})
        f = so.makefile("rb")
        while True:
            line = f.readline(65536)
            if not line:
                raise RuntimeError("STT hat die Verbindung beendet")
            h = json.loads(line)
            data = h.get("data") or {}
            if h.get("data_length"):
                data.update(json.loads(f.read(h["data_length"])))
            if h.get("payload_length"):
                f.read(h["payload_length"])
            if h.get("type") == "transcript":
                return str(data.get("text", "")).strip()
            if h.get("type") == "error":
                raise RuntimeError(str(data.get("text", "STT-Fehler"))[:120])


# Aussprache: englische Fachwörter für die deutsche Piper-Stimme lautschriftlich umschreiben.
# Liste in ~/cockpit/aussprache.json ("Wort": "Schreibweise zum Vorlesen"), wird bei Änderung selbst neu geladen.
_AUSSP = {"mtime": None, "rx": None, "map": {}}
def aussprache(text):
    try:
        f = BASE / "aussprache.json"
        mt = f.stat().st_mtime
        if _AUSSP["mtime"] != mt:
            m = {k.lower(): v for k, v in json.loads(f.read_text(encoding="utf-8")).items()}
            keys = sorted(m, key=len, reverse=True)
            rx = re.compile(r"(?<![^\W_])(" + "|".join(re.escape(k) for k in keys) + r")(s|e|es|en|n|er|ern)?(?![^\W_])", re.I) if keys else None
            _AUSSP.update(mtime=mt, rx=rx, map=m)
        if _AUSSP["rx"]:
            return _AUSSP["rx"].sub(lambda g: _AUSSP["map"][g.group(1).lower()] + (g.group(2) or ""), text)
    except Exception:
        pass
    return text


def wyoming_tts(text):
    """Text -> WAV über das Wyoming-Protokoll (synthesize -> audio-start/chunk/stop)."""
    text = aussprache(text)
    data = {"text": text}
    if TTS_VOICE:
        data["voice"] = {"name": TTS_VOICE}
    with socket.create_connection((TTS_HOST, TTS_PORT), timeout=10) as so:
        so.settimeout(60)
        d = json.dumps(data).encode()
        so.sendall(json.dumps({"type": "synthesize", "data_length": len(d)}).encode() + b"\n" + d)
        f = so.makefile("rb")
        fmt, pcm = None, bytearray()
        while True:
            line = f.readline(65536)
            if not line:
                break
            h = json.loads(line)
            ev = h.get("data") or {}
            if h.get("data_length"):
                ev.update(json.loads(f.read(h["data_length"])))
            payload = f.read(h["payload_length"]) if h.get("payload_length") else b""
            typ = h.get("type")
            if typ == "audio-start":
                fmt = ev
            elif typ == "audio-chunk":
                fmt = fmt or ev
                pcm += payload
                if len(pcm) > 40_000_000:
                    raise RuntimeError("Audio zu lang")
            elif typ == "audio-stop":
                break
            elif typ == "error":
                raise RuntimeError(str(ev.get("text", "TTS-Fehler"))[:120])
    if not fmt or not pcm:
        raise RuntimeError("keine Audiodaten")
    rate, width, ch = int(fmt.get("rate", 22050)), int(fmt.get("width", 2)), int(fmt.get("channels", 1))
    import struct
    hdr = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, ch, rate, rate * width * ch, width * ch, width * 8) + b"data" + struct.pack("<I", len(pcm))
    return hdr + bytes(pcm)


class CveScan:
    def __init__(self):
        self.lock = threading.Lock()
        try:
            self.data = json.loads(CVE_OUT.read_text(encoding="utf-8"))
        except Exception:
            self.data = {"ok": False, "error": "noch kein Inventar", "hosts": []}
        self.inv_mtime = self.data.get("inv_mtime", 0)

    def _scan_file(self, path, container=True):
        r = subprocess.run(["debsecan", "--suite", CVE_SUITE, "--status", str(path), "--format", "summary"],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or "debsecan Fehler").strip()[:120])
        cves, fixed, high, remote, pk, ign = set(), set(), set(), set(), {}, set()
        for line in r.stdout.splitlines():
            m = CVE_LINE.match(line.strip())
            if not m:
                continue
            cve, pkg, flags = m.group(1), m.group(2), (m.group(3) or "")
            if container and CVE_KERNEL_PKG.match(pkg):
                ign.add(cve)
                continue
            cves.add(cve)
            if "high urgency" in flags:
                high.add(cve)
            if "remotely exploitable" in flags:
                remote.add(cve)
            if re.search(r"(^|, )fixed($|,)", flags):
                fixed.add(cve)
                pk.setdefault(pkg, set()).add(cve)
        top = sorted(((p, len(c)) for p, c in pk.items()), key=lambda x: -x[1])[:5]
        return {"cves": len(cves), "fixed": len(fixed), "high": len(high), "high_fixed": len(high & fixed),
                "remote_fixed": len(remote & fixed), "kernel_ign": len(ign - cves),
                "top": [{"pkg": p, "n": n} for p, n in top]}

    def refresh(self):
        try:
            mt = int(CVE_INV.stat().st_mtime)
        except OSError:
            return
        if mt == self.inv_mtime and time.time() - self.data.get("ts", 0) < CVE_EVERY:
            return
        hosts, stand = [], None
        try:
            with tempfile.TemporaryDirectory() as td, tarfile.open(CVE_INV) as tf:
                tf.extractall(td, filter="data")
                st = Path(td) / "stand"
                stand = st.read_text().strip()[:40] if st.is_file() else None
                for f in sorted(Path(td).glob("*.status")):
                    name = f.stem
                    try:
                        hosts.append({"host": name, "ok": True, **self._scan_file(f, container=name.split("-")[0] not in CVE_OWN_KERNEL)})
                    except Exception as e:
                        hosts.append({"host": name, "ok": False, "error": str(e)[:120]})
            hosts.sort(key=lambda h: (-h.get("high_fixed", 0), -h.get("fixed", 0), h["host"]))
            d = {"ok": True, "ts": int(time.time()), "inv_mtime": mt, "stand": stand, "suite": CVE_SUITE, "hosts": hosts}
        except Exception as e:
            d = {"ok": False, "ts": int(time.time()), "inv_mtime": mt, "error": f"{type(e).__name__}: {e}"[:160], "hosts": []}
        with self.lock:
            self.data, self.inv_mtime = d, mt
        try:
            CVE_OUT.write_text(json.dumps(d), encoding="utf-8")
        except OSError:
            pass

    def get(self):
        with self.lock:
            d = dict(self.data)
        try:
            d["inv_age"] = int(time.time() - CVE_INV.stat().st_mtime)
        except OSError:
            d["inv_age"] = None
        return d


CVE = CveScan()


# ---------------------------------------------------------------- Offene Security-Updates
# dpkg-Stände aus dem pve-Inventar gegen den Packages-Index von trixie-security (deb.debian.org).
# Zählt Pakete, für die debian-security eine neuere Version hat. Auf den Hosts ändert sich nichts.
SEC_URL = CFG.get("SECUPD_URL", "https://deb.debian.org/debian-security/dists/trixie-security")
SEC_COMPS = [c.strip() for c in CFG.get("SECUPD_COMPONENTS", "main,contrib,non-free,non-free-firmware").split(",") if c.strip()]
SEC_EVERY = int(CFG.get("SECUPD_RESCAN_SECONDS", "21600"))
SEC_OUT = BASE / "data" / "secupd.json"
SEC_PKG = re.compile(r"^Package: (\S+)", re.M)
SEC_VER = re.compile(r"^Version: (\S+)", re.M)
SEC_INST = re.compile(r"^Status: .* installed$", re.M)


class SecUpdates:
    def __init__(self):
        self.lock = threading.Lock()
        try:
            self.data = json.loads(SEC_OUT.read_text(encoding="utf-8"))
        except Exception:
            self.data = {"ok": False, "error": "noch nicht abgeglichen", "hosts": []}
        self.inv_mtime = self.data.get("inv_mtime", 0)

    @staticmethod
    def _blocks(text):
        for b in text.split("\n\n"):
            m, v = SEC_PKG.search(b), SEC_VER.search(b)
            if m and v:
                yield b, m.group(1), v.group(1)

    def _index(self, apt_pkg):
        import lzma
        sec = {}
        for comp in SEC_COMPS:
            url = f"{SEC_URL}/{comp}/binary-amd64/Packages.xz"
            try:
                with urllib.request.urlopen(url, timeout=60) as r:
                    text = lzma.decompress(r.read()).decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if comp != "main" and e.code == 404:
                    continue
                raise
            for _, p, v in self._blocks(text):
                if p not in sec or apt_pkg.version_compare(v, sec[p]) > 0:
                    sec[p] = v
        return sec

    def refresh(self):
        try:
            mt = int(CVE_INV.stat().st_mtime)
        except OSError:
            return
        if mt == self.inv_mtime and time.time() - self.data.get("ts", 0) < SEC_EVERY:
            return
        try:
            import apt_pkg
            apt_pkg.init()
            sec = self._index(apt_pkg)
            hosts, stand = [], None
            with tempfile.TemporaryDirectory() as td, tarfile.open(CVE_INV) as tf:
                tf.extractall(td, filter="data")
                st = Path(td) / "stand"
                stand = st.read_text().strip()[:40] if st.is_file() else None
                for f in sorted(Path(td).glob("*.status")):
                    name = f.stem
                    container = name.split("-")[0] not in CVE_OWN_KERNEL
                    try:
                        pk = []
                        for b, p, v in self._blocks(f.read_text(encoding="utf-8", errors="replace")):
                            if not SEC_INST.search(b) or p not in sec:
                                continue
                            if container and CVE_KERNEL_PKG.match(p):
                                continue
                            if apt_pkg.version_compare(sec[p], v) > 0:
                                pk.append({"pkg": p, "have": v, "new": sec[p]})
                        hosts.append({"host": name, "ok": True, "n": len(pk), "pkgs": pk[:12]})
                    except Exception as e:
                        hosts.append({"host": name, "ok": False, "error": str(e)[:120]})
            d = {"ok": True, "ts": int(time.time()), "inv_mtime": mt, "stand": stand, "index": len(sec), "hosts": hosts}
        except Exception as e:
            d = {"ok": False, "ts": int(time.time()), "inv_mtime": mt, "error": f"{type(e).__name__}: {e}"[:160], "hosts": []}
        with self.lock:
            self.data, self.inv_mtime = d, (mt if d["ok"] else self.inv_mtime)
        try:
            SEC_OUT.write_text(json.dumps(d), encoding="utf-8")
        except OSError:
            pass

    def get(self):
        with self.lock:
            return dict(self.data)


SECUPD = SecUpdates()


# ---------------------------------------------------------------- OpenVAS (CT 117)
# Abruf als Kindprozess unter netz-secret: das Passwort bleibt in der Vault, nie in cockpit.env.
OV_OUT = BASE / "data" / "openvas.json"
OV_CMD = [str(Path.home() / "bin" / "netz-secret"), "run", "openvas/gmp", "--", "python3", str(BASE / "openvas_fetch.py")]
OV_FULL_MAX_AGE = 8 * 86400


class OpenVas:
    def __init__(self):
        self.lock = threading.Lock()
        try:
            self.data = json.loads(OV_OUT.read_text(encoding="utf-8"))
        except Exception:
            self.data = {"ok": False, "error": "noch nicht abgefragt", "tasks": [], "top": []}

    def refresh(self):
        try:
            r = subprocess.run(OV_CMD, capture_output=True, text=True, timeout=240)
            d = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else None
            if not isinstance(d, dict):
                d = {"ok": False, "error": f"netz-secret Exit {r.returncode}"}
        except Exception as e:
            d = {"ok": False, "error": type(e).__name__}
        d.setdefault("ts", int(time.time()))
        with self.lock:
            if d.get("ok"):
                self.data = d
            else:
                old = dict(self.data)
                old.update(ok=False, error=str(d.get("error", "?"))[:160], err_ts=int(time.time()))
                self.data = old
            snap = dict(self.data)
        try:
            OV_OUT.write_text(json.dumps(snap), encoding="utf-8")
        except OSError:
            pass

    def get(self):
        with self.lock:
            return dict(self.data)


OV = OpenVas()


def iso_age(s):
    try:
        import calendar
        return time.time() - calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


# ---------------------------------------------------------------- Wächter
def probe(check):
    t0 = time.time()
    kind = check.get("kind", "tcp")
    try:
        if kind == "tcp":
            with socket.create_connection((check["host"], int(check["port"])), timeout=3):
                pass
            ok, info = True, "offen"
        elif kind == "http":
            req = urllib.request.Request(check["url"], method="GET")
            try:
                with urllib.request.urlopen(req, timeout=5, context=UNVERIFIED) as r:
                    code = r.status
            except urllib.error.HTTPError as e:
                code = e.code
            ok = code < 500
            info = f"HTTP {code}"
        elif kind == "unit":
            r = subprocess.run(["systemctl", "--user", "is-active", check["unit"]],
                               capture_output=True, text=True, timeout=5)
            state = r.stdout.strip() or r.stderr.strip()
            ok, info = state == "active", state
        elif kind == "pve_lxc":
            node = check.get("node", "pve")
            st = pve_get(f"/nodes/{node}/lxc/{check['vmid']}/status/current")
            state = st.get("status", "?")
            ok, info = state == "running", state
        else:
            ok, info = False, "unbekannte Art"
    except Exception as e:
        ok, info = False, type(e).__name__
    return {"name": check.get("name", "?"), "group": check.get("group", ""), "ok": ok, "info": info,
            "ms": round((time.time() - t0) * 1000)}


class Guard:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"ts": 0, "checks": [], "alerts": [], "level": "unknown"}

    def refresh(self):
        try:
            checks = json.loads(GUARD_FILE.read_text(encoding="utf-8"))
        except Exception:
            checks = []
        results = [probe(c) for c in checks]
        alerts = []
        for r in results:
            if not r["ok"]:
                alerts.append({"level": "bad", "text": f"{r['name']}: {r['info']}"})
        t = TELE.get()
        if t.get("disk_total") and t["disk_used"] / t["disk_total"] > 0.85:
            alerts.append({"level": "warn", "text": "CT 400 Platte über 85 %"})
        if t.get("mem_total") and t["mem_used"] / t["mem_total"] > 0.90:
            alerts.append({"level": "warn", "text": "CT 400 RAM über 90 %"})
        p = PROX.get()
        if not p.get("ok"):
            alerts.append({"level": "bad", "text": "Proxmox-API: " + str(p.get("error", ""))[:120]})
        else:
            for n in p.get("nodes", []):
                if n["disk_total"] and n["disk_used"] / n["disk_total"] > 0.85:
                    alerts.append({"level": "warn", "text": f"{n['name']}: Root-Platte über 85 %"})
            for tsk in p.get("failed_tasks", []):
                alerts.append({"level": "warn", "text": f"PVE-Task {tsk['type']} {tsk.get('id') or ''}: {tsk['status']}"[:140]})
        try:
            inv_age = time.time() - CVE_INV.stat().st_mtime
        except OSError:
            inv_age = None
        if inv_age is not None and inv_age > 48 * 3600:
            alerts.append({"level": "warn", "text": "Paket-Inventar von pve älter als 48 h"})
        su = SECUPD.get()
        if su.get("ok"):
            sh = [h for h in su["hosts"] if h.get("n")]
            if sh:
                alerts.append({"level": "warn", "text": f"Security-Updates offen: {sum(h['n'] for h in sh)} Pakete auf {len(sh)} Host(s)"})
        elif su.get("ts"):
            alerts.append({"level": "warn", "text": "Security-Update-Abgleich: " + str(su.get("error", ""))[:100]})
        ov = OV.get()
        if ov.get("tasks"):
            crit = sum(t["counts"].get("critical", 0) for t in ov["tasks"])
            high = sum(t["counts"].get("high", 0) for t in ov["tasks"])
            if crit or high:
                alerts.append({"level": "bad" if crit else "warn", "text": f"OpenVAS: {crit} kritisch, {high} hoch"})
            for t in ov["tasks"]:
                if t.get("scanner") == "OpenVAS Default" and t.get("schedule") and t.get("last"):
                    a = iso_age(t["last"].get("end") or t["last"].get("ts") or "")
                    if a is not None and a > OV_FULL_MAX_AGE:
                        alerts.append({"level": "warn", "text": f"OpenVAS: letzter Vollscan „{t['name']}“ älter als 8 Tage"[:140]})
        if not ov.get("ok") and ov.get("err_ts"):
            alerts.append({"level": "warn", "text": "OpenVAS-Abruf: " + str(ov.get("error", ""))[:100]})
        level = "bad" if any(a["level"] == "bad" for a in alerts) else ("warn" if alerts else "ok")
        with self.lock:
            self.data = {"ts": int(time.time()), "checks": results, "alerts": alerts, "level": level,
                         "secupd": su, "openvas": ov}

    def get(self):
        with self.lock:
            return dict(self.data)


GUARD = Guard()


# ---------------------------------------------------------------- Notebook (über Rücktunnel)
class Notebook:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"ok": False, "ts": 0, "error": "noch keine Abfrage"}

    def refresh(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "notebook_status", "arguments": {}}}).encode()
        req = urllib.request.Request(NB_URL, data=body, method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + NB_KEY})
        try:
            with urllib.request.urlopen(req, timeout=6) as r:
                res = json.loads(r.read().decode())["result"]
            if res.get("isError"):
                raise RuntimeError(res["content"][0]["text"][:120])
            d = {"ok": True, "ts": int(time.time()), "nb": json.loads(res["content"][0]["text"])}
        except Exception as e:
            last = self.get()
            d = {"ok": False, "ts": int(time.time()), "error": "nicht erreichbar" if isinstance(e, OSError) else type(e).__name__,
                 "last_seen": last.get("nb", {}).get("ts") or last.get("last_seen")}
        with self.lock:
            self.data = d

    def get(self):
        with self.lock:
            return dict(self.data)


NB = Notebook()


def hermes_status():
    try:
        with urllib.request.urlopen(HERMES_DASH + "/api/status", timeout=3) as r:
            s = json.loads(r.read().decode())
        return {"ok": True, "version": s.get("version"), "gateway_state": s.get("gateway_state"),
                "active_agents": s.get("active_agents"), "active_sessions": s.get("active_sessions")}
    except Exception as e:
        return {"ok": False, "error": type(e).__name__}


# ---------------------------------------------------------------- Hermes: laufende Aufgaben und Sitzungen
# Liest Hermes' eigene Zustandsdateien nur lesend (sqlite mode=ro); das Dashboard-API braucht ein Login-Cookie.
HERMES_HOME = Path(CFG.get("HERMES_HOME", str(Path.home() / ".hermes")))
SRC_NAME = {"api_server": "Cockpit/API", "desktop": "Desktop-App", "telegram": "Telegram", "cli": "Terminal",
            "cron": "Cron", "kanban": "Kanban", "signal": "Signal", "tui": "Terminal"}


class HermesWork:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"ok": False, "error": "noch nicht gelesen"}

    @staticmethod
    def _db(name):
        return sqlite3.connect(f"file:{HERMES_HOME / name}?mode=ro", uri=True, timeout=2)

    @staticmethod
    def _why(k, tid):
        """Grund einer blockierten Karte: letztes Block-Ereignis, sonst letzter Kommentar."""
        try:
            r = k.execute("select payload from task_events where task_id=? and kind like '%block%' order by id desc limit 1", (tid,)).fetchone()
            if r and r[0]:
                try:
                    p = json.loads(r[0])
                    if isinstance(p, dict):
                        for key in ("reason", "message", "text", "summary", "note"):
                            if p.get(key):
                                return str(p[key])[:300]
                except Exception:
                    return str(r[0])[:300]
            c = k.execute("select body from task_comments where task_id=? order by id desc limit 1", (tid,)).fetchone()
            return (c[0] or "")[:300] if c else ""
        except Exception:
            return ""

    def refresh(self):
        now = time.time()
        d = {"ok": True, "ts": int(now), "running": [], "sessions": [], "kanban": [], "cron": [], "processes": []}
        try:
            c = self._db("state.db")
            titles = {}
            for sid, src, title, msgs, tools, start, last, parent in c.execute(
                    "select id, source, coalesce(title, display_name, ''), message_count, tool_call_count, started_at,"
                    " last_activity_at, parent_session_id from sessions where ended_at is null and coalesce(archived,0)=0"
                    " and coalesce(hidden,0)=0 and last_activity_at > ? order by last_activity_at desc limit 12", (now - 86400,)):
                titles[sid] = title
                d["sessions"].append({"id": sid[-8:], "source": SRC_NAME.get(src, src or "?"), "title": (title or "")[:80],
                                      "msgs": msgs or 0, "tools": tools or 0, "last": int(last or start or 0),
                                      "sub": bool(parent)})
            for conv, acq, exp in c.execute("select conversation_id, acquired_at, expires_at from session_turn_leases where expires_at > ?", (now,)):
                if not titles.get(conv):
                    r = c.execute("select coalesce(title, display_name, ''), source from sessions where id=?", (conv,)).fetchone()
                    titles[conv] = r[0] if r else ""
                d["running"].append({"kind": "Antwort", "title": (titles.get(conv) or conv[-8:])[:80], "since": int(acq or now)})
            for state, disp, tj in c.execute("select state, dispatched_at, task_json from async_delegations"
                                             " where completed_at is null and state not in ('completed','error','unknown')"
                                             " and dispatched_at > ?", (now - 6 * 3600,)):
                try:
                    goal = json.loads(tj or "{}").get("goal") or ""
                except Exception:
                    goal = ""
                d["running"].append({"kind": "Subagent", "title": str(goal)[:80] or "Teilaufgabe", "since": int(disp or now), "state": state})
            c.close()
        except Exception as e:
            d["ok"], d["error"] = False, f"state.db: {type(e).__name__}"
        try:
            k = self._db("kanban.db")
            for tid, title, st, ass, started, hb in k.execute(
                    "select id, title, status, assignee, started_at, last_heartbeat_at from tasks where status not in ('done','archived','cancelled')"
                    " order by case status when 'blocked' then 0 when 'running' then 1 when 'ready' then 2 else 3 end, created_at desc limit 20"):
                it = {"id": tid, "title": (title or "")[:80], "status": st, "assignee": ass or "", "since": int(started or 0), "hb": int(hb or 0)}
                if st == "blocked":
                    it["why"] = self._why(k, tid)
                d["kanban"].append(it)
            try:
                d["done24"] = k.execute("select count(*) from tasks where status='done' and completed_at > ?", (now - 86400,)).fetchone()[0]
            except Exception:
                d["done24"] = None
            # Ereignisse fürs Cockpit: fertige und blockierte Karten mit Ergebnis bzw. Frage (Hermes meldet sie nur in der Verteiler-Sitzung)
            ev = []
            try:
                for tid, title, ass, comp in k.execute("select id, title, assignee, completed_at from tasks where status='done' and completed_at > ? order by completed_at desc limit 8", (now - 86400,)):
                    r = k.execute("select summary from task_runs where task_id=? and coalesce(summary,'')<>'' order by id desc limit 1", (tid,)).fetchone()
                    ev.append({"id": tid, "kind": "done", "assignee": ass or "", "title": (title or "")[:80], "text": (r[0] if r else "")[:700], "ts": int(comp or 0)})
                for it in d["kanban"]:
                    if it["status"] == "blocked":
                        r = k.execute("select max(created_at) from task_events where task_id=? and kind like '%block%'", (it["id"],)).fetchone()
                        ev.append({"id": it["id"], "kind": "blocked", "assignee": it["assignee"], "title": it["title"], "text": it.get("why", ""), "ts": int((r[0] if r and r[0] else it["since"]) or 0)})
            except Exception:
                pass
            d["events"] = ev
            k.close()
        except Exception:
            pass
        names = [x.strip() for x in CFG.get("COCKPIT_BOTS", "proxmox-admin,network-admin,web-admin,security-monitor,ha-admin").split(",") if x.strip()]
        rank = {"blocked": 0, "running": 1, "ready": 2}
        bots = []
        for n in names:
            mine = sorted((x for x in d["kanban"] if x["assignee"] == n and x["status"] in rank), key=lambda x: rank[x["status"]])
            if not (HERMES_HOME / "profiles" / n).is_dir():
                bots.append({"name": n, "state": "fehlt", "task": "", "n": 0})
            elif mine:
                bots.append({"name": n, "state": mine[0]["status"], "task": mine[0]["title"], "n": len(mine)})
            else:
                bots.append({"name": n, "state": "idle", "task": "", "n": 0})
        d["bots"] = bots
        try:
            jobs = json.loads((HERMES_HOME / "cron" / "jobs.json").read_text()).get("jobs", [])
            for j in jobs[:10]:
                if j.get("enabled", True) is False:
                    continue
                d["cron"].append({"name": str(j.get("name") or j.get("id") or "Job")[:60],
                                  "schedule": str(j.get("schedule") or j.get("cron") or "")[:40],
                                  "next": j.get("next_run_at") or j.get("next_run") or ""})
        except Exception:
            pass
        try:
            for p in json.loads((HERMES_HOME / "processes.json").read_text())[:10]:
                d["processes"].append({"name": str(p.get("command") or p.get("name") or p.get("id") or "Prozess")[:80],
                                       "since": int(p.get("started_at") or 0)})
        except Exception:
            pass
        with self.lock:
            self.data = d

    def get(self):
        with self.lock:
            return self.data




# ---------------------------------------------------------------- Kanban Board API
class KanbanBoard:
    """Read-only Kanban board view with write operations for comments, unblock, status change"""
    
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"ok": False, "ts": 0}
    
    @staticmethod
    def _get_db():
        return sqlite3.connect(str(KANBAN_DB), timeout=5)
    
    @staticmethod
    def _format_ts(ts):
        return ts if ts else int(time.time())
    
    STATUS_ORDER = ["triage", "todo", "ready", "running", "blocked", "review", "done"]
    BLOCK_KINDS = {
        "dependency": "todo",
        "needs_input": "blocked",
        "capability": "blocked",
        "transient": "blocked"
    }
    
    def refresh(self):
        try:
            with self.lock:
                self.data = {"ok": True, "ts": int(time.time())}
        except Exception as e:
            self.data = {"ok": False, "error": str(e)[:200], "ts": 0}
    
    def get(self):
        with self.lock:
            d = dict(self.data)
            try:
                d["board"] = self._get_board_data()
            except Exception as e:
                d["board"] = {"error": str(e)[:200]}
            return d
    
    def _get_board_data(self):
        """Get all tasks organized by status"""
        conn = self._get_db()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        tasks_by_status = {s: [] for s in self.STATUS_ORDER}
        
        cursor.execute("""
            SELECT t.id, t.title, t.body, t.assignee, t.status, t.priority,
                   t.created_at, t.result, t.block_kind, t.block_recurrences,
                   t.last_heartbeat_at, t.started_at, t.completed_at
            FROM tasks t
            WHERE t.status NOT IN ('archived', 'cancelled')
            ORDER BY t.status, t.created_at DESC
        """)
        
        for row in cursor.fetchall():
            task = dict(row)
            cursor.execute("SELECT COUNT(*) FROM task_comments WHERE task_id = ?", (task['id'],))
            task['comment_count'] = cursor.fetchone()[0]
            task['body_preview'] = (task.get('body') or "")[:500]
            cursor.execute("SELECT outcome, summary, error FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task['id'],))
            lr = cursor.fetchone()
            task['last_outcome'] = lr[0] if lr else None
            task['last_summary'] = ((lr[1] or lr[2] or "") if lr else "")[:400]
            cursor.execute("SELECT author, body FROM task_comments WHERE task_id = ? ORDER BY created_at DESC LIMIT 1", (task['id'],))
            lc = cursor.fetchone()
            task['last_comment'] = {"author": lc[0], "body": (lc[1] or "")[:400]} if lc else None
            tasks_by_status[task['status']].append(task)
        
        conn.close()
        return tasks_by_status
    
    def get_task(self, task_id):
        """Get a single task with full details"""
        if not task_id:
            return None
        
        conn = self._get_db()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT t.id, t.title, t.body, t.assignee, t.status, t.priority,
                   t.created_at, t.started_at, t.completed_at, t.result,
                   t.block_kind, t.block_recurrences, t.worker_pid,
                   t.current_run_id, t.skills, t.model_override
            FROM tasks t WHERE t.id = ?
        """, (task_id,))
        
        row = cursor.fetchone()
        if not row:
            conn.close()
            return None
        
        task = dict(row)
        
        # Get comments - limited to recent 50
        cursor.execute("""
            SELECT tc.id, tc.author, tc.body, tc.created_at
            FROM task_comments tc WHERE tc.task_id = ? ORDER BY tc.created_at ASC LIMIT 50
        """, (task_id,))
        task['comments'] = [dict(r) for r in cursor.fetchall()]
        
        # Läufe: Ergebnis (summary) steht hier, nicht in tasks.result
        cursor.execute("""
            SELECT id, profile, status, outcome, summary, error, started_at, ended_at
            FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 8
        """, (task_id,))
        task['runs'] = [dict(r) for r in cursor.fetchall()]

        # Get events - limited to recent 50
        cursor.execute("""
            SELECT id, kind, payload, created_at
            FROM task_events WHERE task_id = ? ORDER BY created_at ASC LIMIT 50
        """, (task_id,))
        task['events'] = [dict(r) for r in cursor.fetchall()]
        
        conn.close()
        return task
    
    def add_comment(self, task_id, author, body):
        """Add a comment to a task"""
        if not task_id or not body:
            return False, "Missing task_id or body"
        if re.fullmatch(r"t_[0-9a-f]{6,12}", task_id):
            try:
                ok, out = self._kanban_cli("comment", "--author", "Chris", task_id, body.strip()[:4000])
                if ok:
                    return True, {"author": "Chris", "body": body, "created_at": int(time.time())}
            except Exception:
                pass
        
        conn = self._get_db()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO task_comments (task_id, author, body, created_at)
                VALUES (?, ?, ?, ?)
            """, (task_id, author or "web-admin", body.strip(), int(time.time())))
            conn.commit()
            conn.close()
            return True, {"id": cursor.lastrowid, "author": author, "body": body, "created_at": int(time.time())}
        except Exception as e:
            conn.close()
            return False, str(e)
    
    def _kanban_cli(self, *args):
        """Hermes' eigenen Kanban-Befehl nutzen: gleiche Regeln und Ereignisse wie bei den Agenten."""
        r = subprocess.run([str(Path.home() / ".local/bin/hermes"), "kanban", *args], capture_output=True, text=True, timeout=30)
        return r.returncode == 0, ((r.stdout or "") + (r.stderr or "")).strip()[-300:]

    def unblock_task(self, task_id, reason=None):
        """Karte freigeben (zurück an den Agenten). Mit reason wird der Text vorher als Kommentar gespeichert."""
        if not task_id or not re.fullmatch(r"t_[0-9a-f]{6,12}", task_id):
            return False, "Ungültige Karte"
        conn = self._get_db(); row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone(); conn.close()
        if not row:
            return False, "Task not found"
        if row[0] != "blocked":
            return False, f"Task is not blocked (status: {row[0]})"
        args = ["unblock"] + (["--reason", reason.strip()[:4000]] if reason and reason.strip() else []) + [task_id]
        ok, out = self._kanban_cli(*args)
        conn = self._get_db(); row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone(); conn.close()
        if not ok or (row and row[0] == "blocked"):
            return False, "Freigabe fehlgeschlagen: " + out
        return True, {"task_id": task_id, "new_status": row[0] if row else "ready"}

    def update_status(self, task_id, new_status):
        """Update task status"""
        if not task_id or new_status not in self.STATUS_ORDER:
            return False, "Invalid parameters"
        
        conn = self._get_db()
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE tasks SET status = ? WHERE id = ?", (new_status, task_id))
            conn.commit()
            conn.close()
            return True, {"task_id": task_id, "new_status": new_status}
        except Exception as e:
            conn.close()
            return False, str(e)
    
    def update_priority(self, task_id, priority):
        """Update task priority"""
        if not task_id:
            return False, "Missing task_id"
        
        conn = self._get_db()
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE tasks SET priority = ? WHERE id = ?", (priority, task_id))
            conn.commit()
            conn.close()
            return True, {"task_id": task_id, "priority": priority}
        except Exception as e:
            conn.close()
            return False, str(e)

BOARD = KanbanBoard()

WORK = HermesWork()


# ---------------------------------------------------------------- Anthropic: Kontingent des Claude-Abos
# Token wird bei jedem Abruf frisch aus Hermes' auth.json gelesen (Hermes erneuert ihn) und nie ausgegeben.
class AnthropicUsage:
    URL = "https://api.anthropic.com/api/oauth/usage"
    TTL = 300

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"ok": False, "error": "noch nicht gelesen"}
        self.ts = 0

    @staticmethod
    def _token():
        d = json.loads((HERMES_HOME / "auth.json").read_text(encoding="utf-8"))
        for e in d.get("credential_pool", {}).get("anthropic", []):
            if e.get("access_token"):
                return e["access_token"]
        raise RuntimeError("kein Anthropic-Zugang in auth.json")

    @staticmethod
    def _win(w):
        if not isinstance(w, dict) or w.get("utilization") is None:
            return None
        return {"pct": float(w["utilization"]), "resets_at": w.get("resets_at")}

    def get(self):
        with self.lock:
            if time.time() - self.ts < self.TTL:
                return dict(self.data)
            self.ts = time.time()
            last = self.data
            try:
                req = urllib.request.Request(self.URL, headers={
                    "Authorization": "Bearer " + self._token(), "anthropic-beta": "oauth-2025-04-20",
                    "Accept": "application/json", "User-Agent": "siggi-cockpit"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    u = json.loads(r.read().decode())
                ex = u.get("extra_usage") if isinstance(u.get("extra_usage"), dict) else None
                self.data = {"ok": True, "ts": int(time.time()), "five_hour": self._win(u.get("five_hour")),
                             "seven_day": self._win(u.get("seven_day")),
                             "extra": {"enabled": bool(ex.get("is_enabled")), "pct": ex.get("utilization")} if ex else None}
            except Exception as e:
                err = ("HTTP " + str(e.code)) if isinstance(e, urllib.error.HTTPError) else \
                      "nicht erreichbar" if isinstance(e, OSError) else type(e).__name__
                self.data = dict(last, ok=False, error=err, ts=int(time.time()))
                self.ts = time.time() - self.TTL + 60   # Fehler: nach 1 min erneut versuchen
            return dict(self.data)


ANTH = AnthropicUsage()


def loop(fn, every):
    def run():
        while True:
            try:
                fn()
            except Exception:
                pass
            time.sleep(every)
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- HTTP
TYPES = {".html": "text/html; charset=utf-8", ".jpg": "image/jpeg", ".png": "image/png",
         ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml",
         ".mjs": "text/javascript; charset=utf-8", ".json": "application/json", ".glb": "model/gltf-binary", ".bin": "application/octet-stream"}
STATIC3D = (STATIC / "3d").resolve()


class Handler(BaseHTTPRequestHandler):
    server_version = "SiggiCockpit/2"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        h = self.headers.get("Authorization", "")
        given = h[7:] if h.startswith("Bearer ") else ""
        if TOKEN and given and hmac.compare_digest(given.encode(), TOKEN.encode()):
            return True
        self._send(401, {"error": "unauthorized"})
        return False

    def _body(self, limit=200_000):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("zu groß")
        return json.loads(self.rfile.read(n).decode() or "{}")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path in ("/siggi.jpg", "/manifest.webmanifest"):
            return self._static(path[1:])
        if re.fullmatch(r"/avatar/[a-z0-9_]{1,40}\.(jpg|json)", path):
            return self._static(path[1:])
        if path.startswith("/3d/"):
            return self._static3d(path[4:])
        if path == "/health":
            return self._send(200, {"ok": True})
        if path == "/board":
            return self._static("board.html")

        if not path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._auth():
            return
        if path == "/api/telemetry":
            return self._send(200, {"ct": TELE.get(), "hermes": hermes_status()})
        if path == "/api/proxmox":
            return self._send(200, PROX.get())
        if path == "/api/guard":
            return self._send(200, GUARD.get())
        if path == "/api/notebook":
            return self._send(200, NB.get())
        if path == "/api/work":
            return self._send(200, WORK.get())
        if path == "/api/anthropic":
            return self._send(200, ANTH.get())
        if path == "/api/board":
            return self._send(200, {"ok": True, "ts": int(time.time()), "board": BOARD._get_board_data()})
        
        # Handle /api/board/{task_id} - GET for task detail
        if path.startswith("/api/board/") and not any(x in path for x in ["/status", "/comment", "/unblock"]):
            task_id = path.split("/")[3]
            if task_id:
                task = BOARD.get_task(task_id)
                if task:
                    return self._send(200, task)
            return self._send(404, {"error": "Task not found"})
        if path == "/api/layout":
            try:
                return self._send(200, json.loads(LAYOUT_FILE.read_text(encoding="utf-8")))
            except Exception:
                return self._send(200, {})
        return self._send(404, {"error": "not found"})

    def do_PUT(self):
        path = self.path.split("?")[0]
        
        # Kanban: PUT /api/board/{task_id}/status
        if path.startswith("/api/board/") and path.endswith("/status"):
            if not self._auth():
                return
            try:
                data = self._body(1000)
                task_id = path.split("/")[3]
                new_status = data.get("status")
                if new_status and new_status in BOARD.STATUS_ORDER:
                    ok, result = BOARD.update_status(task_id, new_status)
                    self._send(200 if ok else 400, result if isinstance(result, dict) else {"ok": ok, "result": result})
                else:
                    self._send(400, {"error": "Invalid status"})
            except Exception as e:
                self._send(400, {"error": str(e)[:200]})
            return
        
        if self.path != "/api/layout":
            return self._send(404, {"error": "not found"})
        if not self._auth():
            return
        try:
            data = self._body(50_000)
            LAYOUT_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = LAYOUT_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, LAYOUT_FILE)
            return self._send(200, {"ok": True})
        except Exception as e:
            return self._send(400, {"error": str(e)[:200]})

    def _handle_kanban_api(self):
        """Handle POST for Kanban API endpoints"""
        path = self.path.split("?")[0]
        
        # POST /api/board/{task_id}/comment
        if path.endswith("/comment"):
            if not self._auth():
                return True
            try:
                data = self._body(10000)
                task_id = path.split("/")[3]
                author = data.get("author", "web-admin")
                body = data.get("body", "")
                if body:
                    ok, result = BOARD.add_comment(task_id, author, body)
                    self._send(200 if ok else 400, result if isinstance(result, dict) else {"ok": ok, "result": result})
                else:
                    self._send(400, {"error": "Comment body required"})
            except Exception as e:
                self._send(400, {"error": str(e)[:200]})
            return True
        
        # POST /api/board/{task_id}/unblock
        if path.endswith("/unblock"):
            if not self._auth():
                return True
            try:
                task_id = path.split("/")[3]
                try:
                    reason = str(self._body(10000).get("reason", "")).strip()
                except Exception:
                    reason = ""
                ok, result = BOARD.unblock_task(task_id, ("Antwort von Chris: " + reason) if reason else None)
                self._send(200 if ok else 400, result if isinstance(result, dict) else {"ok": ok, "result": result})
            except Exception as e:
                self._send(400, {"error": str(e)[:200]})
            return True
        
        return False
    
    def do_POST(self):
        # Check Kanban API first
        if self._handle_kanban_api():
            return
        if self.path == "/api/stt":
            if not self._auth():
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > STT_MAX_BYTES or n % 2:
                return self._send(400, {"error": "Audio fehlt oder zu lang"})
            pcm = self.rfile.read(n)
            try:
                return self._send(200, {"text": wyoming_stt(pcm)[:2000]})
            except Exception as e:
                return self._send(502, {"error": f"Spracherkennung: {type(e).__name__}: {e}"[:160]})
        if self.path == "/api/tts":
            if not self._auth():
                return
            try:
                text = str(self._body(20_000).get("text", "")).strip()[:1200]
            except Exception:
                return self._send(400, {"error": "bad request"})
            if not text:
                return self._send(400, {"error": "kein Text"})
            try:
                return self._send(200, wyoming_tts(text), "audio/wav")
            except Exception as e:
                return self._send(502, {"error": f"Sprachausgabe: {type(e).__name__}: {e}"[:160]})
        if self.path != "/api/chat":
            return self._send(404, {"error": "not found"})
        if not self._auth():
            return
        try:
            msgs = self._body().get("messages", [])
            msgs = [{"role": m["role"], "content": str(m["content"])[:8000]}
                    for m in msgs if m.get("role") in ("user", "assistant")][-20:]
        except Exception:
            return self._send(400, {"error": "bad request"})
        if not msgs:
            return self._send(400, {"error": "keine Nachricht"})
        payload = json.dumps({"model": HERMES_MODEL, "messages": msgs, "stream": True}).encode()
        req = urllib.request.Request(HERMES_URL + "/v1/chat/completions", data=payload, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {HERMES_KEY}"})
        try:
            up = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            return self._send(502, {"error": f"Hermes HTTP {e.code}"})
        except Exception as e:
            return self._send(502, {"error": f"Hermes nicht erreichbar: {type(e).__name__}"})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            while True:
                line = up.readline()
                if not line:
                    break
                self.wfile.write(line)
                if line in (b"\n", b"\r\n"):
                    self.wfile.flush()
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            up.close()
        self.close_connection = True

    def _static3d(self, rel):
        """3D-Avatar: Bibliotheken und Modell unter static/3d, nur bekannte Endungen, kein Verlassen des Ordners, 1 Tag Cache."""
        seg = r"[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)*"                 # Punkte nur innerhalb von Namen, nie ".."
        if not re.fullmatch(seg + r"(/" + seg + r")*", rel) or not rel.endswith((".js", ".mjs", ".json", ".glb", ".bin")):
            return self._send(404, {"error": "not found"})
        f = (STATIC3D / rel).resolve()
        if STATIC3D not in f.parents or not f.is_file():
            return self._send(404, {"error": "not found"})
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", TYPES.get(f.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _static(self, name):
        f = STATIC / name
        if not f.is_file():
            return self._send(404, {"error": "not found"})
        self._send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"))


def main():
    if not TOKEN:
        raise SystemExit("COCKPIT_TOKEN fehlt in cockpit.env")
    loop(TELE.sample, 2)
    loop(PROX.refresh, 10)
    loop(NB.refresh, 15)
    loop(WORK.refresh, 5)
    loop(BOARD.refresh, 10)
    loop(SECUPD.refresh, 600)
    loop(OV.refresh, 900)
    time.sleep(1)
    loop(GUARD.refresh, 20)
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"Siggi-Cockpit läuft auf http://{BIND}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
