"""Verkleinern: Videos per Grafikkarte (NVENC, H.265) neu kodieren und nur deutsche Ton-/Untertitelspuren behalten.

Nicht automatisch – beim Einsortieren per Häkchen (oder im Dateimanager) auswählen.
Ablauf je Datei: prüfen (ffprobe) → kodieren in eine versteckte Datei daneben → neue Datei prüfen (Laufzeit, deutsche
Tonspur, wirklich kleiner) → erst dann das Original ersetzen → Jellyfin informieren. Schlägt etwas fehl, bleibt das
Original unangetastet. ffmpeg kommt aus dem Jellyfin-Image (jellyfin-ffmpeg mit NVENC), läuft als Benutzer 1000:1000.

Messung 2026-12-23 (60 s „Open Range“, 1080p H.264 5 Mbit/s, GTX 1060): 8-Bit cq28 = −29 %, SSIM 0,986
(praktisch nicht vom Original zu unterscheiden); cq26 −13 %, cq30 −45 %. 10-Bit kaum sparsamer → 8-Bit (läuft überall).
"""
import areas
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

IMAGE = "lscr.io/linuxserver/jellyfin:latest"
FFMPEG = "/usr/lib/jellyfin-ffmpeg/ffmpeg"
FFPROBE = "/usr/lib/jellyfin-ffmpeg/ffprobe"
VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".wmv")
GERMAN = re.compile(r"^(ger|deu|de|german|deutsch)$", re.I)
GERMAN_TITLE = re.compile(r"german|deutsch|\bger\b|\bdeu\b", re.I)
QUALITY = {"auto": None, "gut": 26, "ausgewogen": 28, "klein": 30}   # NVENC-cq-Werte (siehe Messung oben)
# „Automatisch“: 3 × 6 s Testausschnitte, sparsamste Stufe mit VMAF-Ø ≥ 95 UND P5 ≥ 90.
# VMAF misst das linuxserver/ffmpeg-Image (CPU) – dessen NVENC braucht Treiber ≥ 610 → Kodieren weiter mit
# jellyfin-ffmpeg. Vorlage je Ausschnitt verlustfrei (FFV1), sonst sind die Bilder gegeneinander verschoben (P5 = 0!).
# Messung 2026-12-23 Open Range: cq26 98,8/96,0 · cq28 97,9/94,5 · cq30 96,7/92,9 · cq32 95,1/90,9 ✓ · cq34 93,0/88,6 ✗
VMAF_IMAGE, VMAF_FFMPEG = "lscr.io/linuxserver/ffmpeg:latest", "/usr/local/bin/ffmpeg"
VMAF_MEAN, VMAF_P5, SAMPLES, SAMPLE_LEN = 95.0, 90.0, (0.2, 0.5, 0.8), 6
CQ_MIN, CQ_MAX, CQ_START = 22, 36, 30
# Rücksicht auf Jellyfin: transkodiert Jellyfin mehr als JF_LIMIT Streams per Grafikkarte, wird die
# laufende Umwandlung eingefroren (docker pause) und erst nach JF_CALM Sekunden Ruhe fortgesetzt (docker unpause).
JF_LIMIT, JF_CALM, JF_CHECK = 2, 60, 15
MIN_SIZE = 300 * 2**20       # kleinere Dateien lohnen nicht
SERIES = re.compile(r"(^|[^a-z0-9])s\d{1,3}e\d{1,4}|/staffel \d+/|/season \d+/|/#?[a-z-]*serien#?/", re.I)


def kind_of(path):
    """Serie oder Film?"""
    return "tv" if SERIES.search(path) else "movie"


def group_of(path):
    """Serie (Ordner über „Staffel N“) bzw. Film (Dateiname) – für die Gesamtersparnis je Titel."""
    parts = path.split("/")
    for k in range(len(parts) - 2, 0, -1):
        if re.match(r"(?i)^(staffel|season)\s*\d+$", parts[k].strip()):
            return parts[k - 1].strip()
    base = os.path.splitext(os.path.basename(path))[0]
    m = re.match(r"(?i)^(.*?)(?:\s+-\s+|[ ._-]+)S\d+E\d+", base)
    if m:
        return re.sub(r"[._]+", " ", m.group(1)).strip()
    return base


def gb(n):
    return f"{n / 1e9:.1f}".replace(".", ",") + " GB"


class Shrinker:
    def __init__(self, data_dir, root, to_container=None, jf_post=None, notify=None, uid=f"{os.getuid()}:{os.getgid()}", is_playing=None,
                 jf_transcodes=None):
        self.file = Path(data_dir) / "shrink.json"
        self.root = root                      # z. B. /media/<benutzer> – wird 1:1 in den Container gereicht
        self.to_container, self.jf_post, self.notify, self.uid = to_container, jf_post, notify, uid
        self.lock = threading.Lock()
        self.gpu = threading.Lock()           # immer nur EINE Umwandlung gleichzeitig (Warteschlange + Einsortieren)
        self.urgent = 0                       # wartende Einsortier-Umwandlungen → Warteschlange lässt ihnen den Vortritt
        self.is_playing = is_playing          # path → True, wenn gerade jemand diese Datei in Jellyfin schaut
        self.jf_transcodes = jf_transcodes    # () → Anzahl Jellyfin-Streams, die gerade Video transkodieren
        self.wake = threading.Event()
        self.cur = None                       # {"id", "pct", "speed", "eta", "proc"}
        self.data = {"items": [], "settings": {"quality": "auto", "paused": False}}
        self.work = Path(data_dir) / "shrink-work"
        try:
            self.data.update(json.loads(self.file.read_text()))
        except (OSError, ValueError):
            pass
        st = self.data["settings"]
        st.setdefault("quality", "auto")            # EINE Stufe für alles
        st.pop("quality_tv", None)
        st.pop("quality_movie", None)
        p = subprocess.run(["docker", "ps", "-q", "--filter", "name=^nm-shrink-"], capture_output=True, text=True)
        for cid in p.stdout.split():
            subprocess.run(["docker", "kill", cid], capture_output=True)
        for it in self.data["items"]:          # nach Neustart von bob: Abgebrochenes aufräumen und neu anstellen
            if it["status"] == "running":
                d, base = os.path.split(it["path"])
                try:
                    os.remove(os.path.join(d, f".{os.path.splitext(base)[0]}.nmshrink.part"))
                except OSError:
                    pass
                it["status"] = "queued" if it.get("origin") != "Einsortieren" else "cancelled"
                it["msg"] = "" if it["status"] == "queued" else "bob wurde neu gestartet – Original wurde einsortiert"
            it.setdefault("kind", kind_of(it["path"]))
        shutil.rmtree(Path(data_dir) / "shrink-work", ignore_errors=True)
        self._save()                           # aufgeräumten Stand gleich festhalten
        self.wake.set()                        # nach einem Neustart sofort weitermachen (nicht erst nach 60 s)
        threading.Thread(target=self._loop, daemon=True).start()

    # ------------------------------------------------------------ Verwaltung
    def _save(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.replace(tmp, self.file)

    def status(self):
        """Für die Karte: läuft (immer ganz oben) → wartet (in Reihenfolge, höchstens 200) → fertig/übersprungen (neueste 200).
        Früher nur die letzten 300 Einträge → bei einer ganzen Serie (500+) fiel die laufende Datei heraus."""
        with self.lock:
            allitems = [dict(i) for i in self.data["items"]]
            cur = {k: v for k, v in (self.cur or {}).items() if k not in ("proc", "log", "prog")}
        running = [i for i in allitems if i["status"] == "running"]
        queued = [i for i in allitems if i["status"] == "queued"]
        rest = [i for i in allitems[::-1] if i["status"] not in ("running", "queued")]
        saved = sum(i["before"] - i["after"] for i in allitems if i["status"] == "done" and i.get("after"))
        # „Durchgang“ = alles seit dem ältesten noch offenen Eintrag → Datei x von y, Gesamtprozent nach Dateigröße
        batch = {}
        open_ = running + queued
        if open_:
            t0 = self.data.get("batch_start") or min(i["added"] for i in open_) - 60
            b = [i for i in allitems if i["added"] >= t0 - 0.001]
            tot = sum(i["before"] for i in b) or 1
            fin = sum(i["before"] for i in b if i["status"] not in ("queued", "running"))
            part = running[0]["before"] * (cur.get("pct", 0) / 100) if running else 0
            batch = {"n": len(b), "done": sum(1 for i in b if i["status"] not in ("queued", "running")),
                     "pct": round(100 * (fin + part) / tot, 1)}
        groups = {}
        for i in allitems:
            i["grp"] = group_of(i["path"])
            if i["status"] == "done" and i.get("after"):
                g = groups.setdefault(i["grp"], {"n": 0, "before": 0, "after": 0})
                g["n"] += 1
                g["before"] += i["before"]
                g["after"] += i["after"]
        return {"items": running + queued[:200] + rest[:200], "current": cur, "saved": saved, "groups": groups,
                "settings": self.data["settings"], "queued": len(queued), "more_queued": max(0, len(queued) - 200),
                "batch": batch}

    def add(self, paths, origin="Hand", kind=None):
        """Videos (oder Ordner mit Videos) in die Warteschlange. Gibt die Anzahl neu angestellter Dateien zurück."""
        files = []
        for p in paths:
            p = os.path.realpath(p)
            if os.path.isdir(p):
                for r, _, fs in os.walk(p):
                    files += [os.path.join(r, f) for f in sorted(fs) if f.lower().endswith(VIDEO_EXT)]
            elif p.lower().endswith(VIDEO_EXT) and os.path.isfile(p):
                files.append(p)
        n = 0
        now = time.time()
        with self.lock:
            active = {i["path"] for i in self.data["items"] if i["status"] in ("queued", "running")}
            if not active:
                self.data["batch_start"] = now      # neuer Durchgang (für „Datei x von y“)
            for f in files:
                if (f in active or "/." in f or not f.startswith(self.root.rstrip("/") + "/")
                        or os.path.getsize(f) < MIN_SIZE):
                    continue
                self.data["items"].append({"id": uuid.uuid4().hex[:10], "path": f, "name": os.path.basename(f),
                                           "kind": kind or kind_of(f),
                                           "status": "queued", "origin": origin, "added": now,
                                           "before": os.path.getsize(f), "after": 0, "msg": ""})
                active.add(f)
                n += 1
            self.data["items"] = self.data["items"][-1000:]
            self._save()
        self.wake.set()
        return n

    def action(self, act, iid=None, **kw):
        with self.lock:
            it = next((i for i in self.data["items"] if i["id"] == iid), None)
            if act == "remove" and it and it["status"] != "running":
                self.data["items"].remove(it)
            elif act == "cancel" and it and it["status"] == "running" and self.cur and self.cur.get("proc"):
                self.cur["cancel"] = True
                subprocess.run(["docker", "unpause", f"nm-shrink-{iid}"], capture_output=True)
                subprocess.run(["docker", "kill", f"nm-shrink-{iid}"], capture_output=True)
            elif act == "retry" and it and it["status"] in ("failed", "skipped", "cancelled"):
                it.update(status="queued", msg="", after=0)
                it.pop("tracks_only", None)
            elif act == "clear":
                self.data["items"] = [i for i in self.data["items"] if i["status"] in ("queued", "running")]
            elif act == "settings":
                if kw.get("quality") in QUALITY:
                    self.data["settings"]["quality"] = kw["quality"]
                if "paused" in kw:
                    self.data["settings"]["paused"] = bool(kw["paused"])
            else:
                return False
            self._save()
        self.wake.set()
        return True

    # ------------------------------------------------------------ Arbeit
    def _loop(self):
        while True:
            self.wake.wait(60)
            self.wake.clear()
            while areas.on("shrink") and not self.data["settings"].get("paused"):
                while self.urgent:                  # Einsortieren wartet → zuerst die, dann weiter mit der Liste
                    time.sleep(2)
                with self.lock:
                    it = next((i for i in self.data["items"] if i["status"] == "queued"), None)
                    if not it:
                        break
                    it["status"] = "running"
                    it["started"] = time.time()
                    self.cur = {"id": it["id"], "pct": 0, "speed": "", "eta": 0}
                    self._save()
                while self._jf_load() > JF_LIMIT and not self.data["settings"].get("paused"):
                    self._step(f"Wartet – Jellyfin transkodiert gerade {self._jf_load()} Streams", jf_pause=True)
                    time.sleep(30)
                try:
                    with self.gpu:
                        status, msg, after = self._process(it)
                except Exception as e:              # nie das Original anfassen, wenn etwas schiefgeht
                    status, msg, after = "failed", f"Fehler: {e}", 0
                with self.lock:
                    if self.cur and self.cur.get("cancel"):
                        status, msg = "cancelled", "abgebrochen"
                    it.update(status=status, msg=msg, after=after, ended=time.time())
                    self.cur = None
                    self._save()
                self._notify_if_finished()

    def _notify_if_finished(self):
        """EINE Push-Nachricht, wenn die Warteschlange leer ist – mit Summe je Serie/Film (
        vorher kam nach jeder Folge eine Nachricht)."""
        if not self.notify:
            return
        with self.lock:
            if any(i["status"] in ("queued", "running") for i in self.data["items"]):
                return
            t0 = self.data.get("batch_start") or 0
            if self.data.get("batch_notified") == t0:
                return
            self.data["batch_notified"] = t0
            batch = [i for i in self.data["items"] if i.get("added", 0) >= t0 - 0.001 and i.get("origin") != "Einsortieren"]
            self._save()
        done = [i for i in batch if i["status"] == "done" and i.get("after")]
        other = len(batch) - len(done)
        if not batch:
            return
        groups = {}
        for i in done:
            g = groups.setdefault(group_of(i["path"]), {"n": 0, "b": 0, "a": 0, "tv": kind_of(i["path"]) == "tv"})
            g["n"] += 1
            g["b"] += i["before"]
            g["a"] += i["after"]
        saved = sum(g["b"] - g["a"] for g in groups.values())
        lines = []
        for name, g in sorted(groups.items(), key=lambda x: x[1]["a"] - x[1]["b"]):
            what = (f"{g['n']} Folge" + ("n" if g["n"] != 1 else "")) + ", " if g["tv"] else ""
            lines.append(f"{name}: {what}−{gb(g['b'] - g['a'])} (−{round(100 - 100 * g['a'] / max(g['b'], 1))} %)")
        if len(lines) > 8:
            lines = lines[:8] + [f"… und {len(lines) - 8} weitere"]
        if other:
            lines.append(f"{other} nicht verkleinert (übersprungen/Fehler) – siehe Speicher → Verkleinern")
        title = f"Verkleinern fertig: {len(done)} Datei{'en' if len(done) != 1 else ''}" + (f" · −{gb(saved)}" if saved else "")
        try:
            self.notify(title, "\n".join(lines) or "Nichts verkleinert")
        except Exception:
            pass

    def convert_now(self, path, log=print, prog=None, kind=None):
        """Beim Einsortieren: Datei im Download-Ordner verkleinern, BEVOR sie in die Bibliothek kommt – Jellyfin sieht
        so nur die fertige Fassung. Gibt den (evtl. neuen, .mkv) Pfad zurück; bei Problemen den alten (Original bleibt)."""
        if os.path.getsize(path) < MIN_SIZE:
            log(f"Verkleinern: {os.path.basename(path)} ist zu klein – übersprungen")
            return path
        it = {"id": uuid.uuid4().hex[:10], "path": path, "name": os.path.basename(path), "status": "running",
              "kind": kind if kind in ("tv", "movie") else kind_of(path),
              "origin": "Einsortieren", "added": time.time(), "before": os.path.getsize(path), "after": 0, "msg": ""}
        with self.lock:
            if not any(i["status"] in ("queued", "running") for i in self.data["items"]):
                self.data["batch_start"] = it["added"]
            self.data["items"].append(it)
            self._save()
        if self.gpu.locked():
            log("Verkleinern: Grafikkarte ist gerade belegt – warte, bis die laufende Umwandlung fertig ist …")
        self.urgent += 1
        try:
            self.gpu.acquire()
        finally:
            self.urgent -= 1
        try:
            with self.lock:
                it["started"] = time.time()
                self.cur = {"id": it["id"], "pct": 0, "speed": "", "eta": 0, "log": log, "prog": prog}
            log(f"Verkleinern: {it['name']} ({gb(it['before'])}) …")
            try:
                status, msg, after = self._process(it, library=False)
            except Exception as e:
                status, msg, after = "failed", f"Fehler: {e}", 0
            with self.lock:
                if self.cur and self.cur.get("cancel"):
                    status, msg = "cancelled", "abgebrochen"
                it.update(status=status, msg=msg, after=after, ended=time.time())
                self.cur = None
                self._save()
        finally:
            self.gpu.release()
        if status == "done":
            log(f"Verkleinert: {gb(it['before'])} → {gb(after)} (−{100 - 100 * after // max(it['before'], 1)} %) · {msg}")
            return it.get("new_path", path)
        log(f"Verkleinern: {msg} – Original wird einsortiert")
        return path

    def _nvenc(self, cq):
        return ["-c:v", "hevc_nvenc", "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                "-spatial-aq", "1", "-aq-strength", "8", "-rc-lookahead", "32", "-profile:v", "main", "-pix_fmt", "yuv420p"]

    def _pick_cq(self, it, src, v, duration):
        """Sparsamste cq-Stufe, die auf allen Testausschnitten zusammen VMAF-Ø ≥ 95 und P5 ≥ 90 schafft.
        Gibt (cq, (Ø, P5)) zurück; zu kurz/Fehler → (28, None)."""
        if duration < 120:
            return 28, None
        work = self.work / it["id"]
        work.mkdir(parents=True, exist_ok=True)
        os.chmod(work, 0o777)
        try:
            self._step("Qualität messen (VMAF)", vmaf="Testausschnitte holen …")
            refs = []
            for n, f in enumerate(SAMPLES):
                r = subprocess.run(self._docker("--entrypoint", FFMPEG, IMAGE, "-hide_banner", "-nostdin", "-y",
                                                "-ss", f"{duration * f:.2f}", "-t", str(SAMPLE_LEN), "-i", src,
                                                "-map", f"0:{v['index']}", "-an", "-sn", "-c:v", "ffv1", "-level", "3",
                                                f"/work/ref{n}.mkv", work=work), capture_output=True, timeout=300)
                if r.returncode == 0 and (work / f"ref{n}.mkv").exists():
                    refs.append(n)
            if not refs:
                return 28, None
            cache = {}

            def score(cq):
                if cq in cache:
                    return cache[cq]
                frames = []
                for n in refs:
                    self._step("Qualität messen (VMAF)", vmaf=f"Stufe cq{cq} · Ausschnitt {refs.index(n) + 1} von {len(refs)}")
                    subprocess.run(self._docker("--entrypoint", FFMPEG, IMAGE, "-hide_banner", "-nostdin", "-y",
                                                "-i", f"/work/ref{n}.mkv", *self._nvenc(cq), f"/work/enc{n}.mkv",
                                                work=work, gpu=True), capture_output=True, timeout=300)
                    subprocess.run(self._docker("--entrypoint", VMAF_FFMPEG, VMAF_IMAGE, "-hide_banner", "-nostdin",
                                                "-i", f"/work/enc{n}.mkv", "-i", f"/work/ref{n}.mkv", "-lavfi",
                                                "[0:v]format=yuv420p[d];[1:v]format=yuv420p[r];"
                                                f"[d][r]libvmaf=log_fmt=json:log_path=/work/vmaf{n}.json:n_threads=10",
                                                "-f", "null", "-", work=work), capture_output=True, timeout=600)
                    try:
                        frames += [x["metrics"]["vmaf"] for x in json.loads((work / f"vmaf{n}.json").read_text())["frames"]]
                    except (OSError, ValueError, KeyError):
                        pass
                if not frames:
                    raise RuntimeError("VMAF-Messung fehlgeschlagen")
                frames.sort()
                cache[cq] = (sum(frames) / len(frames), frames[int(len(frames) * 0.05)])
                return cache[cq]

            ok = lambda cq: score(cq)[0] >= VMAF_MEAN and score(cq)[1] >= VMAF_P5
            cq = CQ_START
            if ok(cq):                          # geht noch sparsamer?
                while cq + 2 <= CQ_MAX and ok(cq + 2):
                    cq += 2
            else:                               # zu schlecht → bessere Stufe suchen
                while cq - 2 >= CQ_MIN and not ok(cq - 2):
                    cq -= 2
                cq = max(CQ_MIN, cq - 2)
            log = (self.cur or {}).get("log")
            if log:
                log("  VMAF: " + ", ".join(f"cq{k} Ø {a:.1f}/P5 {b:.1f}" for k, (a, b) in sorted(cache.items())) + f" → cq{cq}")
            return cq, score(cq)
        except Exception as e:
            log = (self.cur or {}).get("log")
            if log:
                log(f"  VMAF-Messung ging nicht ({e}) – nehme cq28")
            return 28, None
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _docker(self, *args, name=None, work=None, gpu=False):
        cmd = ["docker", "run", "--rm", "--user", self.uid, "-v", f"{self.root}:{self.root}"]
        if work:
            cmd += ["-v", f"{work}:/work"]
        if gpu and not name:
            cmd += ["--gpus", "all", "-e", "NVIDIA_DRIVER_CAPABILITIES=compute,video,utility"]
        if name:
            cmd += ["--name", name, "--gpus", "all", "-e", "NVIDIA_DRIVER_CAPABILITIES=compute,video,utility"]
        return cmd + list(args)

    def probe(self, path):
        p = subprocess.run(self._docker("--entrypoint", FFPROBE, IMAGE, "-v", "error", "-print_format", "json",
                                        "-show_format", "-show_streams", path), capture_output=True, text=True, timeout=120)
        if p.returncode:
            raise RuntimeError("Datei nicht lesbar: " + (p.stderr.strip().splitlines() or ["?"])[-1])
        return json.loads(p.stdout)

    def _jf_load(self):
        try:
            return int(self.jf_transcodes()) if self.jf_transcodes else 0
        except Exception:
            return 0

    def _guard(self, name, stop):
        """Läuft neben einer Umwandlung: friert sie ein, solange Jellyfin viel transkodiert."""
        paused, calm = False, 0
        while not stop.wait(JF_CHECK):
            n = self._jf_load()
            if n > JF_LIMIT:
                calm = 0
                if not paused and subprocess.run(["docker", "pause", name], capture_output=True).returncode == 0:
                    paused = True
                if paused:
                    self._step(f"Pausiert – Jellyfin transkodiert gerade {n} Streams", jf_pause=True)
            elif paused:
                calm += JF_CHECK
                self._step(f"Pausiert – geht gleich weiter (Jellyfin: {n} Streams)", jf_pause=True)
                if calm >= JF_CALM:
                    subprocess.run(["docker", "unpause", name], capture_output=True)
                    paused, calm = False, 0
                    self._step("Umwandeln", jf_pause=False)
        if paused:
            subprocess.run(["docker", "unpause", name], capture_output=True)

    def _step(self, name, **kw):
        with self.lock:
            if self.cur:
                self.cur.update(step=name, **kw)

    @staticmethod
    def _is_german(s):
        t = s.get("tags") or {}
        return bool(GERMAN.match((t.get("language") or "").strip())) or bool(GERMAN_TITLE.search(t.get("title") or ""))

    def _process(self, it, library=True):
        # tracks_only: Bild 1:1 kopieren, nur fremde Ton-/Untertitelspuren entfernen (auch wenn sich das
        # Umwandeln nicht lohnt, sollen nur die deutschen Spuren drinbleiben)
        tracks_only = bool(it.get("tracks_only"))
        src = it["path"]
        self._step("Prüfen")
        if not os.path.isfile(src):
            return "skipped", "Datei gibt es nicht mehr", 0
        info = self.probe(src)
        streams = info.get("streams", [])
        video = [s for s in streams if s["codec_type"] == "video" and not (s.get("disposition") or {}).get("attached_pic")]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        subs = [s for s in streams if s["codec_type"] == "subtitle"]
        if not video:
            return "skipped", "kein Videobild gefunden", 0
        de_audio = [s for s in audio if self._is_german(s)]
        if not de_audio:
            return "skipped", "keine deutsche Tonspur – bleibt unverändert", 0
        de_subs = [s for s in subs if self._is_german(s) and s.get("codec_name") not in ("dvb_teletext",)]
        v = video[0]
        hdr = v.get("color_transfer") in ("smpte2084", "arib-std-b67") or any(
            "dovi" in json.dumps(sd).lower() or "dolby" in json.dumps(sd).lower() for sd in v.get("side_data_list") or [])
        already = v.get("codec_name") in ("hevc", "av1")
        # HDR nur beim NEU-Kodieren überspringen; schon H.265/AV1 = Bild wird 1:1 kopiert, HDR/DV bleibt erhalten
        if hdr and not already and not tracks_only:
            return "skipped", "HDR/Dolby Vision – bleibt unverändert (8-Bit-SDR würde die Farben verfälschen)", 0
        extra = len(audio) > len(de_audio) or len(subs) > len(de_subs)
        if already and not extra:
            return "skipped", "schon H.265/AV1 und nur deutsche Spuren – nichts zu tun", 0
        if tracks_only and not extra:
            return "skipped", "nur deutsche Spuren drin – nichts zu tun", 0
        copy = already or tracks_only
        duration = float(info.get("format", {}).get("duration") or v.get("duration") or 0)
        q = self.data["settings"].get("quality", "auto")
        cq, vm = QUALITY.get(q, 28), None
        if q == "auto" and not copy:
            cq, vm = self._pick_cq(it, src, v, duration)

        d, base = os.path.split(src)
        stem = os.path.splitext(base)[0]
        dst = os.path.join(d, stem + ".mkv")
        if dst != src and os.path.exists(dst):
            return "skipped", f"{stem}.mkv gibt es schon daneben", 0
        tmp = os.path.join(d, f".{stem}.nmshrink.part")      # versteckt + keine Video-Endung → Jellyfin ignoriert sie
        args = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-nostats", "-progress", "pipe:1", "-i", src,
                "-map", f"0:{v['index']}"]
        for s in de_audio:
            args += ["-map", f"0:{s['index']}"]
        for s in de_subs:
            args += ["-map", f"0:{s['index']}"]
        fonts = [s for s in streams if s["codec_type"] == "attachment"]
        for s in fonts:
            args += ["-map", f"0:{s['index']}"]
        args += ["-map_chapters", "0", "-map_metadata", "0"]
        if copy:
            args += ["-c:v", "copy"]
        else:
            args += ["-c:v", "hevc_nvenc", "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                     "-spatial-aq", "1", "-aq-strength", "8", "-rc-lookahead", "32", "-profile:v", "main",
                     "-pix_fmt", "yuv420p", "-tag:v", "hvc1"]
        args += ["-c:a", "copy", "-c:t", "copy"]
        text_subs = {"mov_text", "tx3g"}
        for n, s in enumerate(de_subs):
            args += [f"-c:s:{n}", "srt" if s.get("codec_name") in text_subs else "copy"]
        args += ["-disposition:a:0", "default", "-max_muxing_queue_size", "9999", "-f", "matroska", tmp]

        name = f"nm-shrink-{it['id']}"
        proc = subprocess.Popen(self._docker("--entrypoint", args[0], IMAGE, *args[1:], name=name),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self.lock:
            if self.cur:
                self.cur["proc"] = True
        t0 = time.time()
        self._step("Spuren aufräumen" if copy else "Umwandeln", started=t0, pct=0, fps=0, size=0, est=0)
        if self.cur:
            self.cur["logstep"] = 0
        stop_guard = threading.Event()
        threading.Thread(target=self._guard, args=(name, stop_guard), daemon=True).start()
        err_tail = []
        live = {"fps": 0.0, "size": 0, "frame": 0}
        # Bildrate der Quelle: out_time bleibt bei manchen Dateien (Untertitel-Spur) hängen → Position aus Bildnummer
        try:
            a, b = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1").split("/")
            src_fps = float(a) / float(b) if float(b) else 0.0
        except (ValueError, ZeroDivisionError):
            src_fps = 0.0
        if not 5 <= src_fps <= 120:
            src_fps = 0.0
        threading.Thread(target=lambda: err_tail.extend(proc.stderr.read().splitlines()[-8:]), daemon=True).start()
        try:
            for line in proc.stdout:
                k, _, val = line.strip().partition("=")
                if k == "fps":
                    try:
                        live["fps"] = float(val)
                    except ValueError:
                        pass
                elif k == "total_size" and val.isdigit():
                    live["size"] = int(val)
                elif k == "frame" and val.isdigit():
                    live["frame"] = int(val)
                if k == "out_time_us" and duration and val.isdigit():
                    pos = max(int(val) / 1e6, live["frame"] / src_fps if src_fps else 0)
                    pct = min(99.9, 100 * pos / duration)
                    el = time.time() - t0
                    with self.lock:
                        if self.cur:
                            step = int(pct // 10)
                            if self.cur.get("log") and step > self.cur.get("logstep", 0):
                                self.cur["logstep"] = step
                                self.cur["log"](f"  … {step * 10} % ({pos / max(el, 1):.1f}x)")
                            self.cur.update(pct=round(pct, 1), eta=int(el / max(pos, 1) * (duration - pos)),
                                            speed=f"{pos / max(el, 1):.1f}x", fps=round(live["fps"]), size=live["size"],
                                            est=int(live["size"] * 100 / pct) if pct > 3 else 0, elapsed=int(el))
                            if self.cur.get("prog"):
                                try:
                                    self.cur["prog"](self.cur["pct"], self.cur["eta"],
                                                     f"{self.cur['speed']} · {self.cur['fps']} fps")
                                except Exception:
                                    pass
        except BaseException:
            # Fehler mitten in der Umwandlung: Container stoppen, halbe Datei weg – das Original bleibt unberührt
            stop_guard.set()
            subprocess.run(["docker", "unpause", name], capture_output=True)
            subprocess.run(["docker", "kill", name], capture_output=True)
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        rc = proc.wait()
        stop_guard.set()

        def drop(msg):
            try:
                os.remove(tmp)
            except OSError:
                pass
            return "failed", msg, 0
        if self.cur and self.cur.get("cancel"):
            return drop("abgebrochen")
        if rc:
            return drop("ffmpeg-Fehler: " + (err_tail[-1] if err_tail else f"Code {rc}"))
        # ---- Prüfen, bevor das Original angefasst wird
        self._step("Neue Datei prüfen")
        try:
            new = self.probe(tmp)
        except Exception as e:
            return drop(f"neue Datei unlesbar ({e})")
        ndur = float(new.get("format", {}).get("duration") or 0)
        if duration and abs(ndur - duration) > max(3.0, duration * 0.005):
            return drop(f"Laufzeit passt nicht ({ndur:.0f} s statt {duration:.0f} s)")
        if not any(s["codec_type"] == "audio" and self._is_german(s) for s in new.get("streams", [])):
            return drop("deutsche Tonspur fehlt in der neuen Datei")
        before, after = os.path.getsize(src), os.path.getsize(tmp)
        # schon H.265/AV1: Spuren wurden nur aufgeräumt → jede Verkleinerung zählt („nur Deutsch“ ist das Ziel)
        need = 1.0 if copy else 0.90
        if after >= before * need:
            if not copy and extra:                  # Bild bleibt das Original, aber fremde Spuren fliegen trotzdem raus
                drop("")
                log = (self.cur or {}).get("log")
                if log:
                    log(f"  Umwandeln lohnt nicht ({gb(before)} → {gb(after)}) – entferne nur die fremden Spuren")
                it["tracks_only"] = True
                return self._process(it, library)
            return drop(f"lohnt nicht ({gb(before)} → {gb(after)}) – Original bleibt")
        # ---- Schaut gerade jemand genau diese Datei? Dann mit dem Austauschen warten (höchstens 12 Stunden)
        if library and self.is_playing:
            waited = 0
            while waited < 12 * 3600:
                try:
                    busy = self.is_playing(src)
                except Exception:
                    busy = False
                if not busy:
                    break
                with self.lock:
                    if self.cur:
                        if self.cur.get("cancel"):
                            return drop("abgebrochen")
                        self.cur.update(pct=100, speed="", eta=0, waiting=True, step="Wartet – wird gerade angeschaut")
                time.sleep(60)
                waited += 60
            else:
                return drop("wurde 12 Stunden lang angeschaut – Original bleibt, bitte später nochmal")
        # ---- Ersetzen: erst die neue Datei an ihren Platz, dann (bei anderer Endung) das Original löschen
        self._step("Ersetzen")
        os.replace(tmp, dst)
        it["new_path"] = dst
        if dst != src:
            os.remove(src)
        if library and self.jf_post and self.to_container:
            ups = []
            c_new = self.to_container(dst)
            if c_new:
                ups.append({"Path": c_new, "UpdateType": "Modified" if dst == src else "Created"})
            if dst != src:
                c_old = self.to_container(src)
                if c_old:
                    ups.append({"Path": c_old, "UpdateType": "Deleted"})
            if ups:
                try:
                    self.jf_post({"Updates": ups})
                except Exception:
                    pass
        mode = "Bild unverändert (Umwandeln lohnt nicht), nur Spuren aufgeräumt" if tracks_only else "nur Spuren aufgeräumt" if already else f"H.265 cq{cq}" + (f" (VMAF Ø {vm[0]:.1f} · P5 {vm[1]:.1f})" if vm else "")
        forced = sum(1 for s in de_subs if (s.get("disposition") or {}).get("forced"))
        extra = (f", davon {forced} forced" if forced else "") + (f", {len(fonts)} Schriftart(en)" if fonts else "")
        return "done", f"{mode} · {len(de_audio)} dt. Tonspur(en), {len(de_subs)} dt. Untertitel{extra}", after
