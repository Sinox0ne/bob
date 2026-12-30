# bob
- server.py = Server (nur Python-Standardbibliothek), static/ = Oberfläche (HTML/CSS/JS ohne Framework), areas.py = Bereiche an/aus.
- Installiert nach ~/.local/share/nodemaster-admin, Daten in ~/.config/nodemaster-admin (Zugang, 2FA: Inhalte nie anzeigen). Dienst nodemaster-admin, Port 8765.
- Einsortieren: FileBot mit gültiger Lizenz, sonst namer.py (eigene Erkennung über TMDB). Nur Eindeutiges zuordnen, sonst nachfragen.
- installer_web.py + einrichtung/index.html = Installationsfenster; es liest Zeilen `==> [n/8]` und `    ! …` aus install.sh. Format beibehalten.
- Prüfen: python3 -m py_compile *.py, node --check static/app.js, bash -n install.sh, bash install.sh --vorschau.
- Zugangsdaten nur über Standardeingabe weitergeben, nie als Argument oder in eine Ausgabe. Keine Emojis in der Oberfläche, SVG-Symbole (#i-…) nutzen.
