"""Verlauf: speichert jede Minute einen Mittelwert in SQLite (30 Tage)."""
import sqlite3
import threading
import time

FIELDS = ("cpu", "temp", "ram", "gpu", "gtemp", "down", "up")
RANGES = {"6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


class History:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute(f"CREATE TABLE IF NOT EXISTS s (ts INTEGER PRIMARY KEY, {', '.join(f + ' REAL' for f in FIELDS)})")
        self.db.commit()
        self.acc = {f: [] for f in FIELDS}
        self.minute = int(time.time() // 60)

    def add(self, **vals):
        """Wird alle 2 s vom Collector aufgerufen; schreibt einmal pro Minute."""
        now = int(time.time() // 60)
        with self.lock:
            if now != self.minute:
                self._flush(now)
            for f in FIELDS:
                if vals.get(f) is not None:
                    self.acc[f].append(vals[f])

    def _flush(self, now):
        row = [self.minute * 60] + [(sum(v) / len(v)) if v else None for v in (self.acc[f] for f in FIELDS)]
        self.acc = {f: [] for f in FIELDS}
        self.minute = now
        if all(v is None for v in row[1:]):
            return
        self.db.execute(f"INSERT OR REPLACE INTO s VALUES ({','.join('?' * len(row))})", row)
        if now % 60 == 0:
            self.db.execute("DELETE FROM s WHERE ts < ?", (time.time() - RANGES["30d"] - 3600,))
        self.db.commit()

    def query(self, rng):
        span = RANGES.get(rng, RANGES["24h"])
        bucket = max(60, span // 300)
        since = time.time() - span
        with self.lock:
            rows = self.db.execute(
                f"SELECT (ts / {bucket}) * {bucket} AS b, {', '.join(f'AVG({f}), MAX({f})' for f in FIELDS)} "
                "FROM s WHERE ts >= ? GROUP BY b ORDER BY b", (since,)).fetchall()
        out = {"ts": [r[0] for r in rows], "bucket": bucket, "range": rng}
        for i, f in enumerate(FIELDS):
            out[f] = [None if r[1 + 2 * i] is None else round(r[1 + 2 * i], 2) for r in rows]
            out[f + "_max"] = [None if r[2 + 2 * i] is None else round(r[2 + 2 * i], 2) for r in rows]
        return out
