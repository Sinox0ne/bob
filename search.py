"""Dateisuche über alle Platten (Index im Speicher + Datei) und ZIP-Download als Datenstrom."""
import areas
import gzip
import os
import threading
import time
import zipfile
from pathlib import Path

SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".Trash-1000", "lost+found", "@eaDir", ".Trashes"}


class SearchIndex:
    def __init__(self, roots, path, hours=24, on_built=None):
        self.roots, self.path, self.hours = roots, path, hours
        self.on_built = on_built   # wird nach jedem Neuaufbau aufgerufen (Inhaltslisten)
        self.lock = threading.Lock()
        self.entries = []     # (kleingeschrieben, pfad, ist_ordner)
        self.built = 0
        self.building = False
        if path.exists():
            try:
                with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
                    self.built = float(f.readline().strip() or 0)
                    self.entries = [(p.lower(), p, d == "d") for d, p in (l.rstrip("\n").split("\t", 1) for l in f if "\t" in l)]
            except (OSError, ValueError):
                self.entries = []

    def status(self):
        return {"count": len(self.entries), "built": self.built, "building": self.building}

    def loop(self):
        while True:
            if (areas.on("files") or areas.on("inventory")) and time.time() - self.built > self.hours * 3600:
                self.rebuild()
            time.sleep(600)

    def rebuild(self):
        with self.lock:
            if self.building:
                return
            self.building = True
        try:
            entries = []
            for root in self.roots:
                for dirpath, dirs, files in os.walk(root, onerror=lambda e: None):
                    dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
                    for d in dirs:
                        p = os.path.join(dirpath, d)
                        entries.append((p.lower(), p, True))
                    for f in files:
                        if not f.endswith(".nma-part"):
                            p = os.path.join(dirpath, f)
                            entries.append((p.lower(), p, False))
            built = time.time()
            tmp = self.path.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8", errors="replace") as f:
                f.write(f"{built}\n")
                for _, p, d in entries:
                    f.write(f"{'d' if d else 'f'}\t{p}\n")
            os.replace(tmp, self.path)
            self.entries, self.built = entries, built
        finally:
            self.building = False
        if self.on_built:
            self.on_built()

    def search(self, q, limit=300):
        words = [w for w in q.lower().split() if w]
        if not words:
            return []
        res = []
        for low, p, d in self.entries:
            name = low.rsplit("/", 1)[-1]
            # Alle Wörter müssen im Pfad vorkommen, mindestens eins im Namen selbst.
            if all(w in low for w in words) and any(w in name for w in words):
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                res.append({"path": p, "dir": d, "size": 0 if d else st.st_size, "mtime": st.st_mtime})
                if len(res) >= limit:
                    break
        return res


class ChunkedWriter:
    """Schreibt HTTP/1.1-Chunked-Encoding – für ZIP-Downloads ohne bekannte Größe."""

    def __init__(self, wfile):
        self.w = wfile
        self.buf = bytearray()

    def write(self, b):
        self.buf += b
        if len(self.buf) >= 1024 * 1024:
            self.flush()
        return len(b)

    def flush(self):
        if self.buf:
            self.w.write(f"{len(self.buf):X}\r\n".encode() + bytes(self.buf) + b"\r\n")
            self.buf.clear()

    def close(self):
        self.flush()
        self.w.write(b"0\r\n\r\n")


def stream_zip(writer, paths, allowed):
    """Packt Dateien/Ordner unkomprimiert (Filme lassen sich eh nicht weiter packen).

    allowed(pfad) entscheidet für jede Datei, ob sie rein darf – so können Verknüpfungen
    (Symlinks) nicht auf Dateien außerhalb der Freigaben zeigen.
    """
    with zipfile.ZipFile(writer, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for p in paths:
            p = Path(p)
            if p.is_file():
                if allowed(p):
                    zf.write(p, p.name)
                continue
            for dirpath, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for f in files:
                    full = Path(dirpath) / f
                    if not allowed(full):
                        continue
                    try:
                        zf.write(full, str(full.relative_to(p.parent)))
                    except OSError:
                        pass
