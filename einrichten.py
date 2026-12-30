"""Helfer für install.sh (nicht Teil des laufenden bob): Download-Programme und Backup einrichten.
Zugangsdaten kommen nur über die Standardeingabe, nie über die Befehlszeile, und werden nie ausgegeben."""
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
DATA = Path(os.environ.get("NMA_DATA", Path.home() / ".config/nodemaster-admin"))
APPS = Path(os.environ.get("BOB_APPS", Path.home() / ".local/share/bob-apps"))      # Einstellungen von JDownloader/SABnzbd
STACK = DATA / "stacks/downloads"
ENV = DATA / "admin.env"
PRE = os.environ.get("BOB_PREFIX", "")          # nur für Tests: anderer Container-Name


def env_get(key, default=""):
    try:
        m = re.findall(rf"^{key}=(.*)$", ENV.read_text(), re.M)
        return m[-1].strip() if m else default
    except OSError:
        return default


def env_set(**kw):
    lines = ENV.read_text().splitlines() if ENV.exists() else []
    lines = [l for l in lines if l.split("=", 1)[0].strip() not in kw] + [f"{k}={v}" for k, v in kw.items()]
    write(ENV, "\n".join(lines) + "\n")


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def free_port(want, taken):
    for p in range(want, want + 200):
        if p in taken:
            continue
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", p))
            except OSError:
                continue
        taken.add(p)
        return p
    raise SystemExit("Kein freier Port gefunden")


def tz():
    try:
        return Path("/etc/timezone").read_text().strip()
    except OSError:
        return "Europe/Berlin"


def cmd_apps(folder, web, *which):
    """Compose-Datei + Grundeinstellungen anlegen und starten. web = lokal (nur dieser PC) oder netz (Heimnetz)."""
    folder = Path(folder).expanduser()
    if not folder.is_absolute() or any(c in str(folder) for c in ':"\n$'):
        raise SystemExit("Ungültiger Download-Ordner")
    f = STACK / "docker-compose.yml"
    try:
        comp = json.loads(f.read_text())
    except (OSError, ValueError):
        comp = {"name": f"{PRE}bob-downloads", "services": {}}
    bind = "127.0.0.1:" if web == "lokal" else ""
    ids, taken, env = {"uid": str(os.getuid()), "gid": str(os.getgid())}, set(), {"DL_WEB": web}
    folder.mkdir(parents=True, exist_ok=True)
    if "jd" in which:
        cfg, out = APPS / "jdownloader", folder / "JDownloader"
        (cfg / "cfg").mkdir(parents=True, exist_ok=True)
        out.mkdir(exist_ok=True)
        api, gui, cnl = free_port(3128, taken), free_port(5800, taken), free_port(9666, taken)
        # Schnittstelle für bob einschalten, bevor JDownloader das erste Mal startet (von außen nur über 127.0.0.1 erreichbar)
        r = cfg / "cfg/org.jdownloader.api.RemoteAPIConfig.json"
        try:
            old = json.loads(r.read_text())
        except (OSError, ValueError):
            old = {}
        write(r, json.dumps({**old, "deprecatedapienabled": True, "deprecatedapilocalhostonly": False, "deprecatedapiport": 3128,
                             "externinterfaceenabled": True, "externinterfacelocalhostonly": False,
                             "jdanywhereapienabled": False}, indent=1))
        # Symbolleisten-Erweiterung aus: im Container gibt es keine Leiste, die Fehlermeldung blockiert sonst den ersten Start
        t = cfg / "cfg/org.jdownloader.gui.jdtrayicon.TrayExtension.json"
        if not t.exists():
            write(t, json.dumps({"enabled": False, "freshinstall": False}))
        comp["services"]["jdownloader"] = {
            "image": "jlesage/jdownloader-2:latest", "container_name": f"{PRE}jdownloader2", "restart": "unless-stopped",
            "ports": [f"{bind}{gui}:5800", f"127.0.0.1:{api}:3128", f"127.0.0.1:{cnl}:9666"],
            "environment": {"USER_ID": ids["uid"], "GROUP_ID": ids["gid"], "TZ": tz(), "KEEP_APP_RUNNING": "1", "DARK_MODE": "1"},
            "volumes": [f"{cfg}:/config", f"{out}:/output"]}
        env.update(JD_API=f"http://127.0.0.1:{api}", JD_WEB_PORT=gui, JD_CONTAINER=f"{PRE}jdownloader2")
    if "sab" in which:
        cfg, out = APPS / "sabnzbd", folder / "SABnzbd"
        cfg.mkdir(parents=True, exist_ok=True)
        out.mkdir(exist_ok=True)
        port, ini = free_port(8282, taken), cfg / "sabnzbd.ini"
        if not ini.exists():
            write(ini, "__version__ = 19\n__encoding__ = utf-8\n[misc]\nhost = 0.0.0.0\nport = 8080\nlanguage = de\n"
                       f"api_key = {secrets.token_hex(16)}\nnzb_key = {secrets.token_hex(16)}\n"
                       "download_dir = /downloads/.unfertig\ncomplete_dir = /downloads\nauto_browser = 0\n")
        comp["services"]["sabnzbd"] = {
            "image": "linuxserver/sabnzbd:latest", "container_name": f"{PRE}sabnzbd", "restart": "unless-stopped",
            "ports": [f"{bind}{port}:8080"], "environment": {"PUID": ids["uid"], "PGID": ids["gid"], "TZ": tz()},
            "volumes": [f"{cfg}:/config", f"{out}:/downloads"]}
        env.update(SAB_URL=f"http://127.0.0.1:{port}", SAB_WEB_PORT=port, SAB_CONTAINER=f"{PRE}sabnzbd", SAB_INI=ini)
    # JSON ist gültiges YAML – so kann kein Sonderzeichen im Pfad die Datei kaputt machen
    write(f, json.dumps(comp, indent=1, ensure_ascii=False))
    p = subprocess.run(["docker", "compose", "-f", str(f), "up", "-d"])
    if p.returncode:
        raise SystemExit("Docker konnte die Programme nicht starten (Meldung oben)")
    env_set(**env)
    if "jd" in which:       # beim ersten Mal aktualisiert sich JDownloader selbst; hängt er danach, hilft ein Neustart
        print("    JDownloader richtet sich ein (bis zu 3 Minuten) …", flush=True)
        ok = wait_jd(env["JD_API"], 100)
        if not ok:
            subprocess.run(["docker", "restart", env["JD_CONTAINER"]], capture_output=True)
            ok = wait_jd(env["JD_API"], 80)
        print("    JDownloader läuft" if ok else "    ! JDownloader antwortet noch nicht – in bob in ein paar Minuten nachsehen")


def wait_jd(url, sec):
    end = time.time() + sec
    while time.time() < end:
        try:
            with urllib.request.urlopen(url + "/downloadcontroller/getCurrentState", timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(3)
    return False


def cmd_jellyfin():
    """Jellyfin als Container installieren und fertig einrichten. Standardeingabe: {folder, user, password}"""
    d = json.load(sys.stdin)
    folder = Path(d["folder"]).expanduser()
    if not folder.is_absolute() or folder == Path("/") or any(c in str(folder) for c in ':"\n$'):
        raise SystemExit("Ungültiger Ordner für Filme und Serien")
    cfg, cache = APPS / "jellyfin/config", APPS / "jellyfin/cache"
    if (cfg / "data").exists():
        raise SystemExit("Hier liegen schon Jellyfin-Daten – nichts geändert: " + str(cfg))
    libs = [("Filme", "movies", folder / "Filme"), ("Serien", "tvshows", folder / "Serien")]
    for p in (cfg, cache, *(x[2] for x in libs)):
        p.mkdir(parents=True, exist_ok=True)
    port = free_port(8096, set())
    svc = {"image": "lscr.io/linuxserver/jellyfin:latest", "container_name": f"{PRE}jellyfin", "restart": "unless-stopped",
           "ports": [f"{port}:8096"], "environment": {"PUID": str(os.getuid()), "PGID": str(os.getgid()), "TZ": tz()},
           "volumes": [f"{cfg}:/config", f"{cache}:/config/cache", f"{folder}:{folder}"]}     # gleicher Pfad innen wie außen
    rt = subprocess.run(["docker", "info", "--format", "{{json .Runtimes}}"], capture_output=True, text=True).stdout
    if shutil.which("nvidia-smi") and '"nvidia"' in rt:
        svc["runtime"] = "nvidia"
        svc["environment"].update(NVIDIA_VISIBLE_DEVICES="all", NVIDIA_DRIVER_CAPABILITIES="compute,video,utility")
    elif os.path.isdir("/dev/dri"):
        svc["devices"] = ["/dev/dri:/dev/dri"]
    f = DATA / "stacks/jellyfin/docker-compose.yml"
    write(f, json.dumps({"name": f"{PRE}bob-jellyfin", "services": {"jellyfin": svc}}, indent=1, ensure_ascii=False))
    if subprocess.run(["docker", "compose", "-f", str(f), "up", "-d"]).returncode:
        raise SystemExit("Docker konnte Jellyfin nicht starten (Meldung oben)")
    url, token = f"http://127.0.0.1:{port}", ""

    def call(path, body=None, method=None):
        auth = 'MediaBrowser Client="bob", Device="bob", DeviceId="bob-installer", Version="1"' + (f', Token="{token}"' if token else "")
        data = json.dumps(body).encode() if body is not None else b"" if method == "POST" else None
        r = urllib.request.Request(url + path, data=data, method=method or ("POST" if body is not None else "GET"),
                                   headers={"Authorization": auth, "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=30) as x:
            t = x.read()
        return json.loads(t) if t.strip() else None

    print("    Jellyfin startet und wird eingerichtet (1–2 Minuten) …", flush=True)
    end = time.time() + 180
    while True:         # beim ersten Start antwortet Jellyfin erst mit 503, dann ist die Einrichtung bereit
        try:
            call("/Startup/User")
            break
        except Exception:
            if time.time() > end:
                raise SystemExit(f"Jellyfin antwortet nicht. Bitte im Browser einrichten: {url}")
            time.sleep(2)
    call("/Startup/Configuration", {"ServerName": socket.gethostname(), "UICulture": "de", "MetadataCountryCode": "DE", "PreferredMetadataLanguage": "de"})
    call("/Startup/User", {"Name": d["user"], "Password": d["password"]})
    call("/Startup/RemoteAccess", {"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False})
    call("/Startup/Complete", method="POST")
    token = call("/Users/AuthenticateByName", {"Username": d["user"], "Pw": d["password"]})["AccessToken"]
    call("/Auth/Keys?app=bob", method="POST")
    key = next(k["AccessToken"] for k in call("/Auth/Keys")["Items"] if k.get("AppName") == "bob")
    roots = [x for x in env_get("FILE_ROOTS").split(",") if x]
    if roots and not any(str(folder) == r or str(folder).startswith(r.rstrip("/") + "/") for r in roots):
        env_set(FILE_ROOTS=",".join([*roots, str(folder)]))
    env_set(JELLYFIN_URL=url, JELLYFIN_API_KEY=key, JELLYFIN_CONTAINER=f"{PRE}jellyfin", MEDIA_ROOT=folder)
    for name, kind, path in libs:
        q = urllib.parse.urlencode({"name": name, "collectionType": kind, "refreshLibrary": "false"})
        call(f"/Library/VirtualFolders?{q}", {"LibraryOptions": {"EnableRealtimeMonitor": True, "PreferredMetadataLanguage": "de",
             "MetadataCountryCode": "DE", "PathInfos": [{"Path": str(path)}]}})
    call("/Library/Refresh", method="POST")
    print(f"    Jellyfin ist fertig: Bibliotheken „Filme“ und „Serien“ in {folder}, mit bob verbunden")


def cmd_zugang():
    """Usenet-Server, Indexer und TMDB-Schlüssel aus der Standardeingabe eintragen: {usenet:{}, indexer:{}, tmdb:""}"""
    d, bad = json.load(sys.stdin), 0
    if (d.get("usenet") or {}).get("host"):
        from downloads import Downloads
        cfg = dict(l.split("=", 1) for l in ENV.read_text().splitlines() if "=" in l and not l.startswith("#"))
        dl = Downloads({"MEDIA_ROOT": "/media", **cfg}, None)
        end = time.time() + 120
        while not dl.sab_servers()["online"] and time.time() < end:
            time.sleep(2)
        try:
            u = d["usenet"]
            dl.sab_server("save", u)
            try:
                t = dl.sab_server("test", {**u, "name": u["host"]})
            except Exception:
                t = {"ok": False, "message": "keine Antwort"}
            print("    Usenet-Server gespeichert – " + ("Verbindung klappt" if t["ok"] else f"Test fehlgeschlagen: {t['message']}"))
        except Exception as e:
            bad = 1
            print(f"    ! Usenet-Server nicht gespeichert: {type(e).__name__ if 'http' in str(e) else e} – bitte in bob nachholen")
    if (d.get("indexer") or {}).get("url"):
        from media import Indexers
        try:
            Indexers(DATA / "indexers.json").save(d["indexer"])
            print("    Indexer gespeichert")
        except ValueError as e:
            bad = 1
            print(f"    ! Indexer nicht gespeichert: {e}")
    if d.get("tmdb"):
        env_set(TMDB_API_KEY=d["tmdb"])
        print("    TMDB-Schlüssel gespeichert")
    sys.exit(bad)


def cmd_filebot():
    """FileBot-Lizenz (.psm) von der Standardeingabe einspielen. FileBot läuft als Docker-Container und wird dabei geladen."""
    from downloads import Downloads
    cfg = dict(l.split("=", 1) for l in ENV.read_text().splitlines() if "=" in l and not l.startswith("#"))
    dl = Downloads({"MEDIA_ROOT": "/media", **cfg}, None)
    try:
        cmd = dl.save_license(sys.stdin.read())
    except (ValueError, OSError) as e:
        sys.exit(f"    {e}")
    p = subprocess.run(cmd, capture_output=True, text=True)
    lic = dl.license()
    if p.returncode or not lic["ok"]:
        sys.exit("    " + "\n    ".join((p.stdout + p.stderr).strip().splitlines()[-3:]))
    print(f"    FileBot-Lizenz gespeichert – gültig bis {lic['until'] or 'unbekannt'}")


def cmd_ziele():
    """Laufwerke, die sich als Backup-Ziel eignen: eingebunden unter /media oder /mnt, nicht die Systemplatte."""
    out = subprocess.run(["findmnt", "-rn", "-o", "TARGET,FSTYPE,OPTIONS"], capture_output=True, text=True).stdout
    for l in out.splitlines():
        t, fs, opt = (l.split(" ") + ["", ""])[:3]
        t = t.encode().decode("unicode_escape").encode("latin-1", "replace").decode("utf-8", "replace")
        if t.startswith(("/media/", "/mnt/")) and "ro" not in opt.split(",") and fs not in ("squashfs", "tmpfs", "overlay", "vfat"):
            try:
                u = shutil.disk_usage(t)
            except OSError:
                continue
            if u.free > 10e9:
                print(f"{t}\t{t.rsplit('/', 1)[1]} – {u.free / 1e9:.0f} GB frei")


def cmd_backup(target, private):
    """Einstellungen fürs Backup-Programm (JSON) ausgeben – install.sh reicht sie per sudo weiter."""
    p = subprocess.run([sys.executable, str(HERE / "server.py"), "backup-vorschlag"], capture_output=True, text=True)
    s = json.loads(p.stdout)
    if private == "ja":
        for k in ("DOCUMENTS", "PICTURES", "DESKTOP"):
            d = subprocess.run(["xdg-user-dir", k], capture_output=True, text=True).stdout.strip() if shutil.which("xdg-user-dir") else ""
            if d and os.path.isdir(d) and Path(d) != Path.home():
                s["sources"].append(d)
    ex = ["**/transcodes", "**/.cache", "**/*.log", "**/logs", "*.nma-part", "**/node_modules", str(APPS / "jellyfin/cache"),
          str(Path.home() / ".local/share/nodemaster-admin.vorher"), *s["excludes"]]
    repo = f"{target.rstrip('/')}/Backup-{socket.gethostname().split('.')[0]}"
    print(json.dumps({"sources": sorted(set(s["sources"])), "excludes": ex,
                      "targets": [{"name": Path(target).name, "repo": repo}], "enabled": True, "dumps": True}))


if __name__ == "__main__":
    {"apps": cmd_apps, "zugang": cmd_zugang, "filebot": cmd_filebot, "jellyfin": cmd_jellyfin, "ziele": cmd_ziele, "backup": cmd_backup}[sys.argv[1]](*sys.argv[2:])
