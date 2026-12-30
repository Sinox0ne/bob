"""Downloads fürs Dashboard: JDownloader (lokale „Deprecated API“), SABnzbd (HTTP-API) und Einsortieren (FileBot per Docker oder eigene Erkennung, namer.py)."""
import base64
import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode

import namer

VIDEO = re.compile(r"\.(mkv|mp4|avi|m4v|mov|ts|wmv|webm|mpg|mpeg)$", re.I)
# Gleiche Benennung : Filme flach „Titel (Jahr).mkv“, Serien „Serie/Staffel 1/Serie - S01E01 - Titel.mkv“
# Doppelpunkte als „ - “ („Open Range - Weites Land (2003)“)
DASH = ".replaceAll(/\\s*:\\s*/, ' - ')"
FORMATS = {
    "movie": "{n%s} ({y}){subt}" % DASH,
    "tv": "{n%s}/Staffel {s}/{n%s} - {s00e00} - {t%s}{subt}" % (DASH, DASH, DASH),
}
DBS = {"movie": "TheMovieDB", "tv": "TheMovieDB::TV"}
JD_GENERAL = "org.jdownloader.settings.GeneralSettings"
JD_EXTRACT = ("org.jdownloader.extensions.extraction.ExtractionConfig", "cfg/org.jdownloader.extensions.extraction.ExtractionExtension")
PW_HINT = re.compile(r"(?i)passw|kennw|encrypt|verschl")      # Entpacken scheiterte am Passwort
# Beiwerk, das nie einsortiert wird: Samples, Trailer, Extras – als Dateiname ODER als Unterordner („Sample/abc.mkv“)
JUNK = re.compile(r"(?i)((^|[\\/._ -])(sample|trailer)([\\/._ -]|$)|(^|[\\/])(samples?|trailers?|extras|featurettes?|bonus|behind the scenes|deleted scenes)[\\/])")
MIN_VIDEO = 30 * 2**20      # kleinere Videos sind Samples/Schnipsel
FILE_FILTER = ("(f.video && f.length() > %d || f.subtitle) && !(fn =~ /(?i)(^|[._ -])(sample|trailer)([._ -]|$)/)"
               " && !(f.dir.name =~ /(?i)^(samples?|trailers?|extras|featurettes?|bonus)$/)" % MIN_VIDEO)   # Untertitel kommen mit


def real_video(path, size=None):
    """Echtes Video (kein Sample/Trailer/Extra, nicht winzig)? path relativ zum Download-Ordner reicht."""
    if not VIDEO.search(path) or JUNK.search(path):
        return False
    if size is None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return True
    return size >= MIN_VIDEO
# Prüf-Lauf: deutscher Titel | Originaltitel | Jahr bzw. Folge | Genres | Originalsprache | Schauspieler
# Trenner „§“, weil FileBot „|“ in Dateinamen entfernt. Felder: Titel § Original § Jahr/Folge § Genres § Sprache § Darsteller § TMDB-ID § Jahr
PROBE = {
    "movie": "{n}§{primaryTitle}§{y}§{genres.join(',')}§{info.originalLanguage}§{actors.take(8).join(';')}§{id}§{y}/x",
    "tv": "{n}§{primaryTitle}§{s00e00}§{genres.join(',')}§{info.originalLanguage}§§{id}§{y}/x",
}
# Genre → Bibliothek (Schlüsselwort im Bibliotheksnamen). Reihenfolge = Vorrang.
GENRE_LIBS = [
    ({"Western"}, "WESTERN"),
    ({"Horror"}, "HORROR"),
    ({"Komödie", "Comedy"}, "KOMÖDIE"),
    ({"Action", "Abenteuer", "Adventure", "Science Fiction", "Science-Fiction", "Fantasy", "Kriegsfilm", "Krieg", "War"}, "ACTION"),
    ({"Drama", "Thriller", "Krimi", "Crime", "Mystery", "Liebesfilm", "Romance", "Historie", "History"}, "DRAMA"),
]
BAD_LICENSE = re.compile(r"Bad License|requires a valid license")
AMBIGUOUS = re.compile(r"Multiple options for ambiguous")
CANDIDATE = re.compile(r"^\* (.+?) \[(\d+)\] \| (.+)$", re.M)     # „* Die Schatzinsel [333101] | 6 episodes | 1x01-06“
FB_LINE = re.compile(r"^\[(TEST|MOVE|COPY)\] from \[(.+)\] to \[(.+)\]$")
FB_SKIP = re.compile(r"^\[SKIP\] Skipped \[(.+)\] because \[(.+)\] already exists$")    # Ziel gibt es schon (--conflict skip)


def _http(url, data=None, headers=None, timeout=6):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def inside(p, root):
    p, root = str(p), str(root).rstrip("/")
    return p == root or p.startswith(root + "/")


class Downloads:
    def __init__(self, cfg, jf_auth):
        self.jd_url = cfg.get("JD_API", "http://127.0.0.1:3128").rstrip("/")
        self.jd_name = cfg.get("JD_CONTAINER", "jdownloader2")
        self.sab_url = cfg.get("SAB_URL", "http://127.0.0.1:8282").rstrip("/")
        self.sab_name = cfg.get("SAB_CONTAINER", "sabnzbd")
        self.sab_ini = Path(cfg.get("SAB_INI", "/DATA/AppData/sabnzbd/config/sabnzbd.ini"))
        casa = Path("/DATA/AppData/filebot")        # CasaOS; sonst bei den anderen Programmen von bob
        self.fb_data = Path(cfg.get("FILEBOT_DATA") or (casa if casa.is_dir() else
                            Path(os.environ.get("BOB_APPS", Path.home() / ".local/share/bob-apps")) / "filebot"))
        self.fb_image = cfg.get("FILEBOT_IMAGE", "rednoah/filebot:latest")
        self.tmdb, self._fb_bad = None, None        # TMDB-Zugang (setzt der Server) · von FileBot abgelehnte Lizenz
        self.media_root = cfg["MEDIA_ROOT"]
        self.web_cfg = {"jd": int(cfg.get("JD_WEB_PORT") or 5800), "sab": int(cfg.get("SAB_WEB_PORT") or 8282),
                        "local": cfg.get("DL_WEB", "netz") == "lokal"}
        self.jf_name = cfg.get("JELLYFIN_CONTAINER", "jellyfin")
        self.jf_url = cfg.get("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/")
        self.jf_key = cfg.get("JELLYFIN_API_KEY", "")
        self.jf_auth = jf_auth
        self._mounts = {}
        self._sab_key = (0, "")
        self.previews = {}          # Vorschau-ID -> geplanter FileBot-Lauf (nur bestätigte Vorschauen werden ausgeführt)
        self.stages = {}            # Ladebildschirm: Token -> aktueller Schritt der Vorschau
        self.poster_dir = Path(cfg.get("POSTER_DIR", str(Path.home() / ".cache/nodemaster-admin/posters")))
        self._poster_lock, self._poster_sem = threading.Lock(), threading.BoundedSemaphore(2)
        # Claude Code als zweite Meinung bei unsicheren Zuordnungen
        bin_ = cfg.get("CLAUDE_BIN") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        self.claude_bin = bin_ if cfg.get("CLAUDE_CHECK", "0") == "1" and os.access(bin_, os.X_OK) else None
        self.claude_model = cfg.get("CLAUDE_MODEL", "sonnet")
        self.claude_dir = Path(cfg.get("CLAUDE_DIR", str(Path.home() / ".local/share/nodemaster-admin/claude-check")))

    def web(self):
        """Ports der eigenen Oberflächen, ob sie nur auf diesem PC erreichbar sind und ob die Programme installiert sind."""
        t, names = getattr(self, "_names", (0, set()))
        if time.time() - t > 30:
            try:
                names = set(subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True,
                                           timeout=10).stdout.split())
            except (OSError, subprocess.SubprocessError):
                names = set()
            self._names = (time.time(), names)
        return {**self.web_cfg, "jd_ok": self.jd_name in names, "sab_ok": self.sab_name in names}

    # ------------------------------------------------ Pfade Container <-> Host
    def mounts(self, name):
        """Bind-Mounts eines Containers (Ziel im Container -> Quelle auf dem Host), 60 s zwischengespeichert."""
        t, m = self._mounts.get(name, (0, []))
        if time.time() - t > 60:
            try:
                out = subprocess.run(["docker", "inspect", name, "--format", "{{json .Mounts}}"],
                                     capture_output=True, text=True, timeout=10).stdout
                m = sorted(((x["Destination"], x["Source"]) for x in json.loads(out or "[]") if x.get("Type") == "bind"),
                           key=lambda x: -len(x[0]))
            except (ValueError, OSError, subprocess.SubprocessError):
                m = []
            self._mounts[name] = (time.time(), m)
        return m

    def to_host(self, name, path):
        for dest, src in self.mounts(name):
            if inside(path, dest):
                return src + path[len(dest.rstrip("/")):]
        return path if self.native(name) and path else None

    def to_container(self, name, path):
        for dest, src in sorted(self.mounts(name), key=lambda x: -len(x[1])):
            if inside(path, src):
                return dest.rstrip("/") + path[len(src.rstrip("/")):]
        return path if self.native(name) and path else None

    def native(self, name):
        """Jellyfin ohne Docker installiert (Paket)? Dann sind seine Pfade die echten."""
        return name == self.jf_name and not self.mounts(name) and os.path.isdir("/etc/jellyfin")

    # ------------------------------------------------ JDownloader
    def jd(self, path, *args, timeout=6):
        url = self.jd_url + path
        if args:
            url += "?" + "&".join(quote(json.dumps(a), safe="") for a in args)
        return _http(url, timeout=timeout).get("data")

    def jd_status(self):
        try:
            state = self.jd("/downloadcontroller/getCurrentState")
        except Exception:
            return {"online": False}
        fields = {k: True for k in ("bytesLoaded", "bytesTotal", "status", "finished", "speed", "saveTo",
                                    "childCount", "eta", "running", "enabled")}
        pk = self.jd("/downloadsV2/queryPackages", fields) or []
        extract = {}        # Paket → Entpack-Zustand (schlechtester Link zählt)
        try:
            for l in self.jd("/downloadsV2/queryLinks", {"extractionStatus": True, "status": True}) or []:
                es, pid = l.get("extractionStatus") or "", l.get("packageUUID")
                if es.startswith("ERROR"):
                    extract[pid] = {"state": "error", "text": l.get("status") or es,
                                    "password": bool(PW_HINT.search(l.get("status") or "")) or extract.get(pid, {}).get("password", False)}
                elif es == "RUNNING" and extract.get(pid, {}).get("state") != "error":
                    extract[pid] = {"state": "running", "text": l.get("status") or ""}
        except Exception:
            pass
        grab = self.jd("/linkgrabberv2/queryPackages", {"childCount": True}) or []
        speed = self.jd("/downloadcontroller/getSpeedInBps") or 0
        limit = self.jd("/config/get", JD_GENERAL, None, "DownloadSpeedLimit") if self.jd(
            "/config/get", JD_GENERAL, None, "DownloadSpeedLimitEnabled") else 0
        return {
            "online": True, "state": state, "speed": speed, "limit": limit or 0, "grabber": sum(p.get("childCount", 0) for p in grab),
            "packages": [{
                "id": p.get("uuid"), "name": p.get("name"), "loaded": p.get("bytesLoaded", 0), "total": p.get("bytesTotal", 0),
                "speed": p.get("speed", 0), "eta": p.get("eta") if (p.get("eta") or 0) > 0 else None,
                "status": p.get("status") or "", "finished": bool(p.get("finished")), "running": bool(p.get("running")),
                "files": p.get("childCount", 0), "path": self.to_host(self.jd_name, p.get("saveTo") or ""),
                "extract": extract.get(p.get("uuid")),
            } for p in pk],
        }

    def jd_action(self, act, data):
        if act in ("start", "stop"):
            return self.jd(f"/downloadcontroller/{act}")
        if act in ("pause", "resume"):
            return self.jd("/downloadcontroller/pause", act == "pause")
        if act == "add":
            links = "\n".join(l.strip() for l in str(data.get("links", "")).splitlines() if l.strip())
            if not links:
                raise ValueError("Keine Links angegeben")
            pw = self.clean_pw(data.get("password"), required=False)
            return self.jd("/linkgrabberv2/addLinks", {"links": links[:100000], "autostart": True,
                                                       **({"extractPassword": pw} if pw else {})})
        if act == "extract":        # Entpacken mit Passwort nochmal versuchen (Passwort kommt auch in die Liste)
            pid, pw = int(data.get("id")), self.clean_pw(data.get("password"))
            self.pw_action("add", {"password": pw})
            for a in self.jd("/extraction/getArchiveInfo", [], [pid]) or []:
                self.jd("/extraction/setArchiveSettings", a["archiveId"], {"passwords": [pw]})
            return self.jd("/extraction/startExtractionNow", [], [pid])
        if act == "limit":          # Geschwindigkeit drosseln (Bytes/s, 0 = unbegrenzt)
            bps = max(0, int(data.get("bps") or 0))
            if bps:
                self.jd("/config/set", JD_GENERAL, None, "DownloadSpeedLimit", max(bps, 10240))
            return self.jd("/config/set", JD_GENERAL, None, "DownloadSpeedLimitEnabled", bool(bps))
        if act == "grab_start":     # alles aus dem Linksammler in die Downloadliste und starten
            return self.jd_confirm_grabber(wait=0)
        if act == "remove":     # nur aus der Liste – Dateien bleiben auf der Platte
            ids = [int(i) for i in data.get("ids", [])]
            if not ids:
                raise ValueError("Nichts ausgewählt")
            return self.jd("/downloadsV2/removeLinks", [], ids)
        if act == "clear":      # fertige Pakete aus der Liste entfernen
            ids = [p["id"] for p in self.jd_status().get("packages", []) if p["finished"]]
            return ids and self.jd("/downloadsV2/removeLinks", [], ids)
        raise ValueError("Unbekannte Aktion")

    def jd_add_file(self, name, raw):
        """Link-Datei: Container (.dlc/.ccf/.rsdf) direkt an JDownloader, sonst alle http(s)-Links aus dem Text."""
        ext = os.path.splitext(name or "")[1].lower().lstrip(".")
        if ext in ("dlc", "ccf", "rsdf"):
            self.jd("/linkgrabberv2/addContainer", ext.upper(),
                    "data:application/octet-stream;base64," + base64.b64encode(raw).decode())
            return {"container": ext.upper()}
        text = raw.decode("utf-8", errors="replace")
        links = list(dict.fromkeys(re.findall(r"""https?://[^\s"'<>/]+\.[^\s"'<>]+""", text)))
        if not links:
            raise ValueError("In der Datei wurden keine Links gefunden")
        self.jd("/linkgrabberv2/addLinks", {"links": "\n".join(links)[:500000], "autostart": True})
        return {"links": len(links)}

    def jd_confirm_grabber(self, wait=45):
        """Wartet, bis der Linksammler fertig ist (Pakete ändern sich nicht mehr), schiebt alles in die Downloadliste und startet."""
        last, stable, end = None, 0, time.time() + wait
        while True:
            pk = self.jd("/linkgrabberv2/queryPackages", {"childCount": True}) or []
            ids = sorted(p["uuid"] for p in pk)
            sig = [(p["uuid"], p.get("childCount")) for p in pk]
            stable = stable + 1 if sig == last and ids else 0
            last = sig
            if stable >= 2 or time.time() > end:
                break
            time.sleep(2)
        if ids:
            self.jd("/linkgrabberv2/moveToDownloadlist", [], ids)
            self.jd("/downloadcontroller/start")
        return len(ids)

    def jd_accounts(self):
        fields = {k: True for k in ("userName", "validUntil", "trafficLeft", "trafficMax", "enabled", "valid", "error")}
        try:
            acc = self.jd("/accountsV2/listAccounts", fields) or []
        except Exception:
            return {"online": False}
        return {"online": True, "accounts": [{
            "id": a.get("uuid"), "hoster": a.get("hostname"), "user": a.get("username"), "enabled": bool(a.get("enabled")),
            "until": a["validUntil"] / 1000 if (a.get("validUntil") or -1) > 0 else None,
            "left": a.get("trafficLeft") if (a.get("trafficLeft") or -1) >= 0 else None,
            "max": a.get("trafficMax") if (a.get("trafficMax") or -1) > 0 else None,
            "error": a.get("errorString") or "", "errtype": a.get("errorType") or "",
        } for a in acc]}

    def jd_hosters(self):
        if not getattr(self, "_hosters", None):
            self._hosters = self.jd("/accountsV2/listPremiumHoster", timeout=15) or []
        return self._hosters

    def jd_account(self, act, data):
        if act == "add":
            hoster = str(data.get("hoster", "")).strip().lower()
            user, pw = str(data.get("user", "")).strip(), str(data.get("password", ""))
            if not re.fullmatch(r"[a-z0-9.-]{2,100}", hoster) or not user or not pw:
                raise ValueError("Bitte Hoster, Benutzername und Passwort angeben")
            if hoster not in self.jd_hosters():
                raise ValueError(f"JDownloader kennt keinen Premium-Hoster „{hoster}“")
            return self.jd("/accountsV2/addAccount", hoster, user, pw)
        ids = [int(i) for i in data.get("ids", [])]
        if not ids:
            raise ValueError("Kein Konto gewählt")
        path = {"remove": "removeAccounts", "enable": "enableAccounts", "disable": "disableAccounts",
                "refresh": "refreshAccounts"}.get(act)
        if not path:
            raise ValueError("Unbekannte Aktion")
        return self.jd(f"/accountsV2/{path}", ids)

    # ------------------------------------------------ Entpack-Passwörter (eine Liste für beide Programme)
    @staticmethod
    def clean_pw(pw, required=True):
        pw = str(pw or "").strip()
        if not pw:
            if required:
                raise ValueError("Bitte ein Passwort eingeben")
            return ""
        if len(pw) > 200 or re.search(r"[\r\n\0]", pw):
            raise ValueError("Ungültiges Passwort")
        return pw

    def passwords(self):
        return [p for p in (self.jd("/config/get", *JD_EXTRACT, "PasswordList") or []) if p]

    def pw_action(self, act, data):
        """JDownloaders Passwortliste ist die Quelle; SABnzbd bekommt dieselbe Liste als Passwort-Datei."""
        pw, cur = self.clean_pw(data.get("password")), self.passwords()
        new = [pw] + [p for p in cur if p != pw] if act == "add" else [p for p in cur if p != pw] if act == "remove" else None
        if new is None:
            raise ValueError("Unbekannte Aktion")
        if new != cur:
            self.jd("/config/set", *JD_EXTRACT, "PasswordList", new)
        # unbekanntes Passwort: nicht im (unsichtbaren) JD-Fenster nachfragen und 10 Min. warten, sondern gleich melden
        if self.jd("/config/get", *JD_EXTRACT, "AskForUnknownPasswordsEnabled"):
            self.jd("/config/set", *JD_EXTRACT, "AskForUnknownPasswordsEnabled", False)
        self.sab_passwords(new)
        return new

    def sab_passwords(self, pws):
        host = self.to_host(self.sab_name, "/config")
        if not host or not os.path.isdir(host):
            return
        f = os.path.join(host, "passwords.txt")
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fo:
            fo.write("".join(p + "\n" for p in pws))
        try:
            cur = self.sab("get_config", section="misc", keyword="password_file")["config"]["misc"].get("password_file")
            if cur != "/config/passwords.txt":
                self.sab("set_config", section="misc", keyword="password_file", value="/config/passwords.txt")
        except Exception:
            pass

    # ------------------------------------------------ SABnzbd
    def sab_key(self):
        try:
            mt = self.sab_ini.stat().st_mtime
        except OSError:
            return ""
        if self._sab_key[0] != mt:
            m = re.search(r'^api_key\s*=\s*"?([0-9a-fA-F]+)', self.sab_ini.read_text(errors="replace"), re.M)
            self._sab_key = (mt, m.group(1) if m else "")
        return self._sab_key[1]

    def sab(self, mode, data=None, headers=None, **params):
        key = self.sab_key()
        if not key:
            raise RuntimeError("SABnzbd-API-Key nicht gefunden")
        url = f"{self.sab_url}/api?" + urlencode({"apikey": key, "output": "json", "mode": mode, **params})
        return _http(url, data=data, headers=headers, timeout=15 if data else 6)

    def sab_status(self):
        try:
            q = self.sab("queue", limit=50)["queue"]
            h = self.sab("history", limit=15)["history"]
        except Exception:
            return {"online": False}
        return {
            "online": True, "status": q.get("status"), "paused": bool(q.get("paused")), "limit": int(float(q.get("speedlimit_abs") or 0)),
            "speed": float(q.get("kbpersec") or 0) * 1024, "timeleft": q.get("timeleft"), "sizeleft": q.get("sizeleft"),
            "queue": [{
                "id": s["nzo_id"], "name": s.get("filename"), "percent": float(s.get("percentage") or 0),
                "mb": float(s.get("mb") or 0), "mbleft": float(s.get("mbleft") or 0), "status": s.get("status"),
                "timeleft": s.get("timeleft"),
            } for s in q.get("slots", [])],
            "history": [{
                "id": s["nzo_id"], "name": s.get("name"), "status": s.get("status"), "bytes": s.get("bytes"),
                "done": s.get("completed"), "error": s.get("fail_message") or "",
                "password": s.get("status") == "Failed" and bool(PW_HINT.search(s.get("fail_message") or "")),
                "path": self.to_host(self.sab_name, s.get("storage") or ""),
            } for s in h.get("slots", [])],
        }

    def sab_action(self, act, data):
        sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("id", "")))     # neue SABnzbd-IDs sind UUIDs mit Bindestrichen
        if act in ("pause", "resume"):
            return self.sab(act)
        if act == "limit":          # Geschwindigkeit drosseln (Bytes/s, 0 = unbegrenzt)
            bps = max(0, int(data.get("bps") or 0))
            return self.sab("config", name="speedlimit", value=f"{max(bps // 1024, 10)}K" if bps else "0")
        if act == "add":
            url = str(data.get("url", "")).strip()
            if not re.match(r"^https?://", url):
                raise ValueError("Bitte einen NZB-Link (http/https) angeben")
            pw = self.clean_pw(data.get("password"), required=False)
            return self.sab("addurl", name=url, **({"password": pw} if pw else {}))
        if act == "retry" and sid:     # fehlgeschlagen (z. B. Passwort fehlte) → mit Passwort nochmal entpacken
            pw = self.clean_pw(data.get("password"))
            self.pw_action("add", {"password": pw})
            return self.sab("retry", value=sid, password=pw)
        if act in ("delete", "pause_item", "resume_item") and sid:
            name = {"delete": "delete", "pause_item": "pause", "resume_item": "resume"}[act]
            return self.sab("queue", name=name, value=sid, del_files=1)
        if act == "history_delete" and sid:     # nur aus dem Verlauf, Dateien bleiben
            return self.sab("history", name="delete", value=sid)
        if act == "history_clear":     # ganzer Verlauf (fertig + fehlgeschlagen), Dateien bleiben
            return self.sab("history", name="delete", value="all")
        raise ValueError("Unbekannte Aktion")

    def sab_servers(self):
        try:
            srv = (self.sab("get_config", section="servers").get("config") or {}).get("servers") or []    # frisch installiert: noch keiner
        except Exception:
            return {"online": False}
        return {"online": True, "servers": [{
            "name": x["name"], "host": x.get("host"), "port": x.get("port"), "ssl": bool(x.get("ssl")), "user": x.get("username"),
            "connections": x.get("connections"), "enabled": bool(x.get("enable")), "priority": x.get("priority", 0),
            "optional": bool(x.get("optional")), "expires": x.get("expire_date") or "",
        } for x in srv]}

    @staticmethod
    def _server_params(data):
        host = str(data.get("host", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            raise ValueError("Bitte einen gültigen Server (z. B. news.anbieter.de) angeben")
        port, conns = int(data.get("port") or 563), int(data.get("connections") or 20)
        if not (0 < port < 65536 and 0 < conns <= 100):
            raise ValueError("Port oder Verbindungen ungültig")
        p = {"host": host, "port": port, "ssl": int(bool(data.get("ssl", True))), "connections": conns,
             "username": str(data.get("user", "")).strip()}
        if data.get("password"):        # leer = altes Passwort behalten
            p["password"] = str(data["password"])
        return p

    def sab_server(self, act, data):
        name = str(data.get("name", "")).strip()
        if act == "test":
            p = self._server_params(data)
            p.setdefault("password", "**********")      # Maske = gespeichertes Passwort von „server“ verwenden
            r = self.sab("config", name="test_server", server=name or p["host"], **p).get("value", {})
            return {"ok": bool(r.get("result")), "message": r.get("message", "")}
        if act == "save":
            p = self._server_params(data)
            if not name:
                name = p["host"]
                if any(x["name"] == name for x in self.sab_servers().get("servers", [])):
                    raise ValueError("Diesen Server gibt es schon – bitte dort „Bearbeiten“")
                if "password" not in p:
                    raise ValueError("Bitte das Passwort angeben")
            return self.sab("set_config", section="servers", keyword=name, enable=int(bool(data.get("enabled", True))), **p)
        if not name:
            raise ValueError("Kein Server gewählt")
        if act in ("enable", "disable"):
            return self.sab("set_config", section="servers", keyword=name, enable=int(act == "enable"))
        if act == "delete":
            return self.sab("del_config", section="servers", keyword=name)
        raise ValueError("Unbekannte Aktion")

    def sab_add_file(self, name, raw):
        name = re.sub(r"[^\w.\- ()\[\]]", "_", name or "upload.nzb")[:150]
        if not name.lower().endswith(".nzb"):
            raise ValueError("Bitte eine .nzb-Datei wählen")
        b = "nma" + secrets.token_hex(8)
        body = (f"--{b}\r\nContent-Disposition: form-data; name=\"name\"; filename=\"{name}\"\r\n"
                f"Content-Type: application/x-nzb\r\n\r\n").encode() + raw + f"\r\n--{b}--\r\n".encode()
        return self.sab("addfile", data=body, headers={"Content-Type": f"multipart/form-data; boundary={b}"})

    # ------------------------------------------------ Fertige Downloads
    def done_dirs(self):
        """Ordner, in denen fertige Downloads landen (aus SABnzbd- und JDownloader-Einstellungen)."""
        dirs = []
        try:
            m = re.search(r'^complete_dir\s*=\s*"?([^"\n]+)', self.sab_ini.read_text(errors="replace"), re.M)
            if m:
                dirs.append(self.to_host(self.sab_name, m.group(1).strip()))
        except OSError:
            pass
        dirs.append(self.to_host(self.jd_name, "/output"))
        out = []
        for d in dirs:
            if d and os.path.isdir(d) and d not in out:
                out.append(d)
        return out

    def finished(self):
        items = []
        for d in self.done_dirs():
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith(".") or e.name in ("incomplete", "JDownloader") or e.name.endswith(".nzb"):
                        continue
                    size, videos = 0, 0
                    if e.is_dir(follow_symlinks=False):
                        for root, _, files in os.walk(e.path):
                            for f in files:
                                try:
                                    fs = os.path.getsize(os.path.join(root, f))
                                except OSError:
                                    continue
                                size += fs
                                videos += real_video(os.path.relpath(os.path.join(root, f), e.path), fs)
                    elif e.is_file():
                        size, videos = e.stat().st_size, int(real_video(e.name, e.stat().st_size))
                    else:
                        continue
                    items.append({"name": e.name, "path": e.path, "dir": e.is_dir(), "size": size, "videos": videos,
                                  "mtime": e.stat().st_mtime, "base": d})
        return self.group_series(sorted(self.group_episodes(items), key=lambda i: -i["mtime"]))

    @classmethod
    def group_episodes(cls, items):
        """Einzeln geladene Folgen (je ein Ordner/eine Datei, z. B. „Serie.S01E04…“) derselben Serie und Staffel
        zu EINEM Eintrag zusammenfassen – dann lässt sich die ganze Staffel auf einmal einsortieren."""
        groups, out = {}, []
        for it in items:
            p = cls._parse(re.sub(r"\.(mkv|mp4|avi|m4v)$", "", it["name"], flags=re.I))
            key = (it["base"], re.sub(r"[^a-z0-9äöüß]+", "", p["title"].lower()), p["se"][0]) if p["se"] and p["title"] else None
            (groups.setdefault(key, []) if key else out).append(it)
        for (_, _, season), members in groups.items():
            if len(members) == 1:
                out += members
                continue
            members.sort(key=lambda m: cls._parse(m["name"])["se"] or (0, 0))
            first = cls._parse(members[0]["name"])
            eps = [cls._parse(m["name"])["se"][1] for m in members]
            out.append({"name": f"{first['title']} S{season:02d}", "path": members[0]["path"], "paths": [m["path"] for m in members],
                        "dir": True, "group": True, "episodes": ["E%02d" % e for e in eps],
                        "size": sum(m["size"] for m in members), "videos": sum(m["videos"] for m in members),
                        "mtime": max(m["mtime"] for m in members), "base": members[0]["base"]})
        return out

    @staticmethod
    def _nkey(t):
        t = t.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
        return re.sub(r"[^a-z0-9]+", "", re.sub(r"\s*\(\d{4}\)\s*$", "", t))

    def jf_series_names(self):
        """Serien in Jellyfin: normalisierter Name UND Originaltitel → Jellyfin-ID (5 Min. gemerkt). So erkennt bob,
        dass „Slow Horses“ und „Slow Horses Ein Fall fuer Jackson Lamb“ dieselbe Serie sind."""
        t, data = getattr(self, "_jf_names", (0, {}))
        if time.time() - t > 300:
            data = {}
            try:
                for x in self.jf("/Items?Recursive=true&IncludeItemTypes=Series&CollapseBoxSetItems=false&Fields=OriginalTitle&EnableImages=false")["Items"]:
                    for n in (x.get("Name"), x.get("OriginalTitle")):
                        if n:
                            data.setdefault(self._nkey(n), x["Id"])
            except Exception:
                pass
            self._jf_names = (time.time(), data)
        return data

    def group_series(self, items):
        """Mehrere Staffel-/Folgen-Karten DERSELBEN Serie (auch unter verschiedenen Release-Namen) zusätzlich zu EINER
        Karte „ganze Serie“ zusammenfassen. Die Einzelkarten bleiben (markiert mit in_series) zum Aufklappen erhalten.
        Gleiche Serie = gleicher Name oder laut Jellyfin dieselbe Serie (deutscher/Originaltitel) – nie bloß ähnlich."""
        names = self.jf_series_names()
        series = {}
        for it in items:
            p = self._parse(re.sub(r"\.(mkv|mp4|avi|m4v)$", "", it["name"], flags=re.I))
            if not (p["title"] and (p["se"] or re.search(r"\bS\d{1,3}\b", it["name"]))):
                continue
            if it["size"] < 100 * 2**20 or re.search(r"(^|[._ -])sample([._ -]|$)", it["name"], re.I):
                continue        # nur ein Vorschau-Schnipsel / abgebrochener Download – nicht in „ganze Serie“
            n = self._nkey(p["title"])
            key = names.get(n) or names.get(re.sub(r"(19|20)\d{2}$", "", n)) or n
            season = p["se"][0] if p["se"] else int(re.search(r"\bS(\d{1,3})\b", it["name"]).group(1))
            series.setdefault(key, []).append((it, p["title"], season))
        out, done = [], set()
        for it in items:
            grp = next((g for g in series.values() if len(g) > 1 and any(m[0] is it for m in g)), None)
            if grp and id(grp) not in done:
                done.add(id(grp))
                per = {}
                for m, _, season in grp:
                    per.setdefault(season, []).extend(m.get("paths") or [m["path"]])
                    m["in_series"] = True
                paths = [x for m, _, _ in grp for x in (m.get("paths") or [m["path"]])]
                title = min((t for _, t, _ in grp), key=len)        # kürzester Name, z. B. „Slow Horses“
                out.append({"name": title, "path": grp[0][0]["path"], "paths": paths, "dir": True, "group": True, "series": True,
                            "episodes": [f"S{s:02d} · {len(v)}" for s, v in sorted(per.items())], "seasons": len(per),
                            "size": sum(m["size"] for m, _, _ in grp), "videos": sum(m["videos"] for m, _, _ in grp),
                            "mtime": max(m["mtime"] for m, _, _ in grp), "base": grp[0][0]["base"],
                            "members": [m["path"] for m, _, _ in grp]})
            out.append(it)
        return out

    # ------------------------------------------------ Jellyfin-Bibliotheken als Ziele
    def libraries(self):
        if not self.jf_key:
            return []
        try:
            req = urllib.request.Request(f"{self.jf_url}/Library/VirtualFolders", headers=self.jf_auth(self.jf_key))
            with urllib.request.urlopen(req, timeout=6) as r:
                folders = json.load(r)
        except Exception:
            return []
        libs = []
        for f in folders:
            kind = {"movies": "movie", "tvshows": "tv"}.get(f.get("CollectionType"))
            if not kind:
                continue
            locs = []
            for loc in dict.fromkeys(f.get("Locations", [])):
                host = self.to_host(self.jf_name, loc)
                if host and os.path.isdir(host) and inside(host, self.media_root):
                    try:
                        free = shutil.disk_usage(host).free
                    except OSError:
                        continue
                    drive = host[len(self.media_root):].strip("/").split("/")[0]
                    locs.append({"path": host, "drive": drive, "free": free})
            if locs:
                libs.append({"name": f.get("Name"), "kind": kind, "locations": sorted(locs, key=lambda l: -l["free"])})
        return sorted(libs, key=lambda l: (l["kind"], l["name"].lower()))

    # ------------------------------------------------ FileBot
    def license(self):
        p = self.fb_data / "filebot" / "license.txt"
        try:
            t = p.read_text(errors="replace")
        except OSError:
            return {"ok": False}
        until = re.search(r"Valid-Until:\s*(\S+)", t)
        order = re.search(r"Order:\s*(\S+)", t)
        try:
            ok = not until or date.fromisoformat(until.group(1)[:10]) >= date.today()
        except ValueError:
            ok = True
        if self._fb_bad and self._fb_bad == p.stat().st_mtime:
            ok = False
        return {"ok": ok, "until": until.group(1) if until else None, "order": order.group(1) if order else None}

    def engine(self):
        """Wer erkennt die Titel? FileBot mit gültiger Lizenz, sonst bob selbst mit dem TMDB-Schlüssel, sonst niemand (None)."""
        if self.license()["ok"] and shutil.which("docker"):
            return "filebot"
        return "tmdb" if self.tmdb and self.tmdb.ok else None

    @property
    def namer(self):
        if getattr(self, "_namer", None) is None or self._namer.tmdb is not self.tmdb:
            self._namer = namer.Namer(self.tmdb, real_video)
        return self._namer

    def fb_cmd(self, *args):
        self.fb_data.mkdir(parents=True, exist_ok=True)      # sonst legt Docker den Ordner als root an
        # Medienordner + Download-Ordner, falls die woanders liegen (z. B. ~/Downloads)
        dirs = [self.media_root] if os.path.isdir(self.media_root) else []
        dirs += [d for d in self.done_dirs() if not any(inside(d, x) for x in dirs)]
        vols = [x for d in dirs for x in ("-v", f"{d}:{d}")]
        return ["docker", "run", "--rm", "-e", f"PUID={os.getuid()}", "-e", f"PGID={os.getgid()}",
                "-v", f"{self.fb_data}:/data", *vols, self.fb_image, *args]

    def save_license(self, text):
        text = str(text or "").strip()
        if not text.startswith("-----BEGIN PGP SIGNED MESSAGE-----") or "FileBot" not in text or len(text) > 20000:
            raise ValueError("Das sieht nicht wie eine FileBot-Lizenz (.psm) aus")
        self.fb_data.mkdir(parents=True, exist_ok=True)
        f = self.fb_data / "license.psm"
        f.touch(mode=0o600)
        f.write_text(text + "\n")
        return self.fb_cmd("--license", "/data/license.psm")

    def check_rename(self, src, dest, kind):
        """Prüft Quelle(n) (fertige Downloads – bei Serien auch mehrere Folgen-Ordner auf einmal) und Ziel
        (Ordner einer Jellyfin-Bibliothek) streng. Liefert die Quellen immer als Liste."""
        if kind not in FORMATS:
            raise ValueError("Bitte Film oder Serie wählen")
        srcs = []
        for one in (src if isinstance(src, list) else [src])[:200]:
            one = os.path.realpath(str(one or ""))
            if not any(inside(one, d) and one != d for d in map(os.path.realpath, self.done_dirs())) or not os.path.exists(one):
                raise ValueError("Quelle liegt nicht in einem Download-Ordner")
            if one not in srcs:
                srcs.append(one)
        if not srcs:
            raise ValueError("Keine Quelle angegeben")
        allowed = {l["path"] for lib in self.libraries() if lib["kind"] == kind for l in lib["locations"]}
        if dest is None and allowed:        # automatische Wahl: erstmal irgendein gültiges Ziel für den Probelauf
            return srcs, sorted(allowed)[0]
        if dest not in allowed:
            raise ValueError("Ziel ist kein Ordner einer passenden Jellyfin-Bibliothek")
        return srcs, dest

    @staticmethod
    def norm(name):
        """Vergleichsform eines Serien-Namens: ohne Jahr in Klammern, Groß/Klein, Sonderzeichen, Artikel-Varianten."""
        n = re.sub(r"\s*\(\d{4}\)\s*$", "", name).lower()
        n = n.replace("’", "'").replace("&", "und")
        return re.sub(r"[^a-z0-9äöüß]+", "", n)

    def find_series(self, name):
        """Sucht in ALLEN Serien-Bibliotheken auf allen Platten nach einem Ordner dieser Serie."""
        want, hits = self.norm(name), []
        for lib in self.libraries():
            if lib["kind"] != "tv":
                continue
            for loc in lib["locations"]:
                try:
                    with os.scandir(loc["path"]) as it:
                        for e in it:
                            if e.is_dir() and self.norm(e.name) == want:
                                hits.append({"lib": lib["name"], "drive": loc["drive"], "location": loc["path"],
                                             "folder": e.name, "path": e.path})
                except OSError:
                    continue
        return hits

    def tv_folder(self, path):
        """Vom Nutzer gewählter vorhandener Serien-Ordner („Dorthin einsortieren“) – muss direkt in einer Serien-Bibliothek liegen."""
        path = os.path.realpath(str(path or ""))
        for lib in self.libraries():
            if lib["kind"] != "tv":
                continue
            for loc in lib["locations"]:
                if os.path.dirname(path) == loc["path"] and os.path.isdir(path):
                    return {"lib": lib["name"], "drive": loc["drive"], "location": loc["path"],
                            "folder": os.path.basename(path), "path": path, "chosen": True}
        raise ValueError("Ordner liegt nicht in einer Serien-Bibliothek")

    def find_similar(self, names, skip=(), season=None):
        """Ähnlich heißende Serien-Ordner (Teil-Name oder fast gleich) – Sicherheitsnetz, bevor ein NEUER Ordner entsteht.
        z. B. „FBI“ ↔ „FBI Special Crime Unit“, „Die Bergretter“ ↔ „Bergretter“."""
        want = {self.norm(n) for n in names if n and len(self.norm(n)) >= 3}
        if not want:
            return []
        out = []
        for lib in self.libraries():
            if lib["kind"] != "tv":
                continue
            for loc in lib["locations"]:
                try:
                    with os.scandir(loc["path"]) as it:
                        for e in it:
                            if not e.is_dir() or e.path in skip:
                                continue
                            n = self.norm(e.name)
                            if not n or n in want:
                                continue
                            score = max((min(len(w), len(n)) / max(len(w), len(n)) + 1 if (w in n or n in w) and min(len(w), len(n)) >= 3
                                         else difflib.SequenceMatcher(None, w, n).ratio()) for w in want)
                            if score >= 0.82:
                                has = season is not None and os.path.isdir(os.path.join(e.path, f"Staffel {season}"))
                                out.append({"has_season": has, "lib": lib["name"], "drive": loc["drive"], "location": loc["path"], "folder": e.name,
                                            "path": e.path, "score": score,
                                            "seasons": sum(1 for x in os.listdir(e.path) if x.startswith("Staffel "))})
                except OSError:
                    continue
        return sorted(out, key=lambda h: (not h["has_season"], -h["score"]))[:5]     # mit dieser Staffel zuerst

    def find_series_id(self, tmdb, season=None):
        """Serie über die TMDB-ID aus Jellyfin finden – unabhängig vom Ordnernamen
        („FBI“ liegt als „FBI Special Crime Unit“ auf einer anderen Platte). Ordner mit der passenden Staffel zuerst."""
        if not str(tmdb or "").isdigit():
            return []
        locs = {loc["path"]: (lib, loc) for lib in self.libraries() if lib["kind"] == "tv" for loc in lib["locations"]}
        hits = []
        for path, v in self.jf_series().items():
            if v.get("tmdb") != str(tmdb) or os.path.dirname(path) not in locs or not os.path.isdir(path):
                continue
            lib, loc = locs[os.path.dirname(path)]
            hits.append({"lib": lib["name"], "drive": loc["drive"], "location": loc["path"],
                         "folder": os.path.basename(path), "path": path, "by_id": True})

        def rank(h):
            has = season is not None and os.path.isdir(os.path.join(h["path"], f"Staffel {season}"))
            try:
                mt = os.stat(h["path"]).st_mtime
            except OSError:
                mt = 0
            return (not has, -mt)
        return sorted(hits, key=rank)

    def jf_series(self):
        """Serien in Jellyfin (Host-Pfad → TMDB-ID/Jahr), 5 Minuten zwischengespeichert."""
        t, data = getattr(self, "_jf_series", (0, {}))
        if time.time() - t > 300:
            data = {}
            try:
                for x in self.jf("/Items?Recursive=true&IncludeItemTypes=Series&CollapseBoxSetItems=false&Fields=Path,ProviderIds,ProductionYear")["Items"]:
                    host = self.to_host(self.jf_name, x.get("Path") or "")
                    if host:
                        data[host] = {"tmdb": str((x.get("ProviderIds") or {}).get("Tmdb") or ""), "year": str(x.get("ProductionYear") or "")}
            except Exception:
                pass
            self._jf_series = (time.time(), data)
        return data

    def _series_year(self, hit):
        m = re.search(r"\((\d{4})\)$", hit["folder"])
        return m.group(1) if m else self.jf_series().get(hit["path"], {}).get("year", "")

    def same_series(self, hit, meta):
        """Ist der vorhandene Ordner wirklich DIESE Serie? Erst TMDB-ID (aus Jellyfin), sonst Jahr im Ordnernamen."""
        j = self.jf_series().get(hit["path"], {})
        if j.get("tmdb") and meta.get("id"):
            return j["tmdb"] == meta["id"]
        y = re.search(r"\((\d{4})\)$", hit["folder"])
        if y and meta.get("y"):
            return y.group(1) == meta["y"]
        if j.get("year") and meta.get("y"):
            return abs(int(j["year"]) - int(meta["y"])) <= 1
        return True     # nichts bekannt → wie bisher nach Namen

    def rename_cmd(self, src, dest, kind, action, fmt=None, query=None, flt=None):
        # Ohne -non-strict: FileBot benennt nur um, wenn es sich sicher ist. flt = Auswahl bei gleichnamigen Titeln (Jahr/ID)
        return self.fb_cmd("-rename", *(src if isinstance(src, list) else [src]), "-r", "--db", DBS[kind], "--lang", "de", *(["--q", query] if query else []),
                           *(["--filter", flt] if flt else []),
                           "--action", action, "--conflict", "skip", "--output", dest, "--format", fmt or FORMATS[kind],
                           "--file-filter", FILE_FILTER)

    def _test(self, src, dest, kind, fmt=None, query=None, flt=None):
        eng = self.engine()
        if not eng:
            raise ValueError("Zum Erkennen der Titel fehlt ein TMDB-Schlüssel (kostenlos) oder eine FileBot-Lizenz")
        if eng == "tmdb":
            try:
                return self.namer.test(src, dest, kind, (fmt or FORMATS[kind]).replace(DASH, ""), query, flt)
            except (RuntimeError, OSError) as e:
                raise ValueError(f"TheMovieDB antwortet nicht richtig: {e}") from None
        p = subprocess.run(self.rename_cmd(src, dest, kind, "test", fmt, query, flt), capture_output=True, text=True, timeout=300)
        out = (p.stdout + p.stderr).splitlines()
        if BAD_LICENSE.search(p.stdout + p.stderr) and self.tmdb and self.tmdb.ok:
            # FileBot lehnt die Lizenz ab (z. B. Uhr/Datei) → merken und selbst erkennen
            self._fb_bad = (self.fb_data / "filebot" / "license.txt").stat().st_mtime
            return self._test(src, dest, kind, fmt, query, flt)
        # Übersprungene (Ziel gibt es schon) gehören dazu, mit „exists“ markiert – sonst wirken sie wie „nicht gefunden“
        return out, [{"from": m.group(2), "to": m.group(3)} for m in map(FB_LINE.match, out) if m] + \
                    [{"from": m.group(1), "to": m.group(2), "exists": True} for m in map(FB_SKIP.match, out) if m]

    # ------------------------------------------------ Ist FileBot sich sicher?
    @staticmethod
    def _words(s):
        s = s.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss").replace("’", "'")
        s = re.sub(r"'", "", s)
        return [w for w in re.split(r"[^a-z0-9]+", s) if w and w not in ("der", "die", "das", "the", "a", "an", "und", "and")]

    @classmethod
    def source_info(cls, path):
        """Titel, Jahr, Staffel/Folge aus dem Release-Namen; fehlt etwas im Dateinamen, hilft der Ordnername aus."""
        f = cls._parse(os.path.splitext(os.path.basename(path))[0])
        d = cls._parse(os.path.basename(os.path.dirname(path)))
        cryptic = not re.search(r"[ ._-]", os.path.splitext(os.path.basename(path))[0]) and not f["year"] and not f["se"]
        return {"title": d["title"] if cryptic or not f["title"] else f["title"],
                "year": f["year"] or d["year"], "se": f["se"] or d["se"]}

    @staticmethod
    def _parse(name):
        se, p = namer.episodes(name), namer.split_name(name)
        return {"title": p["title"], "year": p["year"], "se": (se[0], se[1][0]) if se else None}

    def _similar(self, a, names):
        wa = self._words(a)
        if not wa:
            return True
        for n in names:
            wb = self._words(n)
            if not wb:
                continue
            if set(wa) <= set(wb) or set(wb) <= set(wa):
                return True
            if difflib.SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio() >= 0.75:
                return True
        return False

    def probe(self, src, dest, kind, query, flt=None, moves=()):
        """Zweiter, schneller Lauf (FileBot-Cache): liefert pro Quelldatei Titel, Original, Jahr/Folge, Genres, Sprache, Schauspieler."""
        if self.engine() == "tmdb":
            try:
                return self.namer.probe(moves, kind)
            except (RuntimeError, OSError) as e:
                raise ValueError(f"TheMovieDB antwortet nicht richtig: {e}") from None
        _, pm = self._test(src, dest, kind, PROBE[kind], query, flt)
        info = {}
        for m in pm:
            f = (m["to"][len(dest) + 1:].split("/")[0].split("§") + [""] * 8)[:8]
            info[m["from"]] = {"n": f[0], "primary": f[1], "third": f[2], "genres": [g for g in f[3].split(",") if g],
                               "lang": f[4], "actors": [x for x in f[5].split(";") if x], "id": f[6], "y": f[7]}
        return info

    def check_matches(self, src, kind, query, moves, info, flt=None):
        """Eigene Plausibilitätsprüfung nach der Zuordnung. Liefert Liste [{file, reason}] der unsicheren Dateien."""
        own = self.engine() == "tmdb"
        videos = [v for one in (src if isinstance(src, list) else [src])
                  for v in ([os.path.join(r, f) for r, _, fs in os.walk(one) for f in fs
                             if real_video(os.path.join(os.path.relpath(r, one), f), os.path.getsize(os.path.join(r, f)))]
                            if os.path.isdir(one) else [one])]
        matched = {m["from"]: m["to"] for m in moves}
        unsure = [{"file": os.path.basename(v), "reason": (own and self.namer.why.get(v)) or "Dazu wurde nichts Sicheres gefunden"} for v in videos if v not in matched]
        if not moves:
            return unsure
        for f, to in matched.items():
            if not VIDEO.search(f):
                continue                    # Untertitel folgen ihrem Video
            got = info.get(f)
            src_i = self.source_info(f)
            name = os.path.basename(f)
            if not got:
                unsure.append({"file": name, "reason": "Zuordnung ließ sich nicht prüfen", "to": os.path.basename(to)})
                continue
            n, primary, third = got["n"], got["primary"], got["third"]
            match = {"to": os.path.basename(to), "title": n, "original": primary, ("year" if kind == "movie" else "episode"): third}
            if kind == "movie":
                if src_i["year"] and third.isdigit() and abs(int(third) - src_i["year"]) > 1:
                    unsure.append({"file": name, "reason": f"Jahr passt nicht: Datei {src_i['year']}, gefunden {n} ({third})", **match})
                    continue
            elif src_i["se"]:
                want = "S%02dE%02d" % src_i["se"]
                if not third.upper().startswith(want):
                    unsure.append({"file": name, "reason": f"Folge passt nicht: Datei {want}, gefunden {third}", **match})
                    continue
                if own and not query and not flt and src_i["year"] and got["y"].isdigit() and abs(int(got["y"]) - src_i["year"]) > 1:
                    unsure.append({"file": name, "reason": f"Jahr passt nicht: Datei {src_i['year']}, gefunden {n} ({got['y']})", **match})
                    continue
            if not query and not self._similar(src_i["title"], [n, primary, got.get("aka") or ""]):
                unsure.append({"file": name, "reason": f"Titel passt nicht sicher: „{src_i['title']}“ ↔ „{n}“", **match})
        return unsure

    def choose_library(self, kind, meta):
        """Vorschlag: Filme ab einem Jahr mit eigener Bibliothek (FILME 2024/2025/2026) dorthin, sonst nach Genre.
        Serien: Anime/Kinder/normal. Liefert (Bibliothek, Begründung) oder (None, Grund)."""
        libs = [l for l in self.libraries() if l["kind"] == kind]
        find = lambda key: next((l for l in libs if key in l["name"].upper()), None)
        genres, lang = set(meta.get("genres", [])), meta.get("lang", "")
        if kind == "tv":
            if "Animation" in genres and lang == "ja" and find("ANIME"):
                return find("ANIME"), "Anime (Animation, japanisch)"
            if genres & {"Kids", "Kinder", "Familie", "Family", "Animation"} and find("KINDER"):
                return find("KINDER"), f"Kinder/Animation ({', '.join(sorted(genres))})"
            plain = next((l for l in libs if l["name"].upper() == "SERIEN"), None) or \
                next((l for l in libs if not re.search(r"ANIME|KINDER", l["name"].upper())), None)
            return plain, "Serie"
        if len(libs) == 1:          # nur eine Film-Bibliothek → keine Frage
            return libs[0], "einzige Film-Bibliothek"
        year = meta.get("third", "")
        if year.isdigit():
            lib = next((l for l in libs if re.search(rf"(?<!\d){year}(?!\d)", l["name"])), None)
            if lib:
                return lib, f"Jahr {year} → eigene Jahres-Bibliothek"
        if {"Bud Spencer", "Terence Hill"} & set(meta.get("actors", [])) and find("BUD SPENCER"):
            return find("BUD SPENCER"), "mit Bud Spencer / Terence Hill"
        if "Animation" in genres:
            if lang == "ja" and find("ANIME"):
                return find("ANIME"), "Anime (Animation, japanisch)"
            if find("KINDER"):
                return find("KINDER"), "Animation → Kinderfilm"
        if "Familie" in genres and find("KINDER") and not genres & {"Horror", "Thriller", "Krimi"}:
            return find("KINDER"), "Familienfilm → Kinderfilm"
        for key in ("WESTERN", "HORROR"):           # eindeutige Genres haben Vorrang
            wanted = next(w for w, k in GENRE_LIBS if k == key)
            if genres & wanted and find(key):
                return find(key), f"Genre: {', '.join(meta.get('genres', []))}"
        for g in meta.get("genres", []):            # sonst zählt die Reihenfolge von TheMovieDB (Hauptgenre zuerst)
            for wanted, key in GENRE_LIBS:
                if g in wanted and find(key):
                    return find(key), f"Genre: {', '.join(meta.get('genres', []))}"
        return None, f"kein passendes Genre ({', '.join(meta.get('genres', [])) or 'unbekannt'}) – bitte selbst wählen"

    def find_movie(self, stem):
        """Gibt es den Film (gleicher Titel + Jahr) schon in irgendeiner Film-Bibliothek auf irgendeiner Platte?"""
        want, hits = self.norm(stem) + (re.search(r"\((\d{4})\)", stem).group(1) if re.search(r"\((\d{4})\)", stem) else ""), []
        for lib in self.libraries():
            if lib["kind"] != "movie":
                continue
            for loc in lib["locations"]:
                try:
                    with os.scandir(loc["path"]) as it:
                        for e in it:
                            base = os.path.splitext(e.name)[0] if e.is_file() else e.name
                            y = re.search(r"\((\d{4})\)", base)
                            if (e.is_file() and VIDEO.search(e.name) or e.is_dir()) and self.norm(base) + (y.group(1) if y else "") == want:
                                hits.append({"lib": lib["name"], "drive": loc["drive"], "path": e.path,
                                             "size": e.stat().st_size if e.is_file() else None})
                except OSError:
                    continue
        return hits

    def claude_check(self, kind, release, unsure):
        """Fragt Claude Code (headless, ohne Werkzeuge) nach einer Einschätzung. Liefert {"items": [...]} oder {"error": ...}."""
        cases = []
        for u in unsure[:30]:
            c = {"datei": u["file"], "bedenken": u["reason"]}
            if u.get("to"):
                c["zugeordnet_als"] = u["to"]
                c["titel_de"], c["originaltitel"] = u.get("title"), u.get("original")
                c["jahr" if kind == "movie" else "folge"] = u.get("year") or u.get("episode")
            else:
                c["zugeordnet_als"] = None
            cases.append(c)
        prompt = (
            f"Du prüfst für einen Heim-Medienserver (Jellyfin), ob FileBot {'Filme' if kind == 'movie' else 'Serienfolgen'} richtig erkannt hat. "
            f"Download-Ordner: {release!r}. Fälle (JSON):\n{json.dumps(cases, ensure_ascii=False)}\n\n"
            "Regeln: ok=true NUR wenn du sicher bist, dass die Zuordnung stimmt (deutscher Titel und Originaltitel dürfen sich unterscheiden; "
            "Jahr ±1 ist ok; bei Serien muss Staffel/Folge passen). Im Zweifel ok=false. Fälle ohne Zuordnung sind immer ok=false. "
            "reason: ein kurzer deutscher Satz. suggest: bei ok=false der richtige Suchtitel mit Jahr (z. B. 'Ice Age 2002'), sonst leer. "
            "file muss exakt dem Feld 'datei' entsprechen."
        )
        schema = {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
            "type": "object", "required": ["file", "ok", "reason"],
            "properties": {"file": {"type": "string"}, "ok": {"type": "boolean"}, "reason": {"type": "string"}, "suggest": {"type": "string"}}}}}}
        self.claude_dir.mkdir(parents=True, exist_ok=True)
        try:
            p = subprocess.run([self.claude_bin, "-p", prompt, "--tools", "", "--strict-mcp-config", "--no-session-persistence",
                                "--model", self.claude_model, "--output-format", "json", "--json-schema", json.dumps(schema)],
                               capture_output=True, text=True, timeout=180, cwd=self.claude_dir, stdin=subprocess.DEVNULL)
            d = json.loads(p.stdout or "{}")
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {"error": f"Claude nicht erreichbar ({e.__class__.__name__})"}
        if d.get("is_error") or not isinstance(d.get("structured_output"), dict):
            msg = str(d.get("result") or p.stderr or "keine Antwort")[:200]
            return {"error": f"Claude: {msg}"}
        return {"items": d["structured_output"].get("items", [])}

    def best_location(self, lib):
        return lib["locations"][0]["path"]       # Platte mit dem meisten freien Platz

    def stage_reporter(self, token):
        """Merkt sich, woran die Vorschau gerade arbeitet – das Dashboard fragt es für den Ladebildschirm ab."""
        token = str(token or "")
        if not re.fullmatch(r"[0-9a-f]{8,32}", token):
            return lambda key, text: None
        self.stages = {k: v for k, v in self.stages.items() if time.time() - v["t"] < 900}
        steps = []

        def stage(key, text):
            if key not in steps:
                steps.append(key)
            self.stages[token] = {"t": time.time(), "key": key, "text": text, "steps": list(steps)}
        return stage

    def preview(self, src, dest, kind, query=None, auto=False, pick=None, stage=lambda key, text: None, into=None):
        src, dest = self.check_rename(src, None if auto else dest, kind)
        query = (str(query).strip()[:200] or None) if query else None
        # Jahr gehört in den Filter, nicht in die Suche („Die Schatzinsel 2026“ → Suche „Die Schatzinsel“, nur Treffer von 2026)
        year = None
        if query:
            m = re.match(r"^(.*?)[\s(]*((?:19|20)\d\d)\)?$", query)
            if m and m.group(1).strip():
                query, year = m.group(1).strip(), m.group(2)
        year = year or self._parse(os.path.basename(src[0]))["year"]
        flt = f"id in [{int(pick)}]" if pick else None
        own = self.engine() == "tmdb"
        stage("search", f"{'bob' if own else 'FileBot'} sucht den Titel bei TheMovieDB …")
        out, moves = self._test(src, dest, kind, None, query, flt)
        candidates, autopick = [], None
        if not moves and AMBIGUOUS.search("\n".join(out)):
            if not flt and year:            # mehrere gleichnamige Titel → das Jahr aus dem Namen entscheidet
                stage("search", f"Mehrere Titel mit diesem Namen – nehme den von {year} …")
                flt = f"y == {year}"
                out, moves = self._test(src, dest, kind, None, query, flt)
            if not moves:                   # immer noch mehrdeutig → Auswahl anbieten
                candidates = [{"id": int(m.group(2)), "name": m.group(1), "info": m.group(3)}
                              for m in CANDIDATE.finditer("\n".join(out))]
                candidates = list({c["id"]: c for c in candidates}.values())
                want = self.norm(query or self.source_info(src[0] if os.path.isfile(src[0]) else os.path.join(src[0], "x"))["title"])
                for c in candidates:
                    c["match"] = bool(want) and self.norm(c["name"]) == want
                    c["info"], *marks = c["info"].split("§")        # Zusatz der eigenen Erkennung: Titel passt genau / bekanntester
                    c["exact"], c["top"] = "exact" in marks, "top" in marks
                exact = [c for c in candidates if c["match"]]
                # Serie, die schon in Jellyfin ist (gleiche TMDB-ID), hat Vorrang – z. B. „FBI“ (2018) statt „F.B.I.“ (1965)
                owned_ids = {v.get("tmdb") for v in self.jf_series().values()} if kind == "tv" else set()
                # (die eigene Erkennung bietet auch nur ähnliche Titel an – davon nie einen von selbst nehmen)
                owned = [c for c in ([c for c in candidates if c["exact"]] if own else exact or candidates) if str(c["id"]) in owned_ids]
                for c in candidates:
                    c["owned"] = str(c["id"]) in owned_ids
                pick1 = owned[0] if len(owned) == 1 else exact[0] if len(exact) == 1 and (exact[0]["top"] or not own) else None
                if pick1 and not flt:
                    # eindeutig (schon in der Bibliothek ODER heißt als einziger genau wie die Datei) → den nehmen;
                    # die eigene Prüfung (check_matches) schaut danach trotzdem noch drüber
                    why = "hast du schon in Jellyfin" if len(owned) == 1 else "heißt genau wie die Datei"
                    stage("search", f"Nehme „{pick1['name']}“ – {why} …")
                    flt = f"id in [{pick1['id']}]"
                    out, moves = self._test(src, dest, kind, None, query, flt)
                    autopick = {**pick1, "why": why} if moves else None
                    if moves:
                        candidates = []
        if moves:
            stage("info", "Lade Infos: Genre, Jahr, Sprache …")
        info = self.probe(src, dest, kind, query, flt, moves) if moves else {}
        meta = next((info[m["from"]] for m in moves if m["from"] in info and VIDEO.search(m["from"])), {})
        fmt, existing, suggestion, other, similar = None, None, None, [], []
        force_new = into == "new"           # Nutzer hat gesagt: wirklich eine neue Serie
        into = None if force_new else into
        if kind == "tv" and moves:
            # Gibt es die Serie schon irgendwo? Dann dorthin, in den vorhandenen Ordner (auch wenn er etwas anders heißt)
            series = moves[0]["to"][len(dest) + 1:].split("/")[0]
            stage("place", f"Suche „{series}“ auf allen Platten …")
            se = self.source_info(moves[0]["from"])["se"]
            # 1. sicherster Weg: gleiche TMDB-ID wie eine Serie in Jellyfin (egal wie der Ordner heißt)
            hits = [self.tv_folder(into)] if into else self.find_series_id(meta.get("id"), se[0] if se else None)
            if not hits:
                for h in self.find_series(series):      # 2. nach Namen – gleicher Name heißt nicht gleiche Serie (Die Schatzinsel 1966 ≠ 2026)
                    (hits if self.same_series(h, meta) else other).append(h)
            if not hits and not force_new:
                # Sicherheitsnetz: nichts eindeutig gefunden → gibt es eine ähnlich heißende Serie? Dann fragen statt neu anlegen
                similar = self.find_similar([series, meta.get("n"), meta.get("primary"), self.source_info(moves[0]["from"])["title"]],
                                            skip={o["path"] for o in other}, season=se[0] if se else None)
            if other and not hits and meta.get("y"):
                # gleichnamige, aber andere Serie vorhanden → neuer Ordner mit Jahr, damit nichts vermischt wird
                fmt = f"{{n{DASH}}} ({{y}})/Staffel {{s}}/{{n{DASH}}} - {{s00e00}} - {{t{DASH}}}{{subt}}"
                out, moves = self._test(src, dest, kind, fmt, query, flt)
            if hits:
                hit = hits[0] if hits[0].get("by_id") else next((h for h in hits if h["location"] == dest), hits[0])
                if "{" not in hit["folder"] and "}" not in hit["folder"]:
                    # vorhandenen Ordner UND dessen Schreibweise für die Dateinamen übernehmen
                    base = re.sub(r"\s*\(\d{4}\)$", "", hit["folder"])
                    fmt = f"{hit['folder']}/Staffel {{s}}/{base} - {{s00e00}} - {{t{DASH}}}{{subt}}"
                    dest = hit["location"]
                    out, moves = self._test(src, dest, kind, fmt, query, flt)
                    existing = {**hit, "others": [h for h in hits if h is not hit]}
        namesakes = other if kind == "tv" and moves else []
        if auto and moves and not existing:
            stage("place", "Wähle die passende Bibliothek und Platte …")
            lib, why = self.choose_library(kind, meta)
            suggestion = {"lib": lib["name"] if lib else None, "reason": why}
            if lib and dest not in {l["path"] for l in lib["locations"]}:
                dest = self.best_location(lib)
                out, moves = self._test(src, dest, kind, fmt, query, flt)
        lib_now = next((l["name"] for l in self.libraries() if l["kind"] == kind and dest in {x["path"] for x in l["locations"]}), None)
        licensed = not BAD_LICENSE.search("\n".join(out))
        if moves:
            stage("check", "Prüfe, ob alles wirklich zusammenpasst …")
        unsure = self.check_matches(src, kind, query, moves, info, pick) if licensed else []
        confirmed, ai = [], None
        if unsure and self.claude_bin and moves:        # ohne Zuordnung gibt es nichts zu bestätigen
            # Zweite Meinung: Claude (über Claude Code mit dem eigenen Abo) schaut sich nur die unsicheren Fälle an
            stage("check", "Claude schaut sich die unsicheren Fälle an …")
            ai = self.claude_check(kind, ", ".join(os.path.basename(x) for x in src[:5]), unsure)
            if ai.get("items"):
                verdict = {i["file"]: i for i in ai["items"]}
                for u in unsure:
                    v = verdict.get(u["file"])
                    if not v:
                        continue
                    u["ai_reason"], u["suggest"] = v.get("reason", ""), v.get("suggest", "")
                    if v.get("ok") and u.get("to"):         # nur echte Zuordnungen können bestätigt werden
                        confirmed.append(u)
                unsure = [u for u in unsure if u not in confirmed]
        # Schon in der Bibliothek: gleich groß = doppelt; neue größer = darf ersetzen (bessere Qualität);
        # neue kleiner = vorhandene bleibt, der Download wird nicht gebraucht
        if kind == "tv":
            # gleiche Folge (SxxEyy) unter anderem Dateinamen? („9-1-1 Notruf L.A. - S09E03“ ≠ „… L.A - S09E03“)
            # Gesucht wird in der GANZEN Serie (alle Staffel-/Unterordner) und in weiteren Ordnern derselben Serie
            # auf anderen Platten (gleiche TMDB-ID in Jellyfin)
            roots = {os.path.join(dest, m["to"][len(dest) + 1:].split("/")[0]) for m in moves if m["to"].startswith(dest + "/")}
            roots |= {h["path"] for h in self.find_series_id(meta.get("id"))}
            have = {}
            for root in roots:
                for r, _, fs in os.walk(root):
                    for x in fs:
                        e = re.search(r"\bS(\d{1,2})E(\d{1,3})(?!\d)", x, re.I) or re.search(r"\b(\d{1,2})x(\d{2,3})\b", x)
                        if e and VIDEO.search(x) and not re.search(r"(?i)\bsample\b|\.nmpart$", x):
                            have.setdefault((int(e.group(1)), int(e.group(2))), []).append(os.path.join(r, x))
            for m in moves:
                se = re.search(r"\bS(\d+)E(\d+)\b", os.path.basename(m["to"]), re.I)
                if m.get("exists") or not se or not VIDEO.search(m["to"]):
                    continue
                old = [x for x in have.get((int(se.group(1)), int(se.group(2))), []) if x != m["to"] and os.path.isfile(x)]
                if old:
                    m["exists"], m["old_path"] = True, max(old, key=os.path.getsize)
        for m in moves:
            if m.get("exists"):
                try:
                    a, b = os.path.getsize(m["from"]), os.path.getsize(m.get("old_path") or m["to"])
                except OSError:
                    a, b = 0, -1
                m["same"], m["new_size"], m["old_size"] = a == b, a, b
                m["replace"] = a != b and (a > b or not VIDEO.search(m["from"]))      # Untertitel folgen der neuen Datei
                m["smaller"] = bool(VIDEO.search(m["from"])) and 0 < a < b
        dupes = []
        if kind == "movie":
            for m in moves:
                if VIDEO.search(m["to"]) and not m.get("exists"):
                    found = [d for d in self.find_movie(os.path.splitext(os.path.basename(m["to"]))[0]) if d["path"] != m["to"]]
                    new = os.path.getsize(m["from"]) if os.path.isfile(m["from"]) else 0
                    for d in found:
                        d["smaller"] = bool(d["size"]) and d["size"] < new     # alte Datei ist kleiner → darf ersetzt werden
                    # beim Ersetzen werden nur kleinere alte DATEIEN gelöscht (Ordner nie)
                    m["replace_old"] = [d["path"] for d in found if d["smaller"]]
                    dupes += found
        tail = [l for l in out if re.search(r"[A-Za-z]{3}", l) and not FB_LINE.match(l) and not FB_SKIP.match(l)][-12:]   # ohne ASCII-Bilder
        res = {"moves": moves, "log": tail, "dest": dest, "lib": lib_now, "existing": existing, "licensed": licensed, "engine": self.engine(),
               "unsure": unsure, "confirmed": confirmed, "ai_error": (ai or {}).get("error"), "suggestion": suggestion,
               "duplicates": dupes, "genres": meta.get("genres", []), "candidates": candidates, "filter": flt, "autopick": autopick,
               "namesakes": [{**o, "year": self._series_year(o)} for o in namesakes],
               "similar": similar, "new_series": kind == "tv" and bool(moves) and not existing,
               "guess": self.source_info(moves[0]["from"] if moves else src[0])}
        if unsure or not moves or similar:
            return res          # keine Freigabe-ID (bei ähnlicher Serie erst fragen) → so wird nichts verschoben
        pid = secrets.token_hex(8)
        self.previews = {k: v for k, v in self.previews.items() if time.time() - v["t"] < 3600}
        series_dir = os.path.join(dest, moves[0]["to"][len(dest) + 1:].split("/")[0]) if kind == "tv" else None
        self.previews[pid] = {"t": time.time(), "src": src, "dest": dest, "kind": kind, "fmt": fmt, "query": query, "flt": flt,
                              "files": [m["to"] for m in moves if not m.get("exists")], "moves": moves, "series_dir": series_dir,
                              "tmdb": str(meta.get("id") or "") if str(meta.get("id") or "").isdigit() else ""}
        return {**res, "id": pid}

    # ------------------------------------------------ Einsortieren (Verschieben mit Fortschritt)
    @staticmethod
    def apply_moves(moves, log, replace=False):
        """Verschiebt genau nach FileBots bestätigter Vorschau. Gleiche Platte = sofort, andere Platte = kopieren
        (in eine .nmpart-Datei, erst danach umbenennen und das Original löschen) – mit Prozent und Tempo."""
        todo = [m for m in moves if os.path.isfile(m["from"])]
        if not todo:
            raise RuntimeError("Die Dateien aus der Vorschau gibt es nicht mehr – bitte neu prüfen")
        files = [{"name": os.path.basename(m["to"]), "dir": os.path.dirname(m["to"]), "size": os.path.getsize(m["from"]),
                  "done": 0, "state": "wait"} for m in todo]
        total, done, copied, t0, last = sum(f["size"] for f in files), 0, 0, time.time(), 0.0

        def report(force=False):
            nonlocal last
            if force or time.time() - last > 0.4:
                last = time.time()
                log.progress(files=[dict(f) for f in files], done=done, total=total,
                             speed=copied / max(0.5, time.time() - t0) if copied else 0)
        report(True)
        for m, f in zip(todo, files):
            src, dst = m["from"], m["to"]
            f["state"] = "run"
            report(True)
            rep = replace and m.get("replace")
            if rep and (os.path.lexists(dst) or m.get("old_path")):
                log(f"Ersetze (neue Datei ist größer): {m.get('old_path') or dst}")   # alte Datei verschwindet erst, wenn die neue fertig ist
                f["replaced"] = True
            elif os.path.lexists(dst) or m.get("exists"):
                f["state"], done = "skip", done + f["size"]
                log(f"Übersprungen (gibt es schon): {dst}")
                report(True)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            log(f"Verschiebe {os.path.basename(src)} → {dst}")
            try:
                os.rename(src, dst)         # gleiche Platte: sofort fertig
                f["fast"] = True
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                part = dst + ".nmpart"
                try:
                    with open(src, "rb") as fi, open(part, "wb") as fo:
                        while True:
                            buf = fi.read(8 << 20)
                            if not buf:
                                break
                            fo.write(buf)
                            f["done"] += len(buf)
                            done += len(buf)
                            copied += len(buf)
                            report()
                        fo.flush()
                        os.fsync(fo.fileno())       # erst sicher auf der Platte, dann das Original löschen
                    st = os.stat(src)
                    os.utime(part, (st.st_atime, st.st_mtime))
                    os.rename(part, dst)
                except BaseException:
                    if os.path.exists(part):
                        os.unlink(part)
                    raise
                os.unlink(src)
                done -= f["done"]
            f["state"], f["done"], done = "ok", f["size"], done + f["size"]
            olds = (m.get("replace_old") or []) + ([m["old_path"]] if rep and m.get("old_path") else []) if replace else []
            if olds:
                # alte, kleinere Fassung (Film auf seiner Platte / Folge unter anderem Namen) samt Untertiteln/NFO gleichen Namens löschen
                m["removed"] = []
                for old in olds:
                    if not os.path.isfile(old) or old == dst:
                        continue
                    stem, d = os.path.splitext(os.path.basename(old))[0], os.path.dirname(old)
                    for x in os.listdir(d):
                        if x == os.path.basename(old) or x.startswith(stem + "."):
                            os.unlink(os.path.join(d, x))
                            m["removed"].append(os.path.join(d, x))
                    log(f"Alte Fassung gelöscht: {old}")
            report(True)
        moved = sum(f["state"] == "ok" for f in files)
        log(f"{moved} Datei(en) einsortiert" + (f", {len(files) - moved} übersprungen" if moved < len(files) else "")
            + f" in {time.time() - t0:.0f} s")

    # ------------------------------------------------ Cover (Poster von TheMovieDB, über FileBot ermittelt)
    def poster(self, path, kind):
        """Liefert den Pfad zu einem zwischengespeicherten Cover für einen fertigen Download (oder None)."""
        if kind not in FORMATS:
            raise ValueError("Unbekannte Art")
        src = os.path.realpath(str(path or ""))
        if not any(inside(src, d) and src != d for d in map(os.path.realpath, self.done_dirs())) or not os.path.exists(src):
            raise ValueError("Quelle liegt nicht in einem Download-Ordner")
        self.poster_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(f"{src}|{kind}|{os.path.getmtime(src)}".encode()).hexdigest()[:20]
        index_file = self.poster_dir / "index.json"
        with self._poster_lock:
            try:
                index = json.loads(index_file.read_text())
            except (OSError, ValueError):
                index = {}
            hit = index.get(key)
        if isinstance(hit, str) and hit and (self.poster_dir / hit).exists():
            return self.poster_dir / hit
        if isinstance(hit, (int, float)) and time.time() - hit < 6 * 3600:      # kürzlich nichts gefunden
            return None
        if not self.engine():
            return None
        with self._poster_sem:          # höchstens zwei FileBot-Läufe gleichzeitig
            name = self._identify_poster(src, kind)
        with self._poster_lock:
            try:
                index = json.loads(index_file.read_text())
            except (OSError, ValueError):
                index = {}
            index[key] = name or time.time()
            index_file.write_text(json.dumps(index))
        return self.poster_dir / name if name else None

    def _identify_poster(self, src, kind):
        if not self.engine():
            return None
        dest = next(iter(sorted(l["path"] for lib in self.libraries() if lib["kind"] == kind for l in lib["locations"])), None)
        if not dest:
            return None
        # 1) genau erkennen wie beim Einsortieren (nur die TMDB-ID), 2) Cover-Adresse per „-list --q <ID>“ holen
        out, moves = self._test(src, dest, kind, "{id}/x")
        year = self._parse(os.path.basename(src))["year"]
        if not moves and year and AMBIGUOUS.search("\n".join(out)):
            out, moves = self._test(src, dest, kind, "{id}/x", None, f"y == {year}")
        if not moves and self.engine() == "filebot" and AMBIGUOUS.search("\n".join(out)):
            want = self.norm(self.source_info(src if os.path.isfile(src) else os.path.join(src, "x"))["title"])
            exact = {m.group(2) for m in CANDIDATE.finditer("\n".join(out)) if self.norm(m.group(1)) == want}
            if len(exact) == 1:
                return self._fetch_id_info(kind, exact.pop())["poster"]
        tid = moves[0]["to"][len(dest) + 1:].split("/")[0] if moves else ""
        if not tid.isdigit():
            return None
        return self._fetch_id_info(kind, tid)["poster"]

    def _fetch_id_info(self, kind, tid):
        """Jahr + Cover zu einer TMDB-ID über „filebot -list --q <ID>“ (geht auch ohne Lizenz). Cover → w342-JPEG."""
        name = f"{kind}-{tid}.jpg"
        if self.engine() == "tmdb":
            try:
                c = self.namer.details(kind, tid)
                if c.get("poster_path") and not (self.poster_dir / name).exists():
                    shutil.copyfile(self.tmdb.image(c["poster_path"], "w342"), self.poster_dir / name)
            except (RuntimeError, ValueError) as e:
                raise OSError(str(e)) from None
            return {"year": (c.get("release_date") or c.get("first_air_date") or "")[:4],
                    "poster": name if (self.poster_dir / name).exists() else None}
        p = subprocess.run(self.fb_cmd("-list", "--q", str(tid), "--db", DBS[kind], "--lang", "de", "--format", "{y}§{info.poster}"),
                           capture_output=True, text=True, timeout=120)
        first = next((l.strip().split("§") for l in p.stdout.splitlines() if "§" in l), ["", ""])
        year, url = first[0] if first[0].isdigit() else "", first[1] if first[1].startswith("https://image.tmdb.org/") else ""
        if url and not (self.poster_dir / name).exists():
            with urllib.request.urlopen(url.replace("/original/", "/w342/"), timeout=20) as r:     # 342 px breit reicht
                (self.poster_dir / name).write_bytes(r.read(5 * 1024 * 1024))
        return {"year": year, "poster": name if (self.poster_dir / name).exists() else None}

    def id_info(self, kind, tid):
        """Jahr und Cover einer TMDB-ID (Auswahl bei gleichnamigen Titeln), zwischengespeichert in index.json."""
        if kind not in FORMATS or not re.fullmatch(r"\d{1,9}", str(tid or "")):
            raise ValueError("Ungültige ID")
        self.poster_dir.mkdir(parents=True, exist_ok=True)
        key, index_file = f"id:{kind}:{tid}", self.poster_dir / "index.json"
        with self._poster_lock:
            try:
                hit = json.loads(index_file.read_text()).get(key)
            except (OSError, ValueError):
                hit = None
        if isinstance(hit, dict) and time.time() - hit.get("t", 0) < (30 * 86400 if hit.get("poster") else 6 * 3600):
            return hit
        with self._poster_sem:
            try:
                info = {**self._fetch_id_info(kind, tid), "t": time.time()}
            except (OSError, subprocess.SubprocessError):
                info = {"year": "", "poster": None, "t": time.time()}
        with self._poster_lock:
            try:
                index = json.loads(index_file.read_text())
            except (OSError, ValueError):
                index = {}
            index[key] = info
            index_file.write_text(json.dumps(index))
        return info

    def take_preview(self, pid):
        p = self.previews.pop(str(pid), None)
        if not p:
            raise ValueError("Vorschau abgelaufen – bitte nochmal")
        return p

    # ------------------------------------------------ Jellyfin nach dem Einsortieren
    def jf(self, path, data=None):
        req = urllib.request.Request(self.jf_url + path, data=None if data is None else json.dumps(data).encode(),
                                     headers={**self.jf_auth(self.jf_key), "Content-Type": "application/json"},
                                     method="GET" if data is None else "POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
        return json.loads(body) if body else None

    @staticmethod
    def _jf_time(s):
        """Jellyfin liefert bis zu 7 Nachkommastellen – Python versteht nur 6."""
        m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?", s or "")
        return datetime.strptime(f"{m.group(1)}.{(m.group(2) or '0')[:6]:0<6}", "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc)

    def jf_after_move(self, files, series_dir, log, wait=900, deleted=()):
        """Meldet die neuen Dateien gezielt an Jellyfin. Bei Serien mit nur EINER neuen Folge wird die Folge davor
        ebenfalls als „neu“ markiert (Datum hinzugefügt) – Jellyfin zeigt unter „Zuletzt hinzugefügt“ dann die
        ganze Serie statt nur der einzelnen Folge. Es werden dabei keine Dateien verschoben."""
        gone = [c for c in (self.to_container(self.jf_name, f) for f in deleted if VIDEO.search(f)) if c]
        if gone:        # ersetzte alte Fassung aus Jellyfin austragen
            try:
                self.jf("/Library/Media/Updated", {"Updates": [{"Path": c, "UpdateType": "Deleted"} for c in gone]})
                log(f"Jellyfin: {len(gone)} alte Fassung(en) ausgetragen")
            except Exception:
                pass
        files = [f for f in files if os.path.exists(f) and VIDEO.search(f)]     # Untertitel sind keine eigenen Einträge
        if not files:
            return log("Jellyfin: keine neuen Dateien gefunden (evtl. übersprungen, weil schon vorhanden)")
        cpaths = [c for c in (self.to_container(self.jf_name, f) for f in files) if c]
        try:
            self.jf("/Library/Media/Updated", {"Updates": [{"Path": c, "UpdateType": "Created"} for c in cpaths]})
            log(f"Jellyfin: {len(cpaths)} neue Datei(en) gemeldet")
        except Exception:
            self.jf("/Library/Refresh", {})
            log("Jellyfin durchsucht die Bibliotheken")
        if not series_dir:
            return
        cdir = self.to_container(self.jf_name, series_dir)
        log("Warte, bis Jellyfin die neue(n) Folge(n) eingelesen hat (dauert meist 1–3 Minuten) …")
        end, sid, eps = time.time() + wait, None, []
        while True:
            try:
                if not sid:
                    series = self.jf("/Items?Recursive=true&IncludeItemTypes=Series&CollapseBoxSetItems=false&Fields=Path")["Items"]
                    sid = next((x["Id"] for x in series if x.get("Path") == cdir), None)
                if sid:
                    eps = self.jf(f"/Items?ParentId={sid}&Recursive=true&IncludeItemTypes=Episode&Fields=Path,DateCreated")["Items"]
                    if all(c in {e.get("Path") for e in eps} for c in cpaths):
                        break
            except Exception:
                pass
            if time.time() > end:
                return log("Jellyfin hat die Folge noch nicht eingelesen – Serien-Anzeige nicht angepasst (ist aber trotzdem da)")
            time.sleep(15)
        new = [e for e in eps if e.get("Path") in cpaths]
        if len(new) != 1:
            return log(f"Jellyfin: {len(new)} neue Folgen – die Serie erscheint ohnehin komplett unter „Zuletzt hinzugefügt“")
        partner = self.jf_pair_episode(new[0], eps)
        log(f"Jellyfin: „{partner.get('Name')}“ zusätzlich als neu markiert → die Serie erscheint komplett unter „Zuletzt hinzugefügt“"
            if partner else "Jellyfin: erste Folge der Serie – nichts anzupassen")

    def jf_pair_episode(self, new, eps):
        """Bei EINER neuen Folge: die Folge davor (sonst danach) bekommt „hinzugefügt = neue − 1 s“. Jellyfin zeigt unter
        „Zuletzt hinzugefügt“ dann die ganze Serie statt der Einzelfolge. Gibt den Partner zurück (oder None)."""
        key = lambda e: (e.get("ParentIndexNumber") or 0, e.get("IndexNumber") or 0)
        order = sorted([e for e in eps if e.get("LocationType") != "Virtual"], key=key)
        i = next((k for k, e in enumerate(order) if e["Id"] == new["Id"]), None)
        if i is None or len(order) < 2:
            return None
        partner = order[i - 1] if i > 0 else order[i + 1]
        users = self.jf("/Users")
        uid = next(u["Id"] for u in users if u.get("Policy", {}).get("IsAdministrator"))
        dto = self.jf(f"/Items/{partner['Id']}?userId={uid}")
        t = self._jf_time(new["DateCreated"]) - timedelta(seconds=1)
        dto["DateCreated"] = t.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        self.jf(f"/Items/{partner['Id']}", dto)
        return partner
