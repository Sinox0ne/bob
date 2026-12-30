#!/usr/bin/env bash
# bob installieren, aktualisieren oder Bereiche ändern – für jeden Linux-PC (Ubuntu, Mint, Debian). OHNE sudo starten.
#   bash install.sh              installieren / aktualisieren im Installationsfenster (Zugang und Einstellungen bleiben erhalten)
#   bash install.sh --vorschau   das Installationsfenster nur ansehen – ändert nichts
#   bash install.sh --terminal   ohne Fenster, alle Fragen im Terminal (automatisch, wenn es keinen Bildschirm gibt)
#   bash install.sh --bereiche   nur auswählen, was bob zeigen soll
#   bash install.sh --downloads  JDownloader / SABnzbd (Usenet, Indexer) nachträglich einrichten
#   bash install.sh --jellyfin   Jellyfin nachträglich installieren und mit bob verbinden
#   bash install.sh --unterwegs  Zugang von unterwegs einrichten (Tailscale oder etwas Eigenes)
#   bash install.sh --probe      alles fragen und anzeigen, aber NICHTS ändern
set -euo pipefail
[ "$(id -u)" -ne 0 ] || { echo "Bitte NICHT mit sudo starten, sondern:  bash install.sh"; exit 1; }
command -v apt-get >/dev/null || { echo "Dieser Installer braucht Ubuntu, Linux Mint oder Debian."; exit 1; }
MODE="${1:-}"
case "$MODE" in ""|--vorschau|--terminal|--aus-dashboard|--bereiche|--downloads|--jellyfin|--unterwegs|--tailscale|--probe) ;; *) echo "Unbekannt: $MODE  (möglich: --vorschau, --terminal, --bereiche, --downloads, --jellyfin, --unterwegs, --probe)"; exit 1;; esac
SRC="$(cd "$(dirname "$0")" && pwd)"; APP="$HOME/.local/share/nodemaster-admin"; DATA="$HOME/.config/nodemaster-admin"
ME="$(id -un)"; PY=/usr/bin/python3
FENSTER=0; case "$MODE" in --vorschau|--aus-dashboard) FENSTER=1;; esac
if [ -z "$MODE" ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  for b in google-chrome google-chrome-stable chromium chromium-browser brave-browser microsoft-edge vivaldi firefox xdg-open; do
    if command -v "$b" >/dev/null; then FENSTER=1; break; fi
  done
fi
[ $FENSTER = 1 ] || [ -t 0 ] || { echo "Bitte direkt in einem Terminal starten."; exit 1; }
[ $FENSTER = 1 ] || command -v whiptail >/dev/null || sudo apt-get install -y whiptail >/dev/null
abbruch() { echo "Abgebrochen – es wurde nichts geändert."; exit 1; }

# ---------- Was gibt es auf diesem PC? ----------
CONT="$(docker ps -a --format '{{.Names}} {{.Image}}' 2>/dev/null || true)"
hat() { grep -qiE "$1" <<<"$CONT"; }
# Das ganze bob ist vorausgewählt – aus bleibt nur, was dieser PC nicht kann.
WAHL_EXTRA=()      # zusätzliche Bereiche für die Auswahl im Terminal
declare -A AN=([docker]=ON [files]=ON [downloads]=ON [find]=ON [sort]=ON [jellyfin]=ON [shrink]=OFF [inventory]=ON [backup]=ON [claude]=ON)
DOCKER=1; command -v docker >/dev/null || { DOCKER=0; AN[docker]=OFF; AN[downloads]=OFF; AN[find]=OFF; AN[sort]=OFF; }
if command -v nvidia-smi >/dev/null; then AN[shrink]=ON; fi
if [ ! -x "$HOME/.local/bin/claude" ]; then AN[claude]=OFF; fi
ts_ip() { tailscale ip -4 2>/dev/null | head -1 || true; }
TSDA=0; ! command -v tailscale >/dev/null || TSDA=1; TSIP="$(ts_ip)"      # installiert? schon verbunden?
JFDA=0      # Jellyfin schon da? (Container, installiertes Paket oder etwas, das sich auf 8096 als Jellyfin meldet)
if hat '^jellyfin |/jellyfin(:|@|$)' || systemctl cat jellyfin.service >/dev/null 2>&1 \
  || [[ "$(curl -sf -m 2 http://127.0.0.1:8096/System/Info/Public 2>/dev/null || true)" == *'"ProductName"'* ]]; then JFDA=1; fi
GPU="keine auslesbare"; ! command -v nvidia-smi >/dev/null || GPU="$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1 || true)"
AKKU=nein; ! ls -d /sys/class/power_supply/BAT* >/dev/null 2>&1 || AKKU=ja
# Schon einmal ausgewählt? Dann ist diese Auswahl vorbelegt.
if [ -f "$DATA/areas.json" ]; then
  while read -r k v; do [ -z "${AN[$k]:-}" ] || AN[$k]=$v; done < <("$PY" -c 'import json,sys
for k,v in json.load(open(sys.argv[1])).items(): print(k, "ON" if v else "OFF")' "$DATA/areas.json")
fi

waehlen() {
  local d; d=$([ -x "$(command -v docker)" ] && echo "Docker – Container, Dienste, Updates" || echo "Docker – hier nicht installiert")
  local JFTEXT="Jellyfin – noch nicht installiert (wird gleich gefragt)"; [ $JFDA = 0 ] || JFTEXT="Jellyfin – ist schon installiert"
  AUSWAHL="$(whiptail --title "bob – Was soll eingeschaltet sein?" --ok-button "Weiter" --cancel-button "Abbrechen" --separate-output --notags \
    --checklist "Leertaste = an/aus · Pfeiltasten = bewegen · Tab = zu „Weiter“\nAlles, was dieser PC kann, ist schon angekreuzt.\nSpäter änderbar in bob: System → Bereiche." 23 76 11 \
    docker        "$d" "${AN[docker]}" \
    files         "Dateien – Dateimanager und Suche" "${AN[files]}" \
    downloads     "Downloads – JDownloader, SABnzbd" "${AN[downloads]}" \
    find          "  Entdecken – Filme/Serien suchen, Abos (zu Downloads)" "${AN[find]}" \
    sort          "  Einsortieren – umbenennen und nach Jellyfin (zu Downloads)" "${AN[sort]}" \
    jellyfin      "$JFTEXT" "${AN[jellyfin]}" \
    "${WAHL_EXTRA[@]}" \
    shrink        "Verkleinern – Videos nach H.265 (nur Nvidia)" "${AN[shrink]}" \
    inventory     "Inhaltslisten – Filme und Serien je Platte" "${AN[inventory]}" \
    backup        "Backup – tägliche Sicherung mit Passwort" "${AN[backup]}" \
    claude        "Claude-Fernsteuerung – Ordner freigeben" "${AN[claude]}" 3>&1 1>&2 2>&3)" || abbruch
}
an() { grep -qx "$1" <<<"$AUSWAHL"; }
bereiche_speichern() {
  mkdir -p "$DATA"; chmod 700 "$DATA"
  printf '%s\n' "$AUSWAHL" | NMA_DATA="$DATA" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SRC" "$PY" -c 'import sys, areas
w = set(sys.stdin.read().split()); areas.save({k: k in w for k in areas.AREAS})'
}
frage() { whiptail --title "bob" --ok-button "Weiter" --cancel-button "Abbrechen" --inputbox "$1" 11 72 "$2" 3>&1 1>&2 2>&3 || abbruch; }
geheim() { whiptail --title "bob" --ok-button "Weiter" --cancel-button "Abbrechen" --passwordbox "$1" 11 72 3>&1 1>&2 2>&3 || abbruch; }
janein() { whiptail --title "bob" --yes-button "Ja" --no-button "${3:-Nein}" ${2:+--defaultno} --yesno "$1" 13 72; }
sauber() { tr -d '\n\r"'"'"'\\' <<<"$1"; }

# ---------- Download-Programme ----------
FBLIC=""; PROGS=""; DLDIR=""; DLWEB=lokal; UHOST=""; UPORT=563; USSL=1; UUSER=""; UPASS=""; UCONN=20; INAME=""; IURL=""; IKEY=""; TMDB=""
fragen_downloads() {
  local w=() v
  if [ $DOCKER = 0 ]; then echo "Hinweis: JDownloader und SABnzbd brauchen Docker – übersprungen."; return 0; fi
  hat '^jdownloader2 ' || w+=(jd "JDownloader – Links von Hostern laden" ON)
  hat '^sabnzbd ' || w+=(sab "SABnzbd – aus dem Usenet laden" ON)
  if [ ${#w[@]} -gt 0 ]; then
    PROGS="$(whiptail --title "bob – Download-Programme" --ok-button "Weiter" --cancel-button "Abbrechen" --separate-output --notags \
      --checklist "Was soll mitinstalliert werden? (Leertaste = an/aus)\nBeides läuft als Docker-Container und wird in bob bedient." 13 72 2 "${w[@]}" 3>&1 1>&2 2>&3)" || abbruch
  fi
  if [ -n "$PROGS" ]; then
    DLDIR="$(sauber "$(frage "In welchen Ordner sollen die Downloads?" "$HOME/Downloads/bob")")"
    if janein "Bedienen kannst du beide in bob.\n\nIhre EIGENEN Oberflächen haben kein Passwort. Sollen sie trotzdem im ganzen Heimnetz erreichbar sein?\n\n(Nein = nur direkt an diesem PC – sicherer)" 1; then DLWEB=netz; fi
  fi
  if grep -qx sab <<<"$PROGS" && janein "Usenet-Zugang jetzt eintragen?\n\n(Später geht es in bob: Downloads → SABnzbd → Server)" "" "Später"; then
    UHOST="$(sauber "$(frage "Usenet-Server (z. B. news.anbieter.de):" "")")"
    if [ -n "$UHOST" ]; then
      UPORT="$(sauber "$(frage "Port (563 = verschlüsselt, 119 = unverschlüsselt):" "563")")"; [ "$UPORT" != 119 ] || USSL=0
      UUSER="$(sauber "$(frage "Benutzername beim Usenet-Anbieter:" "")")"
      UPASS="$(geheim "Passwort beim Usenet-Anbieter (wird nicht angezeigt):")"
      UCONN="$(sauber "$(frage "Wie viele Verbindungen erlaubt dein Anbieter?" "20")")"
    fi
  fi
  if { [ "$MODE" = --downloads ] || an find; } && [ ! -f "$DATA/indexers.json" ] && janein "Indexer jetzt eintragen? Damit kannst du in bob unter „Entdecken“ suchen.\n\n(Später geht es in bob: Downloads → Entdecken → Indexer)" "" "Später"; then
    IURL="$(sauber "$(frage "Adresse des Indexers (https://…):" "https://")")"; [ "$IURL" != "https://" ] || IURL=""
    if [ -n "$IURL" ]; then
      INAME="$(sauber "$(frage "Name des Indexers:" "$(sed -E 's#^https?://(www\.)?([^/]+).*#\2#' <<<"$IURL")")")"
      IKEY="$(geheim "API-Schlüssel des Indexers (steht dort in deinem Profil, wird nicht angezeigt):")"
    fi
  fi
}
# ---------- TMDB-Schlüssel (Titel erkennen, Cover) ----------
fragen_tmdb() {
  ! grep -q '^TMDB_API_KEY=.' "$DATA/admin.env" 2>/dev/null || return 0
  TMDB="$(geheim "TMDB-Schlüssel: Damit erkennt bob Filme und Serien, benennt sie richtig und zeigt Cover.\nKostenlos auf themoviedb.org (Einstellungen → API).\n\nLeer lassen = später in bob eintragen.")"
}
# ---------- FileBot-Lizenz (freiwillig, fürs Einsortieren) ----------
fragen_filebot() {
  local f
  [ $DOCKER = 1 ] || return 0
  ! ls /DATA/AppData/filebot/filebot/license.txt "$HOME/.local/share/bob-apps/filebot/filebot/license.txt" 2>/dev/null | grep -q . || return 0
  janein "Hast du eine FileBot-Lizenz (Datei .psm von filebot.net)?\n\nDie ist nicht nötig: Ohne sie erkennt bob die Titel selbst mit dem TMDB-Schlüssel." 1 "Nein" || return 0
  while :; do
    f="$(sauber "$(frage "Wo liegt die Lizenz-Datei?" "$HOME/Downloads/FileBot_License.psm")")"; f="${f/#\~/$HOME}"
    if [ -f "$f" ] && [ "$(stat -c %s "$f")" -lt 20000 ] && grep -q "BEGIN PGP SIGNED MESSAGE" "$f"; then FBLIC="$(cat "$f")"; return 0; fi
    janein "Das ist keine FileBot-Lizenz oder die Datei gibt es nicht. Nochmal versuchen?" "" "Später" || return 0
  done
}
filebot_einrichten() {
  echo "    lade FileBot und spiele die Lizenz ein"
  printf '%s\n' "$FBLIC" | PYTHONDONTWRITEBYTECODE=1 "$PY" "$SRC/einrichten.py" filebot || echo "    ! FileBot-Lizenz nicht eingespielt – bitte in bob unter Downloads nachholen."
}
# ---------- Zugang von unterwegs (Tailscale) ----------
EXTERN=nein; TSAN=0
fragen_extern() {      # Tailscale, etwas Eigenes oder gar nicht
  local t="Tailscale – einfach und privat (wird installiert)"
  if [ -n "$TSIP" ]; then t="Tailscale – ist schon verbunden"; elif [ $TSDA = 1 ]; then t="Tailscale – ist installiert, nur noch anmelden"; fi
  EXTERN="$(whiptail --title "bob – von unterwegs" --ok-button "Weiter" --cancel-button "Abbrechen" --notags --default-item nein \
    --menu "Möchtest du bob auch von unterwegs nutzen?" 15 72 5 \
    nein "Nein, nur zu Hause" tailscale "$t" anders "Ja, aber ich nutze etwas anderes" 3>&1 1>&2 2>&3)" || abbruch
  if [ "$EXTERN" = anders ]; then
    EXTERN="$(whiptail --title "bob – von unterwegs" --ok-button "Weiter" --cancel-button "Abbrechen" --notags \
      --menu "Was nutzt du? bob zeigt dir am Ende, was du dort eintragen musst.\n(An deinem System wird dafür nichts verändert.)" 16 72 5 \
      vpn "Eigenes VPN (Fritzbox, WireGuard, ZeroTier …)" cloudflare "Cloudflare-Tunnel" \
      proxy "Eigene Domain mit Reverse-Proxy (Nginx, Caddy …)" sonst "Etwas anderes" 3>&1 1>&2 2>&3)" || abbruch
  fi
  if [ "$EXTERN" = tailscale ] && [ -z "$TSIP" ]; then TSAN=1; fi
}
extern_speichern() {   # bob sagen, ob es hinter Cloudflare steht (echte Besucher-Adresse für die Anmeldesperre)
  [ "$EXTERN" = cloudflare ] || return 0
  sed -i '/^BEHIND=/d' "$DATA/admin.env"; echo "BEHIND=cloudflare" >> "$DATA/admin.env"
}
extern_hinweis() {     # $1 = Port
  local ip; ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p' || true)"; ip="${ip:-IP-DIESES-PCS}"
  case "$EXTERN" in
    vpn) echo " Von unterwegs:    VPN verbinden, dann  http://$ip:$1  öffnen" ;;
    cloudflare)
      echo " Von unterwegs:    im Cloudflare-Tunnel einen „Public Hostname“ anlegen, Typ HTTP, Ziel:"
      echo "                     localhost:$1   (cloudflared direkt auf diesem PC)"
      echo "                     $ip:$1   (cloudflared als Docker-Container)"
      echo "   Wichtig: davor „Cloudflare Access“ einschalten, damit nur du die Seite überhaupt siehst." ;;
    proxy)
      echo " Von unterwegs:    im Reverse-Proxy als Ziel  http://$ip:$1  eintragen"
      echo "   Nur mit HTTPS freigeben. Der Proxy muss „Host“ und „X-Forwarded-Proto“ weitergeben (sonst klappt die Anmeldung nicht)." ;;
    sonst)
      echo " Von unterwegs:    deinen Zugang auf  http://$ip:$1  zeigen lassen"
      echo "   Bitte keinen Port im Router offen ins Internet freigeben – das wäre unverschlüsselt." ;;
  esac
}
tailscale_einrichten() {
  if ! command -v tailscale >/dev/null; then
    echo "    installiere Tailscale (offizielles Skript von tailscale.com)"
    local f; f="$(mktemp)"
    if ! curl -fsSL https://tailscale.com/install.sh -o "$f" || ! sudo sh "$f" >"$f.log" 2>&1; then
      tail -5 "$f.log" 2>/dev/null || true; rm -f "$f" "$f.log"
      echo "    ! Tailscale ließ sich nicht installieren. Nochmal: bash install.sh --unterwegs"; return 0
    fi
    rm -f "$f" "$f.log"
  fi
  echo; echo "    JETZT ANMELDEN: Link im Browser öffnen oder den Code mit dem Handy scannen."
  echo "    Nimm auf allen Geräten dasselbe Konto. (Abbrechen: Strg+C – bob läuft trotzdem)"; echo
  local neu=(); [ $TSDA = 1 ] || neu=(--accept-dns=false)       # eigene Einstellungen eines vorhandenen Tailscale nicht anfassen
  trap ':' INT
  sudo timeout --foreground 600 tailscale up --qr "${neu[@]}" || true
  trap - INT
  TSIP="$(ts_ip)"
  if [ -n "$TSIP" ]; then echo "    verbunden: $TSIP"; else echo "    ! Noch nicht verbunden. Nachholen: bash install.sh --unterwegs"; fi
}
ts_hinweis() {
  echo " Von unterwegs:    http://$TSIP:$1"
  echo "   Auf Handy/Laptop die App „Tailscale“ installieren und mit demselben Konto anmelden."
  echo "   Tipp: auf login.tailscale.com bei diesem PC „Disable key expiry“ wählen, sonst musst du dich nach 180 Tagen neu anmelden."
}
# ---------- Jellyfin ----------
JFNEU=0; JFDIR=""; JFUSER=""; JFPASS=""
fragen_jellyfin() {
  local p2
  if [ $DOCKER = 0 ]; then echo "Hinweis: Jellyfin wird als Docker-Container installiert – Docker fehlt, übersprungen."; return 0; fi
  janein "Jellyfin ist auf diesem PC noch nicht installiert.\n\nSoll es mitinstalliert werden? bob richtet es fertig ein (Benutzer, Bibliotheken „Filme“ und „Serien“, Verbindung zu bob)." || return 0
  JFDIR="$(sauber "$(frage "In welchem Ordner liegen deine Filme und Serien?\n(Darin werden „Filme“ und „Serien“ angelegt, falls sie fehlen)" "$HOME/Medien")")"
  JFUSER="$(sauber "$(frage "Benutzername für Jellyfin:" "$ME")")"
  while :; do
    JFPASS="$(geheim "Neues Passwort für Jellyfin (wird nicht angezeigt).\nJellyfin ist im Heimnetz erreichbar – bitte ein gutes nehmen.")"
    [ -n "$JFPASS" ] || { whiptail --title "bob" --msgbox "Bitte ein Passwort eingeben." 8 50; continue; }
    p2="$(geheim "Passwort zur Kontrolle noch einmal:")"
    [ "$JFPASS" != "$p2" ] || break
    whiptail --title "bob" --msgbox "Die beiden Passwörter sind verschieden – bitte nochmal." 8 60
  done
  JFNEU=1
}
jellyfin_einrichten() {
  echo "    lade Jellyfin (beim ersten Mal ein paar Minuten)"
  printf '%s\0' "$JFDIR" "$JFUSER" "$JFPASS" | "$PY" -c 'import sys, json
f, u, p = sys.stdin.read().split("\0")[:3]
json.dump({"folder": f, "user": u, "password": p}, sys.stdout)' | PYTHONDONTWRITEBYTECODE=1 "$PY" "$SRC/einrichten.py" jellyfin \
    || { echo "    ! Jellyfin ist nicht fertig eingerichtet (Meldung oben)."; JFNEU=0; }
}
downloads_einrichten() {
  if [ -n "$PROGS" ]; then
    echo "    lade und starte: $(tr '\n' ' ' <<<"$PROGS")(beim ersten Mal ein paar Minuten)"
    # shellcheck disable=SC2086
    PYTHONDONTWRITEBYTECODE=1 "$PY" "$SRC/einrichten.py" apps "$DLDIR" "$DLWEB" $PROGS || { echo "    ! Download-Programme nicht vollständig eingerichtet. Nochmal: bash install.sh --downloads"; return 0; }
  fi
  if [ -n "$UHOST$IURL$TMDB" ]; then      # Zugangsdaten nur über die Leitung, nicht als Befehl (sonst in der Prozessliste sichtbar)
    printf '%s\0' "$UHOST" "$UPORT" "$USSL" "$UUSER" "$UPASS" "$UCONN" "$IURL" "$INAME" "$IKEY" "$TMDB" | "$PY" -c 'import sys, json
h, p, s, u, w, c, iu, n, k, t = sys.stdin.read().split("\0")[:10]
z = lambda x, d: int(x) if x.isdigit() else d
json.dump({"usenet": {"host": h, "port": z(p, 563), "ssl": s == "1", "user": u, "password": w, "connections": z(c, 20)},
           "indexer": {"url": iu, "name": n, "apikey": k}, "tmdb": t}, sys.stdout)' | PYTHONDONTWRITEBYTECODE=1 "$PY" "$SRC/einrichten.py" zugang || true
  fi
}

if [ "$MODE" = --downloads ]; then
  [ -f "$DATA/admin.env" ] || { echo "bob ist hier noch nicht installiert – erst:  bash install.sh"; exit 1; }
  fragen_downloads; fragen_tmdb
  if [ -z "$PROGS$UHOST$IURL$TMDB" ]; then echo "Nichts zu tun – JDownloader und SABnzbd gibt es hier schon (Zugänge trägst du in bob ein)."; exit 0; fi
  sudo systemctl stop nodemaster-admin; downloads_einrichten; sudo systemctl start nodemaster-admin
  echo "Fertig – in bob unter „Downloads“."; exit 0
fi

if [ "$MODE" = --unterwegs ] || [ "$MODE" = --tailscale ]; then
  [ -f "$DATA/admin.env" ] || { echo "bob ist hier noch nicht installiert – erst:  bash install.sh"; exit 1; }
  if [ "$MODE" = --unterwegs ]; then fragen_extern; else EXTERN=tailscale; [ -n "$TSIP" ] || TSAN=1; fi
  if [ $TSAN = 1 ]; then tailscale_einrichten; fi
  if [ "$EXTERN" = cloudflare ]; then extern_speichern; sudo systemctl restart nodemaster-admin; fi
  P="$(grep -E '^PORT=' "$DATA/admin.env" 2>/dev/null | cut -d= -f2 || true)"
  if [ "$EXTERN" = tailscale ]; then [ -z "$TSIP" ] || ts_hinweis "${P:-8765}"; else extern_hinweis "${P:-8765}"; fi
  exit 0
fi

if [ "$MODE" = --jellyfin ]; then
  [ -f "$DATA/admin.env" ] || { echo "bob ist hier noch nicht installiert – erst:  bash install.sh"; exit 1; }
  if [ $JFDA = 1 ]; then echo "Jellyfin ist schon installiert – nichts zu tun."; exit 0; fi
  fragen_jellyfin; [ $JFNEU = 1 ] || exit 0
  trap 'sudo systemctl start nodemaster-admin' EXIT
  sudo systemctl stop nodemaster-admin; jellyfin_einrichten; exit 0
fi

if [ "$MODE" = --bereiche ]; then
  waehlen; bereiche_speichern
  [ ! -f /etc/systemd/system/nodemaster-admin.service ] || sudo systemctl restart nodemaster-admin
  echo "Gespeichert. Eingeschaltet: $(tr '\n' ' ' <<<"$AUSWAHL")"; exit 0
fi

NEU=1; [ ! -f "$DATA/admin.env" ] || NEU=0
AUSWAHL=""; FRAGEN=1

# ---------- Installationsfenster (Browser) ----------
if [ $FENSTER = 1 ] && [ "$MODE" != --aus-dashboard ]; then
  L=""; for k in "${!AN[@]}"; do [ "${AN[$k]}" != ON ] || L="$L $k"; done
  export BOB_AN="$L" BOB_DOCKER=$DOCKER BOB_NEU=$NEU BOB_CONT="$CONT" BOB_JFDA=$JFDA BOB_TSDA=$TSDA BOB_TSIP="$TSIP" BOB_GPU="$GPU" BOB_AKKU=$AKKU
  if [ "$MODE" = --vorschau ]; then
    BOB_NEU=1 BOB_VORSCHAU=1 BOB_CONT="" BOB_JFDA=0 BOB_TSDA=0 BOB_TSIP="" BOB_DOCKER=1 "$PY" "$SRC/installer_web.py" || true; exit 0
  fi
  echo; echo "  Willkommen bei bob!"; echo
  echo "  Gib einmal dein Linux-Passwort ein (beim Tippen siehst du nichts), dann geht es im Fenster weiter."
  sudo -v || abbruch
  command -v qrencode >/dev/null || { echo "  Einen Moment …"; sudo apt-get install -y qrencode >/dev/null; }
  ( while sleep 45; do sudo -n -v 2>/dev/null || exit; done ) & WACH=$!      # Passwort nicht mittendrin nochmal fragen
  trap 'kill $WACH 2>/dev/null || true' EXIT
  RC=0; "$PY" "$SRC/installer_web.py" || RC=$?
  exit $RC
fi
NAME=""; ORDNER=""; FARBE=""; JFURL=""; JFKEY=""; BKZIEL=""; BKPRIV=nein; AUTOMOUNT=0
if [ "$MODE" = --aus-dashboard ]; then      # Antworten kommen vom Installationsfenster (geprüft in installer_web.py)
  while IFS= read -r -d '' k && IFS= read -r -d '' v; do
    case " AUSWAHL NAME ORDNER FARBE JFURL JFKEY PROGS DLDIR DLWEB UHOST UPORT USSL UUSER UPASS UCONN INAME IURL IKEY TMDB FBLIC JFNEU JFDIR JFUSER JFPASS BKZIEL BKPRIV AUTOMOUNT EXTERN TSAN " in
      *" $k "*) printf -v "$k" '%s' "$v" ;;
    esac
  done
  exec </dev/null
else
if [ $NEU = 0 ] && [ -f "$DATA/areas.json" ] && [ "$MODE" != --probe ]; then
  whiptail --title "bob aktualisieren" --yes-button "Ändern" --no-button "So lassen" --defaultno --yesno "bob ist hier schon installiert und wird aktualisiert.\n\nMöchtest du auch ändern, welche Bereiche eingeschaltet sind?" 11 66 || FRAGEN=0
fi
[ $FRAGEN = 0 ] || waehlen
if [ $NEU = 1 ] || [ "$MODE" = --probe ] || ! grep -q "^ACCENT=" "$DATA/admin.env"; then
  FARBE="$(whiptail --title "bob" --ok-button "Weiter" --cancel-button "Abbrechen" --notags --menu "Welche Farbe? So erkennst du sofort, auf welchem PC du bist." 14 60 5 \
    tuerkis "Türkis" gruen "Grün" orange "Orange" pink "Pink" blau "Blau" 3>&1 1>&2 2>&3)" || abbruch
fi
if [ $NEU = 1 ] || [ "$MODE" = --probe ]; then
  NAME="$(sauber "$(frage "Gefunden: Grafikkarte $GPU · Akku $AKKU\n\nWie soll dieser PC in bob heißen?" "$(hostname)")")"
  STD="$HOME,/media/$ME"; [ ! -d /DATA ] || STD="$STD,/DATA"      # /media/… auch, wenn noch keine Platte eingebunden ist
  if an files; then ORDNER="$(sauber "$(frage "Welche Ordner soll der Dateimanager zeigen?\n(mehrere mit Komma trennen)" "$STD")")"; else ORDNER="$STD"; fi
  if an jellyfin && [ $JFDA = 1 ]; then
    JFURL="$(sauber "$(frage "Jellyfin ist schon installiert.\n\nAdresse von Jellyfin:" "http://127.0.0.1:8096")")"
    JFKEY="$(whiptail --title "bob" --passwordbox "Jellyfin-API-Schlüssel (Jellyfin → Dashboard → API-Schlüssel).\nLeer lassen = später eintragen." 10 70 3>&1 1>&2 2>&3)" || abbruch
    JFKEY="$(sauber "$JFKEY")"
  fi
fi
if [ $FRAGEN = 1 ] && an jellyfin && [ $JFDA = 0 ]; then fragen_jellyfin; fi
# Download-Programme: bei der ersten Auswahl fragen (später: install.sh --downloads)
if [ $FRAGEN = 1 ] && an downloads; then fragen_downloads; fi
if [ $FRAGEN = 1 ] && an downloads && { an find || an sort; }; then fragen_tmdb; fi
if [ $FRAGEN = 1 ] && an downloads && an sort; then fragen_filebot; fi
# ---------- Backup ----------
if [ $FRAGEN = 1 ] && an backup && { [ ! -f /var/lib/nodemaster/backup-status.json ] || [ "$MODE" = --probe ]; }; then
  Z=(); while IFS=$'\t' read -r m t; do Z+=("$m" "$t"); done < <("$PY" "$SRC/einrichten.py" ziele)
  if [ ${#Z[@]} -gt 0 ]; then
    BKZIEL="$(whiptail --title "bob – Backup" --ok-button "Weiter" --cancel-button "Abbrechen" --notags --menu "Auf welche Platte soll jede Nacht gesichert werden?\n(verschlüsselt, vorhandene Dateien dort bleiben)" 16 72 6 "${Z[@]}" spaeter "Später in bob einstellen" 3>&1 1>&2 2>&3)" || abbruch
    [ "$BKZIEL" != spaeter ] || BKZIEL=""
    if [ -n "$BKZIEL" ] && janein "Gesichert werden deine Container-Daten und bob selbst.\n\nAuch deine Ordner Dokumente, Bilder und Schreibtisch?" ""; then BKPRIV=ja; fi
  else
    whiptail --title "bob – Backup" --msgbox "Es ist keine zweite Platte eingebunden, auf die gesichert werden kann.\n\nDas Backup-Programm wird trotzdem installiert. Platte anstecken und einbinden, dann in bob: System → Backup → Einstellungen." 12 72
  fi
fi
if [ $FRAGEN = 1 ] && [ ! -f /etc/udev/rules.d/99-nodemaster-automount.rules ]; then
  if janein "Soll bob neue Festplatten verwalten?\n\nJa: bob meldet neue Platten und bindet sie nach deiner Bestätigung fest ein (gut für Server).\nNein: Platten und USB-Sticks öffnen sich wie gewohnt auf dem Desktop." 1; then AUTOMOUNT=1; fi
fi
if [ $FRAGEN = 1 ] && [ -z "$TSIP" ]; then fragen_extern; fi      # Tailscale schon verbunden → keine Frage (sonst: --unterwegs)
fi
if [ "$MODE" = --probe ]; then
  echo "Von unterwegs: $([ -n "$TSIP" ] && echo "Tailscale ist schon verbunden" || echo "$EXTERN")"
  echo "Download-Programme: $(tr '\n' ' ' <<<"${PROGS:-keine}") | Ordner: $DLDIR | Oberflächen: $DLWEB | Usenet: ${UHOST:-später} | Indexer: ${INAME:-später} | FileBot-Lizenz: $([ -n "$FBLIC" ] && echo ja || echo "später/vorhanden")"
  echo "Jellyfin: $([ $JFDA = 1 ] && echo "schon installiert" || { [ $JFNEU = 1 ] && echo "wird installiert, Ordner $JFDIR" || echo "nein"; })"
  echo "Backup-Ziel: ${BKZIEL:-später} | eigene Ordner mitsichern: $BKPRIV | Platten-Automatik: $AUTOMOUNT"
  echo "PROBE – nichts geändert. Name: $NAME | Farbe: $FARBE | Ordner: $ORDNER"; echo "Eingeschaltet: $(tr '\n' ' ' <<<"$AUSWAHL")"; exit 0
fi

echo "==> [1/8] Pakete"
sudo apt-get install -y qrencode smartmontools ethtool curl restic rsync >/dev/null; echo "    ok"

echo "==> [2/8] bob kopieren"
mkdir -p "$APP" "$DATA"; chmod 700 "$DATA"
if [ -f "$APP/server.py" ]; then rm -rf "$APP.vorher"; cp -r "$APP" "$APP.vorher"; echo "    alte Fassung gesichert: $APP.vorher"; fi
cp "$SRC"/*.py "$APP/"; rm -rf "$APP/static"; cp -r "$SRC/static" "$APP/"
if [ "$SRC" != "$APP/paket" ]; then      # Installer mit ablegen: für --downloads/--bereiche und den Neuaufbau aus dem Backup
  rm -rf "$APP/paket"; mkdir -p "$APP/paket"
  cp -r "$SRC"/*.py "$SRC/static" "$SRC/einrichtung" "$SRC/install.sh" "$SRC/wiederherstellen.sh" "$SRC/nodemaster-helper" "$SRC/nodemaster-backup" "$SRC/claude-rc-loop" "$SRC/CLAUDE.md" "$APP/paket/"
fi
echo "    ok"

echo "==> [3/8] Einstellungen"
[ $FRAGEN = 0 ] || bereiche_speichern
if [ $NEU = 1 ]; then
  SCHUTZ=""; for c in cloudflare-tunnel cloudflared vaultwarden; do ! grep -q "^$c " <<<"$CONT" || SCHUTZ="$SCHUTZ,$c"; done
  ( umask 077; cat > "$DATA/admin.env" <<EOF
# bob – Einstellungen. Nach Änderungen: sudo systemctl restart nodemaster-admin
PORT=8765
BIND=0.0.0.0
DISPLAY_NAME=$NAME
# tuerkis, gruen, orange, pink, blau
ACCENT=$FARBE
NET_IFACE=
MIN_DRIVE_GB=20
DRIVE_EXCLUDE=^/(boot|snap|var/lib/docker|run|proc|sys)
# Nur mit 2FA-Code stoppbar (Komma-getrennt)
PROTECTED_CONTAINERS=${SCHUTZ#,}
FILE_ROOTS=$ORDNER
SEARCH_ROOTS=$ORDNER
# 1 = Platten unter /media/$ME sind immer freigegeben, auch neue. 0 = nur die Ordner oben
NEW_DRIVES=$(case ",${ORDNER//, /,}," in *",/media/$ME,"*|*",/media/$ME/,"*) echo 1;; *) echo 0;; esac)
JELLYFIN_URL=${JFURL:-http://127.0.0.1:8096}
JELLYFIN_API_KEY=$JFKEY
SESSION_HOURS=12
ELEVATE_MINUTES=10
EOF
  ); echo "    angelegt"
else
  if [ -n "$FARBE" ]; then sed -i '/^ACCENT=/d;/^# tuerkis, gruen/d' "$DATA/admin.env"; printf '# tuerkis, gruen, orange, pink, blau\nACCENT=%s\n' "$FARBE" >> "$DATA/admin.env"; fi
  if [ -n "$JFKEY" ]; then
    sed -i '/^JELLYFIN_\(URL\|API_KEY\)=/d' "$DATA/admin.env"
    printf 'JELLYFIN_URL=%s\nJELLYFIN_API_KEY=%s\n' "${JFURL:-http://127.0.0.1:8096}" "$JFKEY" >> "$DATA/admin.env"
  fi
  echo "    vorhanden – bleibt erhalten"
fi
if [ ! -f "$DATA/notify.json" ]; then
  ( umask 077; printf '{"ntfy_url": "https://ntfy.sh/bob-%s"}\n' "$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')" > "$DATA/notify.json" )
fi
if grep -qs '"claude": true' "$DATA/areas.json" && [ ! -f "$HOME/.local/bin/claude-rc-loop" ]; then
  mkdir -p "$HOME/.local/bin"; install -m 755 "$SRC/claude-rc-loop" "$HOME/.local/bin/claude-rc-loop"
  command -v tmux >/dev/null || sudo apt-get install -y tmux >/dev/null
  sudo loginctl enable-linger "$ME"
fi

echo "==> [4/8] Dein Zugang (Passwort + 2FA)"
if [ -f "$DATA/admin.json" ]; then echo "    bereits eingerichtet"; else "$PY" "$APP/server.py" setup; fi

echo "==> [5/8] Rechte: Neustart, Platten-Hilfsprogramm, Backup"
SOLL="$ME ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff, /usr/local/sbin/nodemaster-helper, /usr/local/sbin/nodemaster-backup"
[ -f /etc/nodemaster-helper.conf ] || printf 'USER=%s\nUID=%s\nGID=%s\nMIN_GB=50\nPREFIX=HDD_\nASK_NEW=1\n' "$ME" "$(id -u)" "$(id -g)" | sudo tee /etc/nodemaster-helper.conf >/dev/null
sudo install -m 755 -o root -g root "$SRC/nodemaster-helper" /usr/local/sbin/nodemaster-helper
sudo install -m 755 -o root -g root "$SRC/nodemaster-backup" /usr/local/sbin/nodemaster-backup
sudo install -D -m 644 -o root -g root "$SRC/wiederherstellen.sh" /usr/local/share/bob/wiederherstellen.sh
if ! sudo grep -qsxF "$SOLL" /etc/sudoers.d/nodemaster-admin; then
  TMP="$(mktemp)"; echo "$SOLL" > "$TMP"; sudo visudo -cf "$TMP" >/dev/null
  sudo install -m 440 -o root -g root "$TMP" /etc/sudoers.d/nodemaster-admin; rm -f "$TMP"
fi
sudo tee /etc/systemd/system/nodemaster-backup.service >/dev/null <<'UNIT'
[Unit]
Description=bob: Backup
After=network-online.target docker.service local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/nodemaster-backup run
Nice=10
IOSchedulingClass=idle
UNIT
sudo tee /etc/systemd/system/nodemaster-wol.service >/dev/null <<'UNIT'
[Unit]
Description=bob: Wake-on-LAN einschalten
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/nodemaster-helper wol

[Install]
WantedBy=multi-user.target
UNIT
if [ $AUTOMOUNT = 1 ]; then
  sudo mkdir -p /etc/udev/rules.d
  sudo tee /etc/udev/rules.d/99-nodemaster-automount.rules >/dev/null <<'RULES'
# bob: bekannte Laufwerke automatisch einbinden, neue im Dashboard melden
ACTION=="add", SUBSYSTEM=="block", KERNEL=="sd*|nvme*", ENV{ID_FS_USAGE}=="filesystem", ENV{ID_FS_UUID}=="?*", ENV{UDISKS_AUTO}="0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="nodemaster-automount@%k.service"
ACTION=="remove", SUBSYSTEM=="block", KERNEL=="sd*|nvme*", ENV{ID_FS_USAGE}=="filesystem", RUN+="/usr/bin/systemd-run --no-block --collect /usr/local/sbin/nodemaster-helper remove %k"
RULES
  sudo tee /etc/systemd/system/nodemaster-automount@.service >/dev/null <<'UNIT'
[Unit]
Description=bob: Laufwerk %I einbinden
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/nodemaster-helper auto %I
TimeoutStartSec=180
UNIT
  sudo udevadm control --reload-rules
fi
sudo systemctl daemon-reload; sudo systemctl enable --now nodemaster-wol >/dev/null 2>&1 || true
echo "    ok"

echo "==> [6/8] Jellyfin und Download-Programme"
if [ -f /etc/systemd/system/nodemaster-admin.service ]; then
  trap 'sudo systemctl start nodemaster-admin' EXIT      # falls unterwegs etwas schiefgeht: bob läuft danach trotzdem wieder
  sudo systemctl stop nodemaster-admin
fi
if [ $JFNEU = 1 ]; then jellyfin_einrichten; elif [ $JFDA = 1 ]; then echo "    Jellyfin ist schon installiert"; fi
extern_speichern
if [ -n "$PROGS$UHOST$IURL$TMDB" ]; then downloads_einrichten; else echo "    Download-Programme: nichts zu tun"; fi
[ -z "$FBLIC" ] || filebot_einrichten

echo "==> [7/8] Backup"
if [ -n "$BKZIEL" ]; then
  sudo install -d -m 700 /etc/nodemaster
  if "$PY" "$APP/einrichten.py" backup "$BKZIEL" "$BKPRIV" | sudo /usr/local/sbin/nodemaster-backup config >/dev/null; then
    echo "    eingerichtet: jede Nacht 03:30 Uhr nach $BKZIEL (war der PC aus, dann beim nächsten Einschalten)"
  else echo "    ! nicht eingerichtet – bitte in bob: System → Backup → Einstellungen"; BKZIEL=""; fi
else echo "    Programm installiert – Einstellungen in bob: System → Backup"; fi

echo "==> [8/8] Dienst starten (läuft auch nach jedem Neustart)"
if [ ! -f /etc/systemd/system/nodemaster-admin.service ]; then
  sudo tee /etc/systemd/system/nodemaster-admin.service >/dev/null <<EOF
[Unit]
Description=bob Dashboard
After=network-online.target docker.service
Wants=network-online.target

[Service]
User=$ME
ExecStart=$PY $APP/server.py
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload; sudo systemctl enable nodemaster-admin >/dev/null 2>&1
fi
sudo systemctl restart nodemaster-admin; sleep 4
# Einträge im Startmenü: „bob“ öffnet das Dashboard, „bob einrichten“ dieses Installationsfenster
STARTER="$HOME/.local/share/applications"; mkdir -p "$STARTER"
printf '[Desktop Entry]\nType=Application\nName=bob\nComment=Dashboard für diesen PC\nExec=xdg-open http://127.0.0.1:%s\nIcon=%s\nCategories=System;\n' \
  "$(grep -E '^PORT=' "$DATA/admin.env" | cut -d= -f2 || true)" "$APP/static/icon-512.png" > "$STARTER/bob.desktop"
printf '[Desktop Entry]\nType=Application\nName=bob einrichten\nComment=Bereiche, Programme und Zugang ändern\nExec=bash "%s"\nTerminal=true\nIcon=%s\nCategories=System;\n' \
  "$APP/paket/install.sh" "$APP/static/icon-512.png" > "$STARTER/bob-einrichten.desktop"
if [ $TSAN = 1 ]; then echo "==> Zugang von unterwegs (Tailscale)"; tailscale_einrichten; fi
PORT="$(grep -E '^PORT=' "$DATA/admin.env" | cut -d= -f2 || true)"; PORT="${PORT:-8765}"
if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/me")" = 401 ]; then
  echo; echo "=================================================="
  echo " Fertig! bob läuft auf diesem PC."
  echo " Direkt hier:      http://127.0.0.1:$PORT"
  if [ $TSAN = 1 ] && [ -n "$TSIP" ]; then ts_hinweis "$PORT"; elif [ -n "$TSIP" ]; then echo " Von unterwegs:    http://$TSIP:$PORT  (Tailscale)"; fi
  extern_hinweis "$PORT"
  echo " Push-Thema für die App ntfy:  $(grep -oE 'ntfy.sh/[^"]*' "$DATA/notify.json" | cut -d/ -f2 || true)"
  [ $JFNEU = 0 ] || echo " Jellyfin:         $(grep '^JELLYFIN_URL=' "$DATA/admin.env" | cut -d= -f2)"
  echo " Bereiche an/aus:  in bob unter System → Bereiche"
  [ -z "$BKZIEL" ] || echo " WICHTIG: Backup-Passwort aufschreiben – in bob: System → Backup → Backup-Passwort"
  echo "=================================================="
else
  echo "!! bob antwortet nicht. Bitte diese Ausgabe an Claude schicken:"
  sudo systemctl status nodemaster-admin --no-pager | tail -20
  exit 1
fi
