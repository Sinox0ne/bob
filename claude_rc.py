"""Claude-Fernsteuerung (Remote Control): je freigegebenem Ordner ein systemd-User-Dienst
claude-<name>.service, der in einer eigenen tmux-Sitzung `claude-rc-loop <Name>` startet
."""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

HOME = Path.home()
UNIT_DIR = HOME / ".config/systemd/user"
TRASH = HOME / ".config/systemd/user-sicherung-entfernt"
LOOP = HOME / ".local/bin/claude-rc-loop"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")
EXEC_RE = re.compile(r'tmux -L (\S+) new-session .*?-c "([^"]+)" "[^"]*claude-rc-loop')

UNIT = """[Unit]
Description=Claude Remote Control – {name} ({base})

[Service]
Type=forking
ExecStart=/usr/bin/tmux -L {name} new-session -d -s {name} -c "{dir}" "%h/.local/bin/claude-rc-loop {name}"
ExecStop=/usr/bin/tmux -L {name} kill-server
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
"""


def _env():
    run = f"/run/user/{os.getuid()}"
    return {**os.environ, "XDG_RUNTIME_DIR": run, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/bus"}


def _run(*cmd, timeout=20):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_env())
    return r.returncode, (r.stdout + r.stderr).strip()


def _sysctl(*args):
    return _run("systemctl", "--user", *args)


class ClaudeRC:
    def __init__(self, roots, blocked):
        self.roots = [Path(os.path.realpath(r)) for r in [HOME, *roots]]
        self.blocked = [Path(os.path.realpath(b)) for b in blocked]
        self.cache = {}     # Name -> (Zeit, Zustand aus dem tmux-Fenster)

    # ---------------------------------------------------------- Lesen
    def _units(self):
        out = []
        for f in sorted(UNIT_DIR.glob("claude-*.service")):
            m = EXEC_RE.search(f.read_text(errors="replace"))
            if m:
                out.append({"unit": f.name, "name": m.group(1),
                            "dir": m.group(2).replace("%h", str(HOME))})
        return out

    def _pane(self, name):
        """Letzte Zeilen der tmux-Sitzung. Läuft über systemd-run, weil der Admin-Dienst ein
        eigenes /tmp hat (PrivateTmp) und die tmux-Sockets sonst nicht sieht."""
        hit = self.cache.get(name)
        if hit and time.time() - hit[0] < 15:
            return hit[1]
        code, out = _run("systemd-run", "--user", "--pipe", "--quiet", "--wait",
                         "tmux", "-L", name, "capture-pane", "-p", "-t", name, timeout=10)
        lines = [l for l in out.splitlines() if l.strip()] if code == 0 else []
        self.cache[name] = (time.time(), lines)
        return lines

    @staticmethod
    def _state(lines):
        # Von unten nach oben: der jüngste Zustand zählt
        for l in reversed(lines):
            if "Connected" in l:
                return "ok", "verbunden"
            if "must be logged in" in l or "auth login" in l:
                return "bad", "nicht angemeldet – im Terminal „claude auth login“"
            if "Warte auf Netz" in l:
                return "warn", "wartet aufs Netz"
            if "neuer Versuch" in l or "Error" in l:
                return "warn", "startet neu …"
        return "warn", "startet …"

    def list(self):
        items = []
        for u in self._units():
            _, active = _sysctl("is-active", u["unit"])
            _, enabled = _sysctl("is-enabled", u["unit"])
            _, since = _sysctl("show", "-p", "ActiveEnterTimestampMonotonic", "--value", u["unit"])
            it = {**u, "active": active == "active", "enabled": enabled == "enabled",
                  "exists": Path(u["dir"]).is_dir()}
            if it["active"]:
                it["level"], it["status"] = self._state(self._pane(u["name"]))
                try:
                    up = time.monotonic() - int(since) / 1e6
                    it["since"] = int(time.time() - up)
                except ValueError:
                    pass
            else:
                it["level"], it["status"] = "bad", "aus"
            items.append(it)
        return {"sessions": items, "suggest": self.suggest(items), "ready": LOOP.exists()}

    def suggest(self, items):
        """Ordner, in denen Claude Code schon benutzt wurde, die aber noch keine Fernsteuerung haben."""
        have = {os.path.realpath(i["dir"]) for i in items}
        try:
            projects = json.loads((HOME / ".claude.json").read_text()).get("projects", {})
        except (OSError, ValueError):
            return []
        out = []
        for p in projects:
            rp = os.path.realpath(p)
            if rp not in have and rp != str(HOME) and os.path.isdir(rp) and self._allowed(Path(rp)):
                out.append({"dir": rp, "name": self.default_name(rp)})
        return sorted(out, key=lambda x: x["dir"].lower())

    @staticmethod
    def default_name(path):
        return re.sub(r"[^A-Za-z0-9_-]+", "_", Path(path).name).strip("_-")[:40] or "Projekt"

    # ---------------------------------------------------------- Ändern
    def _allowed(self, p):
        if any(p == b or b in p.parents for b in self.blocked):
            return False
        return any(p == r or r in p.parents for r in self.roots)

    def _find(self, name):
        u = next((u for u in self._units() if u["name"] == name), None)
        if not u:
            raise ValueError("Diese Sitzung gibt es nicht")
        return u

    def add(self, name, folder, autostart=True):
        name = str(name or "").strip()
        if not NAME_RE.fullmatch(name):
            raise ValueError("Name: 2–40 Zeichen, nur Buchstaben, Ziffern, _ und - (keine Leerzeichen)")
        p = Path(os.path.realpath(str(folder or "").strip()))
        if not p.is_dir():
            raise ValueError("Ordner gibt es nicht")
        if p == HOME or not self._allowed(p):
            raise ValueError("Dieser Ordner darf nicht freigegeben werden")
        if '"' in str(p) or "%" in str(p) or "\n" in str(p):
            raise ValueError("Ordnername mit \" oder % geht nicht")
        units = self._units()
        if any(u["name"].lower() == name.lower() for u in units):
            raise ValueError("Name ist schon vergeben")
        if any(os.path.realpath(u["dir"]) == str(p) for u in units):
            raise ValueError("Dieser Ordner ist schon freigegeben")
        if not LOOP.exists():
            raise RuntimeError(f"{LOOP} fehlt")
        unit = f"claude-{name.lower()}.service"
        if (UNIT_DIR / unit).exists():
            raise ValueError("Dienstname ist schon belegt")
        d = str(p)
        if d.startswith(str(HOME) + "/"):
            d = "%h" + d[len(str(HOME)):]
        UNIT_DIR.mkdir(parents=True, exist_ok=True)
        (UNIT_DIR / unit).write_text(UNIT.format(name=name, base=p.name, dir=d))
        _sysctl("daemon-reload")
        code, out = _sysctl(*(["enable", "--now"] if autostart else ["start"]), unit)
        if code:
            raise RuntimeError(out or "Start fehlgeschlagen")
        return {"name": name, "unit": unit, "dir": str(p)}

    def remove(self, name):
        u = self._find(name)
        _sysctl("disable", "--now", u["unit"])
        TRASH.mkdir(parents=True, exist_ok=True)
        shutil.move(str(UNIT_DIR / u["unit"]), str(TRASH / f"{u['unit']}.{time.strftime('%Y-%m-%d_%H%M%S')}"))
        _sysctl("daemon-reload")
        self.cache.pop(name, None)

    def control(self, name, act):
        u = self._find(name)
        if act in ("enable", "disable"):     # beim Server-Neustart mitstarten ja/nein (läuft jetzt weiter wie es ist)
            code, out = _sysctl(act, u["unit"])
            if code:
                raise RuntimeError(out or "Fehlgeschlagen")
            return
        if act not in ("restart", "stop", "start"):
            raise ValueError("Unbekannte Aktion")
        self.cache.pop(name, None)
        # Nicht auf das Ende warten: trifft es die eigene Sitzung (Claude_BOB), soll die Antwort noch rausgehen
        subprocess.Popen(["systemctl", "--user", act, u["unit"]], env=_env(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
