# bob – Box of Bits

Ein Dashboard für deinen Linux-PC oder Heimserver. bob läuft im Browser, auch am Handy, und kommt mit einem Einrichtungsfenster, das dich Schritt für Schritt führt.

*English: bob is a self-hosted dashboard for Linux home servers (Docker, files, downloads, Jellyfin, backups). The interface is currently German only.*

![Das Einrichtungsfenster](bilder/einrichtung.png)

## Was bob kann

- **Übersicht:** CPU, RAM, Grafikkarte, Netzwerk, Laufwerke mit SMART-Werten
- **Docker:** Container starten, stoppen, aktualisieren, neue anlegen
- **Dateien:** Dateimanager mit Suche, Vorschau und Hochladen
- **Downloads:** JDownloader und SABnzbd steuern, fertige Downloads umbenennen und einsortieren
- **Entdecken:** Filme und Serien suchen und abonnieren (eigener Newznab-Indexer und TMDB-Schlüssel nötig)
- **Jellyfin:** Status und laufende Streams
- **Backup:** jede Nacht verschlüsselt sichern (restic), mit Skript zum Wiederherstellen
- **Verkleinern:** Videos mit einer Nvidia-Karte nach H.265 umwandeln
- **Nachrichten:** aufs Handy über ntfy oder Telegram

Jeden Bereich kannst du ein- und ausschalten.

Zum Einsortieren braucht bob Jellyfin und einen kostenlosen TMDB-Schlüssel (themoviedb.org → Einstellungen → API). Damit erkennt bob Filme und Serien und benennt sie um. Ist ein Titel nicht eindeutig, fragt bob nach. Wer eine FileBot-Lizenz hat, kann sie zusätzlich einspielen, dann erkennt FileBot die Titel.

## Voraussetzungen

- Ubuntu 24.04 oder neuer (andere Systeme mit `apt` und systemd können klappen, sind aber nicht getestet)
- Ein Benutzer mit `sudo`-Rechten
- Docker ist freiwillig, wird aber für Downloads und die Jellyfin-Installation gebraucht

## Installieren

```bash
sudo apt install -y git
git clone https://github.com/Sinox0ne/bob.git
bash bob/install.sh
```

Starte den Befehl **ohne** `sudo`. Es öffnet sich ein Fenster im Browser. Ohne Bildschirm, zum Beispiel per SSH, kommen die Fragen im Terminal.

Nur ansehen, ohne etwas zu ändern: `bash bob/install.sh --vorschau`

## Aktualisieren

```bash
cd bob && git pull && bash install.sh
```

Zugang und Einstellungen bleiben erhalten.

## Sicherheit

- Anmeldung mit Passwort **und** Handy-Code, Sperre nach mehreren Fehlversuchen
- bob darf Container verwalten, Dateien löschen und den PC neu starten. Gib den Port 8765 deshalb **nie** offen ins Internet frei. Für unterwegs eignen sich Tailscale oder ein eigenes VPN.
- Deine Daten bleiben auf deinem PC. Nach außen geht nur, was du einrichtest: ntfy oder Telegram, TMDB, dein Indexer und die Update-Prüfung bei den Docker-Registries.
- Ist Claude Code installiert, kann bob unsichere Zuordnungen beim Einsortieren von Claude prüfen lassen. Dabei werden Datei- und Titelnamen verschickt. Das ist aus, bis du `CLAUDE_CHECK=1` in `~/.config/nodemaster-admin/admin.env` einträgst.

## Hinweise

Lade nur Inhalte, die du laden darfst. bob liefert keine Inhalte und keine Zugänge mit.

Dieses Projekt nutzt die TMDB-API, wird von TMDB aber weder unterstützt noch zertifiziert. Jellyfin, JDownloader, SABnzbd, FileBot, Tailscale und Docker gehören ihren jeweiligen Inhabern; bob ist mit ihnen nicht verbunden.

## Lizenz

[GPL-3.0](LICENSE)
