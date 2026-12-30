"""Bereiche von bob: was ist auf diesem PC eingeschaltet? Gespeichert in areas.json im Datenordner.
Ohne Datei ist alles an (wie bisher). Umschalten: Dashboard → System → „Bereiche“ (Admin-Modus) oder install.sh."""
import json
import os
import threading
from pathlib import Path

# Schlüssel -> (Name, Erklärung, Symbol, gesperrte API-Pfade)
AREAS = {
    "docker": ("Docker", "Container, Dienste, Updates", "box", ("/api/docker", "/api/updates")),
    "files": ("Dateien", "Dateimanager und Suche", "dir", ("/api/files",)),
    "downloads": ("Downloads", "JDownloader und SABnzbd", "download", ("/api/dl/",)),
    "find": ("Entdecken", "Filme und Serien suchen, Abos (Indexer nötig)", "sparkle", ("/api/media/",)),
    "sort": ("Einsortieren", "Fertige Downloads umbenennen und nach Jellyfin", "folder",
             ("/api/dl/filebot", "/api/dl/finished", "/api/dl/poster", "/api/dl/idinfo")),
    "jellyfin": ("Jellyfin", "Status und laufende Streams", "film", ("/api/jellyfin/",)),
    "shrink": ("Verkleinern", "Videos nach H.265 (Nvidia-Karte nötig)", "zap", ("/api/shrink",)),
    "inventory": ("Inhaltslisten", "Filme und Serien je Platte als Liste", "filetext", ("/api/inventory",)),
    "backup": ("Backup", "Anzeige und Erinnerungen", "save", ("/api/backup",)),
    "claude": ("Claude-Fernsteuerung", "Ordner für Claude freigeben", "message", ("/api/claude",)),
}
PARENT = {"find": "downloads", "sort": "downloads"}       # gehören zu Downloads: ist das aus, sind sie es auch
FILE = Path(os.environ.get("NMA_DATA", Path.home() / ".config/nodemaster-admin")) / "areas.json"
_lock = threading.Lock()


def _load():
    try:
        d = json.loads(FILE.read_text())
        return {k: bool(d.get(k, d.get(PARENT.get(k), False))) for k in AREAS}
    except (OSError, ValueError, AttributeError):
        return {k: True for k in AREAS}


_state = _load()


def on(key):
    return _state.get(key, True) and (key not in PARENT or _state.get(PARENT[key], True))


def state():
    return dict(_state)


def save(new):
    """Nur bekannte Bereiche übernehmen, sicher schreiben."""
    global _state
    with _lock:
        s = {k: bool(new.get(k, _state[k])) for k in AREAS}
        FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=1))
        os.replace(tmp, FILE)
        _state = s
    return s


def blocked(path):
    """Gehört der API-Pfad zu einem ausgeschalteten Bereich?"""
    return next((AREAS[k][0] for k in AREAS if not on(k) and AREAS[k][3] and path.startswith(AREAS[k][3])), None)


def body_class():
    return " ".join(f"no-{k}" for k in AREAS if not on(k))
