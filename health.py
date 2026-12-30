"""Frühwarnung für Platten (Kernel-Protokoll + SMART-Verlauf), Inhaltslisten je Platte und Projekt-Überwachung."""
import areas
import glob
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

VIDEO = re.compile(r"\.(mkv|mp4|avi|mov|m4v|webm|ts|wmv|mpg|mpeg|iso|m2ts)$", re.I)
TEMP = re.compile(r"transco|transkod|##DOWNLOADS##", re.I)   # Zwischendateien, keine Sammlung
EXTRA = re.compile(r"(^|[ ._-])(sample|trailer)([ ._-]|$)", re.I)   # Beiwerk, kein eigener Film
SEASON = re.compile(r"^(?:staffel|season|s)\s*0*(\d{1,3})$", re.I)
EPISODE = re.compile(r"S(\d{1,3})E\d{1,4}", re.I)


def _run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


# ---------------------------------------------------------------- Kernel-Protokoll

class DiskLog:
    """Zählt je Platte Verbindungsabbrüche (SATA-Link / USB-Reset) und Lesefehler aus dem Kernel-Protokoll."""

    LINK = re.compile(r"^(ata\d+): SATA link up")
    USB = re.compile(r"^usb (\d+-[\d.]+): reset .*USB device")
    IO = re.compile(r"(?:^I/O error, dev|^Buffer I/O error on dev) (sd[a-z]+)")

    def __init__(self):
        self.lock = threading.Lock()
        self.events = {}        # kname -> deque[(zeit, "link"|"io")]
        self.cursor = None

    @staticmethod
    def _paths():
        """kname -> Gerätepfad in /sys (enthält ataN bzw. den USB-Port)."""
        res = {}
        for b in glob.glob("/sys/block/sd*"):
            try:
                res[os.path.basename(b)] = os.path.realpath(b + "/device")
            except OSError:
                pass
        return res

    def poll(self):
        cmd = ["journalctl", "-k", "-o", "json", "--output-fields=MESSAGE", "--no-pager"]
        if self.cursor:
            cmd += ["--after-cursor", self.cursor]
        else:
            cmd += ["--since", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))]
        rc, out = _run(cmd, 60)
        if rc or not out:
            return
        paths = self._paths()
        found = []
        for line in out.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            self.cursor = e.get("__CURSOR") or self.cursor
            msg = e.get("MESSAGE")
            if not isinstance(msg, str):
                continue
            # Beim Hochfahren meldet sich jede Platte einmal an – das ist kein Abbruch.
            if int(e.get("__MONOTONIC_TIMESTAMP") or 0) < 300e6:
                continue
            ts = int(e.get("__REALTIME_TIMESTAMP") or 0) / 1e6
            m = self.LINK.match(msg)
            if m:
                found += [(k, ts, "link") for k, p in paths.items() if f"/{m.group(1)}/" in p]
                continue
            m = self.USB.match(msg)
            if m:
                found += [(k, ts, "link") for k, p in paths.items() if f"/{m.group(1)}/" in p]
                continue
            m = self.IO.match(msg)
            if m:
                found.append((m.group(1), ts, "io"))
        with self.lock:
            for k, ts, kind in found:
                self.events.setdefault(k, deque(maxlen=5000)).append((ts, kind))
            cut = time.time() - 86400
            for q in self.events.values():
                while q and q[0][0] < cut:
                    q.popleft()

    def count(self, kname, kind, seconds):
        cut = time.time() - seconds
        with self.lock:
            return sum(1 for ts, k in self.events.get(kname, ()) if k == kind and ts >= cut)

    def summary(self, kname):
        return {"link_24h": self.count(kname, "link", 86400), "io_24h": self.count(kname, "io", 86400),
                "link_1h": self.count(kname, "link", 3600)}


class DiskWatch:
    """Entscheidet, wann eine Platten-Warnung aufs Handy geht. Merkt sich Stand und Pausen in einer Datei,
    damit ein Neustart von bob nicht dieselbe Meldung noch einmal schickt."""

    def __init__(self, path, notify):
        self.path, self.notify = path, notify
        try:
            self.state = json.loads(path.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("smart", {})     # Seriennummer -> letzte Werte
        self.state.setdefault("quiet", {})     # Meldungs-Schlüssel -> Zeitpunkt

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state))
        os.replace(tmp, self.path)

    def _send(self, key, pause, title, text, prio):
        if time.time() - self.state["quiet"].get(key, 0) < pause:
            return
        self.state["quiet"][key] = time.time()
        self.notify.send("smart", title, text, priority=prio, tags="warning")

    def check_log(self, smart, log):
        for d in smart:
            k = d.get("kname") or d["dev"].rsplit("/", 1)[-1]
            name = ", ".join(Path(m).name for m in d.get("mounts", [])) or k
            links, ios = log.count(k, "link", 3600), log.count(k, "io", 600)
            if links >= 10:
                self._send(f"link:{k}", 12 * 3600, f"{name}: Verbindung bricht ständig ab",
                           f"{links} Abbrüche in der letzten Stunde. Meist das Kabel (SATA/USB) oder der Stecker – "
                           f"bitte prüfen, sonst drohen Lesefehler.\n{d.get('model', '')} · {d.get('serial', '')}", 4)
            if ios:
                self._send(f"io:{k}", 6 * 3600, f"{name}: Lesefehler",
                           f"{ios} Lesefehler in den letzten 10 Minuten. Kabel prüfen und SMART-Werte im Dashboard "
                           f"ansehen.\n{d.get('model', '')} · {d.get('serial', '')}", 4)
        self.save()

    def check_smart(self, smart):
        """Steigende SMART-Zähler melden – ein Anstieg zeigt, dass gerade etwas kaputtgeht."""
        for d in smart:
            sn = d.get("serial")
            if not sn or d.get("error") or d.get("standby"):
                continue
            cur = {k: d.get(k) for k in ("realloc", "pending", "uncorrectable", "crc")}
            old = self.state["smart"].get(sn)
            name = ", ".join(Path(m).name for m in d.get("mounts", [])) or d["dev"]
            if old:
                grew = [(k, old.get(k) or 0, v) for k, v in cur.items()
                        if v is not None and k != "crc" and v > (old.get(k) or 0)]
                if grew:
                    lbl = {"realloc": "neu zugewiesene Sektoren", "pending": "schwebende Sektoren",
                           "uncorrectable": "unkorrigierbare Sektoren"}
                    bad = any(k != "realloc" for k, *_ in grew)
                    self._send(f"smart:{sn}", 0, f"{name}: Platte wird schlechter",
                               "\n".join(f"{lbl[k]}: {a} → {b}" for k, a, b in grew) +
                               ("\nWichtige Daten von dieser Platte jetzt sichern!" if bad else ""), 5 if bad else 4)
                # Kabelfehler: erst ab +5 melden; bis dahin bleibt der alte Vergleichswert stehen
                crc_old, crc = old.get("crc") or 0, cur["crc"] or 0
                if crc - crc_old >= 5:
                    self._send(f"crc:{sn}", 24 * 3600, f"{name}: Übertragungsfehler steigen",
                               f"Kabelfehler (CRC): {crc_old} → {crc}. Die Platte selbst ist meist ok – "
                               f"das SATA-Kabel oder der Anschluss ist schuld.", 4)
                elif crc >= crc_old:
                    cur["crc"] = crc_old
            self.state["smart"][sn] = cur
        self.save()


# ---------------------------------------------------------------- Inhaltslisten

class Inventory:
    """Schreibt aus dem Suchindex je Platte eine Textliste – fällt eine Platte aus, weiß man, was drauf war.
    Fasst die Platten nicht an (nutzt nur den schon vorhandenen Index)."""

    def __init__(self, folder):
        self.dir = folder
        self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, entries, built, drives, smart):
        by_mount = {}
        for d in drives:
            if d["mount"] != "/":
                by_mount[d["mount"].rstrip("/") + "/"] = d
        files = {m: [] for m in by_mount}
        dirs = {m: 0 for m in by_mount}
        for _, p, is_dir in entries:
            for m in by_mount:
                if p.startswith(m):
                    if is_dir:
                        dirs[m] += 1
                    else:
                        files[m].append(p[len(m):])
                    break
        sm = {mnt: s for s in smart for mnt in s.get("mounts", [])}
        stamp = time.strftime("%d.%m.%Y %H:%M", time.localtime(built))
        for m, d in by_mount.items():
            if not files[m]:
                continue      # leer oder nicht gelesen – alte Liste lieber behalten
            vids = [f for f in files[m] if VIDEO.search(f) and not TEMP.search(f) and not EXTRA.search(f.rsplit("/", 1)[-1])]
            cats, n_movies, n_eps, series_all = self._group(vids)
            s = sm.get(d["mount"], {})
            size = f"{d['total'] / 1e12:.1f}".replace(".", ",")
            out = [f"Inhaltsliste {d['name']}  (Stand {stamp})",
                   f"Platte: {s.get('model', '?')} · Seriennr. {s.get('serial', '?')} · {size} TB",
                   f"Pfad: {d['mount']}",
                   f"Videos: {len(vids)} · Dateien gesamt: {len(files[m])} · Ordner: {dirs[m]}",
                   f"Filme: {n_movies} · Serien: {len(series_all)} ({n_eps} Folgen)", ""]
            for cat in sorted(cats, key=str.lower):
                series, movies = cats[cat]
                head = " · ".join(x for x in (f"{len(series)} Serien" if series else "", f"{len(movies)} Filme" if movies else "") if x)
                out.append(f"== {cat} – {head} ==")
                for name in sorted(series, key=str.lower):
                    st = sorted(series[name]["seasons"])
                    seasons = "" if not st else f"Staffel {st[0]}" if len(st) == 1 else \
                        f"Staffel {st[0]}–{st[-1]}" if st == list(range(st[0], st[-1] + 1)) else "Staffel " + ", ".join(map(str, st))
                    eps = series[name]["episodes"]
                    out.append(f"{name}  ({' · '.join(x for x in (seasons, f'{eps} Folge' + ('' if eps == 1 else 'n')) if x)})")
                out += sorted(movies, key=str.lower)
                out.append("")
            target = self.dir / f"{d['name']}.txt"
            if target.exists():
                os.replace(target, self.dir / f"{d['name']}.vorher.txt")
            tmp = target.with_suffix(".tmp")
            tmp.write_text("\n".join(out), encoding="utf-8")
            os.replace(tmp, target)

    @staticmethod
    def _group(vids):
        """Ordnet Videos nach oberstem Ordner; Serien nur mit Namen (Staffeln + Anzahl Folgen), Filme einzeln."""
        cats, n_movies, n_eps, series_all = {}, 0, 0, set()
        for f in vids:
            parts = f.split("/")
            cat = parts[0] if len(parts) > 1 else "(oberste Ebene)"
            inner = parts[1:] if len(parts) > 1 else parts
            series, movies = cats.setdefault(cat, ({}, set()))
            name = season = None
            for k, part in enumerate(inner[:-1]):
                m = SEASON.match(part)
                if m and k > 0:
                    name, season = inner[k - 1], int(m.group(1))
                    break
            if not name:
                m = EPISODE.search(inner[-1])
                if m:
                    season = int(m.group(1))
                    name = inner[-2] if len(inner) > 1 else re.split(r"\s*-\s*S\d", inner[-1], 1, re.I)[0]
            if name:
                e = series.setdefault(name, {"seasons": set(), "episodes": 0})
                e["seasons"].add(season)
                e["episodes"] += 1
                n_eps += 1
                series_all.add(name.lower())
            else:
                movies.add(re.sub(r"\.[^.]+$", "", inner[-1]))
                n_movies += 1
        return cats, n_movies, n_eps, series_all

    def list(self):
        res = []
        for f in sorted(self.dir.glob("*.txt"), key=lambda x: x.name.lower()):
            if f.name.endswith(".vorher.txt"):
                continue
            head = f.open(encoding="utf-8", errors="replace").readlines()[:4]
            m = re.search(r"Videos: (\d+) · Dateien gesamt: (\d+)", "".join(head))
            res.append({"name": f.stem, "time": f.stat().st_mtime,
                        "videos": int(m.group(1)) if m else None, "files": int(m.group(2)) if m else None})
        return res

    def path(self, name):
        if not re.fullmatch(r"[A-Za-z0-9_. -]{1,64}", name or ""):
            return None
        p = self.dir / f"{name}.txt"
        return p if p.is_file() else None


# ---------------------------------------------------------------- Dienste (laufende Container + Stabilität)

# Schöne Namen; Hilfs-Container ("name-db", "name-redis" …) werden automatisch ihrem Dienst zugeordnet.
TITLES = {"jdownloader2": "JDownloader",
          "sabnzbd": "SABnzbd", "cloudflare-tunnel": "Cloudflare-Tunnel", "noip-duc": "No-IP (DynDNS)",
          "vaultwarden": "Vaultwarden", "nextcloud": "Nextcloud", "paperless": "Paperless"}
PARTS = {}
PART_NAMES = {"db": "Datenbank", "redis": "Redis", "postgres": "Datenbank", "mariadb": "Datenbank", "worker": "Worker"}
# Web-Prüfung (Port antwortet?) und „Öffnen“-Port, wo Docker keinen veröffentlichten Port zeigt
CHECKS = {}
OPEN = {}
NO_OPEN = {"cloudflare-tunnel", "noip-duc"}
# Reihenfolge in der Übersicht (wichtigste zuerst); Probleme stehen trotzdem immer ganz oben. Anpassbar: services.json "order"
ORDER = ["jellyfin", "cloudflare-tunnel", "nextcloud", "vaultwarden",
         "paperless", "jdownloader2", "sabnzbd", "radarr", "sonarr", "jellyseerr", "noip-duc"]
STABLE_AFTER = 3600       # so lange muss ein Dienst ohne Neustart laufen, um als „stabil“ zu gelten


def _iso(ts):
    """Docker-Zeit „2026-10-20T14:59:46.123456789Z“ → Unix-Zeit."""
    try:
        from datetime import datetime, timezone
        return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        return 0


class Services:
    """Prüft jede Minute die laufenden Container: seit wann, Abstürze in 24 h, Health-Check, Web-Antwort.
    Anpassbar über services.json im Datenordner: {"titles": {…}, "checks": {…}, "open": {…}}."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.titles, self.checks, self.open, self.order = dict(TITLES), dict(CHECKS), dict(OPEN), list(ORDER)
        try:
            extra = json.loads(path.read_text())
            self.titles.update(extra.get("titles", {}))
            self.checks.update({k: int(v) for k, v in extra.get("checks", {}).items()})
            self.open.update({k: int(v) for k, v in extra.get("open", {}).items()})
            self.order = list(extra.get("order") or self.order)
        except (OSError, ValueError, AttributeError):
            pass
        self.http = {}            # container -> {"up", "ms", "fails"}
        self.crashes = {}         # container -> [Zeitpunkte] (Ende mit Fehlercode, 24 h)
        self.crash_checked = 0
        self.groups = []

    @staticmethod
    def _probe(port):
        t0 = time.time()
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=6).close()
        except urllib.error.HTTPError:
            pass              # antwortet (z. B. Anmeldung nötig oder 404) – läuft also
        except Exception:
            return None
        return round((time.time() - t0) * 1000)

    def _crashes(self):
        """Abstürze der letzten 24 h aus den Docker-Ereignissen. Kein Absturz: Ende mit Code 0/143 und jedes Ende,
        dem kurz vorher ein Stopp/Kill durch Docker vorausging (Update, Neustart – z. B. Code 137 nach Zeitüberschreitung)."""
        now = int(time.time())
        rc, out = _run(["docker", "events", "--since", str(now - 86400), "--until", str(now), "--filter", "type=container",
                        "--filter", "event=die", "--filter", "event=kill", "--filter", "event=stop",
                        "--format", "{{.Action}}|{{.Actor.Attributes.name}}|{{.Actor.Attributes.exitCode}}|{{.Time}}"], 30)
        if rc:
            return
        res, asked = {}, {}
        for line in out.splitlines():
            action, name, code, ts = (line.split("|") + ["", "", "", ""])[:4]
            ts = int(ts or 0)
            if action in ("kill", "stop"):
                asked[name] = ts
            elif action == "die" and code not in ("0", "143") and ts - asked.get(name, 0) > 60:
                res.setdefault(name, []).append(ts)
        self.crashes, self.crash_checked = res, time.time()

    def _title(self, name):
        return self.titles.get(name) or name.replace("_", " ").replace("-", " ").title()

    def refresh(self):
        rc, out = _run(["docker", "ps", "--format", "{{.Names}}|{{.Ports}}"], 15)
        if rc:
            return
        ports = {}
        for line in out.splitlines():
            name, p = (line.split("|", 1) + [""])[:2]
            # erster veröffentlichter TCP-Port, der nicht nur auf 127.0.0.1 lauscht
            m = re.search(r"(?:^|, )(?:0\.0\.0\.0:)?(\d+)->\d+/tcp", p)
            ports[name] = int(m.group(1)) if m else None
        names = list(ports)
        rc, out = _run(["docker", "inspect", "--format", "{{.Name}}|{{.State.StartedAt}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.Created}}", *names], 20) \
            if names else (1, "")
        info = {}
        for line in out.splitlines():
            n, started, health, created = (line.split("|") + ["", "", ""])[:4]
            info[n.lstrip("/")] = {"started": _iso(started), "health": health, "created": _iso(created)}
        for name, port in self.checks.items():
            if name in ports:
                ms = self._probe(port)
                h = self.http.get(name, {"fails": 0})
                self.http[name] = {"up": ms is not None, "ms": ms, "fails": 0 if ms is not None else h["fails"] + 1}
            else:
                self.http.pop(name, None)
        if time.time() - self.crash_checked > 300:
            self._crashes()
        now = time.time()

        def status(name):
            i = info.get(name, {})
            crashes = len(self.crashes.get(name, []))
            h = self.http.get(name)
            if h and h["fails"] >= 2:
                return "bad", "antwortet nicht"
            if i.get("health") == "unhealthy":
                return "bad", "Health-Check schlägt fehl"
            if crashes:
                return "warn", f"{crashes}× abgestürzt in 24 h"
            if now - i.get("started", now) < STABLE_AFTER:
                mins = max(1, int((now - i["started"]) // 60))
                # Container frisch angelegt (Update/neu eingerichtet) = gewollt; nur ein Neustart desselben Containers ist auffällig
                if abs(i["started"] - i.get("created", 0)) < 180:
                    return "ok", f"aktualisiert vor {mins} Min"
                return "warn", f"neu gestartet vor {mins} Min"
            if i.get("health") == "starting":
                return "warn", "startet gerade"
            return "ok", ""

        # Hilfs-Container ihrem Dienst zuordnen
        parent = {}
        for n in names:
            if n in PARTS and PARTS[n][0] in ports:
                parent[n] = PARTS[n]
                continue
            base, _, suffix = n.rpartition("-")
            if base in ports and base != n:
                parent[n] = (base, PART_NAMES.get(suffix, suffix.title()))
        rank = {"bad": 0, "warn": 1, "ok": 2}
        groups = []
        for n in names:
            if n in parent:
                continue
            st, why = status(n)
            parts = []
            for c, (p, label) in parent.items():
                if p == n:
                    pst, pwhy = status(c)
                    parts.append({"name": label, "container": c, "state": pst, "why": pwhy})
                    if rank[pst] < rank[st]:
                        st, why = pst, f"{label}: {pwhy}"
            h = self.http.get(n)
            groups.append({"container": n, "title": self._title(n), "state": st, "why": why,
                           "since": info.get(n, {}).get("started"), "ms": h["ms"] if h else None,
                           "open": None if n in NO_OPEN else self.open.get(n) or ports.get(n), "parts": parts})
        prio = {n: i for i, n in enumerate(self.order)}
        groups.sort(key=lambda g: (rank[g["state"]], prio.get(g["container"], len(prio)), g["title"].lower()))
        with self.lock:
            self.groups = groups

    def loop(self):
        while True:
            try:
                if areas.on("docker"):
                    self.refresh()
            except Exception as e:
                print("dienste:", e)
            time.sleep(60)

    def snapshot(self):
        with self.lock:
            return list(self.groups)

    def web_checks(self):
        """Für die Push-Meldungen: je geprüftem Container Name, Port, Fehlversuche."""
        with self.lock:
            labels = {g["container"]: g["title"] for g in self.groups}
            labels.update({p["container"]: f"{g['title']}: {p['name']}" for g in self.groups for p in g["parts"]})
            return [{"label": labels.get(c, c), "port": self.checks[c], **h} for c, h in self.http.items()]


