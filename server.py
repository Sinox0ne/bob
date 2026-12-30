#!/usr/bin/env python3
"""Node Master Admin – Web-Dashboard (bob).

Nur Python-Standardbibliothek. Läuft als systemd-Dienst unter dem normalen
Benutzer (Docker-Gruppe). Herunterfahren/Neustart über eine eng begrenzte
sudoers-Regel.

  python3 server.py           Server starten
  python3 server.py setup     Benutzer, Passwort und 2FA (TOTP) einrichten
"""
import base64
import errno
import mimetypes
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import areas
import updates
from claude_rc import ClaudeRC
from downloads import VIDEO, Downloads, real_video
from health import DiskLog, DiskWatch, Inventory, Services
from history import History
from media import DupError, Media, Subs
from shrink import Shrinker
from notify import Notifier
from search import ChunkedWriter, SearchIndex, stream_zip

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA = Path(os.environ.get("NMA_DATA", Path.home() / ".config/nodemaster-admin"))
UPDATE_HOUR = 18          # Update-Nachricht einmal täglich ab dieser Uhrzeit (gebündelt)
AUTH_FILE = DATA / "admin.json"
ENV_FILE = DATA / "admin.env"
AUDIT_FILE = DATA / "audit.log"
HELPER = "/usr/local/sbin/nodemaster-helper"
BACKUP = "/usr/local/sbin/nodemaster-backup"
BACKUP_STATUS = Path("/var/lib/nodemaster/backup-status.json")
EVENTS_FILE = Path("/var/lib/nodemaster/events.jsonl")


def load_env():
    cfg = {
        "BIND": "0.0.0.0",
        "PORT": "8765",
        "NET_IFACE": "",
        "JELLYFIN_URL": "http://127.0.0.1:8096",
        "JELLYFIN_API_KEY": "",
        "MIN_DRIVE_GB": "50",
        "DRIVE_EXCLUDE": r"^/(boot|snap|var/lib/docker|run|proc|sys)",
        "PROTECTED_CONTAINERS": "cloudflare-tunnel",
        "CF_ACCESS_TEAM": "",
        "CF_ACCESS_AUD": "",
        "BEHIND": "",            # cloudflare = bob ist über einen Cloudflare-Tunnel erreichbar (nur dann dessen Kopfzeilen glauben)
        "SESSION_HOURS": "12",
        "DISPLAY_NAME": "",
        "FILE_ROOTS": f"/media/{getpass.getuser()},/DATA",
        "NEW_DRIVES": "1",       # 1 = Platten unter /media/<benutzer> sind immer für „Dateien“ und die Suche freigegeben (auch neue)
        "MEDIA_ROOT": f"/media/{getpass.getuser()}",
        "ACCENT": "",            # Farbe der Oberfläche: leer/tuerkis, gruen, orange, pink, blau
        "ELEVATE_MINUTES": "10",
        "SEARCH_ROOTS": f"/media/{getpass.getuser()}",
        "UPDATE_CHECK_HOURS": "6",
    }
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


CFG = load_env()
PROTECTED = {c.strip() for c in CFG["PROTECTED_CONTAINERS"].split(",") if c.strip()}


def audit(ip, action, result="ok"):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {ip:<15}  {action}  {result}\n"
    try:
        with open(AUDIT_FILE, "a") as f:
            f.write(line)
    except OSError:
        pass


# ---------------------------------------------------------------- Kryptografie

def hash_password(pw):
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${h.hex()}"


def check_password(pw, stored):
    try:
        _, n, r, p, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n),
                              r=int(r), p=int(p), dklen=len(h) // 2)
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, TypeError):
        return False


RECOVERY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def new_recovery_codes(n=10):
    """-> (Klartext-Codes zum Aufschreiben, gespeicherte Hashes)"""
    codes = ["".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(8)) for _ in range(n)]
    hashes = []
    for c in codes:
        salt = secrets.token_hex(8)
        hashes.append(f"{salt}${hashlib.sha256((salt + c).encode()).hexdigest()}")
    return [f"{c[:4]}-{c[4:]}" for c in codes], hashes


def hotp(secret, counter):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 15
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


class Auth:
    """Benutzerdaten, Sessions und Sperre bei Fehlversuchen."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}          # token -> {"exp": Ablauf, "elev": Admin-Modus bis}
        self.fails = {}             # ip -> [zeitpunkte]
        self.last_counter = 0       # verhindert Wiederverwendung eines TOTP-Codes
        self.lock_alerted = set()   # IPs, für die schon eine Sperr-Nachricht kam
        self.pending_totp = {}      # Session -> neuer, noch nicht bestätigter TOTP-Schlüssel
        self.data = json.loads(AUTH_FILE.read_text()) if AUTH_FILE.exists() else None

    def configured(self):
        return bool(self.data)

    def locked(self, ip):
        now = time.time()
        with self.lock:
            self.fails = {k: r for k, v in self.fails.items() if (r := [t for t in v if now - t < 900])}
            recent = self.fails.get(ip, [])
            total = sum(len(v) for v in self.fails.values())
        return len(recent) >= 5 or total >= 30

    def fail(self, ip):
        with self.lock:
            self.fails.setdefault(ip, []).append(time.time())

    def verify_totp(self, code):
        code = re.sub(r"\D", "", str(code or ""))
        self.totp_why = "Code hat nicht 6 Ziffern"
        if len(code) != 6 or not self.data:
            return False
        now = int(time.time() // 30)
        with self.lock:
            # bis 60 s nach dem Wechsel gültig (Abtippen am Handy dauert manchmal), 30 s im Voraus
            for c in (now - 2, now - 1, now, now + 1):
                if hmac.compare_digest(hotp(self.data["totp"], c), code):
                    if c <= self.last_counter:
                        self.totp_why = "Code schon benutzt (auf nächsten Code warten)"
                        return False
                    self.last_counter = c
                    return True
        self.totp_why = "Code falsch oder abgelaufen"
        return False

    def save(self):
        AUTH_FILE.write_text(json.dumps(self.data))
        os.chmod(AUTH_FILE, 0o600)

    def use_recovery(self, code):
        """Wiederherstellungscode prüfen und verbrauchen (jeder gilt nur einmal)."""
        c = re.sub(r"[^A-Z0-9]", "", str(code or "").upper())
        if len(c) != 8:
            return False
        with self.lock:
            for h in list(self.data.get("recovery", [])):
                salt, digest = h.split("$", 1)
                if hmac.compare_digest(hashlib.sha256((salt + c).encode()).hexdigest(), digest):
                    self.data["recovery"].remove(h)
                    self.save()
                    return True
        return False

    def login(self, user, pw, code):
        """-> (token, mit_wiederherstellungscode) oder (None, False)"""
        if not self.data:
            return None, False
        # Leerzeichen vorne/hinten am Namen ignorieren (iPhone-Autofill hängt gern eins an)
        ok_user = hmac.compare_digest(str(user or "").strip().lower(), self.data["user"].lower())
        ok_pw = check_password(str(pw or ""), self.data["pw"])
        if not ok_pw and str(pw or "") != str(pw or "").strip():
            ok_pw = check_password(str(pw or "").strip(), self.data["pw"])
        if not (ok_user and ok_pw):
            self.fail_why = "Name oder Passwort" if ok_user else "Name"
            return None, False
        recovery = False
        if not self.verify_totp(code):
            if not self.use_recovery(code):
                self.fail_why = self.totp_why
                return None, False
            recovery = True
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            # Der Login-Code schaltet den Admin-Modus direkt mit frei.
            self.sessions[token] = {"exp": now + float(CFG["SESSION_HOURS"]) * 3600,
                                    "elev": now + float(CFG["ELEVATE_MINUTES"]) * 60}
        return token, recovery

    def valid(self, token):
        if not token:
            return False
        with self.lock:
            s = self.sessions.get(token)
            if s and s["exp"] > time.time():
                return True
            self.sessions.pop(token, None)
        return False

    def elevate(self, token, code):
        if not (self.valid(token) and self.verify_totp(code)):
            return False
        with self.lock:
            self.sessions[token]["elev"] = time.time() + float(CFG["ELEVATE_MINUTES"]) * 60
        return True

    def elevated(self, token):
        with self.lock:
            s = self.sessions.get(token)
            return bool(s and s["elev"] > time.time())

    def elev_left(self, token):
        with self.lock:
            s = self.sessions.get(token)
            return max(0, int(s["elev"] - time.time())) if s else 0

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)


class CfAccess:
    """Prüft das JWT von Cloudflare Access (RS256), wenn Team + AUD gesetzt sind."""

    DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")

    def __init__(self, team, aud):
        self.team = team.replace(".cloudflareaccess.com", "").strip()
        self.aud = aud.strip()
        self.keys = {}
        self.fetched = 0

    @property
    def enabled(self):
        return bool(self.team and self.aud)

    @staticmethod
    def _b64(s):
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    def _load_keys(self):
        if time.time() - self.fetched < 60:
            return
        self.fetched = time.time()
        url = f"https://{self.team}.cloudflareaccess.com/cdn-cgi/access/certs"
        with urllib.request.urlopen(url, timeout=5) as r:
            jwks = json.load(r)
        self.keys = {
            k["kid"]: (int.from_bytes(self._b64(k["n"]), "big"), int.from_bytes(self._b64(k["e"]), "big"))
            for k in jwks.get("keys", []) if k.get("kty") == "RSA"
        }

    def verify(self, token):
        try:
            h64, p64, s64 = token.split(".")
            header = json.loads(self._b64(h64))
            if header.get("alg") != "RS256":
                return False
            if header.get("kid") not in self.keys:
                self._load_keys()
            n, e = self.keys[header["kid"]]
            k = (n.bit_length() + 7) // 8
            em = pow(int.from_bytes(self._b64(s64), "big"), e, n).to_bytes(k, "big")
            t = self.DIGESTINFO + hashlib.sha256(f"{h64}.{p64}".encode()).digest()
            expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
            if not hmac.compare_digest(em, expected):
                return False
            claims = json.loads(self._b64(p64))
            aud = claims.get("aud")
            aud = aud if isinstance(aud, list) else [aud]
            return (self.aud in aud and claims.get("exp", 0) > time.time()
                    and claims.get("iss") == f"https://{self.team}.cloudflareaccess.com")
        except Exception:
            return False


# ---------------------------------------------------------------- Messwerte

def read(path, default=""):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def default_iface():
    for line in read("/proc/net/route").splitlines()[1:]:
        f = line.split()
        if len(f) > 1 and f[1] == "00000000":
            return f[0]
    return "eth0"


def cpu_temp():
    for h in Path("/sys/class/hwmon").glob("hwmon*"):
        name = read(h / "name")
        if name not in ("k10temp", "coretemp", "zenpower"):
            continue
        temps = {}
        for lbl in h.glob("temp*_label"):
            val = read(str(lbl).replace("_label", "_input"))
            if val:
                temps[read(lbl)] = int(val) / 1000
        for key in ("Tdie", "Tccd1", "Package id 0", "Tctl"):
            if key in temps:
                return round(temps[key], 1)
        val = read(h / "temp1_input")
        if val:
            return round(int(val) / 1000, 1)
    return None


class Collector(threading.Thread):
    """Sammelt alle Werte im Hintergrund; Anfragen lesen nur den Cache."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.iface = CFG["NET_IFACE"] or default_iface()
        self.hostname = socket.gethostname()
        self.kernel = os.uname().release
        self.cpu_model = next((l.split(":", 1)[1].strip() for l in read("/proc/cpuinfo").splitlines()
                               if l.startswith("model name")), "CPU")
        self.hist = {k: deque(maxlen=90) for k in ("cpu", "down", "up", "gpu")}
        self.stats = {}
        self.drives = []
        self.jellyfin = {"online": False, "sessions": []}
        self.docker_stats = {}
        self.smart = []           # SMART-Werte je Platte (über den Root-Helfer)
        self.smart_checked = 0
        self.unmounted = []       # angesteckte, aber nicht eingebundene Laufwerke
        self.blank_seen = None    # schon gemeldete leere Platten (None = noch kein Durchlauf)
        self.wol = []
        self.updates = {}         # image -> {"update": bool|None, "error": …}
        self.updates_checked = 0
        self.updating = False
        self._prev_cpu = None
        self._prev_net = None
        self._prev_io = None

    # -- CPU / RAM
    def _cpu(self):
        lines = [l.split() for l in read("/proc/stat").splitlines() if l.startswith("cpu")]
        cur = [(sum(map(int, l[1:9])), int(l[4]) + int(l[5])) for l in lines]
        prev, self._prev_cpu = self._prev_cpu, cur
        if not prev:
            return 0.0, []
        usage = []
        for (t1, i1), (t0, i0) in zip(cur, prev):
            dt = t1 - t0
            usage.append(round(100 * (1 - (i1 - i0) / dt), 1) if dt else 0.0)
        return usage[0], usage[1:]

    @staticmethod
    def _mem():
        m = {}
        for l in read("/proc/meminfo").splitlines():
            k, v = l.split(":", 1)
            m[k] = int(v.split()[0]) * 1024
        total, avail = m.get("MemTotal", 1), m.get("MemAvailable", 0)
        st, sf = m.get("SwapTotal", 0), m.get("SwapFree", 0)
        return {"total": total, "used": total - avail, "swap_total": st, "swap_used": st - sf}

    # -- Netzwerk / Disk-IO
    def _net(self, dt):
        for l in read("/proc/net/dev").splitlines()[2:]:
            name, rest = l.split(":", 1)
            if name.strip() == self.iface:
                f = rest.split()
                rx, tx = int(f[0]), int(f[8])
                prev, self._prev_net = self._prev_net, (rx, tx)
                if not prev or dt <= 0:
                    return 0, 0, rx, tx
                return max(0, (rx - prev[0]) / dt), max(0, (tx - prev[1]) / dt), rx, tx
        return 0, 0, 0, 0

    def _io(self, dt):
        rd = wr = 0
        for l in read("/proc/diskstats").splitlines():
            f = l.split()
            if len(f) > 9 and re.fullmatch(r"sd[a-z]+|nvme\d+n\d+|vd[a-z]+|hd[a-z]+", f[2]):
                rd += int(f[5]) * 512
                wr += int(f[9]) * 512
        prev, self._prev_io = self._prev_io, (rd, wr)
        if not prev or dt <= 0:
            return 0, 0
        return max(0, (rd - prev[0]) / dt), max(0, (wr - prev[1]) / dt)

    # -- GPU
    @staticmethod
    def _gpu():
        if not shutil.which("nvidia-smi"):
            return None
        rc, out, _ = run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,"
                          "temperature.gpu,power.draw,fan.speed", "--format=csv,noheader,nounits"], 5)
        if rc or not out.strip():
            return None
        f = [x.strip() for x in out.splitlines()[0].split(",")]

        def num(x):
            try:
                return float(x)
            except ValueError:
                return None
        return {"name": f[0], "util": num(f[1]), "mem_used": num(f[2]), "mem_total": num(f[3]),
                "temp": num(f[4]), "power": num(f[5]), "fan": num(f[6]) if len(f) > 6 else None}

    # -- Laufwerke
    @staticmethod
    def _drives():
        min_bytes = float(CFG["MIN_DRIVE_GB"]) * 1e9
        exclude = re.compile(CFG["DRIVE_EXCLUDE"]) if CFG["DRIVE_EXCLUDE"] else None
        seen, out = set(), []
        for l in read("/proc/mounts").splitlines():
            dev, mnt, fs = l.split()[:3]
            mnt = mnt.replace("\\040", " ")
            if fs in ("squashfs", "tmpfs", "devtmpfs", "overlay", "vfat", "proc", "sysfs") and mnt != "/":
                continue
            if not (dev.startswith("/dev/") or fs.startswith("fuse.mergerfs") or fs == "zfs"):
                continue
            if dev.startswith("/dev/loop") or (exclude and mnt != "/" and exclude.search(mnt)):
                continue
            try:
                st = os.statvfs(mnt)
                key = (dev, os.stat(mnt).st_dev)
            except OSError:
                continue
            total = st.f_blocks * st.f_frsize
            if total < min_bytes or key in seen or dev in {d["dev"] for d in out}:
                continue
            seen.add(key)
            free = st.f_bavail * st.f_frsize
            out.append({"dev": dev, "mount": mnt, "name": "system" if mnt == "/" else Path(mnt).name,
                        "fs": fs, "total": total, "free": free, "used": total - st.f_bfree * st.f_frsize})
        out.sort(key=lambda d: (d["mount"] != "/", d["name"].lower()))
        return out

    # -- Jellyfin
    @staticmethod
    def _jellyfin():
        url, key = CFG["JELLYFIN_URL"].rstrip("/"), CFG["JELLYFIN_API_KEY"]
        res = {"online": False, "sessions": [], "configured": bool(key)}
        try:
            with urllib.request.urlopen(f"{url}/System/Info/Public", timeout=3) as r:
                info = json.load(r)
            res.update(online=True, version=info.get("Version"), name=info.get("ServerName"))
        except Exception:
            return res
        if not key:
            return res
        try:
            req = urllib.request.Request(f"{url}/Sessions?activeWithinSeconds=960",
                                         headers=jf_auth(key))
            with urllib.request.urlopen(req, timeout=4) as r:
                sessions = json.load(r)
        except Exception:
            return res
        for s in sessions:
            item = s.get("NowPlayingItem")
            if not item:
                continue
            ps = s.get("PlayState", {})
            title = item.get("Name", "?")
            if item.get("SeriesName"):
                title = f"{item['SeriesName']} · {title}"
            run_t = item.get("RunTimeTicks") or 0
            res["sessions"].append({
                "id": s.get("Id", ""), "user": s.get("UserName", "?"), "title": title, "device": s.get("DeviceName", ""),
                "client": s.get("Client", ""), "paused": ps.get("IsPaused", False),
                "method": ps.get("PlayMethod", ""),
                "progress": round(100 * (ps.get("PositionTicks") or 0) / run_t, 1) if run_t else None,
            })
        # Jellyfin liefert die Sitzungen bei jeder Abfrage anders sortiert → feste Reihenfolge, sonst springen die Kacheln
        res["sessions"].sort(key=lambda x: (x["user"].lower(), x["device"].lower(), x["id"]))
        return res

    # -- Docker-Ressourcen (langsam, daher selten)
    def _docker_stats(self):
        rc, out, _ = run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], 30)
        if rc:
            return
        stats = {}
        for line in out.splitlines():
            try:
                d = json.loads(line)
                stats[d["Name"]] = {"cpu": d.get("CPUPerc", ""), "mem": d.get("MemUsage", "").split(" / ")[0],
                                    "memp": d.get("MemPerc", "")}
            except (ValueError, KeyError):
                pass
        with self.lock:
            self.docker_stats = stats

    @staticmethod
    def _unmounted():
        rc, out, _ = run(["lsblk", "-J", "-b", "-o", "KNAME,PATH,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINTS,TYPE,MODEL,TRAN,PKNAME"], 10)
        if rc:
            return []
        res = []

        def walk(devs, parent=None):
            for d in devs:
                fs = (d.get("fstype") or "").lower()
                if (d.get("type") in ("part", "disk") and fs in ("ntfs", "exfat", "ext4", "ext3", "xfs", "btrfs", "vfat")
                        and d.get("uuid") and int(d.get("size") or 0) >= 1e9 and not any(d.get("mountpoints") or [])):
                    res.append({"kname": d["kname"], "size": int(d["size"]), "fs": fs, "label": d.get("label") or "",
                                "uuid": d["uuid"], "model": ((parent or {}).get("model") or d.get("model") or "").strip(),
                                "tran": (parent or {}).get("tran") or d.get("tran") or ""})
                walk(d.get("children") or [], d)
        walk(json.loads(out).get("blockdevices", []))
        # Vorschlag des Hilfsprogramms (freier Name HDD_xx / USB_…, bekannt aus fstab?) und „Ignorieren“
        ignored = ignored_drives()
        for d in res:
            d["ignored"] = d["uuid"] in ignored
            if Path(HELPER).exists():
                rc, out, _ = run([HELPER, "suggest", d["kname"]], 30)
                try:
                    sug = json.loads(out) if rc == 0 else {}
                except ValueError:
                    sug = {}
                d["action"], d["name"] = sug.get("action", ""), sug.get("name", "")
        res = [d for d in res if d.get("action") != "skip"]
        # Völlig leere Platten (noch nicht formatiert) – können im Dashboard formatiert werden
        if Path(HELPER).exists():
            rc, out, _ = run([HELPER, "blank"], 30)
            try:
                blank = json.loads(out) if rc == 0 else []
            except ValueError:
                blank = []
            known = known_disk_serials()
            for b in blank:
                key = "blank-" + (re.sub(r"[^A-Za-z0-9-]", "", b.get("serial") or "")[:50] or b["kname"])
                if (b.get("serial") or "").strip() in known:
                    # Bekannte Datenplatte ohne lesbare Partitionstabelle = Lese-/Anschlussfehler, NIE „leer“
                    # (z. B. Hardware Error beim Lesen von Sektor 0 → lsblk zeigte keine Partitionen)
                    res.append({**b, "blank": False, "unreadable": True, "fs": "", "label": "", "uuid": key,
                                "action": "unreadable", "name": known[b["serial"].strip()], "ignored": False})
                    continue
                res.append({**b, "blank": True, "fs": "", "label": "", "uuid": key, "action": "format",
                            "ignored": key in ignored})
        return res

    def _set_unmounted(self, drives, res):
        with self.lock:
            self.drives, self.unmounted = drives, res
        # Neue LEERE Platte → Push (die udev-Regel meldet nur Platten mit Dateisystem). Beim ersten Durchlauf nach
        # dem Start nur merken, sonst käme nach jedem Neustart von bob dieselbe Meldung.
        keys = {d["uuid"] for d in res if d.get("blank")}
        if self.blank_seen is not None:
            for d in res:
                if d.get("blank") and d["uuid"] not in self.blank_seen and not d.get("ignored"):
                    gb = d["size"] / 1e9
                    NOTIFY.send("disks", "🖴 Neue LEERE Platte gefunden – kann im Dashboard formatiert werden",
                                f"{d.get('model') or d['kname']} · " + (f"{gb / 1000:.1f} TB" if gb >= 1000 else f"{gb:.0f} GB"),
                                priority=4, tags="floppy_disk")
        self.blank_seen = keys

    def refresh_unmounted(self, log=None):
        """Nach dem Einbinden/Entfernen sofort aktualisieren statt auf die nächste Runde zu warten."""
        self._set_unmounted(self._drives(), self._unmounted())

    def helper(self, *args, timeout=300):
        return run(["sudo", "-n", HELPER, *args], timeout)

    def refresh_smart(self):
        rc, out, err = self.helper("smart")
        if rc:
            return
        try:
            new = {d["dev"]: d for d in json.loads(out)}
        except ValueError:
            return
        with self.lock:
            old = {d["dev"]: d for d in self.smart}
            # Schlafende Platten: letzte bekannte Werte behalten, nur als "schläft" markieren
            for dev, d in new.items():
                if d.get("standby") and dev in old and not old[dev].get("error"):
                    new[dev] = {**old[dev], "standby": True}
            self.smart = sorted(new.values(), key=lambda d: d.get("mounts", [""])[:1] or [""])
            self.smart_checked = time.time()

    def refresh_updates(self):
        if self.updating:
            return
        self.updating = True
        try:
            rc, out, _ = run(["docker", "ps", "-a", "--format", "{{.Image}}"], 15)
            images = sorted(set(out.split())) if rc == 0 else []
            res = {img: updates.check(img) for img in images}
            with self.lock:
                self.updates, self.updates_checked = res, time.time()
        finally:
            self.updating = False

    def _rare_loop(self):
        """SMART alle 30 Min., Updates alle paar Stunden, WoL stündlich."""
        n = 0
        while True:
            try:
                if n % 6 == 0:
                    rc, out, _ = self.helper("wol", timeout=30)
                    if rc == 0:
                        with self.lock:
                            self.wol = json.loads(out)
                if n % 6 == 0 or time.time() - self.smart_checked > 1800:
                    self.refresh_smart()
                if areas.on("docker") and time.time() - self.updates_checked > float(CFG["UPDATE_CHECK_HOURS"]) * 3600:
                    self.refresh_updates()
            except Exception as e:
                print("rare:", e, file=sys.stderr)
            n += 1
            time.sleep(600)

    def _slow_loop(self):
        n = 0
        threading.Thread(target=self._rare_loop, daemon=True).start()
        while True:
            try:
                if n % 15 == 0:
                    self._set_unmounted(self._drives(), self._unmounted())
                jf = self._jellyfin() if areas.on("jellyfin") else {"online": False, "sessions": []}
                with self.lock:
                    self.jellyfin = jf
                if n % 5 == 0 and areas.on("docker"):
                    self._docker_stats()
            except Exception as e:
                print("collector:", e, file=sys.stderr)
            n += 1
            time.sleep(2)

    def run(self):
        threading.Thread(target=self._slow_loop, daemon=True).start()
        last = time.time()
        while True:
            now = time.time()
            dt, last = now - last, now
            try:
                cpu, cores = self._cpu()
                down, up, rx, tx = self._net(dt)
                rd, wr = self._io(dt)
                gpu = self._gpu()
                load = read("/proc/loadavg").split()[:3]
                stats = {
                    "hostname": self.hostname, "display_name": CFG["DISPLAY_NAME"] or self.hostname.split("-")[0],
                    "kernel": self.kernel, "cpu_model": self.cpu_model,
                    "uptime": float(read("/proc/uptime", "0").split()[0]), "load": [float(x) for x in load],
                    "time": now, "cpu": cpu, "cores": cores, "cpu_temp": cpu_temp(), "mem": self._mem(),
                    "gpu": gpu, "net": {"iface": self.iface, "down": down, "up": up, "rx": rx, "tx": tx},
                    "io": {"read": rd, "write": wr},
                }
                if HISTORY:
                    m = stats["mem"]
                    HISTORY.add(cpu=cpu, temp=stats["cpu_temp"], ram=100 * m["used"] / max(1, m["total"]),
                                gpu=gpu["util"] if gpu else None, gtemp=gpu["temp"] if gpu else None, down=down, up=up)
                with self.lock:
                    self.hist["cpu"].append(cpu)
                    self.hist["down"].append(down)
                    self.hist["up"].append(up)
                    self.hist["gpu"].append(gpu["util"] if gpu else 0)
                    self.stats = stats
            except Exception as e:
                print("collector:", e, file=sys.stderr)
            time.sleep(2)

    def snapshot(self):
        with self.lock:
            smart_by_mount = {}
            for d in self.smart:
                for mnt in d.get("mounts", []):
                    smart_by_mount[mnt] = smart_level(d)
            drives = [{**d, "health": smart_by_mount.get(d["mount"])} for d in self.drives]
            ups = sum(1 for u in self.updates.values() if u.get("update"))
            return {**self.stats, "drives": drives, "jellyfin": self.jellyfin, "unmounted": self.unmounted,
                    "services": SERVICES.snapshot() if SERVICES and areas.on("docker") else [],
                    "battery": battery(), "home": str(Path.home()),
                    "updates_available": ups, "hist": {k: list(v) for k, v in self.hist.items()}}


def battery(base="/sys/class/power_supply"):
    """Akku (Laptop): Stand, Zustand, Gesundheit. None ohne Akku."""
    for b in sorted(Path(base).glob("BAT*")):
        def num(*names):
            for n in names:
                try:
                    return int((b / n).read_text())
                except (OSError, ValueError):
                    pass
            return None
        pct = num("capacity")
        if pct is None:
            continue
        full, design = num("energy_full", "charge_full"), num("energy_full_design", "charge_full_design")
        power, volt, amp = num("power_now"), num("voltage_now"), num("current_now")
        if power is None and volt and amp is not None:
            power = volt * amp / 1e6
        return {"pct": pct, "status": read(b / "status"), "cycles": num("cycle_count"),
                "health": min(100, round(100 * full / design)) if full and design else None,
                "watt": round(abs(power) / 1e6, 1) if power else None}
    return None


def area_list():
    """Für die Karte „Bereiche“: an/aus und was auf diesem PC dafür fehlt."""
    off = "" if areas.on("downloads") else "erst „Downloads“ einschalten"
    miss = {"find": off, "sort": off,
            "docker": "" if shutil.which("docker") else "Docker ist nicht installiert",
            "shrink": "" if shutil.which("nvidia-smi") else "keine Nvidia-Grafikkarte gefunden",
            "backup": "" if Path(BACKUP).exists() else "Backup-Programm ist nicht eingerichtet",
            "claude": "" if (Path.home() / ".local/bin/claude").exists() else "Claude Code ist nicht installiert"}
    return [{"key": k, "name": a[0], "text": a[1], "icon": a[2], "on": areas.on(k), "missing": miss.get(k, "")}
            for k, a in areas.AREAS.items()]


STARTED = set()


def start_areas():
    """Hintergrund-Dienste der eingeschalteten Bereiche starten (jeden nur einmal; ausgeschaltete pausieren in ihrer Schleife)."""
    global SHRINK

    def once(key, *loops):
        if areas.on(key) and key not in STARTED:
            STARTED.add(key)
            for f in loops:
                threading.Thread(target=f, daemon=True).start()
    if areas.on("shrink") and not SHRINK:
        SHRINK = Shrinker(DATA, CFG["MEDIA_ROOT"], to_container=lambda f: DL.to_container(DL.jf_name, f),
                          jf_post=lambda body: DL.jf("/Library/Media/Updated", body),
                          notify=lambda t, m: NOTIFY.send("jobs", t, m, priority=2), is_playing=jf_is_playing,
                          jf_transcodes=jf_transcodes)
    once("docker", SERVICES.loop)
    once("find", MEDIA.subs.loop, MEDIA.subs.digest_loop)


def backup_status():
    """Letzter Lauf (vom Backup-Programm in eine für alle lesbare Datei geschrieben)."""
    try:
        return json.loads(BACKUP_STATUS.read_text())
    except (OSError, ValueError):
        return {}


def backup_config():
    """Einstellungen (Zugangsdaten maskiert) – liegen root-geschützt in /etc/nodemaster."""
    if not Path(BACKUP).exists():
        return None
    rc, out, _ = run(["sudo", "-n", BACKUP, "show"], 15)
    try:
        return json.loads(out) if rc == 0 else None
    except ValueError:
        return None


def smart_level(d):
    """ok / warn / bad / None aus den SMART-Werten einer Platte."""
    if d.get("error") or d.get("passed") is None and d.get("realloc") is None:
        return None
    if d.get("passed") is False or (d.get("pending") or 0) > 0 or (d.get("uncorrectable") or 0) > 0 \
            or (d.get("media_errors") or 0) > 0:
        return "bad"
    if (d.get("realloc") or 0) > 0 or (d.get("crc") or 0) > 0 or (d.get("temp") or 0) >= 55 or (d.get("wear") or 0) >= 90:
        return "warn"
    return "ok"


ACTED = {}   # Container, die gerade über das Dashboard bedient wurden -> Zeitpunkt (kein Absturz-Alarm)


class Watcher(threading.Thread):
    """Prüft regelmäßig auf Probleme und schickt Push-Nachrichten."""

    def __init__(self):
        super().__init__(daemon=True)
        self.disk_alert = set()
        self.containers = None
        self.hot = {"cpu": 0, "gpu": 0}
        self.smart = {}
        # Updates: gemeldete merken (Datei, sonst nach jedem Neustart alles nochmal) + einmal täglich gebündelt
        try:
            _u = json.loads((DATA / "updates-notified.json").read_text())
        except (OSError, ValueError):
            _u = {}
        self.notified_updates = set(_u.get("images", []))
        self.updates_day = _u.get("day", "")
        self.pw_alert = set()
        self.disks = DiskWatch(DATA / "health-state.json", NOTIFY)
        self.log_polled = 0
        self.smart_seen = 0
        self.projects_alert = set()
        self.events_pos = EVENTS_FILE.stat().st_size if EVENTS_FILE.exists() else 0

    def run(self):
        up = float(read("/proc/uptime", "0").split()[0])
        if up < 900:
            NOTIFY.send("boot", f"✅ {CFG['DISPLAY_NAME'] or socket.gethostname()} ist wieder online", f"Der Server wurde vor {int(up // 60)} Minuten gestartet.",
                        tags="white_check_mark")
        while True:
            time.sleep(30)
            try:
                self.check()
            except Exception as e:
                print("watcher:", e, file=sys.stderr)

    def check(self):
        snap = COLLECTOR.snapshot()
        # Download lässt sich nicht entpacken, weil das Passwort fehlt → Push (das Dashboard fragt beim Öffnen selbst nach)
        try:
            need = [] if not areas.on("downloads") else [p["name"] for p in DL.jd_status().get("packages", []) if (p.get("extract") or {}).get("password")]
            need += [] if not areas.on("downloads") else [h["name"] for h in DL.sab_status().get("history", []) if h.get("password")]
            for name in need:
                if name not in self.pw_alert:
                    self.pw_alert.add(name)
                    NOTIFY.send("jobs", "🔒 Entpack-Passwort fehlt", f"{name}\nIm Dashboard unter Downloads das Passwort eingeben.",
                                priority=4, tags="lock")
            self.pw_alert &= set(need)
        except Exception:
            pass
        # Laufwerke über 90 %
        for d in snap.get("drives", []):
            p = 100 * (d["total"] - d["free"]) / max(1, d["total"])
            if p >= 90 and d["mount"] not in self.disk_alert:
                self.disk_alert.add(d["mount"])
                NOTIFY.send("disk_full", f"💾 {d['name']} ist fast voll", f"{p:.0f} % belegt, nur noch "
                            f"{d['free'] / 1024 ** 3:.0f} GiB frei.", priority=4, tags="floppy_disk")
            elif p < 88:
                self.disk_alert.discard(d["mount"])
        # Temperaturen (3 Messungen hintereinander = 1,5 Minuten)
        for key, val in (("cpu", snap.get("cpu_temp")), ("gpu", (snap.get("gpu") or {}).get("temp"))):
            self.hot[key] = self.hot[key] + 1 if (val or 0) >= 85 else 0
            if self.hot[key] == 3:
                NOTIFY.send("temp", f"🔥 {key.upper()} ist sehr heiß", f"{val:.0f} °C seit über einer Minute.",
                            priority=4, tags="fire")
        # Container abgestürzt / unhealthy
        cur = {c["name"]: (c["state"], c["health"]) for c in docker_list({}).get("containers", [])} if areas.on("docker") else None
        if self.containers is not None and cur is not None:
            for name, (state, health) in cur.items():
                was = self.containers.get(name)
                if not was or time.time() - ACTED.get(name, 0) < 180:
                    continue
                if was[0] == "running" and state != "running":
                    NOTIFY.send("container", f"⚠️ Container {name} ist gestoppt", f"Status: {state}. Logs im Dashboard ansehen.",
                                priority=4, tags="warning")
                elif health == "unhealthy" and was[1] != "unhealthy":
                    NOTIFY.send("container", f"⚠️ Container {name} ist unhealthy", "Der Health-Check schlägt fehl.",
                                priority=4, tags="warning")
        self.containers = cur
        # Web-Dienste: 2 Prüfungen ohne Antwort = Meldung
        for p in (SERVICES.web_checks() if areas.on("docker") else []):
            if p["fails"] >= 2 and p["label"] not in self.projects_alert:
                self.projects_alert.add(p["label"])
                NOTIFY.send("projects", f"{p['label']} antwortet nicht",
                            f"Port {p['port']} reagiert seit ein paar Minuten nicht.", priority=4, tags="warning")
            elif p["up"] and p["label"] in self.projects_alert:
                self.projects_alert.discard(p["label"])
                NOTIFY.send("projects", f"{p['label']} läuft wieder", f"Port {p['port']} antwortet wieder.", tags="white_check_mark")
        # Neue Einzelfolgen in Jellyfin (egal woher) alle 2 Minuten mit der Folge davor „paaren“
        if areas.on("jellyfin") and CFG["JELLYFIN_API_KEY"] and time.time() - getattr(self, "jf_pair_t", 0) > 120:
            self.jf_pair_t = time.time()
            threading.Thread(target=jf_pair_new_episodes, daemon=True).start()
        # Neue Jellyfin-Nutzer alle 6 Stunden: Serie statt Einzelfolge unter „Zuletzt hinzugefügt“
        if areas.on("jellyfin") and CFG["JELLYFIN_API_KEY"] and time.time() - getattr(self, "jf_users_t", 0) > 6 * 3600:
            self.jf_users_t = time.time()
            threading.Thread(target=jf_new_users_latest, daemon=True).start()
        # Platten: Kernel-Protokoll (jede Minute) und steigende SMART-Zähler (nach jeder SMART-Prüfung)
        with COLLECTOR.lock:
            smart, checked = list(COLLECTOR.smart), COLLECTOR.smart_checked
        if time.time() - self.log_polled >= 60:
            self.log_polled = time.time()
            DISKLOG.poll()
            self.disks.check_log(smart, DISKLOG)
        if checked != self.smart_seen:
            self.smart_seen = checked
            self.disks.check_smart(smart)
        # SMART
        with COLLECTOR.lock:
            smart = list(COLLECTOR.smart)
        for d in smart:
            lvl, before = smart_level(d), self.smart.get(d["dev"])
            if lvl in ("warn", "bad") and before not in (lvl, "bad") and before is not None:
                name = ", ".join(Path(m).name for m in d.get("mounts", [])) or d["dev"]
                NOTIFY.send("smart", f"🩺 Festplatte {name}: {'DEFEKT DROHT' if lvl == 'bad' else 'Warnung'}",
                            f"{d.get('model')} – neu zugewiesen: {d.get('realloc')}, schwebend: {d.get('pending')}, "
                            f"unkorrigierbar: {d.get('uncorrectable')}, Temp: {d.get('temp')} °C",
                            priority=5 if lvl == "bad" else 4, tags="stethoscope")
            self.smart[d["dev"]] = lvl if lvl else self.smart.get(d["dev"])
        # Updates
        # Einmal täglich ab UPDATE_HOUR gebündelt, nur noch nicht gemeldete
        with COLLECTOR.lock:
            avail = {img for img, u in COLLECTOR.updates.items() if u.get("update")}
            known = set(COLLECTOR.updates)
        today = time.strftime("%Y-%m-%d")
        gone = {i for i in self.notified_updates if i in known and i not in avail}   # inzwischen aktualisiert → später wieder melden
        new = sorted(avail - self.notified_updates)
        if gone or (new and time.localtime().tm_hour >= UPDATE_HOUR and self.updates_day != today):
            self.notified_updates -= gone
            if new and time.localtime().tm_hour >= UPDATE_HOUR and self.updates_day != today:
                self.notified_updates.update(new)
                self.updates_day = today
                NOTIFY.send("updates", f"⬇️ {len(new)} Update{'s' if len(new) > 1 else ''} verfügbar",
                            "\n".join(new[:15]) + (f"\n… und {len(new) - 15} weitere" if len(new) > 15 else "")
                            + "\nAktualisieren: bob → Docker", priority=2, tags="arrow_down")
            try:
                (DATA / "updates-notified.json").write_text(json.dumps({"images": sorted(self.notified_updates), "day": self.updates_day}))
            except OSError:
                pass
        # Backup zu alt? (einmal pro Tag erinnern)
        bc = backup_config() if areas.on("backup") and time.time() - getattr(self, "backup_nag", 0) > 86400 else None
        if bc and bc.get("configured") and bc.get("enabled"):
            bs = backup_status()
            age = time.time() - (bs.get("last_ok") or bs.get("started") or time.time())
            if age > 36 * 3600 and time.time() - getattr(self, "backup_nag", 0) > 86400:
                self.backup_nag = time.time()
                NOTIFY.send("backup", "⚠️ Kein aktuelles Backup",
                            "Das letzte erfolgreiche Backup ist " + (f"{age / 86400:.0f} Tage alt." if bs.get("last_ok") else "noch nie gelaufen."),
                            priority=4, tags="warning")
        # Ereignisse vom Root-Helfer (Laufwerk angesteckt usw.)
        if EVENTS_FILE.exists():
            size = EVENTS_FILE.stat().st_size
            if size < self.events_pos:
                self.events_pos = 0
            with open(EVENTS_FILE) as f:
                f.seek(self.events_pos)
                lines = f.read().splitlines()
                self.events_pos = f.tell()
            for line in lines:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                k = e.get("kind")
                if k == "disk-mounted":
                    NOTIFY.send("disks", f"🖴 Laufwerk {'NEU ' if e.get('new') else ''}eingebunden: {e.get('name')}",
                                f"{e.get('model') or e.get('dev')}", tags="floppy_disk")
                elif k == "disk-new":
                    gb = (e.get("size") or 0) / 1e9
                    NOTIFY.send("disks", "🖴 Neue Platte gefunden – bitte im Dashboard bestätigen",
                                f"{e.get('model') or e.get('dev')} · {gb / 1000:.1f} TB" if gb >= 1000 else
                                f"{e.get('model') or e.get('dev')} · {gb:.0f} GB",
                                priority=4, tags="floppy_disk")
                    threading.Thread(target=COLLECTOR.refresh_unmounted, daemon=True).start()
                elif k == "disk-error":
                    NOTIFY.send("disks", "❌ Laufwerk konnte nicht eingebunden werden",
                                f"{e.get('model') or e.get('dev')}: {e.get('error')}", priority=4, tags="x")
                elif k == "backup-ok":
                    if e.get("state") == "warn":
                        NOTIFY.send("backup", "💾 Backup fertig – mit Warnungen", e.get("message") or "Details im Dashboard.",
                                    priority=3, tags="floppy_disk")
                elif k == "backup-error":
                    NOTIFY.send("backup", "❌ BACKUP FEHLGESCHLAGEN", e.get("message") or "Details im Dashboard.",
                                priority=5, tags="x")
                elif k == "disk-removed":
                    NOTIFY.send("disks", f"🖴 Laufwerk abgezogen: {e.get('name')}", "Es wurde ausgehängt.", tags="floppy_disk")


# ---------------------------------------------------------------- Docker

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def docker_list(stats):
    rc, out, err = run(["docker", "ps", "-a", "--format", "{{json .}}"], 15)
    if rc:
        return {"error": err.strip() or "Docker nicht erreichbar", "containers": []}
    items = []
    for line in out.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        name = d.get("Names", "").split(",")[0]
        status = d.get("Status", "")
        health = next((h for h in ("unhealthy", "healthy", "starting") if f"({h}" in status), None)
        labels = d.get("Labels", "")
        items.append({
            "name": name, "image": d.get("Image", ""), "state": d.get("State", ""), "status": status,
            "health": health, "ports": d.get("Ports", ""), "created": d.get("RunningFor", ""),
            "protected": name in PROTECTED, "compose": "com.docker.compose.project=" in labels,
            "update": COLLECTOR.updates.get(d.get("Image", ""), {}).get("update"),
            **stats.get(name, {}),
        })
    items.sort(key=lambda c: (c["state"] != "running", c["name"].lower()))
    return {"containers": items}


def docker_exists(name):
    rc, out, _ = run(["docker", "ps", "-a", "--format", "{{.Names}}"], 15)
    return rc == 0 and name in out.split()


IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
PORT_RE = re.compile(r"^((\d{1,3}\.){3}\d{1,3}:)?(\d{1,5}(-\d{1,5})?:)?\d{1,5}(-\d{1,5})?(/(tcp|udp))?$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*=.*$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


def lines(v):
    return [x.strip() for x in str(v or "").splitlines() if x.strip()]


def docker_run_steps(d):
    """Baut aus dem Formular einen 'docker run'-Befehl (ohne Shell, Werte einzeln geprüft)."""
    image, name = str(d.get("image", "")).strip(), str(d.get("name", "")).strip()
    if not IMAGE_RE.match(image):
        raise ValueError("Ungültiges Image")
    if not NAME_RE.match(name):
        raise ValueError("Ungültiger Name (nur Buchstaben, Zahlen, - _ .)")
    if docker_exists(name):
        raise ValueError(f"Ein Container „{name}“ existiert bereits")
    restart = d.get("restart", "unless-stopped")
    if restart not in ("no", "always", "unless-stopped", "on-failure"):
        raise ValueError("Ungültige Neustart-Regel")
    args = ["docker", "run", "-d", "--name", name, "--restart", restart]
    for p in lines(d.get("ports")):
        if not PORT_RE.match(p):
            raise ValueError(f"Ungültiger Port: {p}  (Beispiel: 8080:80)")
        args += ["-p", p]
    for v in lines(d.get("volumes")):
        host = v.split(":", 1)[0]
        if ":" not in v or not (host.startswith("/") or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host)):
            raise ValueError(f"Ungültiger Ordner: {v}  (Beispiel: /DATA/AppData/name:/data)")
        args += ["-v", v]
    env = lines(d.get("env"))
    if d.get("lsio"):
        env = [f"PUID={os.getuid()}", f"PGID={os.getgid()}", "TZ=Europe/Berlin"] + env
    for e in env:
        if not ENV_RE.match(e):
            raise ValueError(f"Ungültige Variable: {e}  (Beispiel: TZ=Europe/Berlin)")
        args += ["-e", e]
    net = str(d.get("network", "")).strip()
    if net:
        if not NAME_RE.match(net):
            raise ValueError("Ungültiges Netzwerk")
        args += ["--network", net]
    if d.get("gpu"):
        args += ["--gpus", "all"]
    args.append(image)
    return f"Installieren: {name}", [["docker", "pull", image], args]


def docker_compose_steps(d):
    project, yaml = str(d.get("project", "")).strip().lower(), str(d.get("compose", ""))
    if not PROJECT_RE.match(project):
        raise ValueError("Ungültiger Projektname (klein, Zahlen, - _)")
    if not yaml.strip() or len(yaml) > 200_000:
        raise ValueError("Compose-Text fehlt")
    folder = DATA / "stacks" / project
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "compose.yaml"
    f.write_text(yaml)
    base = ["docker", "compose", "-p", project, "-f", str(f)]
    return f"Compose: {project}", [base + ["config", "-q"], base + ["pull"], base + ["up", "-d"]]


def docker_inspect(name):
    rc, out, _ = run(["docker", "inspect", name], 15)
    try:
        return json.loads(out)[0] if rc == 0 else None
    except (ValueError, IndexError):
        return None


def docker_update_steps(name):
    info = docker_inspect(name)
    labels = (info or {}).get("Config", {}).get("Labels") or {}
    project, service = labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service")
    files = [f for f in labels.get("com.docker.compose.project.config_files", "").split(",") if f]
    if not (project and service and files and all(Path(f).is_file() for f in files)):
        raise ValueError("Nur für Compose-Container möglich (Compose-Datei nicht gefunden)")
    if not all(os.access(f, os.R_OK) for f in files):
        # CasaOS-Apps: Compose-Datei gehört root (rw-------) → über das Root-Hilfsprogramm aktualisieren
        if files == [f"/var/lib/casaos/apps/{project}/docker-compose.yml"] and Path(HELPER).exists():
            return f"Aktualisieren: {name}", [["sudo", "-n", HELPER, "compose-update", project, service]]
        raise ValueError("Keine Leserechte für die Compose-Datei – install.sh erneut ausführen")
    base = ["docker", "compose", "-p", project]
    for f in files:
        base += ["-f", f]
    wd = labels.get("com.docker.compose.project.working_dir")
    if wd and Path(wd).is_dir():
        base += ["--project-directory", wd]
    return f"Aktualisieren: {name}", [base + ["pull", service], base + ["up", "-d", service]]


def docker_remove_steps(name, volumes, image):
    info = docker_inspect(name)
    steps = [["docker", "rm", "-f"] + (["-v"] if volumes else []) + [name]]
    if image and info:
        steps.append(("optional", ["docker", "rmi", info["Image"]]))
    return f"Löschen: {name}", steps


def backup_suggestions():
    """Wichtige Ordner aus den Docker-Containern ableiten (ohne Filme, Downloads und rohe Datenbank-Dateien)."""
    rc, out, _ = run(["docker", "ps", "-a", "--format", "{{.Names}}"], 15)
    names = out.split() if rc == 0 else []
    rc, out, _ = run(["docker", "inspect", *names], 30) if names else (1, "", "")
    paths, db_dirs, vols = set(), set(), set()
    home = Path.home()
    for c in (json.loads(out) if rc == 0 else []):
        image = c["Config"]["Image"].lower()
        if re.search(r"(postgres|mariadb|mysql|redis)", image):
            # Datenbanken werden als Dump gesichert (Rohdateien laufender DBs sind unbrauchbar), Redis ist nur Cache
            # … außer der Container ist aus: dann gibt es keinen Dump, aber die Rohdateien sind in Ruhe und brauchbar
            data = [m for m in c.get("Mounts", []) if m.get("Source")]
            if c["State"].get("Running"):
                db_dirs.update(m["Source"] for m in data if m.get("Type") == "bind")
            elif "redis" not in image:
                paths.update(m["Source"] for m in data if m.get("Type") == "bind")
                vols.update(m["Source"] for m in data if m.get("Type") == "volume")
            continue
        labels = c["Config"].get("Labels") or {}
        wd = labels.get("com.docker.compose.project.working_dir")
        if wd and Path(wd) != home and wd.startswith(("/home/", "/DATA/", "/media/", "/opt/", "/srv/")):
            paths.add(wd)
        for m in c.get("Mounts", []):
            src = m.get("Source", "")
            if re.search(r"/jellyfin(:|$)", image) and m.get("Destination") != "/config":
                continue        # Filme und Serien gehören nicht ins Backup
            if m.get("Type") == "volume" and not re.fullmatch(r"[0-9a-f]{64}", m.get("Name") or "") \
                    and src.startswith("/var/lib/docker/volumes/"):
                vols.add(src)
                continue
            if m.get("Type") != "bind" or Path(src) == home or not src.startswith(("/home/", "/DATA/", "/media/")):
                continue
            if os.path.ismount(src) or src in ("/media/" + getpass.getuser(), "/DATA") \
                    or m.get("Destination") in ("/downloads", "/output") or re.search(r"(?i)/(#*downloads?#*|movies|tv shows|filme|serien|cache|logs?|transcodes)(/|$)", src) \
                    or src.startswith("/media/") and Path(src).parent == Path("/media"):
                continue
            paths.add(src)
    # bob selbst (Programm + Installer, Login/2FA/Einstellungen, Backup-Konfiguration) und eigene Dienste/Skripte
    for p in ("/DATA/AppData", "/var/lib/casaos/apps", "/etc/nodemaster", home / ".local/share/nodemaster-admin",
              home / ".config/nodemaster-admin", home / ".local/share/bob-apps", home / ".config/systemd/user",
              home / ".config/autostart", home / ".local/bin"):
        if Path(p).exists():
            paths.add(str(p))
    # Unterordner weglassen, wenn der Oberordner schon drin ist
    paths = sorted({p for p in paths if Path(p).exists()} | vols)       # Volumes darf nur root sehen → nicht prüfbar
    sources = [p for p in paths if not any(p != q and p.startswith(q.rstrip("/") + "/") for q in paths)]
    return sources, sorted(db_dirs)


def backup_target_suggestion(sources):
    """Platte mit dem meisten freien Platz – aber nie eine, auf der gesicherte Daten liegen."""
    best = None
    for d in COLLECTOR.drives:
        m = d["mount"]
        if m == "/" or not m.startswith("/media/") or any(s == m or s.startswith(m + "/") for s in sources):
            continue
        if not best or d["free"] > best["free"]:
            best = d
    return f"{best['mount']}/Backup-{socket.gethostname().split('-')[0]}" if best else ""


def backup_suggest():
    sources, db_dirs = backup_suggestions()
    return {"sources": sources, "excludes": db_dirs, "target": backup_target_suggestion(sources)}


class Jobs:
    """Längere Aufgaben (Image laden, löschen …) im Hintergrund mit Live-Ausgabe."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def start(self, title, steps, ip, progress=None):
        jid = secrets.token_hex(6)
        job = {"id": jid, "title": title, "status": "running", "log": [], "started": time.time(), "ended": None}
        if progress is not None:        # Aufgaben mit Fortschritt (Einsortieren) bekommen im Dashboard eine eigene Ansicht
            job["progress"] = progress
        with self.lock:
            self.jobs[jid] = job
            for old in sorted(self.jobs.values(), key=lambda j: j["started"])[:-30]:
                self.jobs.pop(old["id"], None)
        threading.Thread(target=self._run, args=(job, steps, ip), daemon=True).start()
        return jid

    def _log(self, job, line):
        with self.lock:
            job["log"].append(line.rstrip()[:500])
            del job["log"][:-3000]

    def _progress(self, job, values):
        with self.lock:
            job.setdefault("progress", {}).update(values)

    def _run(self, job, steps, ip):
        ok = True
        log = lambda l: self._log(job, l)
        log.progress = lambda **kw: self._progress(job, kw)
        for step in steps:
            optional = isinstance(step, tuple)
            if optional:
                step = step[1]
            try:
                if callable(step):
                    step(log)
                    continue
                self._log(job, "$ " + " ".join(step))
                p = subprocess.Popen(step, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                for line in p.stdout:
                    self._log(job, line)
                if p.wait() != 0 and not optional:
                    ok = False
                    break
            except Exception as e:
                self._log(job, f"{'Hinweis' if optional else 'Fehler'}: {e}")
                if optional:        # optionale Nacharbeiten dürfen scheitern, ohne den Job zu verderben
                    continue
                ok = False
                break
        self._log(job, "✓ Fertig" if ok else "✗ Fehlgeschlagen")
        with self.lock:
            job["status"], job["ended"] = ("ok" if ok else "error"), time.time()
        audit(ip, job["title"], "ok" if ok else "FEHLER")
        if not ok:
            NOTIFY.send("jobs", f"❌ Aufgabe fehlgeschlagen: {job['title']}", "\n".join(job["log"][-5:]), priority=4, tags="x")

    def get(self, jid, since=0):
        with self.lock:
            j = self.jobs.get(jid)
            return j and {**j, "log": j["log"][since:], "lines": len(j["log"]),
                          **({"progress": dict(j["progress"])} if "progress" in j else {})}

    def list(self):
        with self.lock:
            return [{k: j[k] for k in ("id", "title", "status", "started", "ended")}
                    for j in sorted(self.jobs.values(), key=lambda j: -j["started"])]


# ---------------------------------------------------------------- Dateien

def shared_roots(value, base=None):
    """Freigaben aus der Einstellung (nur vorhandene Ordner). Dazu der Ort, an dem Platten eingebunden werden – auch wenn es
    ihn beim Start noch nicht gibt, sonst fehlt die erste neue Platte."""
    roots = [Path(os.path.realpath(p.strip())) for p in value.split(",") if p.strip() and Path(p.strip()).is_dir()]
    if CFG["NEW_DRIVES"] != "0":
        roots.append(Path(os.path.realpath(base or f"/media/{getpass.getuser()}")))
    return list(dict.fromkeys(roots))


FILE_ROOTS = shared_roots(CFG["FILE_ROOTS"])
BLOCKED = [Path(os.path.realpath(DATA)), Path(os.path.realpath(Path.home() / ".ssh"))]
CHUNK_MAX = 128 * 1024 * 1024
INLINE_TYPES = ("image/", "video/", "audio/", "application/pdf", "text/plain")


def inside(p, base):
    return p == base or base in p.parents


def jf_auth(key):
    """Jellyfin ab 10.11 akzeptiert nur noch den Authorization-Header (X-Emby-Token ist abgeschaltet)."""
    return {"Authorization": f'MediaBrowser Client="NodeMaster", Device="bob", DeviceId="nodemaster-admin", Version="1", Token="{key}"'}


def safe_path(p, must_exist=True):
    """Löst Pfade samt Symlinks auf und erlaubt nur Ziele unterhalb von FILE_ROOTS."""
    if not p or "\0" in str(p):
        raise PermissionError("Pfad fehlt")
    rp = Path(os.path.realpath(p))
    if not any(inside(rp, r) for r in FILE_ROOTS) or any(inside(rp, b) for b in BLOCKED):
        raise PermissionError("Dieser Ort ist nicht freigegeben")
    if must_exist and not rp.exists():
        raise FileNotFoundError("Nicht gefunden")
    return rp


def safe_name(n):
    n = str(n or "").strip()
    if not n or n in (".", "..") or "/" in n or "\0" in n or len(n.encode()) > 255:
        raise ValueError("Ungültiger Name")
    return n


def list_dir(p):
    rp = safe_path(p)
    if not rp.is_dir():
        raise NotADirectoryError("Kein Ordner")
    items = []
    with os.scandir(rp) as it:
        for e in it:
            if e.name.endswith(".nma-part"):
                continue
            try:
                isdir = e.is_dir()
                st = e.stat()
            except OSError:
                continue
            items.append({"name": e.name, "dir": isdir, "size": 0 if isdir else st.st_size, "mtime": st.st_mtime,
                          "mount": isdir and os.path.ismount(e.path)})
            if len(items) >= 20000:
                break
    items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    du = shutil.disk_usage(rp)
    return {"path": str(rp), "parent": None if rp in FILE_ROOTS else str(rp.parent), "items": items,
            "free": du.free, "total": du.total, "roots": [str(r) for r in FILE_ROOTS]}


def zip_allowed(p):
    try:
        safe_path(str(p))
        return True
    except (PermissionError, FileNotFoundError):
        return False


def deletable(rp, verb="gelöscht"):
    if rp in FILE_ROOTS or os.path.ismount(rp):
        raise PermissionError(f"{rp.name}: Laufwerke/Freigaben selbst können nicht {verb} werden")
    return rp


def delete_steps(paths):
    targets = [deletable(safe_path(p)) for p in paths]

    def work(log):
        for t in targets:
            log(f"Lösche {t}")
            if t.is_dir() and not t.is_symlink():
                shutil.rmtree(t)
            else:
                t.unlink()
    title = f"Löschen: {targets[0].name}" + (f" (+{len(targets) - 1})" if len(targets) > 1 else "")
    return title, [work]


IGNORED_FILE = DATA / "ignored-drives.json"


def known_disk_serials():
    """Seriennummer → Plattenname aller Platten, von denen bob schon eine Inhaltsliste hat (= hatten Daten).
    Solche Platten dürfen nie als „leer“ gelten, auch wenn ihre Partitionstabelle gerade nicht lesbar ist."""
    res = {}
    for f in sorted((DATA / "inventar").glob("*.txt")):
        try:
            head = f.read_text(errors="replace")[:600]
        except OSError:
            continue
        m = re.search(r"Seriennr\.\s*([^\s·]+)", head)
        if m:
            res.setdefault(m.group(1).strip(), f.name.split(".")[0])
    return res


def ignored_drives():
    try:
        return set(json.loads(IGNORED_FILE.read_text()))
    except (OSError, ValueError):
        return set()


def set_ignored(uuid, on):
    ids = ignored_drives()
    ids.add(uuid) if on else ids.discard(uuid)
    IGNORED_FILE.write_text(json.dumps(sorted(ids)))


def fs_drives():
    """„Dieser PC“: alle freigegebenen Laufwerke mit Füllstand."""
    with COLLECTOR.lock:
        drives = list(COLLECTOR.drives)
    out, seen = [], set()
    for d in drives:
        try:
            rp = safe_path(d["mount"])
        except (PermissionError, FileNotFoundError):
            continue
        seen.add(rp)
        out.append({"path": str(rp), "name": d["name"], "total": d["total"], "free": d["free"], "fs": d["fs"]})
    # Freigaben, die selbst keine eigene Platte sind (z. B. /DATA auf der Systemplatte)
    for r in FILE_ROOTS[::-1]:
        if r in seen or any(inside(Path(d["path"]), r) for d in out):
            continue
        try:
            if r.parent == Path("/media") and not any(r.iterdir()):
                continue                    # noch keine Platte eingebunden
            du = shutil.disk_usage(r)
        except OSError:
            continue
        out.insert(0, {"path": str(r), "name": r.name or str(r), "total": du.total, "free": du.free, "folder": True})
    return out


def fs_props(p):
    """Größe und Inhalt eines Ordners (bei riesigen Ordnern nach 20 s abgebrochen)."""
    rp = safe_path(p)
    st = rp.stat()
    res = {"path": str(rp), "dir": rp.is_dir(), "mtime": st.st_mtime, "size": st.st_size, "files": 0, "dirs": 0,
           "partial": False, "mount": os.path.ismount(rp)}
    if res["dir"]:
        size, stop = 0, time.time() + 20
        for root, dirs, files in os.walk(rp):
            res["dirs"] += len(dirs)
            for f in files:
                try:
                    size += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
            res["files"] += len(files)
            if time.time() > stop:
                res["partial"] = True
                break
        res["size"] = size
        du = shutil.disk_usage(rp)
        res.update(free=du.free, total=du.total)
    return res


def unique_dest(folder, name, is_dir):
    """Wie Windows: „Name - Kopie“, „Name - Kopie (2)“ …"""
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    n = 1
    while True:
        cand = folder / f"{stem} - Kopie{'' if n == 1 else f' ({n})'}{ext}"
        if not os.path.lexists(cand):
            return cand
        n += 1


def copy_file(src, dst, progress):
    """Kopiert in großen Stücken (copy_file_range = schnell), meldet den Fortschritt."""
    fi = os.open(src, os.O_RDONLY)
    try:
        fo = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            fast = hasattr(os, "copy_file_range")
            while True:
                if fast:
                    try:
                        n = os.copy_file_range(fi, fo, 64 << 20)
                    except OSError:
                        fast = False        # z. B. zwischen verschiedenen Dateisystemen → normal kopieren
                        continue
                else:
                    buf = os.read(fi, 8 << 20)
                    n = len(buf)
                    os.write(fo, buf)
                if not n:
                    break
                progress(n)
        finally:
            os.close(fo)
    finally:
        os.close(fi)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass        # z. B. NTFS/exFAT ohne Rechte – egal


def tree_size(p):
    if p.is_symlink() or not p.is_dir():
        return p.lstat().st_size
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def paste_steps(paths, dest, mode, conflict):
    """Kopieren/Verschieben wie im Explorer. conflict: rename (beide behalten) | overwrite | skip."""
    if mode not in ("copy", "move") or conflict not in ("rename", "overwrite", "skip"):
        raise ValueError("Ungültige Aktion")
    folder = safe_path(dest)
    if not folder.is_dir():
        raise NotADirectoryError("Ziel ist kein Ordner")
    srcs = []
    for p in paths:
        src = safe_path(p)
        if mode == "move":
            deletable(src, "verschoben")
        if src.is_dir() and not src.is_symlink() and inside(folder, src):
            raise ValueError(f"„{src.name}“ kann nicht in sich selbst {'kopiert' if mode == 'copy' else 'verschoben'} werden")
        safe_path(str(folder / src.name), must_exist=False)
        srcs.append(src)
    move = mode == "move"

    def work(log):
        total = sum(tree_size(s) for s in srcs)
        done, last, t0 = [0], [0.0], time.time()

        def progress(n):
            done[0] += n
            if time.time() - last[0] > 3:
                last[0] = time.time()
                speed = done[0] / max(0.5, time.time() - t0)
                log(f"  … {100 * done[0] / max(1, total):.0f} % · {human_bytes(done[0])} von {human_bytes(total)} · "
                    f"{human_bytes(speed)}/s")

        def copy_any(src, dst):
            if src.is_dir() and not src.is_symlink():
                shutil.copytree(src, dst, symlinks=True, copy_function=lambda s, d: copy_file(s, d, progress))
            elif src.is_symlink():
                os.symlink(os.readlink(src), dst)
            else:
                copy_file(src, dst, progress)

        for src in srcs:
            dst = folder / src.name
            if src.parent == folder:
                if move:
                    log(f"Übersprungen (liegt schon hier): {src.name}")
                    continue
                dst = unique_dest(folder, src.name, src.is_dir())
            elif os.path.lexists(dst):
                if conflict == "skip":
                    log(f"Übersprungen (gibt es schon): {src.name}")
                    continue
                if conflict == "rename":
                    dst = unique_dest(folder, src.name, src.is_dir())
                else:
                    deletable(dst)
                    log(f"Ersetze {dst}")
                    shutil.rmtree(dst) if dst.is_dir() and not dst.is_symlink() else dst.unlink()
            log(f"{'Verschiebe' if move else 'Kopiere'} {src} → {dst}")
            if move:
                try:
                    os.rename(src, dst)         # gleiche Platte: sofort fertig
                    continue
                except OSError as e:
                    if e.errno != errno.EXDEV:
                        raise
                copy_any(src, dst)              # andere Platte: kopieren, erst danach das Original löschen
                shutil.rmtree(src) if src.is_dir() and not src.is_symlink() else src.unlink()
            else:
                copy_any(src, dst)
        if done[0]:
            log(f"{human_bytes(done[0])} übertragen in {time.time() - t0:.0f} s")

    verb = "Verschieben" if move else "Kopieren"
    title = f"{verb}: {srcs[0].name}" + (f" (+{len(srcs) - 1})" if len(srcs) > 1 else "") + f" → {folder.name}"
    return title, [work]


def human_bytes(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000:
            return f"{n:.1f} {u}".replace(".", ",")
        n /= 1000
    return f"{n:.1f} PB".replace(".", ",")


# ---------------------------------------------------------------- HTTP

AUTH = Auth()
CF = CfAccess(CFG["CF_ACCESS_TEAM"], CFG["CF_ACCESS_AUD"])
COLLECTOR = Collector()
JOBS = Jobs()
NOTIFY = None
SHRINK = None
DL = Downloads(CFG, jf_auth)
MEDIA = Media(CFG, DATA, DL, DL.jf)
DL.tmdb = MEDIA.tmdb        # Einsortieren ohne FileBot
CLAUDE = ClaudeRC(FILE_ROOTS, BLOCKED)


def jf_transcodes():
    """Wie viele Jellyfin-Streams transkodieren gerade das BILD (das belastet die Grafikkarte)?"""
    n = 0
    for s in DL.jf("/Sessions?ActiveWithinSeconds=120") or []:
        t = s.get("TranscodingInfo") or {}
        if s.get("NowPlayingItem") and t and not t.get("IsVideoDirect", True):
            n += 1
    return n


def jf_is_playing(path):
    """Schaut gerade jemand genau diese Datei in Jellyfin? (Verkleinern tauscht sie dann noch nicht aus.)"""
    c = DL.to_container(DL.jf_name, path)
    if not c:
        return False
    return any((s.get("NowPlayingItem") or {}).get("Path") == c for s in DL.jf("/Sessions?ActiveWithinSeconds=300") or [])


JF_PAIRED = set()
JF_DATE_FIXED = set()


def jf_fix_series_date(sid, new):
    """Wird eine Folge einzeln erkannt (z. B. per Hand hineingelegt), zieht Jellyfin „zuletzt Inhalt hinzugefügt“
    (DateLastMediaAdded) der Serie oft nicht nach – manche Apps sortieren aber danach. Dann einmal einen
    leichten Ordner-Abgleich der Serie anstoßen (ValidationOnly, keine neuen Metadaten/Bilder)."""
    newest = max(new, key=lambda e: e["DateCreated"])
    if newest["Id"] in JF_DATE_FIXED:
        return
    try:
        users = DL.jf("/Users")
        uid = next(u["Id"] for u in users if u.get("Policy", {}).get("IsAdministrator"))
        ser = DL.jf(f"/Users/{uid}/Items/{sid}?Fields=DateLastMediaAdded")
        last = ser.get("DateLastMediaAdded") or "0001-01-01T00:00:00Z"
        if (DL._jf_time(newest["DateCreated"]) - DL._jf_time(last)).total_seconds() > 60:
            req = urllib.request.Request(f"{DL.jf_url}/Items/{sid}/Refresh?Recursive=true&MetadataRefreshMode=ValidationOnly"
                                         "&ImageRefreshMode=ValidationOnly&ReplaceAllMetadata=false&ReplaceAllImages=false",
                                         data=b"", headers=jf_auth(CFG["JELLYFIN_API_KEY"]), method="POST")
            urllib.request.urlopen(req, timeout=20).close()
            print(f"jellyfin: {newest.get('SeriesName')} – Serien-Datum nachgezogen", flush=True)
        JF_DATE_FIXED.add(newest["Id"])
    except Exception as e:
        print("jellyfin-datum:", e)


def jf_pair_new_episodes():
    """Alle 2 Minuten: neu in Jellyfin aufgetauchte Folgen (egal ob über bob, per Hand oder anders hineingelegt).
    Kam bei einer Serie nur EINE neue Folge dazu, bekommt die Folge davor dasselbe „hinzugefügt“-Datum (−1 s) –
    so zeigt Jellyfin unter „Zuletzt hinzugefügt“ die ganze Serie statt der Einzelfolge."""
    try:
        eps = DL.jf("/Items?Recursive=true&IncludeItemTypes=Episode&SortBy=DateCreated&SortOrder=Descending&Limit=80"
                    "&Fields=DateCreated&EnableImages=false&EnableUserData=false")["Items"]
    except Exception:
        return
    now = datetime.now(timezone.utc)
    recent = {}
    for e in eps:
        try:
            age = (now - DL._jf_time(e["DateCreated"])).total_seconds()
        except (KeyError, TypeError, AttributeError):
            continue
        if age <= 1800 and e.get("SeriesId"):
            recent.setdefault(e["SeriesId"], []).append(e)
    for sid, new in recent.items():
        jf_fix_series_date(sid, new)
        if len(new) != 1 or new[0]["Id"] in JF_PAIRED:
            continue        # mehrere neue Folgen → Jellyfin zeigt die Serie ohnehin
        try:
            allx = DL.jf(f"/Items?ParentId={sid}&Recursive=true&IncludeItemTypes=Episode&Fields=DateCreated&EnableImages=false&EnableUserData=false")["Items"]
            t = DL._jf_time(new[0]["DateCreated"])
            if any(x["Id"] != new[0]["Id"] and abs((DL._jf_time(x["DateCreated"]) - t).total_seconds()) < 120 for x in allx):
                JF_PAIRED.add(new[0]["Id"])     # schon gepaart (z. B. beim Einsortieren über bob)
                continue
            p = DL.jf_pair_episode(new[0], allx)
            JF_PAIRED.add(new[0]["Id"])
            if p:
                print(f"jellyfin: {new[0].get('SeriesName')} – „{p.get('Name')}“ als neu markiert (Serie statt Einzelfolge)", flush=True)
        except Exception as e:
            print("jellyfin-paar:", e)


def jf_new_users_latest():
    """Neue Jellyfin-Nutzer: „Gesehene Inhalte bei ‚Zuletzt hinzugefügt‘ ausblenden“ AUS –
    sonst zeigt Jellyfin bei einer neuen Folge nur die Folge statt der ganzen Serie. Bekannte Nutzer bleiben unberührt
    (wer es selbst wieder einschaltet, behält seine Wahl)."""
    f = DATA / "jf-users-known.json"
    try:
        users = DL.jf("/Users")
    except Exception:
        return
    try:
        known = set(json.loads(f.read_text()))
    except (OSError, ValueError):
        f.write_text(json.dumps(sorted(u["Id"] for u in users)))
        return
    for u in users:
        if u["Id"] in known:
            continue
        cfg = u.get("Configuration") or {}
        if cfg.get("HidePlayedInLatest", True):
            try:
                DL.jf(f"/Users/{u['Id']}/Configuration", {**cfg, "HidePlayedInLatest": False})
                audit("bob", f"jellyfin: neuer nutzer {u.get('Name')} – gesehenes in „zuletzt hinzugefügt“ sichtbar")
            except Exception:
                continue
        known.add(u["Id"])
    f.write_text(json.dumps(sorted(known)))


def subs_after_sort(log):
    if not areas.on("find"):
        return
    """Nach dem Einsortieren: Jellyfin-Bestand neu laden und Abos sofort neu prüfen (Suchen kostet nichts) –
    sonst zeigt die Abo-Karte bis zur nächsten 3-Stunden-Prüfung noch „neue Folgen“, obwohl sie schon da sind."""
    if not getattr(MEDIA, "subs", None) or not MEDIA.subs.list():
        return
    MEDIA._lib = (0, MEDIA._lib[1], MEDIA._lib[2])
    MEDIA.subs.check_all()
    log("Abos neu geprüft")


def set_env(key, value):
    """Einen Wert in admin.env setzen (Datei bleibt nur für bob lesbar)."""
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    lines = [l for l in lines if not l.strip().startswith(f"{key}=")] + [f"{key}={value}"]
    tmp = ENV_FILE.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV_FILE)
    CFG[key] = value
HISTORY = None
SEARCH = None
INVENTORY = None
SERVICES = None
DISKLOG = DiskLog()


def write_inventory():
    """Inhaltslisten je Platte aus dem Suchindex (läuft nach jedem Index-Neuaufbau, fasst die Platten nicht an)."""
    if not areas.on("inventory"):
        return
    with COLLECTOR.lock:
        drives, smart = list(COLLECTOR.drives), list(COLLECTOR.smart)
    try:
        INVENTORY.write(SEARCH.entries, SEARCH.built, drives, smart)
    except Exception as e:
        print("inventar:", e, file=sys.stderr)
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
        ".webmanifest": "application/manifest+json", ".json": "application/json"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class Handler(BaseHTTPRequestHandler):
    server_version = "NodeMasterAdmin"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- Helfer
    @property
    def ip(self):
        # Hinter Cloudflare kommt die echte Adresse im Header; sonst die Socket-Adresse.
        # Nur wenn der Tunnel eingerichtet ist – sonst könnte jeder die Adresse fälschen und die Sperre nach Fehlversuchen umgehen.
        if CFG["BEHIND"] == "cloudflare" or CFG["CF_ACCESS_TEAM"]:
            return self.headers.get("CF-Connecting-IP") or self.client_address[0]
        return self.client_address[0]

    @property
    def via_cloudflare(self):
        return "CF-Ray" in self.headers

    def token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "nma_session":
                return v
        return None

    def send(self, code, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def gate(self):
        """Cloudflare-Access-Prüfung für Anfragen, die über den Tunnel kommen."""
        if CF.enabled and self.via_cloudflare:
            jwt = self.headers.get("Cf-Access-Jwt-Assertion", "")
            if not CF.verify(jwt):
                self.send(403, {"error": "Cloudflare Access fehlt"})
                return False
        return True

    def authed(self):
        if AUTH.valid(self.token()):
            return True
        self.send(401, {"error": "Nicht angemeldet"})
        return False

    def need_elev(self):
        """Sensible Aktionen nur im Admin-Modus (2FA-Code, gilt einige Minuten)."""
        if AUTH.elevated(self.token()):
            return False
        self.send(403, {"error": "Admin-Modus nötig", "need_elev": True})
        return True

    def query(self, key, default=""):
        return (parse_qs(urlparse(self.path).query).get(key) or [default])[0]

    def send_file(self, rp):
        size = rp.stat().st_size
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and size and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                return self.send(416, "", "text/plain", {"Content-Range": f"bytes */{size}"})
            code = 206
        ctype = mimetypes.guess_type(rp.name)[0] or "application/octet-stream"
        inline = self.query("inline") == "1" and ctype.startswith(INLINE_TYPES)
        if not inline:
            ctype = "application/octet-stream"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        disp = "inline" if inline else "attachment"
        self.send_header("Content-Disposition", f"{disp}; filename*=UTF-8''{quote(rp.name)}")
        # Hochgeladene Dateien dürfen nie als Teil des Dashboards Skripte ausführen.
        self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; media-src 'self'; "
                         "style-src 'unsafe-inline'; sandbox")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(rp, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    buf = f.read(min(1024 * 1024, left))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    left -= len(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def upload(self):
        """Ein Stück (Chunk) einer Datei empfangen – große Dateien kommen in mehreren Teilen."""
        n = int(self.headers.get("Content-Length") or 0)
        close = {"Connection": "close"}
        try:
            folder = safe_path(self.query("dir"))
            # Ordner-Upload: Unterordner (relativ zu dir) werden bei Bedarf angelegt
            sub = [safe_name(s) for s in self.query("sub", "").split("/") if s]
            if sub:
                if not folder.is_dir():
                    raise ValueError("Ungültiger Upload")
                folder = safe_path(str(folder.joinpath(*sub)), must_exist=False)
                if folder.exists() and not folder.is_dir():
                    raise ValueError(f"„{folder.name}“ gibt es dort schon als Datei")
                if not folder.exists():
                    folder.mkdir(parents=True, exist_ok=True)
                    audit(self.ip, f"ordner {folder}")
            if self.query("mkdir") == "1":
                return self.send(200, {"ok": True})
            name = safe_name(self.query("name"))
            offset, total = int(self.query("offset", "0")), int(self.query("total", "0"))
            target = safe_path(str(folder / name), must_exist=False)
            if not folder.is_dir() or n > CHUNK_MAX or offset < 0 or offset + n > total:
                raise ValueError("Ungültiger Upload")
        except (ValueError, OSError) as e:
            self.close_connection = True
            return self.send(400, {"error": str(e)}, headers=close)
        part = folder / f".{name}.nma-part"
        if offset == 0:
            if target.exists() and self.query("overwrite") != "1":
                self.close_connection = True
                return self.send(409, {"error": f"„{name}“ gibt es schon", "exists": True}, headers=close)
            if shutil.disk_usage(folder).free < total:
                self.close_connection = True
                return self.send(507, {"error": "Nicht genug Platz auf dem Laufwerk"}, headers=close)
            mode = "wb"
        else:
            have = part.stat().st_size if part.exists() else 0
            if have != offset:
                self.close_connection = True
                return self.send(409, {"error": "Upload-Stand passt nicht", "have": have}, headers=close)
            mode = "ab"
        try:
            with open(part, mode) as f:
                left = n
                while left > 0:
                    buf = self.rfile.read(min(1024 * 1024, left))
                    if not buf:
                        raise ConnectionError("Verbindung abgebrochen")
                    f.write(buf)
                    left -= len(buf)
        except (OSError, ConnectionError) as e:
            self.close_connection = True
            return self.send(500, {"error": str(e)}, headers=close)
        if offset + n >= total:
            os.replace(part, target)
            audit(self.ip, f"upload {target}")
            return self.send(200, {"done": True})
        return self.send(200, {"ok": True, "received": offset + n})

    def csrf_ok(self):
        if self.headers.get("X-NMA") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return False
        return True

    # -- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.gate():
            return
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            return self.api_get(path)
        if path == "/":
            path = "/index.html"
        f = (STATIC / path.lstrip("/")).resolve()
        if not str(f).startswith(str(STATIC.resolve()) + os.sep) or not f.is_file():
            return self.send(404, "Nicht gefunden", "text/plain; charset=utf-8")
        if f.name == "index.html":
            accent = CFG["ACCENT"] if re.fullmatch(r"[a-z]+", CFG["ACCENT"] or "") else ""
            cls = f"{areas.body_class()} {'acc-' + accent if accent else ''}".strip()
            return self.send(200, f.read_bytes().replace(b"<body>", f'<body class="{cls}">'.encode(), 1), MIME[".html"])
        self.send(200, f.read_bytes(), MIME.get(f.suffix, "application/octet-stream"))

    def save_tmdb(self, data):
        key = str(data.get("key") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{20,400}", key):
            return self.send(400, {"error": "Das sieht nicht wie ein TMDB-Schlüssel aus"})
        old, MEDIA.tmdb.key = MEDIA.tmdb.key, key
        try:
            MEDIA.tmdb.get("/configuration", ttl=0)
        except Exception as e:
            MEDIA.tmdb.key = old
            return self.send(400, {"error": str(e)})
        set_env("TMDB_API_KEY", key)
        audit(self.ip, "tmdb-schlüssel gespeichert")
        return self.send(200, {"ok": True})

    def media_get(self, act):
        q = self.query
        try:
            if act == "status":
                return self.send(200, MEDIA.status())
            if act == "img":
                f = MEDIA.tmdb.image(q("p"), q("w", "w342"))
                return self.send(200, f.read_bytes(), "image/jpeg", headers={"Cache-Control": "private, max-age=604800"})
            if act == "discover":
                return self.send(200, {"rows": MEDIA.discover()})
            if act == "search":
                return self.send(200, {"items": MEDIA.search(q("q").strip()[:100])})
            if act == "list":
                pg = q("page", "1")
                return self.send(200, MEDIA.list(q("key"), int(pg) if pg.isdigit() else 1))
            if act == "subs":
                return self.send(200, {"subs": MEDIA.subs.list(), "hours": MEDIA.subs.hours, "running": MEDIA.subs.running})
            if act == "tv":
                return self.send(200, {**MEDIA.tv(q("id")), "sub": MEDIA.subs.get("tv", q("id"))})
            if act == "season":
                return self.send(200, MEDIA.season(q("id"), q("s")))
            if act == "movie":
                return self.send(200, {**MEDIA.movie(q("id")), "sub": MEDIA.subs.get("movie", q("id"))})
            if act == "raw":        # freie Suche / neueste Releases direkt bei den Indexern (ohne TMDB)
                return self.send(200, MEDIA.raw(q("q")[:100], q("kind", "all"), q("all") == "1"))
            if act == "releases":
                s, e = q("s"), q("e")
                return self.send(200, MEDIA.releases(q("kind"), q("id"), int(s) if s.isdigit() else None,
                                                     int(e) if e.isdigit() else None, q("all") == "1"))
        except (ValueError, RuntimeError) as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            return self.send(502, {"error": f"Fehler: {e}"})
        return self.send(404, {"error": "Unbekannt"})

    def api_get(self, path):
        if path == "/api/me":
            if AUTH.valid(self.token()):
                return self.send(200, {"ok": True, "user": AUTH.data["user"], "elev": AUTH.elev_left(self.token())})
            return self.send(401, {"ok": False, "configured": AUTH.configured()})
        if not self.authed():
            return
        if areas.blocked(path):
            return self.send(404, {"error": f"Bereich „{areas.blocked(path)}“ ist ausgeschaltet"})
        if path == "/api/areas":
            return self.send(200, {"areas": area_list()})
        if path == "/api/stats":
            return self.send(200, COLLECTOR.snapshot())
        if path == "/api/docker":
            with COLLECTOR.lock:
                stats = dict(COLLECTOR.docker_stats)
            return self.send(200, docker_list(stats))
        m = re.fullmatch(r"/api/docker/([^/]+)/logs", path)
        if m:
            name = m.group(1)
            if not NAME_RE.match(name) or not docker_exists(name):
                return self.send(404, {"error": "Container unbekannt"})
            t = (parse_qs(urlparse(self.path).query).get("tail") or ["300"])[0]
            tail = str(min(2000, max(10, int(t)))) if t.isdigit() else "300"
            rc, out, err = run(["docker", "logs", "--tail", tail, "--timestamps", name], 20)
            text = (out + err)[-400_000:]
            return self.send(200, {"name": name, "logs": text})
        if path == "/api/jobs":
            return self.send(200, {"jobs": JOBS.list()})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
        if m:
            since = self.query("since", "0")
            job = JOBS.get(m.group(1), int(since) if since.isdigit() else 0)
            return self.send(200, job) if job else self.send(404, {"error": "Unbekannt"})
        if path in ("/api/files", "/api/files/download"):
            try:
                p = self.query("path") or (str(FILE_ROOTS[0]) if FILE_ROOTS else "")
                if path == "/api/files":
                    return self.send(200, list_dir(p))
                rp = safe_path(p)
                if not rp.is_file():
                    raise FileNotFoundError("Keine Datei")
                return self.send_file(rp)
            except (PermissionError, FileNotFoundError, NotADirectoryError, ValueError) as e:
                return self.send(403 if isinstance(e, PermissionError) else 404, {"error": str(e)})
            except OSError as e:
                return self.send(500, {"error": str(e)})
        if path == "/api/claude":           # Claude-Fernsteuerung: freigegebene Ordner
            return self.send(200, CLAUDE.list())
        if path == "/api/backup":
            cfg = backup_config()
            res = {"installed": Path(BACKUP).exists(), "config": cfg, "status": backup_status()}
            if not (cfg and cfg.get("configured")):
                res["suggest"] = backup_suggest()
            return self.send(200, res)
        if path == "/api/backup/suggest":
            return self.send(200, backup_suggest())
        if path == "/api/backup/snapshots":
            t = self.query("target", "0")
            if not t.isdigit():
                return self.send(400, {"error": "Ungültiges Ziel"})
            rc, out, err = run(["sudo", "-n", BACKUP, "snapshots", t], 600)
            if rc:
                return self.send(500, {"error": (err or out).strip()[-300:] or "Fehler"})
            return self.send(200, {"snapshots": json.loads(out or "[]")})
        if path == "/api/2fa":
            return self.send(200, {"recovery_left": len(AUTH.data.get("recovery", []))})
        if path == "/api/history":
            return self.send(200, HISTORY.query(self.query("range", "24h")))
        if path == "/api/notify":
            return self.send(200, {**NOTIFY.settings(), "recent": NOTIFY.recent})
        if path == "/api/disks":
            with COLLECTOR.lock:
                smart = [{**d, "level": smart_level(d), **DISKLOG.summary(d.get("kname", ""))} for d in COLLECTOR.smart]
            for d in smart:
                if d["level"] == "ok" and (d["link_24h"] >= 10 or d["io_24h"]):
                    d["level"] = "warn"
            with COLLECTOR.lock:
                res = {"smart": smart, "smart_checked": COLLECTOR.smart_checked, "unmounted": COLLECTOR.unmounted,
                       "wol": COLLECTOR.wol, "helper": Path(HELPER).exists()}
            return self.send(200, res)
        if path == "/api/inventory":
            return self.send(200, {"lists": INVENTORY.list(), "built": SEARCH.built})
        if path == "/api/inventory/file":
            f = INVENTORY.path(self.query("name"))
            if not f:
                return self.send(404, {"error": "Keine Inhaltsliste für diese Platte"})
            return self.send(200, f.read_bytes(), "text/plain; charset=utf-8",
                             {"Content-Disposition": f'attachment; filename="Inhalt-{f.stem}.txt"'})
        if path == "/api/updates":
            with COLLECTOR.lock:
                return self.send(200, {"images": COLLECTOR.updates, "checked": COLLECTOR.updates_checked,
                                       "running": COLLECTOR.updating})
        if path == "/api/docker/df":
            rc, out, err = run(["docker", "system", "df", "--format", "{{json .}}"], 60)
            rows = [json.loads(l) for l in out.splitlines() if l.strip()] if rc == 0 else []
            return self.send(200, {"rows": rows})
        if path == "/api/dl/status":
            return self.send(200, {"jd": DL.jd_status(), "sab": DL.sab_status(), "web": DL.web()})
        if path == "/api/shrink":
            return self.send(200, SHRINK.status())
        if path == "/api/dl/filebot/stage":       # Zwischenstand einer laufenden Vorschau (Ladebildschirm)
            return self.send(200, DL.stages.get(self.query("t"), {}))
        if path == "/api/dl/idinfo":        # Jahr + Cover-Vorhandensein zu einer TMDB-ID (Auswahl-Kacheln)
            try:
                i = DL.id_info(self.query("kind"), self.query("id"))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, {"year": i.get("year", ""), "poster": bool(i.get("poster"))})
        if path.startswith("/api/media/"):      # Entdecken & Laden (TMDB + Usenet-Indexer)
            return self.media_get(path[len("/api/media/"):])
        if path == "/api/dl/poster":
            try:
                if self.query("id"):
                    i = DL.id_info(self.query("kind"), self.query("id"))
                    f = DL.poster_dir / i["poster"] if i.get("poster") else None
                else:
                    f = DL.poster(self.query("path"), self.query("kind"))
            except (ValueError, OSError, subprocess.SubprocessError) as e:
                return self.send(404, {"error": str(e)})
            if not f:
                return self.send(404, {"error": "Kein Cover gefunden"})
            return self.send(200, f.read_bytes(), "image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
        if path == "/api/dl/passwords":
            try:
                return self.send(200, {"passwords": DL.passwords()})
            except Exception:
                return self.send(502, {"error": "JDownloader antwortet nicht"})
        if path == "/api/dl/accounts":
            return self.send(200, {"jd": DL.jd_accounts(), "sab": DL.sab_servers()})
        if path == "/api/dl/hosters":
            try:
                return self.send(200, {"hosters": DL.jd_hosters()})
            except Exception:
                return self.send(502, {"error": "JDownloader antwortet nicht"})
        if path == "/api/dl/finished":
            return self.send(200, {"items": DL.finished(), "dirs": DL.done_dirs(), "libraries": DL.libraries(),
                                   "license": DL.license(), "engine": DL.engine(), "tmdb": MEDIA.tmdb.ok, "sort": bool(DL.jf_key)})
        if path == "/api/files/drives":
            return self.send(200, {"drives": fs_drives()})
        if path == "/api/files/props":
            try:
                return self.send(200, fs_props(self.query("path")))
            except (PermissionError, FileNotFoundError) as e:
                return self.send(403 if isinstance(e, PermissionError) else 404, {"error": str(e)})
        if path == "/api/files/search":
            return self.send(200, {"results": SEARCH.search(self.query("q")), **SEARCH.status()})
        if path == "/api/files/zip":
            try:
                paths = [safe_path(p) for p in parse_qs(urlparse(self.path).query).get("path", [])]
                if not paths:
                    raise FileNotFoundError("Nichts ausgewählt")
            except (PermissionError, FileNotFoundError) as e:
                return self.send(403, {"error": str(e)})
            name = (paths[0].name if len(paths) == 1 else "Download") + ".zip"
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            audit(self.ip, f"zip {', '.join(str(p) for p in paths)[:200]}")
            w = ChunkedWriter(self.wfile)
            try:
                stream_zip(w, paths, zip_allowed)
                w.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if path == "/api/audit":
            lines = AUDIT_FILE.read_text().splitlines()[-100:] if AUDIT_FILE.exists() else []
            return self.send(200, {"lines": lines[::-1]})
        self.send(404, {"error": "Unbekannt"})

    # -- POST
    def do_POST(self):
        if not self.gate():
            return
        path = urlparse(self.path).path
        if not self.csrf_ok():
            self.close_connection = True
            return self.send(403, {"error": "Ungültige Anfrage"}, headers={"Connection": "close"})
        if areas.blocked(path):
            self.close_connection = True
            return self.send(404, {"error": f"Bereich „{areas.blocked(path)}“ ist ausgeschaltet"}, headers={"Connection": "close"})
        if path == "/api/dl/jd/file":      # Datei mit Links (.dlc/.ccf/.rsdf oder Text)
            if not AUTH.valid(self.token()):
                return self.send(401, {"error": "Nicht angemeldet"})
            n = int(self.headers.get("Content-Length") or 0)
            if n > 10 * 1024 * 1024:
                self.close_connection = True
                return self.send(413, {"error": "Datei zu groß (max. 10 MB)"}, headers={"Connection": "close"})
            try:
                r = DL.jd_add_file(self.query("name"), self.rfile.read(n))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except Exception as e:
                return self.send(502, {"error": f"JDownloader antwortet nicht ({e})"})
            if r.get("container"):      # Container landen im Linksammler → im Hintergrund übernehmen und starten
                def confirm():
                    try:
                        DL.jd_confirm_grabber()
                    except Exception:
                        pass
                threading.Thread(target=confirm, daemon=True).start()
            audit(self.ip, f"jdownloader datei {self.query('name')[:80]}")
            return self.send(200, r)
        if path == "/api/dl/sab/nzb":
            if not AUTH.valid(self.token()):
                return self.send(401, {"error": "Nicht angemeldet"})
            n = int(self.headers.get("Content-Length") or 0)
            if n > 50 * 1024 * 1024:
                self.close_connection = True
                return self.send(413, {"error": "NZB-Datei zu groß"}, headers={"Connection": "close"})
            try:
                DL.sab_add_file(self.query("name"), self.rfile.read(n))
            except Exception as e:
                return self.send(400, {"error": f"SABnzbd: {e}"})
            audit(self.ip, f"sabnzbd nzb {self.query('name')[:80]}")
            return self.send(200, {"ok": True})
        if path == "/api/files/upload":
            if not AUTH.valid(self.token()):
                self.close_connection = True
                return self.send(401, {"error": "Nicht angemeldet"}, headers={"Connection": "close"})
            return self.upload()
        data = self.body()

        if path == "/api/login":
            if AUTH.locked(self.ip):
                audit(self.ip, "login", "gesperrt")
                if self.ip not in AUTH.lock_alerted:
                    AUTH.lock_alerted.add(self.ip)
                    NOTIFY.send("login", "🚨 Login gesperrt", f"Zu viele Fehlversuche von {self.ip}.", priority=5, tags="rotating_light")
                return self.send(429, {"error": "Zu viele Fehlversuche – bitte 15 Minuten warten."})
            token, recovery = AUTH.login(data.get("user"), data.get("password"), data.get("code"))
            if not token:
                AUTH.fail(self.ip)
                audit(self.ip, f"login {str(data.get('user'))[:30]}", f"FEHLER: {getattr(AUTH, 'fail_why', '?')}")
                time.sleep(1)
                return self.send(401, {"error": "Benutzer, Passwort oder Code falsch. Tipp: Jeder 2FA-Code gilt nur einmal – "
                                                "wurde er gerade schon benutzt, auf den nächsten warten."})
            ua = self.headers.get("User-Agent", "")[:80]
            if recovery:
                left = len(AUTH.data.get("recovery", []))
                audit(self.ip, "login mit WIEDERHERSTELLUNGSCODE", f"noch {left}")
                NOTIFY.send("login", "🚨 Anmeldung mit Wiederherstellungscode",
                            f"IP {self.ip}\n{ua}\nNoch {left} Codes übrig. Warst du das nicht: sofort Codes erneuern!",
                            priority=5, tags="rotating_light", force=True)
            else:
                audit(self.ip, "login", "ok")
                NOTIFY.send("login", "🔑 Neue Anmeldung", f"IP {self.ip}\n{ua}", tags="key")
            secure = "; Secure" if self.via_cloudflare or self.headers.get("X-Forwarded-Proto") == "https" else ""
            hours = int(float(CFG["SESSION_HOURS"]) * 3600)
            cookie = f"nma_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={hours}{secure}"
            return self.send(200, {"ok": True, "recovery": recovery,
                                   "recovery_left": len(AUTH.data.get("recovery", []))}, headers={"Set-Cookie": cookie})

        if path == "/api/logout":
            AUTH.logout(self.token())
            return self.send(200, {"ok": True},
                             headers={"Set-Cookie": "nma_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})

        if not self.authed():
            return

        if path == "/api/areas":
            new = data.get("areas")
            if not isinstance(new, dict) or any(k not in areas.AREAS or not isinstance(v, bool) for k, v in new.items()):
                return self.send(400, {"error": "Ungültige Angabe"})
            if self.need_elev():
                return
            miss = {a["key"]: a["missing"] for a in area_list()}
            bad = [k for k, v in new.items() if v and not areas.on(k) and miss[k]]
            if bad:
                return self.send(400, {"error": f"{areas.AREAS[bad[0]][0]}: {miss[bad[0]]}"})
            if new.get("shrink") is False and SHRINK and SHRINK.cur:
                return self.send(409, {"error": "Gerade wird ein Video verkleinert – erst fertig werden lassen oder abbrechen."})
            areas.save(new)
            start_areas()
            audit(self.ip, "bereiche: " + ", ".join(f"{k} {'an' if v else 'aus'}" for k, v in new.items()))
            return self.send(200, {"areas": area_list()})
        if path == "/api/elevate":
            if AUTH.locked(self.ip):
                return self.send(429, {"error": "Zu viele Fehlversuche – bitte 15 Minuten warten."})
            if not AUTH.elevate(self.token(), data.get("code")):
                AUTH.fail(self.ip)
                audit(self.ip, "admin-modus", "2FA-Code falsch")
                return self.send(403, {"error": "2FA-Code falsch oder schon benutzt – nächsten Code abwarten."})
            audit(self.ip, "admin-modus", "ok")
            return self.send(200, {"ok": True, "elev": AUTH.elev_left(self.token())})

        if path == "/api/backup/run":
            if not Path(BACKUP).exists():
                return self.send(400, {"error": "Backup-Programm fehlt – install.sh erneut ausführen"})
            return self.send(200, {"job": JOBS.start("Backup", [["sudo", "-n", BACKUP, "run"]], self.ip)})
        if path in ("/api/backup/config", "/api/backup/restore", "/api/backup/password"):
            if self.need_elev():
                return
            if path.endswith("config"):
                p = subprocess.run(["sudo", "-n", BACKUP, "config"], input=json.dumps(data), capture_output=True,
                                   text=True, timeout=120)
                if p.returncode:
                    return self.send(400, {"error": (p.stderr or p.stdout).strip()[-300:] or "Fehler"})
                audit(self.ip, "backup-einstellungen geändert")
                return self.send(200, {"config": json.loads(p.stdout)})
            if path.endswith("password"):
                rc, out, err = run(["sudo", "-n", BACKUP, "password"], 15)
                audit(self.ip, "backup-passwort angezeigt")
                return self.send(200, {"password": out.strip()}) if rc == 0 else self.send(500, {"error": err.strip()})
            args = [str(data.get("target", "0")), str(data.get("id", "")), str(data.get("dest", ""))]
            if data.get("include"):
                args.append(str(data["include"]))
            if not args[0].isdigit() or not re.fullmatch(r"[0-9a-f]{8,64}", args[1]):
                return self.send(400, {"error": "Ungültige Angaben"})
            return self.send(200, {"job": JOBS.start(f"Wiederherstellen: {args[1]}",
                                                     [["sudo", "-n", BACKUP, "restore", *args]], self.ip)})

        if path in ("/api/2fa/recovery", "/api/2fa/new", "/api/2fa/confirm"):
            if self.need_elev():
                return
            if path.endswith("recovery"):
                codes, hashes = new_recovery_codes()
                with AUTH.lock:
                    AUTH.data["recovery"] = hashes
                    AUTH.save()
                audit(self.ip, "neue wiederherstellungscodes")
                return self.send(200, {"codes": codes})
            if path.endswith("new"):
                secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
                AUTH.pending_totp[self.token()] = secret
                uri = f"otpauth://totp/NodeMaster:{AUTH.data['user']}@{socket.gethostname().split('-')[0]}?secret={secret}&issuer=NodeMaster"
                svg = ""
                if shutil.which("qrencode"):
                    p = subprocess.run(["qrencode", "-t", "SVG", "-m", "2", "-o", "-", uri], capture_output=True, text=True)
                    svg = p.stdout if p.returncode == 0 else ""
                return self.send(200, {"secret": secret, "uri": uri, "svg": svg})
            secret = AUTH.pending_totp.get(self.token())
            code = re.sub(r"\D", "", str(data.get("code", "")))
            now = int(time.time() // 30)
            if not secret or not any(hmac.compare_digest(hotp(secret, c), code) for c in (now - 1, now, now + 1)):
                return self.send(400, {"error": "Code passt nicht – Uhrzeit am Handy prüfen und nochmal versuchen."})
            with AUTH.lock:
                AUTH.data["totp"] = secret
                AUTH.last_counter = now + 1
                AUTH.save()
            AUTH.pending_totp.pop(self.token(), None)
            audit(self.ip, "authenticator neu eingerichtet")
            NOTIFY.send("login", "🔐 Authenticator wurde neu eingerichtet", f"Von IP {self.ip}. Alte Codes gelten nicht mehr.",
                        priority=4, tags="closed_lock_with_key", force=True)
            return self.send(200, {"ok": True})

        if path == "/api/notify":
            if self.need_elev():
                return
            NOTIFY.save(data)
            audit(self.ip, "benachrichtigungen geändert")
            return self.send(200, NOTIFY.settings())
        if path == "/api/notify/test":
            if not NOTIFY.configured:
                return self.send(400, {"error": "Noch kein ntfy-Thema oder Telegram eingetragen"})
            NOTIFY.send("test", "🔔 Test von bob", "Wenn du das liest, funktionieren die Benachrichtigungen.",
                        force=True, tags="bell")
            return self.send(200, {"ok": True})

        if path.startswith("/api/jellyfin/"):
            key, url = CFG["JELLYFIN_API_KEY"], CFG["JELLYFIN_URL"].rstrip("/")
            if not key:
                return self.send(400, {"error": "Kein Jellyfin-API-Key eingetragen (admin.env)"})
            sid = re.sub(r"[^A-Za-z0-9]", "", str(data.get("id", "")))
            act = path.rsplit("/", 1)[1]
            target, body = {
                "scan": ("/Library/Refresh", None),
                "stop": (f"/Sessions/{sid}/Playing/Stop", None),
                "message": (f"/Sessions/{sid}/Message", {"Header": "Nachricht vom Server",
                                                          "Text": str(data.get("text", ""))[:300], "TimeoutMs": 15000}),
            }.get(act, (None, None))
            if not target or (act != "scan" and not sid):
                return self.send(404, {"error": "Unbekannt"})
            try:
                req = urllib.request.Request(url + target, method="POST", data=json.dumps(body or {}).encode(),
                                             headers={**jf_auth(key), "Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10).close()
            except Exception as e:
                return self.send(502, {"error": f"Jellyfin: {e}"})
            audit(self.ip, f"jellyfin {act} {sid}")
            return self.send(200, {"ok": True})

        if path.startswith("/api/media/"):
            act = path[len("/api/media/"):]
            try:
                if act in ("indexer/save", "indexer/remove", "tmdb") and self.need_elev():
                    return
                if act == "grab":
                    try:
                        MEDIA.grab(data.get("link"), data.get("title"), force=bool(data.get("force")))
                    except DupError as e:        # schon da / lädt schon → Oberfläche fragt „trotzdem laden?“
                        return self.send(409, {"error": str(e), "dup": e.info})
                    audit(self.ip, f"usenet laden {str(data.get('title'))[:100]}{' (trotz vorhanden)' if data.get('force') else ''}")
                    return self.send(200, {"ok": True})
                if act == "grab_missing":
                    r = MEDIA.grab_missing(str(int(data.get("tmdb"))), int(data.get("season")), str(data.get("quality") or "1080p"))
                    audit(self.ip, f"usenet staffel laden tmdb {data.get('tmdb')} S{data.get('season')}: {len(r['grabbed'])} Folgen")
                    return self.send(200, r)
                if act == "sub/save":
                    sid = MEDIA.subs.save(data)
                    audit(self.ip, f"abo {data.get('kind')} {data.get('tmdb')} {data.get('mode')}")
                    return self.send(200, {"ok": True, "id": sid})
                if act == "sub/remove":
                    MEDIA.subs.remove(str(data.get("id")))
                    return self.send(200, {"ok": True})
                if act == "sub/check":
                    if data.get("id"):
                        threading.Thread(target=MEDIA.subs.check_one, args=(str(data["id"]),), daemon=True).start()
                    else:
                        threading.Thread(target=MEDIA.subs.check_all, daemon=True).start()
                    return self.send(200, {"ok": True})
                if act == "indexer/save":
                    iid = MEDIA.ix.save(data)
                    audit(self.ip, f"indexer gespeichert {data.get('name') or ''}"[:120])
                    return self.send(200, {"ok": True, "id": iid, **MEDIA.ix.test(iid)})
                if act == "indexer/remove":
                    MEDIA.ix.remove(str(data.get("id")))
                    audit(self.ip, "indexer gelöscht")
                    return self.send(200, {"ok": True})
                if act == "indexer/test":
                    return self.send(200, MEDIA.ix.test(str(data.get("id"))))
                if act == "indexer/move":
                    MEDIA.ix.move(str(data.get("id")), -1 if data.get("up") else 1)
                    return self.send(200, {"ok": True})
                if act == "tmdb":
                    return self.save_tmdb(data)
            except (ValueError, RuntimeError) as e:
                return self.send(400, {"error": str(e)})
            except Exception as e:
                return self.send(502, {"error": f"Fehler: {e}"})
            return self.send(404, {"error": "Unbekannt"})

        if path.startswith("/api/dl/acc/"):     # Premium-Konten (JDownloader) und Usenet-Server (SABnzbd)
            prog, act = path.split("/")[4:6]
            if act in ("add", "save", "remove", "delete") and self.need_elev():
                return
            try:
                r = (DL.jd_account if prog == "jd" else DL.sab_server)(act, data)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except Exception as e:
                return self.send(502, {"error": f"{'JDownloader' if prog == 'jd' else 'SABnzbd'} antwortet nicht ({e})"})
            if act != "test":
                audit(self.ip, f"{prog} konto {act} {data.get('hoster') or data.get('host') or data.get('name') or ''}"[:120])
            return self.send(200, r if isinstance(r, dict) and "ok" in r else {"ok": True})

        if path in ("/api/dl/pw/add", "/api/dl/pw/remove"):      # Entpack-Passwörter (JDownloader + SABnzbd)
            try:
                return self.send(200, {"passwords": DL.pw_action(path.rsplit("/", 1)[1], data)})
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except Exception as e:
                return self.send(502, {"error": f"JDownloader antwortet nicht ({e})"})

        if path.startswith("/api/dl/jd/") or path.startswith("/api/dl/sab/"):
            prog, act = path.split("/")[3:5]
            try:
                (DL.jd_action if prog == "jd" else DL.sab_action)(act, data)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except Exception as e:
                name = "JDownloader" if prog == "jd" else "SABnzbd"
                return self.send(502, {"error": f"{name} antwortet nicht ({e})"})
            audit(self.ip, f"{prog} {act}")
            return self.send(200, {"ok": True})

        if path == "/api/dl/filebot/tmdb":        # TMDB-Schlüssel auch ohne den Bereich „Entdecken“ eintragen
            return self.save_tmdb(data)
        if path == "/api/dl/filebot/license":
            try:
                cmd = DL.save_license(data.get("text"))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, {"job": JOBS.start("FileBot-Lizenz einspielen", [cmd], self.ip)})

        if path == "/api/dl/filebot/preview":
            try:
                r = DL.preview(data.get("src"), data.get("dest"), data.get("kind"), data.get("query"), bool(data.get("auto")),
                               data.get("pick"), DL.stage_reporter(data.get("token")), data.get("into"))
                if r["licensed"] and (r["unsure"] or not r["moves"]) and not r.get("similar"):
                    name = data.get("src")[0] if isinstance(data.get("src"), list) and data.get("src") else data.get("src")
                    first = r["unsure"][0] if r["unsure"] else {"file": os.path.basename(str(name)), "reason": "nichts gefunden"}
                    NOTIFY.send("jobs", "⚠ Einsortieren: nicht sicher erkannt – bitte nachsehen",
                                f"{first['file']}: {first['reason']}" + (f" (+{len(r['unsure']) - 1} weitere)" if len(r["unsure"]) > 1 else ""),
                                priority=3, tags="warning")
                return self.send(200, r)
            except (ValueError, subprocess.SubprocessError) as e:
                return self.send(400, {"error": str(e)})

        if path.startswith("/api/shrink/"):
            act = path.rsplit("/", 1)[1]
            if act == "add":
                try:
                    paths = [str(safe_path(x)) for x in (data.get("paths") or [])][:500]
                except PermissionError as e:
                    return self.send(403, {"error": str(e)})
                n = SHRINK.add(paths, "Dateimanager")
                audit(self.ip, f"verkleinern: {n} Datei(en) angestellt")
                return self.send(200, {"added": n})
            if act in ("remove", "retry", "cancel", "clear", "settings"):
                ok = SHRINK.action(act, str(data.get("id", "")), **({k: data[k] for k in ("quality", "kind", "paused") if k in data}))
                return self.send(200 if ok else 400, {"ok": ok} if ok else {"error": "Geht gerade nicht"})
            return self.send(404, {"error": "Unbekannt"})

        if not areas.on("shrink"):
            data.pop("shrink", None)
        if path == "/api/dl/filebot/run":
            try:
                p = DL.take_preview(data.get("id"))
                srcs, dest = DL.check_rename(p["src"], p["dest"], p["kind"])
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            src = srcs[0]
            title = os.path.basename(src) if len(srcs) == 1 else f"{data.get('name') or os.path.basename(src)} · {len(srcs)} Folgen"
            # Die Namen stehen schon seit der Vorschau fest – verschoben wird selbst, damit es echten Fortschritt gibt
            replace = bool(data.get("replace"))
            steps = []
            if data.get("shrink"):
                # Jellyfin soll nur die fertige, kleine Fassung sehen → erst im Download-Ordner
                # verkleinern, dann einsortieren. Ändert sich die Endung (.mp4 → .mkv), werden Ziel + Jellyfin-Liste angepasst.
                def shrink_first(log, p=p, replace=replace):
                    for m in p["moves"]:
                        if not VIDEO.search(m["from"]) or not os.path.isfile(m["from"]) or not real_video(m["from"], os.path.getsize(m["from"])):
                            continue
                        if m.get("exists") and not (replace and m.get("replace")):
                            continue            # wird ohnehin nicht einsortiert
                        log.progress(phase="shrink", sname=os.path.basename(m["to"]), spct=0, seta=0, sspeed="")
                        new = SHRINK.convert_now(m["from"], log, kind=p["kind"],
                                                 prog=lambda pct, eta, sp, n=os.path.basename(m["to"]):
                                                 log.progress(phase="shrink", sname=n, spct=pct, seta=eta, sspeed=sp))
                        if new != m["from"]:
                            old_to = m["to"]
                            m["from"], m["to"] = new, os.path.splitext(m["to"])[0] + os.path.splitext(new)[1]
                            p["files"] = [m["to"] if f == old_to else f for f in p["files"]]
                    log.progress(phase="move")
                steps.append(shrink_first)
            steps.append(lambda log, p=p: DL.apply_moves(p["moves"], log, replace))
            # Jellyfin bekommt auch ersetzte Dateien (gleicher Pfad, neuer Inhalt) gemeldet
            p["files"] = [m["to"] for m in p["moves"] if not m.get("exists") or (replace and m.get("replace"))]
            phases = ["shrink", "move"] if data.get("shrink") else ["move"]
            dirs = [x for x in srcs if os.path.isdir(x)]
            if data.get("cleanup") and dirs:
                phases.append("cleanup")

                def cleanup(log, dirs=dirs, moves=p["moves"]):
                    log.progress(phase="cleanup")
                    # Videos, die es in der Bibliothek schon gleich groß gibt, sind doppelt und halten den Ordner nicht auf
                    def dupe(f):
                        # gleich groß, oder die vorhandene ist größer (Download wird nicht gebraucht)
                        return any((m.get("same") or m.get("smaller")) and m["from"] == f and os.path.isfile(m.get("old_path") or m["to"])
                                   and os.path.getsize(m.get("old_path") or m["to"]) >= os.path.getsize(f) for m in moves)
                    for d in dirs:
                        left = [f for r, _, fs in os.walk(d) for f in fs
                                if real_video(os.path.join(os.path.relpath(r, d), f), os.path.getsize(os.path.join(r, f)))
                                and not dupe(os.path.join(r, f))]
                        if left:
                            log(f"Download-Ordner bleibt (noch {len(left)} Video(s) drin): {d}")
                            continue
                        shutil.rmtree(d)
                        log(f"Rest-Ordner gelöscht: {d}")
                steps.append(("optional", cleanup))
            if CFG["JELLYFIN_API_KEY"] and (p["files"] or any(m.get("replace_old") or m.get("old_path") for m in p["moves"])):
                # Jellyfin braucht oft 1–3 Minuten zum Einlesen → eigene Aufgabe im Hintergrund, das Fenster ist schon fertig
                def jellyfin(log, p=p, ip=self.ip, name=title):
                    gone = [x for m in p["moves"] for x in m.get("removed", [])]
                    JOBS.start(f"Jellyfin: {name}", [("optional", lambda l: DL.jf_after_move(p["files"], p["series_dir"], l, deleted=gone)),
                                                     ("optional", subs_after_sort)], ip)
                    log("Jellyfin wird im Hintergrund informiert (siehe „Aufgaben“)")
                steps.append(("optional", jellyfin))
            info = {"phases": phases, "phase": phases[0], "kind": p["kind"], "src": src, "dest": p["dest"],
                    "target": p["series_dir"] or p["dest"], "files": [], "done": 0, "total": 0,
                    "jellyfin": bool(CFG["JELLYFIN_API_KEY"] and p["files"]), "tmdb": p.get("tmdb", "")}
            return self.send(200, {"job": JOBS.start(f"Einsortieren: {title}", steps, self.ip, info)})

        if path == "/api/docker/prune":
            if self.need_elev():
                return
            steps = []
            if data.get("images"):
                steps.append(["docker", "image", "prune", "-a", "-f"])
            if data.get("cache"):
                steps.append(["docker", "builder", "prune", "-f"])
            if data.get("networks"):
                steps.append(["docker", "network", "prune", "-f"])
            if not steps:
                return self.send(400, {"error": "Nichts ausgewählt"})
            return self.send(200, {"job": JOBS.start("Docker aufräumen", steps + [["docker", "system", "df"]], self.ip)})

        if path.startswith("/api/claude/"):
            act = path.rsplit("/", 1)[1]
            name = str(data.get("name", ""))
            if act in ("add", "remove") and self.need_elev():
                return
            try:
                if act == "add":
                    r = CLAUDE.add(name, data.get("dir"), data.get("autostart", True) is not False)
                    audit(self.ip, f"claude-fernsteuerung freigeben {r['name']} ({r['dir']})")
                    return self.send(200, r)
                if act == "remove":
                    CLAUDE.remove(name)
                    audit(self.ip, f"claude-fernsteuerung entfernen {name}")
                    return self.send(200, {"ok": True})
                if act in ("restart", "stop", "start", "enable", "disable"):
                    CLAUDE.control(name, act)
                    audit(self.ip, f"claude-fernsteuerung {act} {name}")
                    return self.send(200, {"ok": True})
            except (ValueError, RuntimeError, OSError) as e:
                return self.send(400, {"error": str(e)})
            return self.send(404, {"error": "Unbekannt"})

        if path == "/api/updates/check":
            threading.Thread(target=COLLECTOR.refresh_updates, daemon=True).start()
            return self.send(200, {"ok": True})

        if path == "/api/files/reindex":
            threading.Thread(target=SEARCH.rebuild, daemon=True).start()
            return self.send(200, {"ok": True})

        if path == "/api/disks/ignore":
            uuid = str(data.get("uuid", ""))
            if not re.fullmatch(r"[A-Za-z0-9-]{4,64}", uuid):
                return self.send(400, {"error": "Ungültiges Laufwerk"})
            set_ignored(uuid, bool(data.get("ignore", True)))
            audit(self.ip, f"laufwerk {'ignorieren' if data.get('ignore', True) else 'wieder anzeigen'} {uuid}")
            with COLLECTOR.lock:
                for d in COLLECTOR.unmounted:
                    if d["uuid"] == uuid:
                        d["ignored"] = bool(data.get("ignore", True))
            return self.send(200, {"ok": True})

        if path == "/api/disks/format":
            # Leere Platte formatieren: Admin-Modus (2FA) + Name zur Bestätigung erneut eingetippt.
            # Der Root-Helfer prüft selbst noch einmal, dass die Platte wirklich leer ist und die Seriennummer stimmt.
            if self.need_elev():
                return
            kname, fs, name = str(data.get("kname", "")), str(data.get("fs", "")), str(data.get("name", ""))
            serial = str(data.get("serial", ""))
            if not re.fullmatch(r"sd[a-z]{1,2}|nvme\d{1,2}n\d{1,2}", kname):
                return self.send(400, {"error": "Ungültiges Gerät"})
            if fs not in ("ext4", "ntfs"):
                return self.send(400, {"error": "Format muss ext4 oder NTFS sein"})
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,15}", name):
                return self.send(400, {"error": "Name: 1–16 Zeichen, nur Buchstaben, Ziffern, _ und -"})
            if str(data.get("confirm", "")) != name:
                return self.send(400, {"error": "Bestätigung stimmt nicht mit dem Namen überein"})
            if not re.fullmatch(r"[\x21-\x7e]{1,64}", serial):
                return self.send(400, {"error": "Seriennummer fehlt"})
            if serial.strip() in known_disk_serials():
                return self.send(400, {"error": "Diese Platte hatte Daten (bob hat eine Inhaltsliste) – wird NICHT formatiert"})
            with COLLECTOR.lock:
                known = any(d.get("blank") and d["kname"] == kname and d.get("serial") == serial for d in COLLECTOR.unmounted)
            if not known:
                return self.send(400, {"error": "Diese Platte ist nicht (mehr) als leer bekannt – Seite neu laden"})
            audit(self.ip, f"platte formatieren {kname} ({serial}) als {fs} {name}")
            return self.send(200, {"job": JOBS.start(f"Platte formatieren: {name}",
                                                     [["sudo", "-n", HELPER, "format", kname, fs, name, serial],
                                                      COLLECTOR.refresh_unmounted], self.ip)})

        if path in ("/api/disks/mount", "/api/disks/eject", "/api/disks/smart"):
            if not Path(HELPER).exists():
                return self.send(400, {"error": "Hilfsprogramm fehlt – install.sh erneut ausführen"})
            if path.endswith("smart"):
                threading.Thread(target=COLLECTOR.refresh_smart, daemon=True).start()
                return self.send(200, {"ok": True})
            if path.endswith("mount"):
                kname, mode, name = str(data.get("kname", "")), data.get("mode", "permanent"), str(data.get("name") or "")
                if not re.fullmatch(r"sd[a-z]{1,2}\d{0,3}|nvme\d{1,2}n\d{1,2}(p\d{1,3})?", kname):
                    return self.send(400, {"error": "Ungültiges Gerät"})
                if mode not in ("permanent", "once") or (name and not NAME_RE.match(name)):
                    return self.send(400, {"error": "Ungültiger Name"})
                cmd = ["sudo", "-n", HELPER, "mount", kname, mode] + ([name] if name else [])
                return self.send(200, {"job": JOBS.start(f"Laufwerk einbinden: {name or kname}",
                                                         [cmd, COLLECTOR.refresh_unmounted], self.ip)})
            name = str(data.get("name", ""))
            if not NAME_RE.match(name):
                return self.send(400, {"error": "Ungültiger Name"})
            return self.send(200, {"job": JOBS.start(f"Sicher entfernen: {name}",
                                                     [["sudo", "-n", HELPER, "eject", name], COLLECTOR.refresh_unmounted], self.ip)})

        if path in ("/api/docker/create", "/api/docker/compose"):
            if self.need_elev():
                return
            try:
                title, steps = (docker_run_steps if path.endswith("create") else docker_compose_steps)(data)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, {"job": JOBS.start(title, steps, self.ip)})

        m = re.fullmatch(r"/api/docker/([^/]+)/(update|remove)", path)
        if m:
            name, action = m.groups()
            ACTED[name] = time.time() + 600     # Update/Löschen kann dauern
            if not NAME_RE.match(name) or not docker_exists(name):
                return self.send(404, {"error": "Container unbekannt"})
            if action == "remove":
                if self.need_elev():
                    return
                if name in PROTECTED and not AUTH.verify_totp(data.get("code")):
                    return self.send(403, {"error": "Geschützter Container – frischer 2FA-Code nötig.", "need_code": True})
                title, steps = docker_remove_steps(name, bool(data.get("volumes")), bool(data.get("image")))
            else:
                try:
                    title, steps = docker_update_steps(name)
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            return self.send(200, {"job": JOBS.start(title, steps, self.ip)})

        if path == "/api/files/paste":
            try:
                paths = data.get("paths") or []
                if not isinstance(paths, list) or not paths:
                    raise ValueError("Nichts ausgewählt")
                conflict = data.get("conflict", "rename")
                # Ersetzen löscht vorhandene Dateien → wie Löschen nur im Admin-Modus
                if conflict == "overwrite" and self.need_elev():
                    return
                title, steps = paste_steps(paths, data.get("dest"), data.get("mode"), conflict)
                return self.send(200, {"job": JOBS.start(title, steps, self.ip)})
            except (PermissionError, FileNotFoundError, NotADirectoryError, ValueError) as e:
                return self.send(400, {"error": str(e)})

        if path in ("/api/files/mkdir", "/api/files/rename", "/api/files/delete"):
            try:
                if path.endswith("mkdir"):
                    folder = safe_path(data.get("dir"))
                    target = safe_path(str(folder / safe_name(data.get("name"))), must_exist=False)
                    target.mkdir()
                    audit(self.ip, f"ordner {target}")
                    return self.send(200, {"ok": True})
                if path.endswith("rename"):
                    src = deletable(safe_path(data.get("path")))
                    dst = safe_path(str(src.parent / safe_name(data.get("name"))), must_exist=False)
                    if dst.exists():
                        raise FileExistsError("Name schon vergeben")
                    src.rename(dst)
                    audit(self.ip, f"umbenennen {src} -> {dst.name}")
                    return self.send(200, {"ok": True})
                if self.need_elev():
                    return
                paths = data.get("paths") or []
                if not isinstance(paths, list) or not paths:
                    raise ValueError("Nichts ausgewählt")
                title, steps = delete_steps(paths)
                return self.send(200, {"job": JOBS.start(title, steps, self.ip)})
            except (PermissionError, FileNotFoundError, FileExistsError, ValueError) as e:
                return self.send(400, {"error": str(e)})
            except OSError as e:
                return self.send(500, {"error": e.strerror or str(e)})

        m = re.fullmatch(r"/api/docker/([^/]+)/(start|stop|restart)", path)
        if m:
            name, action = m.groups()
            if not NAME_RE.match(name) or not docker_exists(name):
                return self.send(404, {"error": "Container unbekannt"})
            if name in PROTECTED and action != "start" and not AUTH.verify_totp(data.get("code")):
                audit(self.ip, f"docker {action} {name}", "2FA-Code falsch")
                return self.send(403, {"error": "Geschützter Container – frischer 2FA-Code nötig.", "need_code": True})
            ACTED[name] = time.time()
            rc, out, err = run(["docker", action, name], 90)
            audit(self.ip, f"docker {action} {name}", "ok" if rc == 0 else "FEHLER")
            if rc:
                return self.send(500, {"error": err.strip() or "Fehlgeschlagen"})
            return self.send(200, {"ok": True})

        m = re.fullmatch(r"/api/power/(reboot|poweroff)", path)
        if m:
            action = m.group(1)
            if not AUTH.verify_totp(data.get("code")):
                AUTH.fail(self.ip)
                audit(self.ip, f"power {action}", "2FA-Code falsch")
                return self.send(403, {"error": "2FA-Code falsch oder schon benutzt – nächsten Code abwarten."})
            rc, _, err = run(["sudo", "-n", "-l", "/usr/bin/systemctl", action], 5)
            if rc:
                audit(self.ip, f"power {action}", "keine Berechtigung")
                return self.send(500, {"error": "Keine sudo-Berechtigung (install.sh erneut ausführen)."})
            audit(self.ip, f"power {action}", "ausgeführt")

            def later():
                time.sleep(2)
                run(["sudo", "-n", "/usr/bin/systemctl", action], 30)
            threading.Thread(target=later, daemon=True).start()
            return self.send(200, {"ok": True})

        self.send(404, {"error": "Unbekannt"})


# ---------------------------------------------------------------- Einrichtung

def setup():
    DATA.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    print("\n=== bob – Zugang einrichten ===\n")
    user = input(f"Benutzername [{getpass.getuser()}]: ").strip() or getpass.getuser()
    while True:
        pw = getpass.getpass("Neues Passwort (mind. 10 Zeichen, wird nicht angezeigt): ")
        if len(pw) < 10:
            print("  Zu kurz.")
            continue
        if getpass.getpass("Passwort wiederholen: ") != pw:
            print("  Stimmt nicht überein.")
            continue
        break
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
    uri = f"otpauth://totp/NodeMaster:{user}@{socket.gethostname()}?secret={secret}&issuer=NodeMaster"
    print("\nScanne diesen QR-Code mit deiner Authenticator-App")
    print("(z. B. Google Authenticator, Aegis, Microsoft Authenticator, 2FAS):\n")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ansiutf8", uri])
    print(f"Oder manuell eingeben – Schlüssel: {secret}\n")
    while True:
        code = re.sub(r"\D", "", input("Zur Kontrolle: 6-stelligen Code aus der App eingeben: "))
        now = int(time.time() // 30)
        if any(hotp(secret, c) == code for c in (now - 1, now, now + 1)):
            break
        print("  Code passt nicht – bitte nochmal (Uhrzeit am Handy korrekt?).")
    codes, hashes = new_recovery_codes()
    AUTH_FILE.write_text(json.dumps({"user": user, "pw": hash_password(pw), "totp": secret, "recovery": hashes}))
    os.chmod(AUTH_FILE, 0o600)
    print("\n" + "=" * 60)
    print(" WIEDERHERSTELLUNGSCODES – JETZT AUFSCHREIBEN ODER FOTOGRAFIEREN!")
    print(" Wenn dein Handy weg ist, kommst du damit ins Dashboard")
    print(" (statt des 6-stelligen Codes eingeben). Jeder Code gilt nur einmal.\n")
    for i in range(0, len(codes), 2):
        print("    " + "      ".join(codes[i:i + 2]))
    print("=" * 60)
    input("\nWenn du die Codes sicher notiert hast: Enter drücken … ")
    print(f"\nGespeichert in {AUTH_FILE}. Fertig!\n")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        return setup()
    if len(sys.argv) > 1 and sys.argv[1] == "backup-vorschlag":     # für install.sh: was sollte gesichert werden?
        sources, db_dirs = backup_suggestions()
        return print(json.dumps({"sources": sources, "excludes": db_dirs}))
    if not AUTH.configured():
        sys.exit(f"Noch kein Zugang eingerichtet. Bitte zuerst: python3 {__file__} setup")
    global NOTIFY, HISTORY, SEARCH, INVENTORY, SERVICES
    NOTIFY = Notifier(DATA / "notify.json")
    HISTORY = History(DATA / "history.db")
    roots = shared_roots(CFG["SEARCH_ROOTS"])
    roots = [r for r in roots if not any(r != o and inside(r, o) for o in roots)]     # nichts doppelt durchsuchen
    INVENTORY = Inventory(DATA / "inventar")
    SEARCH = SearchIndex(roots, DATA / "search-index.gz", on_built=write_inventory)
    threading.Thread(target=SEARCH.loop, daemon=True).start()
    SERVICES = Services(DATA / "services.json")
    MEDIA.subs = Subs(MEDIA, DATA / "subs.json", NOTIFY, CFG.get("SUB_CHECK_HOURS", "1"))
    start_areas()
    if areas.on("inventory") and SEARCH.entries and not INVENTORY.list():
        # Erste Inhaltslisten aus dem vorhandenen Index, sobald die Laufwerksliste da ist
        threading.Thread(target=lambda: (time.sleep(60), write_inventory()), daemon=True).start()
    COLLECTOR.start()
    Watcher().start()
    srv = ThreadingHTTPServer((CFG["BIND"], int(CFG["PORT"])), Handler)
    srv.daemon_threads = True
    print(f"bob läuft auf http://{CFG['BIND']}:{CFG['PORT']}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
