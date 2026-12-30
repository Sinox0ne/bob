"""Installationsfenster von bob: kleiner Server NUR für diesen PC (127.0.0.1), den install.sh startet.
Die Seite (einrichtung/index.html) sammelt die Antworten; installiert wird mit install.sh --aus-dashboard.
Geheime Angaben gehen nur über die Leitung an install.sh, nie als Befehl, nie in eine Ausgabe.
BOB_VORSCHAU=1 = nur ansehen: es wird nichts installiert und nichts gespeichert."""
import base64
import hmac
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import areas            # noqa: E402
import einrichten       # noqa: E402
import server           # noqa: E402

DEMO = os.environ.get("BOB_VORSCHAU") == "1"
E = lambda k, d="": os.environ.get("BOB_" + k, d)
DATA, HOME = server.DATA, Path.home()
START_TOKEN, SESSION = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")
KEYS = ("AUSWAHL NAME ORDNER FARBE JFURL JFKEY PROGS DLDIR DLWEB UHOST UPORT USSL UUSER UPASS UCONN INAME IURL IKEY TMDB FBLIC "
        "JFNEU JFDIR JFUSER JFPASS BKZIEL BKPRIV AUTOMOUNT EXTERN TSAN").split()
FARBEN = ("tuerkis", "gruen", "orange", "pink", "blau")
state = {"phase": "fragen", "lines": [], "step": 0, "link": "", "rc": None, "seen": time.time(), "result": {}}
lock, later = threading.Lock(), threading.Event()
login = {"used": False, "secret": "", "codes": [], "hashes": [], "ok": False}


def qr(text):
    if not shutil.which("qrencode"):
        return ""
    p = subprocess.run(["qrencode", "-t", "SVG", "-m", "2", "-o", "-", text], capture_output=True, text=True)
    return p.stdout[p.stdout.find("<svg"):] if p.returncode == 0 else ""


def drives():
    p = subprocess.run([sys.executable, str(HERE / "einrichten.py"), "ziele"], capture_output=True, text=True)
    return [dict(zip(("path", "text"), l.split("\t", 1))) for l in p.stdout.splitlines() if "\t" in l]


def info():
    try:
        os_name = re.search(r'^PRETTY_NAME="?([^"\n]+)', Path("/etc/os-release").read_text(), re.M).group(1)
        cpu = re.search(r"^model name\s*:\s*(.+)$", Path("/proc/cpuinfo").read_text(), re.M)
        cpu = re.sub(r"\((R|TM)\)|CPU|Processor|w/.*|with .*|@.*|\s+(Six|Eight|Quad|\d+)-Core", "", cpu.group(1)).strip() if cpu else platform.machine()
        ram = round(int(re.search(r"MemTotal:\s*(\d+)", Path("/proc/meminfo").read_text()).group(1)) / 1024**2)
    except (OSError, AttributeError):
        os_name, cpu, ram = "Linux", "", 0
    an, docker = set(E("AN").split()), E("DOCKER") == "1"
    neu = E("NEU", "1") == "1"
    miss = {} if docker else dict.fromkeys(("docker", "downloads", "find", "sort"), "Docker ist hier nicht installiert")
    if not shutil.which("nvidia-smi"):
        miss["shrink"] = "braucht eine Nvidia-Grafikkarte"
    std = [str(HOME), f"/media/{HOME.name}", *(d for d in ("/DATA",) if os.path.isdir(d))]     # /media/… auch, wenn noch keine Platte da ist
    cont = E("CONT")
    return {"demo": DEMO, "neu": neu, "host": socket.gethostname(), "user": HOME.name, "home": str(HOME), "os": os_name, "cpu": cpu,
            "ram": ram, "gpu": E("GPU"), "akku": E("AKKU") == "ja", "docker": docker,
            "areas": [{"key": k, "name": a[0], "text": a[1], "icon": a[2], "on": k in an and k not in miss, "missing": miss.get(k, ""),
                       "parent": areas.PARENT.get(k, "")} for k, a in areas.AREAS.items()],
            "jf": E("JFDA") == "1", "jfkey": not DEMO and bool(einrichten.env_get("JELLYFIN_API_KEY")),
            "jd": bool(re.search(r"^jdownloader2 ", cont, re.M)), "sab": bool(re.search(r"^sabnzbd ", cont, re.M)),
            "fblic": not DEMO and any(p.exists() for p in (Path("/DATA/AppData/filebot/filebot/license.txt"), einrichten.APPS / "filebot/filebot/license.txt")),
            "tmdb": not DEMO and bool(einrichten.env_get("TMDB_API_KEY")),
            "indexer": not DEMO and (DATA / "indexers.json").exists(), "tsda": E("TSDA") == "1", "tsip": E("TSIP"),
            "drives": drives(), "backup": Path("/var/lib/nodemaster/backup-status.json").exists() and not DEMO,
            "automount": Path("/etc/udev/rules.d/99-nodemaster-automount.rules").exists() and not DEMO,
            "login": server.AUTH_FILE.exists() and not DEMO, "accent": einrichten.env_get("ACCENT", "tuerkis") or "tuerkis",
            "name": einrichten.env_get("DISPLAY_NAME") or socket.gethostname(), "folders": ",".join(std)}


# ---------------------------------------------------------------- Antworten prüfen
def text(d, key, what="", rx=None, maxlen=300, secret=False):
    v = str(d.get(key) or "")
    v = v if secret else v.strip()
    if len(v) > maxlen or re.search(r"[\0\r\n]", v) or (not secret and re.search(r"[\"'\\`$]", v)):
        raise ValueError(f"{what}: ungültige Zeichen")
    if what and not v:
        raise ValueError(f"{what} fehlt noch")
    if v and rx and not re.fullmatch(rx, v):
        raise ValueError(f"{what or key}: bitte prüfen")
    return v


def folder(d, key, what):
    v = os.path.normpath(os.path.expanduser(text(d, key, what)))
    if not v.startswith("/") or v == "/" or ":" in v:
        raise ValueError(f"{what}: bitte einen vollständigen Ordner angeben, z. B. {HOME}/Medien")
    return v


def answers(d):
    inf = info()
    can = {a["key"] for a in inf["areas"] if not a["missing"]}
    on = {k for k in d.get("areas", []) if k in can}
    on -= {k for k, p in areas.PARENT.items() if p not in on}
    a = dict.fromkeys(KEYS, "")
    a.update(AUSWAHL="\n".join(k for k in areas.AREAS if k in on), UPORT="563", USSL="1", UCONN="20", DLWEB="lokal", JFNEU="0",
             BKPRIV="nein", AUTOMOUNT="1" if d.get("automount") and not inf["automount"] else "0", EXTERN="nein", TSAN="0")
    a["FARBE"] = d.get("farbe") if d.get("farbe") in FARBEN else "tuerkis"
    if inf["neu"]:
        a["NAME"] = text(d, "name", "Der Name für diesen PC", maxlen=40)
        a["ORDNER"] = text(d, "ordner", maxlen=1000) or inf["folders"]
    if "jellyfin" in on and inf["jf"]:
        a["JFURL"] = text(d, "jfurl", rx=r"https?://[^\s/]+(/\S*)?") or "http://127.0.0.1:8096"
        a["JFKEY"] = text(d, "jfkey", rx=r"[0-9A-Za-z_-]{8,128}")
    elif "jellyfin" in on and d.get("jfneu") and inf["docker"]:
        a.update(JFNEU="1", JFDIR=folder(d, "jfdir", "Der Ordner für Filme und Serien"), JFUSER=text(d, "jfuser", "Der Jellyfin-Benutzername", maxlen=60),
                 JFPASS=text(d, "jfpass", "Das Jellyfin-Passwort", maxlen=200, secret=True))
    if "downloads" in on:
        progs = [p for p in ("jd", "sab") if d.get(p) and not inf[p]]
        if progs:
            a.update(PROGS="\n".join(progs), DLDIR=folder(d, "dldir", "Der Download-Ordner"), DLWEB="netz" if d.get("dlweb") else "lokal")
        if "sab" in progs and str(d.get("uhost") or "").strip():
            a.update(UHOST=text(d, "uhost", "Der Usenet-Server", r"[A-Za-z0-9.-]+"), UPORT=text(d, "uport", "Der Port", r"\d{1,5}"),
                     UUSER=text(d, "uuser", "Der Usenet-Benutzername"), UPASS=text(d, "upass", "Das Usenet-Passwort", secret=True),
                     UCONN=text(d, "uconn", "Die Verbindungen", r"\d{1,3}"))
            a["USSL"] = "0" if a["UPORT"] == "119" else "1"
        if "find" in on and not inf["indexer"] and str(d.get("iurl") or "").strip():
            url = text(d, "iurl", "Die Indexer-Adresse")
            url = url if re.match(r"https?://", url) else "https://" + url
            a.update(IURL=url, INAME=text(d, "iname") or re.sub(r"^https?://(www\.)?|/.*", "", url),
                     IKEY=text(d, "ikey", "Der API-Schlüssel des Indexers", secret=True))
        if ({"find", "sort"} & on) and not inf["tmdb"] and str(d.get("tmdb") or "").strip():
            a["TMDB"] = text(d, "tmdb", "Der TMDB-Schlüssel", rx=r"[0-9A-Za-z._-]{20,400}", maxlen=400)
    if "sort" in on and inf["docker"] and not inf["fblic"] and d.get("fblic"):
        lic = str(d["fblic"]).strip()
        if not lic.startswith("-----BEGIN PGP SIGNED MESSAGE-----") or "FileBot" not in lic or len(lic) > 20000 or "\0" in lic:
            raise ValueError("Das ist keine FileBot-Lizenz (.psm)")
        a["FBLIC"] = lic
    if "backup" in on and d.get("bkziel"):
        if d["bkziel"] not in {x["path"] for x in inf["drives"]}:
            raise ValueError("Die gewählte Backup-Platte ist nicht mehr da")
        a.update(BKZIEL=d["bkziel"], BKPRIV="ja" if d.get("bkpriv") else "nein")
    if d.get("extern") in ("nein", "tailscale", "vpn", "cloudflare", "proxy", "sonst"):
        a.update(EXTERN=d["extern"], TSAN="1" if d["extern"] == "tailscale" and not inf["tsip"] else "0")
    if not inf["login"]:
        if len(str(d.get("pw") or "")) < 10:
            raise ValueError("Das bob-Passwort braucht mindestens 10 Zeichen")
        if not login["ok"]:
            raise ValueError("Der 2FA-Code ist noch nicht bestätigt")
        text(d, "user", "Der Benutzername für bob", r"[\w.@ -]+", 40)
    return a, inf


def save_login(d):
    DATA.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    einrichten.write(server.AUTH_FILE, json.dumps({"user": d["user"].strip(), "pw": server.hash_password(d["pw"]),
                                                   "totp": login["secret"], "recovery": login["hashes"]}))


# ---------------------------------------------------------------- Installieren
def feed(line):
    line = ANSI.sub("", line).rstrip()
    if not line or re.search(r"[█▀▄]{3}", line):       # QR-Code fürs Terminal: die Seite zeigt ihren eigenen
        return
    m = re.search(r"https://login\.tailscale\.com/a/\w+", line)
    s = re.match(r"==> \[(\d)/8\]", line)
    with lock:
        if m:
            state["link"] = m.group(0)
        if s:
            state["step"] = int(s.group(1))
        if line.startswith("==> Zugang von unterwegs"):
            state["step"] = 9
        if line.lstrip().startswith("verbunden: ") or "Noch nicht verbunden" in line:
            state["link"] = ""
        state["lines"].append(line)
    print(line, flush=True)


def install(a):
    if DEMO:
        rc = demo(a)
    else:
        try:
            p = subprocess.Popen(["bash", str(HERE / "install.sh"), "--aus-dashboard"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            p.stdin.write("".join(f"{k}\0{v}\0" for k, v in a.items()).encode())
            p.stdin.close()
            for raw in p.stdout:
                feed(raw.decode(errors="replace"))
            rc = p.wait()
        except OSError as e:
            feed(f"!! {e}")
            rc = 1
    with lock:
        state["rc"] = rc
        state["result"] = result(a) if rc == 0 else {}
        state["phase"] = "fertig" if rc == 0 else "fehler"


def result(a):
    port = einrichten.env_get("PORT", "8765") or "8765"
    ts = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True).stdout.split() if shutil.which("tailscale") else []
    try:
        topic = json.loads((DATA / "notify.json").read_text()).get("ntfy_url", "").rsplit("/", 1)[-1]
    except (OSError, ValueError):
        topic = ""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))         # schickt nichts, fragt nur nach der eigenen Adresse
            lan = s.getsockname()[0]
        except OSError:
            lan = ""
    r = {"url": f"http://127.0.0.1:{port}", "port": port, "lan": lan, "ts": ts[0] if ts else "", "topic": topic, "extern": a["EXTERN"],
         "jellyfin": einrichten.env_get("JELLYFIN_URL") if a["JFNEU"] == "1" else "", "backup": bool(a["BKZIEL"]),
         "hints": [re.sub(r"\s*(\(Meldung oben\)|Noch(mal|holen): bash.*|Nachholen: bash.*)", "", l.strip()[2:]) for l in state["lines"] if l.startswith("    ! ")]}
    if any("Jellyfin ist nicht fertig" in h for h in r["hints"]):
        r["jellyfin"] = ""
    r["backup"] = r["backup"] and not any("nicht eingerichtet" in h for h in r["hints"])
    if DEMO:
        r.update(ts="100.64.0.1" if a["EXTERN"] == "tailscale" else "", topic="bob-beispiel", jellyfin="http://127.0.0.1:8096" if a["JFNEU"] == "1" else "")
    return r


def demo(a):
    todo = [("[1/8] Pakete", 1.2), ("[2/8] bob kopieren", .8), ("[3/8] Einstellungen", .7), ("[4/8] Dein Zugang (Passwort + 2FA)", .6),
            ("[5/8] Rechte: Neustart, Platten-Hilfsprogramm, Backup", 1), ("[6/8] Jellyfin und Download-Programme", 2.6), ("[7/8] Backup", .9),
            ("[8/8] Dienst starten", 1.4)]
    for t, sec in todo:
        feed("==> " + t)
        time.sleep(sec)
        feed("    ok (Vorschau – nichts geändert)")
    if a["TSAN"] == "1":
        later.clear()
        feed("==> Zugang von unterwegs (Tailscale)")
        feed("https://login.tailscale.com/a/vorschau")
        later.wait(6)
        feed("    ! Noch nicht verbunden. Nachholen: bash install.sh --unterwegs" if later.is_set() else "    verbunden: 100.64.0.1")
    return 0


# ---------------------------------------------------------------- Seite
def page():
    html = (HERE / "einrichtung/index.html").read_text()
    idx = (HERE / "static/index.html").read_text()
    return html.replace("<!--SYMBOLE-->", '<svg width="0" height="0" style="position:absolute" aria-hidden="true">'
                        + "".join(re.findall(r"<symbol.*?</symbol>", idx, re.S)) + "</svg>")


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, code, body, ctype="application/json"):
        body = json.dumps(body).encode() if isinstance(body, dict) else body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
                     ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                     ("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):      # fremde Webseiten dürfen diesen Server nicht über einen eigenen Namen ansprechen
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.host_ok():
            return self.out(403, {"error": "nein"})
        if self.path == "/":
            return self.out(200, page(), "text/html; charset=utf-8")
        if self.path in ("/img/jdownloader.png", "/img/sabnzbd.png", "/logo.svg", "/icon.svg"):
            f = HERE / "static" / self.path[1:]
            return self.out(200, f.read_bytes(), "image/svg+xml" if f.suffix == ".svg" else "image/png")
        self.out(404, {"error": "gibt es nicht"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            d = json.loads(self.rfile.read(n) or b"{}") if 0 <= n < 100000 else None
        except ValueError:
            d = None
        if not self.host_ok() or not isinstance(d, dict):
            return self.out(403, {"error": "nein"})
        if self.path == "/los":         # der Start-Schlüssel gilt nur einmal
            with lock:
                good = not login["used"] and hmac.compare_digest(str(d.get("t", "")), START_TOKEN)
                login["used"] = login["used"] or good
            return self.out(200, {"s": SESSION, "info": info()}) if good else self.out(403, {"error": "Dieses Fenster ist abgelaufen – bitte den Installer neu starten."})
        if not hmac.compare_digest(self.headers.get("X-Bob", ""), SESSION):
            return self.out(403, {"error": "Dieses Fenster ist abgelaufen – bitte den Installer neu starten."})
        state["seen"] = time.time()
        try:
            self.api(d)
        except ValueError as e:
            self.out(400, {"error": str(e)})

    def api(self, d):
        if self.path == "/info":
            return self.out(200, {"info": info(), "phase": state["phase"]})
        if self.path == "/platten":
            return self.out(200, {"drives": drives()})
        if self.path == "/2fa/neu":
            user = text(d, "user", "Der Benutzername", r"[\w.@ -]+", 40)
            login.update(secret=base64.b32encode(secrets.token_bytes(20)).decode().rstrip("="), ok=False)
            uri = f"otpauth://totp/bob:{user.replace(' ', '%20')}@{socket.gethostname()}?secret={login['secret']}&issuer=bob"
            return self.out(200, {"svg": qr(uri), "secret": login["secret"]})
        if self.path == "/2fa/pruefen":
            code, now = re.sub(r"\D", "", str(d.get("code", ""))), int(time.time() // 30)
            ok = DEMO and len(code) == 6        # Vorschau: niemand soll dafür sein Handy koppeln müssen
            if not login["secret"] or not ok and not any(hmac.compare_digest(server.hotp(login["secret"], c), code) for c in (now - 1, now, now + 1)):
                raise ValueError("Der Code passt nicht. Stimmt die Uhrzeit am Handy?")
            login["codes"], login["hashes"] = server.new_recovery_codes()
            login["ok"] = True
            return self.out(200, {"codes": login["codes"]})
        if self.path == "/installieren":
            a, inf = answers(d)
            if d.get("nurpruefen"):
                return self.out(200, {"ok": True})
            with lock:
                if state["phase"] not in ("fragen", "fehler"):
                    raise ValueError("Die Installation läuft schon")
                state.update(phase="laeuft", lines=[], step=0, link="", rc=None)
            if not inf["login"] and not DEMO:
                save_login(d)
            threading.Thread(target=install, args=(a,), daemon=True).start()
            return self.out(200, {"ok": True})
        if self.path == "/stand":
            with lock:
                s = {k: state[k] for k in ("phase", "step", "link", "result")}
                s["lines"] = state["lines"][max(0, int(d.get("ab") or 0)):]
            s["qr"] = qr(s["link"]) if s["link"] else ""
            return self.out(200, s)
        if self.path == "/ts-spaeter":      # nur das wartende „tailscale up“ beenden, das der Installer gestartet hat
            later.set()
            if state["link"] and not DEMO:
                subprocess.run(["sudo", "-n", "pkill", "-INT", "-f", "^tailscale up --qr"], capture_output=True, timeout=20)
            return self.out(200, {"ok": True})
        if self.path == "/backup-passwort":
            if state["phase"] != "fertig" or not state["result"].get("backup"):
                raise ValueError("Es ist kein Backup eingerichtet")
            if DEMO:
                return self.out(200, {"password": "nur-eine-Vorschau"})
            p = subprocess.run(["sudo", "-n", "/usr/local/sbin/nodemaster-backup", "password"], capture_output=True, text=True, timeout=20)
            if p.returncode:
                raise ValueError("Ging nicht – du findest es in bob unter System → Backup")
            return self.out(200, {"password": p.stdout.strip()})
        if self.path == "/ende":
            self.out(200, {"ok": True})
            if state["phase"] != "laeuft":
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            return None
        return self.out(404, {"error": "gibt es nicht"})


def open_browser(url):
    env = {**os.environ}
    for b in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser", "microsoft-edge", "vivaldi"):
        if shutil.which(b):         # eigenes Fenster ohne Adressleiste
            cmd = [b, f"--app={url}", "--window-size=1180,860"]
            break
    else:
        cmd = ["firefox", "--new-window", url] if shutil.which("firefox") else ["xdg-open", url]
    try:
        subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", int(E("PORT", "0"))), H)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{srv.server_port}/#{START_TOKEN}"
    print(f"\n  Das Installationsfenster öffnet sich im Browser." + ("  (VORSCHAU – es wird nichts installiert)" if DEMO else "")
          + f"\n  Falls nicht, diese Adresse öffnen:\n\n    {url}\n\n  Dieses Terminal bitte offen lassen. Abbrechen: Strg+C\n", flush=True)
    if E("OHNE_FENSTER") != "1":
        open_browser(url)

    def watch():            # Fenster zu und nichts läuft → nach einer Weile von selbst beenden
        while True:
            time.sleep(5)
            if state["phase"] != "laeuft" and time.time() - state["seen"] > (120 if state["phase"] == "fertig" else 1200):
                srv.shutdown()
    threading.Thread(target=watch, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
    sys.exit(0 if state["phase"] == "fertig" else 1)


if __name__ == "__main__":
    main()
