"""Push-Nachrichten aufs Handy über ntfy und/oder Telegram."""
import base64
import json
import threading
import time
import urllib.parse
import urllib.request

DEFAULTS = {
    "ntfy_url": "",            # z. B. https://ntfy.sh/bob-geheimes-thema
    "telegram_token": "",
    "telegram_chat": "",
    "alerts": {
        "disk_full": True,     # Laufwerk über 90 %
        "smart": True,         # SMART-Warnung
        "container": True,     # Container abgestürzt / unhealthy
        "temp": True,          # CPU/GPU über 85 °C
        "login": True,         # Anmeldungen und Fehlversuche
        "boot": True,          # Server wieder online
        "disks": True,         # Laufwerk angesteckt/abgezogen
        "updates": True,       # neue Image-Versionen
        "jobs": True,          # Aufgabe fehlgeschlagen
        "backup": True,        # Backup fehlgeschlagen / zu alt
        "subs": True,          # Abos: neue Folge / bessere Fassung auf Deutsch
        "projects": True,      # Web-Dienste antworten nicht
    },
}


class Notifier:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.cfg = json.loads(json.dumps(DEFAULTS))
        if path.exists():
            try:
                saved = json.loads(path.read_text())
                self.cfg.update({k: v for k, v in saved.items() if k != "alerts"})
                self.cfg["alerts"].update(saved.get("alerts", {}))
            except ValueError:
                pass
        self.recent = []      # zuletzt gesendet (für die Anzeige)

    def settings(self, public=True):
        with self.lock:
            c = json.loads(json.dumps(self.cfg))
        if public and c["telegram_token"]:
            c["telegram_token"] = c["telegram_token"][:6] + "…"
        return c

    def save(self, data):
        with self.lock:
            for k in ("ntfy_url", "telegram_chat"):
                if k in data:
                    self.cfg[k] = str(data[k]).strip()[:300]
            tok = str(data.get("telegram_token", "")).strip()
            if tok and "…" not in tok:
                self.cfg["telegram_token"] = tok[:200]
            elif "telegram_token" in data and not tok:
                self.cfg["telegram_token"] = ""
            for k, v in (data.get("alerts") or {}).items():
                if k in self.cfg["alerts"]:
                    self.cfg["alerts"][k] = bool(v)
            self.path.write_text(json.dumps(self.cfg, indent=2))
            self.path.chmod(0o600)

    @property
    def configured(self):
        return bool(self.cfg["ntfy_url"] or (self.cfg["telegram_token"] and self.cfg["telegram_chat"]))

    def send(self, kind, title, message, priority=3, tags="", force=False):
        """kind = Schlüssel aus alerts; force = immer senden (Test)."""
        if not force and not self.cfg["alerts"].get(kind, True):
            return
        if not self.configured:
            return
        self.recent = ([{"ts": time.time(), "title": title, "message": message}] + self.recent)[:30]
        threading.Thread(target=self._send, args=(title, message, priority, tags), daemon=True).start()

    def _send(self, title, message, priority, tags):
        c = self.settings(public=False)
        if c["ntfy_url"]:
            try:
                # HTTP-Header sind nur ASCII – Umlaute daher nach RFC 2047 kodieren (versteht ntfy).
                enc_title = title if title.isascii() else f"=?UTF-8?B?{base64.b64encode(title.encode()).decode()}?="
                req = urllib.request.Request(c["ntfy_url"], data=message.encode(), method="POST", headers={
                    "Title": enc_title, "Priority": str(priority), "Tags": tags})
                urllib.request.urlopen(req, timeout=10).close()
            except Exception as e:
                print("ntfy:", e)
        if c["telegram_token"] and c["telegram_chat"]:
            try:
                body = urllib.parse.urlencode({"chat_id": c["telegram_chat"], "text": f"{title}\n{message}"}).encode()
                urllib.request.urlopen(f"https://api.telegram.org/bot{c['telegram_token']}/sendMessage",
                                       data=body, timeout=10).close()
            except Exception as e:
                print("telegram:", e)
