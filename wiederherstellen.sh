#!/bin/bash
# =====================================================================================================
#  bob – ALLES AUS DEM BACKUP VON „@HOST@“ WIEDERHERSTELLEN (Neuaufbau nach Totalausfall)
#  Liegt automatisch neben dem Backup-Archiv und wird bei jedem Backup erneuert.
#  Auf einem FRISCH installierten Ubuntu/Mint/Debian als Benutzer „@USER@“ starten – NICHT mit sudo:
#      bash …/WIEDERHERSTELLEN.sh            (jeder Schritt fragt vorher nach)
#      bash …/WIEDERHERSTELLEN.sh --probe    (nur ansehen, ändert nichts)
#  Vorhandene Dateien werden NIE gelöscht, nur ergänzt/überschrieben.
# =====================================================================================================
set -u
PROBE=0; [ "${1:-}" = "--probe" ] && PROBE=1
REPO="$(cd "$(dirname "$0")" && pwd)"
ME="$(id -un)"; OLDUSER="@USER@"; H="@HOME@"
SOURCES=(
@SOURCES@
)
G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; B=$'\e[1m'; N=$'\e[0m'
step() { echo; echo "${B}== $* ==${N}"; }
ok()   { echo "  ${G}✓${N} $*"; }
warn() { echo "  ${Y}!${N} $*"; }
die()  { echo "  ${R}✗ $*${N}"; exit 1; }
ask()  { [ "$PROBE" = 1 ] && { echo "  (Probe) würde fragen: $1 → übersprungen"; return 1; }
         local a; read -r -p "  $1 [j/N] " a; [[ "$a" =~ ^[jJyY] ]]; }
run()  { echo "    \$ $*"; [ "$PROBE" = 1 ] && return 0; "$@"; }

echo "${B}bob – Wiederherstellung von @HOST@${N}"; echo "Archiv: $REPO"
[ "$PROBE" = 1 ] && echo "${Y}PROBE-MODUS: es wird nichts verändert.${N}"

step "0/8 Vorprüfung"
[ "$(id -u)" = 0 ] && die "Bitte NICHT mit sudo starten, sondern als Benutzer $OLDUSER: bash $0"
[ "$ME" = "$OLDUSER" ] || warn "Du bist als „$ME“ angemeldet, gesichert wurde „$OLDUSER“ – die Dateien kommen nach $H."
[ -f "$REPO/config" ] && [ -d "$REPO/snapshots" ] || die "In $REPO liegt kein restic-Archiv."
ok "Archiv gefunden"
TARGET="$(findmnt -n -o TARGET --target "$REPO" 2>/dev/null)"; TARGET="${TARGET%/}/Wiederherstellung"
SYS="$TARGET/var/lib/nodemaster/dumps/system"
ok "Wiederherstellung landet in: $TARGET"
[ "$PROBE" = 1 ] || sudo -v || die "sudo wird gebraucht (dein Passwort)."

step "1/8 Benötigte Programme"
NEED=""; for p in restic rsync curl python3; do command -v "$p" >/dev/null || NEED="$NEED $p"; done
if [ -n "$NEED" ]; then
  warn "Fehlt:$NEED"; ask "Jetzt installieren (apt)?" && { run sudo apt-get update && run sudo apt-get install -y $NEED; }
else ok "alles da"; fi
[ "$PROBE" = 1 ] || command -v restic >/dev/null || die "restic fehlt – ohne geht es nicht."

step "2/8 Backup-Passwort"
if [ "$PROBE" = 1 ]; then echo "  (Probe) würde nach dem Backup-Passwort fragen"
else
  read -r -s -p "  Backup-Passwort eingeben (steht auf deinem Zettel): " RESTIC_PASSWORD; echo; export RESTIC_PASSWORD
  LISTE="$(sudo --preserve-env=RESTIC_PASSWORD restic -r "$REPO" snapshots --compact 2>&1)" || { echo "$LISTE"; die "Passwort falsch oder Archiv nicht lesbar."; }
  ok "Passwort stimmt. Vorhandene Sicherungen:"; tail -n 12 <<<"$LISTE" | sed 's/^/    /'
fi

step "3/8 Neueste Sicherung auspacken"
ask "Neueste Sicherung nach $TARGET auspacken?" && run sudo --preserve-env=RESTIC_PASSWORD restic -r "$REPO" restore latest --target "$TARGET"
[ "$PROBE" = 1 ] || sudo test -d "$SYS" || die "In $TARGET ist keine Sicherung – abgebrochen."

step "4/8 Datenplatten wieder einbinden"
MISSING=""
sudo -n test -f "$SYS/fstab" 2>/dev/null && MISSING="$(sudo grep -v '^\s*#' "$SYS/fstab" | awk '$2 ~ "^/(media|mnt)/"' | while read -r l; do
  u="$(awk '{print $1}' <<<"$l")"; grep -qF "$u " /etc/fstab || echo "$l"; done)"
if [ -n "$MISSING" ]; then
  echo "  Diese Einträge fehlen in /etc/fstab:"; awk '{print "    " $2}' <<<"$MISSING"
  if ask "Eintragen und Platten einbinden?"; then
    run sudo cp /etc/fstab /etc/fstab.vor-wiederherstellung
    # nofail: eine fehlende Platte darf den Start des PCs nicht aufhalten
    awk '{ if ($4 !~ /nofail/) $4 = $4 ",nofail"; print }' <<<"$MISSING" | sudo tee -a /etc/fstab >/dev/null
    awk '{print $2}' <<<"$MISSING" | sed 's/\\040/ /g' | while read -r m; do run sudo mkdir -p "$m"; done
    run sudo systemctl daemon-reload; run sudo mount -a
  fi
else ok "nichts einzubinden"; fi

step "5/8 Docker"
if command -v docker >/dev/null; then ok "ist installiert"
elif [ "$PROBE" = 1 ] || sudo test -s "$SYS/container.txt"; then
  if sudo -n test -d "$TARGET/var/lib/casaos/apps" 2>/dev/null; then
    ask "CasaOS (mit Docker) installieren?" && run bash -c "curl -fsSL https://get.casaos.io | sudo bash"
  else
    ask "Docker installieren (offizielles Skript von docker.com)?" && { run bash -c "curl -fsSL https://get.docker.com | sudo sh"; run sudo usermod -aG docker "$ME"; }
  fi
fi

step "6/8 Dateien an den alten Platz kopieren"
if [ "$PROBE" = 0 ] && command -v docker >/dev/null && [ -n "$(sudo docker ps -q 2>/dev/null)" ]; then
  warn "Es laufen Container – die sollten beim Zurückkopieren aus sein."
  ask "Alle laufenden Container jetzt anhalten?" && run bash -c 'sudo docker stop $(sudo docker ps -q)'
fi
if ask "Alle gesicherten Ordner zurückkopieren (Rechte und Besitzer bleiben wie gesichert)?"; then
  for s in "${SOURCES[@]}"; do
    sudo test -e "$TARGET$s" || { warn "nicht im Backup: $s"; continue; }
    if [[ "$s" == /media/* || "$s" == /mnt/* ]] && [ "$(findmnt -n -o TARGET --target "$(dirname "$s")" 2>/dev/null)" = / ]; then
      warn "Platte fehlt noch, übersprungen: $s"; continue; fi
    run sudo mkdir -p "$(dirname "$s")"
    if sudo test -d "$TARGET$s"; then run sudo rsync -a "$TARGET$s/" "$s/"; else run sudo rsync -a "$TARGET$s" "$s"; fi
    # neu angelegte Zwischenordner im Home gehören sonst root
    d="$(dirname "$s")"; while [[ "$d" == "$H"/* ]]; do [ "$(stat -c %u "$d")" != 0 ] || run sudo chown "$ME:" "$d"; d="$(dirname "$d")"; done
  done
  ok "zurückkopiert"
fi

step "7/8 bob installieren"
P="$H/.local/share/nodemaster-admin/paket/install.sh"
if [ -f "$P" ] || [ "$PROBE" = 1 ]; then ask "bob jetzt installieren? (Login, 2FA und Einstellungen sind wie vorher)" && run bash "$P"
else warn "Installer nicht gefunden: $P"; fi

step "8/8 Container und Extras"
if [ "$PROBE" = 0 ] && command -v docker >/dev/null && sudo test -s "$SYS/stacks.txt" && ask "Container von früher wieder starten?"; then
  while IFS=$'\t' read -r -u 9 name dir files; do
    args=(); IFS=, read -r -a fl <<<"$files"; for f in "${fl[@]}"; do args+=(-f "$f"); done
    if sudo test -f "${fl[0]}"; then run sudo docker compose -p "$name" --project-directory "$dir" "${args[@]}" up -d
    else warn "$name: ${fl[0]} fehlt"; fi
  done 9< <(sudo cat "$SYS/stacks.txt")
  warn "Fehlen Daten in einer App mit Datenbank → ANLEITUNG-Wiederherstellen.txt, Punkt D."
fi
if ls "$H"/.config/systemd/user/claude-*.service >/dev/null 2>&1 && ask "Claude-Fernsteuerung wieder einschalten?"; then
  run sudo loginctl enable-linger "$ME"; run systemctl --user daemon-reload
  for u in "$H"/.config/systemd/user/claude-*.service; do run systemctl --user enable --now "$(basename "$u")"; done
fi
if [ "$PROBE" = 0 ] && sudo test -s "$SYS/crontab.txt" && ! crontab -l >/dev/null 2>&1; then
  ask "Alte Cron-Aufgaben wiederherstellen?" && sudo cat "$SYS/crontab.txt" | crontab -
fi
echo; ok "Fertig. $TARGET kann gelöscht werden, wenn alles läuft."
