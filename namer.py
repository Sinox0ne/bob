"""Titel erkennen und umbenennen ohne FileBot – mit dem eigenen TMDB-Schlüssel.

Liefert dieselben Daten wie ein FileBot-Probelauf (Ausgabezeilen + Zuordnungen), damit alles dahinter gleich bleibt.
Grundsatz: Nur was eindeutig ist, wird zugeordnet. Sonst gibt es eine Auswahl oder eine Begründung – nie geraten."""
import difflib
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

SUBS = re.compile(r"\.(srt|sub|idx|ass|ssa|vtt|sup)$", re.I)
YEAR = re.compile(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)")
# Ab hier beginnt der Release-Kram
TAGS = re.compile(r"\b(german|deutsch|dl|ml|ac3|eac3|dts|480p|576p|720p|1080[pi]|2160p|4k|uhd|web|webrip|web-dl|bluray|blu-ray|bdrip|brrip|dvdrip|"
                  r"hdtv|hdrip|x264|x265|h264|h265|h\.26[45]|hevc|avc|multi|dubbed|xvid)\b", re.I)
EPISODE = re.compile(r"\bS(\d{1,4})[ ._-]?E(\d{1,3})((?:[ ._]?-?[ ._]?E\d{1,3})*)(?:-(\d{1,3}))?(?!\d)", re.I)
EPISODE_X = re.compile(r"(?<!\d)(\d{1,2})x(\d{2,3})(?!\d)", re.I)
SEASON = re.compile(r"\b(?:S(\d{1,2})|(?:staffel|season)[ ._-]?(\d{1,2}))\b", re.I)
EDITION = re.compile(r"(?i)[ ._\-(\[]+(extended|uncut|unrated|remastered|theatrical|imax|3d|proper|repack|internal|complete|komplett|limited|"
                     r"(the )?(director'?s|final|extended|kino)[ ._-]?(cut|edition|fassung|version)|cut|edition|open matte)[)\]]*$")
ROMAN = {"ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
LANGS = {"de": "deu", "ger": "deu", "deu": "deu", "german": "deu", "deutsch": "deu", "en": "eng", "eng": "eng", "english": "eng",
         "fr": "fra", "fre": "fra", "fra": "fra", "es": "spa", "spa": "spa", "it": "ita", "ita": "ita", "tr": "tur", "tur": "tur"}
MAX_CAND = 8


def keys(s):
    """Vergleichsformen eines Titels. Artikel bleiben drin („The Batman“ ist nicht „Batman“)."""
    s = (s or "").lower().replace("ß", "ss")
    out = set()
    for table in ({"ä": "ae", "ö": "oe", "ü": "ue"}, {}):
        for amp in ("und", "and", ""):
            t = "".join(table.get(c, c) for c in s).replace("&", f" {amp} ").replace("+", f" {amp} ")
            t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
            out.add("".join(c for c in t if c.isalnum()))
    return out - {""}


def umlauts(s):
    """„Schlaeger“ → „Schläger“ für die Suche (TMDB findet die ae-Schreibweise nicht). „neue“, „Mauer“, „Quelle“ bleiben."""
    s = re.sub(r"(?i)ae", lambda m: "Ä" if m.group()[0] == "A" else "ä", s)
    s = re.sub(r"(?i)oe", lambda m: "Ö" if m.group()[0] == "O" else "ö", s)
    return re.sub(r"(?i)(?<![aeqäö])ue", lambda m: "Ü" if m.group()[0] == "U" else "ü", s)


def _nums(s):
    """Zahlen im Titel (auch römisch) – „Toy Story“ und „Toy Story 3“ dürfen nie verwechselt werden."""
    return sorted(ROMAN.get(w, w) for w in re.findall(r"[a-z]+|\d+", (s or "").lower()) if w.isdigit() or w in ROMAN)


def close(a, b):
    """Ähnlich genug, um es zur Auswahl anzubieten?"""
    ka, kb = max(keys(a), default="", key=len), max(keys(b), default="", key=len)
    if not ka or not kb:
        return False
    short, long = sorted((ka, kb), key=len)
    return (len(short) >= 4 and short in long) or difflib.SequenceMatcher(None, ka, kb).ratio() >= 0.75


def split_name(name):
    """Release-Name → {title, year, tagged}. Das LETZTE Jahr vor dem Release-Kram zählt („Blade.Runner.2049.2017“, „1917.2019“)."""
    name = name.replace("_", ".")
    cuts = [m.start() for m in (TAGS.search(name), EPISODE.search(name), EPISODE_X.search(name), SEASON.search(name)) if m and m.start() > 0]
    head = name[:min(cuts)] if cuts else name
    years = [m for m in YEAR.finditer(head) if re.search(r"\w", head[:m.start()])]
    if years:
        year, head = int(years[-1].group(1)), head[:years[-1].start()]
    else:       # „Titel.German.2019.DL“ – Jahr erst hinter der Sprache
        late = YEAR.search(name[len(head):]) if cuts else None
        year = int(late.group(1)) if late else None
    title = re.sub(r"\s+", " ", re.sub(r"[._]+", " ", head)).strip(" -([")
    while EDITION.search(title):
        title = EDITION.sub("", title).strip(" -([")
    return {"title": title, "year": year, "tagged": bool(cuts) or year is not None}


def episodes(name):
    """„S01E02“, „S01E01E02“, „S01E01-E03“, „1x02“ → (Staffel, [Folgen]) oder None."""
    name = name.replace("_", ".")
    m = EPISODE.search(name)
    if m:
        eps = [int(m.group(2))] + [int(x) for x in re.findall(r"E(\d{1,3})", m.group(3), re.I)]
        end = int(m.group(4)) if m.group(4) else None
        if end and eps[-1] < end <= eps[-1] + 5:
            eps.append(end)
        if "-" in m.group(3) or m.group(4):         # Bereich: Lücken auffüllen
            eps = list(range(eps[0], eps[-1] + 1)) if 0 < eps[-1] - eps[0] <= 10 else eps
        return int(m.group(1)), sorted(set(eps))
    m = EPISODE_X.search(name)
    return (int(m.group(1)), [int(m.group(2))]) if m else None


def clean(s):
    """Zeichen entfernen, die in Datei- und Ordnernamen nicht gehen (auch nicht auf Windows-Platten)."""
    s = re.sub(r"\s*:\s*", " - ", s)
    s = re.sub(r"\s*/\s*", " ", s)
    s = re.sub(r'[\\*?"<>|\x00-\x1f]', "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or "_"


class Namer:
    def __init__(self, tmdb, is_video):
        self.tmdb, self.is_video = tmdb, is_video       # is_video(relativer Pfad, Größe): echtes Video, kein Sample
        self.why = {}               # Datei → warum es keine Zuordnung gab
        self.info = {}              # (Datei, Art) → Infos zur letzten Zuordnung

    # ------------------------------------------------ Dateien
    def files(self, srcs):
        """[(Video, oberster Ordner der Quelle oder None)], {Video: [Untertitel]}"""
        videos, subs = [], {}
        for src in srcs:
            if not os.path.isdir(src):
                videos.append((src, None))       # einzelne Datei: der Ordner darüber ist der Download-Ordner, sagt also nichts
                continue
            vids, texts = [], []
            for r, _, fs in os.walk(src):
                for f in sorted(fs):
                    p = os.path.join(r, f)
                    rel = os.path.relpath(p, src)
                    try:
                        if self.is_video(rel, os.path.getsize(p)):
                            vids.append(p)
                        elif SUBS.search(f) and self.is_video(SUBS.sub(".mkv", rel), 1 << 40):
                            texts.append(p)
                    except OSError:
                        continue
            videos += [(v, src) for v in vids]
            for t in texts:
                stem = os.path.basename(t).lower()
                own = [v for v in vids if stem.startswith(os.path.splitext(os.path.basename(v))[0].lower() + ".")]
                v = max(own, key=len) if own else vids[0] if len(vids) == 1 else None
                if v:
                    subs.setdefault(v, []).append(t)
        return videos, subs

    @staticmethod
    def read(path, root, kind):
        """Mögliche Titel für eine Datei: Dateiname zuerst, dann die Ordner bis zur Quelle. Dazu Staffel/Folge."""
        names = [os.path.splitext(os.path.basename(path))[0]]
        d = os.path.dirname(path)
        while root and (d == root or d.startswith(root + "/")):
            names.append(os.path.basename(d))
            if d == root:
                break
            d = os.path.dirname(d)
        se = None
        if kind == "tv":
            se = episodes(names[0])
            if not se:
                season = next((int(m.group(1) or m.group(2)) for m in map(SEASON.search, (n.replace("_", ".") for n in names)) if m), None)
                m = re.search(r"\bE(?:p(?:isode)?)?[ ._-]?(\d{1,3})\b|\bFolge[ ._-]?(\d{1,3})\b", names[0].replace("_", "."), re.I)
                if season is not None and m:
                    se = (season, [int(m.group(1) or m.group(2))])
            if not se:
                se = next((e for e in map(episodes, names[1:]) if e), None)
        parts, seen = [], set()
        for n in names:
            p = split_name(n)
            if p["title"] and keys(p["title"]) and (p["tagged"] or n == names[-1] or n == names[0]) and p["title"].lower() not in seen:
                seen.add(p["title"].lower())
                parts.append(p)
        # aussagekräftige Namen (mit Jahr/Folge/Release-Kram) vor nackten
        parts.sort(key=lambda p: not p["tagged"])
        return parts, se

    # ------------------------------------------------ Titel bei TMDB
    def _card(self, x, kind):
        date = x.get("release_date" if kind == "movie" else "first_air_date") or ""
        return {"id": x["id"], "n": x.get("title") or x.get("name") or "", "primary": x.get("original_title") or x.get("original_name") or "",
                "y": date[:4], "pop": x.get("popularity") or 0}

    def details(self, kind, tid):
        more = "credits,alternative_titles,translations" if kind == "movie" else "alternative_titles,translations"
        return self.tmdb.get(f"/{kind}/{int(tid)}", ttl=86400, append_to_response=more)

    def _aka(self, kind, tid):
        d = self.details(kind, tid)
        alt = d.get("alternative_titles") or {}
        names = [a.get("title") for a in alt.get("titles") or alt.get("results") or []]
        for t in (d.get("translations") or {}).get("translations") or []:
            if t.get("iso_639_1") in ("de", "en"):
                names.append((t.get("data") or {}).get("title") or (t.get("data") or {}).get("name"))
        return [n for n in names if n]

    def search(self, kind, title, year=None):
        """(Treffer oder None, Auswahl). Treffer nur, wenn Titel genau passt und das Jahr nicht widerspricht."""
        want = keys(title)
        cards, exact = {}, []
        soon = time.strftime("%Y-%m-%d", time.localtime(time.time() + 60 * 86400))
        known = [{"primary_release_year" if kind == "movie" else "first_air_date_year": year}] if year else []
        fits = lambda c: not year or (c["y"].isdigit() and abs(int(c["y"]) - year) <= 1)
        for q in dict.fromkeys((title, umlauts(title))):
            for extra in known + [{}]:
                for x in (self.tmdb.get(f"/search/{kind}", query=q, include_adult="false", **extra).get("results") or [])[:20]:
                    if (x.get("release_date") or x.get("first_air_date") or "") <= soon:       # noch nicht erschienen = kann es nicht sein
                        cards.setdefault(x["id"], self._card(x, kind))
            exact = [c for c in cards.values() if want & (keys(c["n"]) | keys(c["primary"]))]
            if any(map(fits, exact)):
                break
        # Name steht evtl. nur bei den weiteren Titeln (englisch, anderer deutscher Verleihtitel). Ohne Jahr immer nachsehen:
        # sonst gewänne eine Neuauflage, nur weil das Original anders eingetragen ist
        if not year or not any(map(fits, exact)):
            for c in [c for c in cards.values() if fits(c) and c not in exact][:5]:
                aka = next((a for a in self._aka(kind, c["id"]) if keys(a) & want), None)
                if aka:
                    exact.append({**c, "aka": aka})
        good = [c for c in exact if fits(c)]
        if year and len(good) > 1:
            same = [c for c in good if c["y"] == str(year)]
            good = same or good
        if len(good) == 1:
            return good[0], []
        # Nichts oder mehreres: zur Auswahl anbieten, Passendes zuerst
        pool = good or exact or [c for c in cards.values() if _nums(c["n"]) == _nums(title) and (close(title, c["n"]) or close(title, c["primary"]))]
        ids, top = {c["id"] for c in good or exact}, max((c["pop"] for c in pool), default=0)
        return None, [{**c, "exact": c["id"] in ids, "top": c["pop"] == top}
                      for c in sorted(pool, key=lambda c: (not fits(c), -c["pop"]))[:MAX_CAND]]

    def _by_id(self, kind, tid):
        return self._card(self.details(kind, tid), kind)

    def _identify(self, kind, parts, query, flt):
        """flt wie bei FileBot: „id in [123]“ oder „y == 2026“."""
        m = re.search(r"id in \[(\d+)\]", flt or "")
        if m:
            return self._by_id(kind, m.group(1)), []
        m = re.search(r"y == (\d{4})", flt or "")
        if query:
            parts = [{"title": query, "year": parts[0]["year"] if parts else None}]
            if m:
                parts[0]["year"] = int(m.group(1))
        pool = {}
        for p in parts:
            hit, cand = self.search(kind, p["title"], p["year"] or (int(m.group(1)) if m else None))
            if hit and (query or p.get("tagged")):
                return hit, []
            if hit:     # nackter Name ohne Jahr, Folge oder Release-Kram („Urlaub.mkv“) – kann alles sein, also fragen
                cand = [{**hit, "exact": True}]
            for c in cand:
                pool.setdefault(c["id"], c)
        return None, list(pool.values())[:MAX_CAND]

    # ------------------------------------------------ Folgen
    def _season(self, tid, season, lang="de-DE"):
        try:
            d = self.tmdb.get(f"/tv/{int(tid)}/season/{int(season)}", ttl=3600, language=lang)
        except RuntimeError as e:
            if "404" in str(e):
                return {}
            raise
        return {x["episode_number"]: x.get("name") or "" for x in d.get("episodes") or []}

    def _titles(self, tid, season, eps):
        de = self._season(tid, season)
        if any(e not in de for e in eps):
            return None
        names = [de[e] for e in eps]
        if any(not n or re.fullmatch(r"(Folge|Episode) \d+", n) for n in names):        # noch kein deutscher Titel → englischer
            en = self._season(tid, season, "en-US")
            generic = lambda n: not n or re.fullmatch(r"(Folge|Episode) \d+", n)
            names = [en[e] if generic(n) and not generic(en.get(e)) else n or f"Folge {e}" for e, n in zip(eps, names)]
        base = [re.sub(r"\s*\(?(Teil )?\d+\)?$", "", n) for n in names]
        return names[0] if len(set(names)) == 1 else base[0] if len(set(base)) == 1 and base[0] else " & ".join(names)

    # ------------------------------------------------ Probelauf wie bei FileBot
    def test(self, srcs, dest, kind, fmt, query=None, flt=None):
        srcs = srcs if isinstance(srcs, list) else [srcs]
        videos, subs = self.files(srcs)
        out, plan, found = [], [], {}
        reads = [(v, *self.read(v, root, kind)) for v, root in videos]
        group = lambda parts: tuple((p["title"].lower(), p["year"]) for p in parts)
        todo = {group(p): p for _, p, se in reads if p or query or flt}
        with ThreadPoolExecutor(4) as ex:
            found = dict(zip(todo, ex.map(lambda p: self._identify(kind, p, query, flt), todo.values())))
        cands = {}
        for v, parts, se in reads:
            self.why.pop(v, None)
            hit, cand = found.get(group(parts), (None, []))
            if not hit:
                cands.update({c["id"]: c for c in cand})
                self.why[v] = "Mehrere Titel kommen in Frage" if cand else "Bei TheMovieDB nichts Eindeutiges gefunden"
                continue
            if kind == "tv" and not se:
                self.why[v] = "Staffel und Folge stehen nicht im Namen"
                continue
            plan.append((v, hit, se))
        if kind == "tv" and len({h["id"] for _, h, _ in plan}) > 1:
            for v, h, _ in plan:
                self.why[v] = f"Hier liegen verschiedene Serien zusammen (diese: {h['n']}) – bitte einzeln einsortieren"
            plan = []
        # Zwei Dateien für denselben Film / dieselbe Folge: welche stimmt, kann bob nicht wissen
        seen = {}
        for v, h, se in plan:
            for e in (se[1] if se else [0]):
                seen.setdefault((h["id"], se[0] if se else 0, e), []).append(v)
        double = {v for vs in seen.values() if len(vs) > 1 for v in vs}
        moves = []
        for v, h, se in plan:
            if v in double:
                self.why[v] = "Mehrere Dateien für denselben Film" if kind == "movie" else "Mehrere Dateien für dieselbe Folge"
                continue
            val = {"n": h["n"], "y": h["y"], "id": str(h["id"]), "subt": ""}
            if kind == "tv":
                t = self._titles(h["id"], *se)
                if t is None:
                    self.why[v] = f"„{h['n']}“ hat bei TheMovieDB keine Folge S{se[0]:02d}E{se[1][-1]:02d}"
                    continue
                val.update(s=str(se[0]), t=t, s00e00=f"S{se[0]:02d}" + "-".join(f"E{e:02d}" for e in ([se[1][0]] if len(se[1]) == 1 else [se[1][0], se[1][-1]])))
            elif not h["y"]:
                self.why[v] = f"„{h['n']}“ hat bei TheMovieDB kein Erscheinungsjahr"
                continue
            self.info[(v, kind)] = {**h, "third": val.get("s00e00") or h["y"]}
            moves.append({"from": v, "to": self._path(dest, fmt, val, v)})
            used = set()
            for s in subs.get(v, []):
                rest = re.split(r"[._ \-()\[\]]+", os.path.splitext(os.path.basename(s))[0].lower())[-3:]
                tag = next((f".{LANGS[w]}" for w in reversed(rest) if w in LANGS), "") + (".forced" if "forced" in rest else "")
                to = self._path(dest, fmt, {**val, "subt": tag}, s)
                if to not in used:
                    used.add(to)
                    moves.append({"from": s, "to": to})
        for m in moves:
            if os.path.exists(m["to"]):
                m["exists"] = True
        if cands and not moves:
            out.append("Multiple options for ambiguous title")
            for c in cands.values():
                out.append(f"* {c['n']} [{c['id']}] | Originaltitel: {c['primary'] or c['n']}" +
                           ("§exact" if c.get("exact") else "") + ("§top" if c.get("top") else ""))
        return out, moves

    @staticmethod
    def _path(dest, fmt, val, src):
        # Nur Eingesetztes säubern – der Name eines vorhandenen Serien-Ordners („S.W.A.T.“) muss genau so bleiben
        tpl = fmt.split("/")
        parts = [re.sub(r"\{(\w+)\}", lambda m: clean(val[m.group(1)]) if val.get(m.group(1)) else "", p) for p in tpl]
        parts = [p.rstrip(". ") or "_" if "{" in t and i < len(tpl) - 1 else p for i, (p, t) in enumerate(zip(parts, tpl))]
        ext = os.path.splitext(src)[1]
        while len((parts[-1] + ext).encode()) > 240:        # Dateisysteme erlauben höchstens 255 Bytes
            parts[-1] = parts[-1][:-1].rstrip()
        return os.path.join(dest, *parts) + ext

    def probe(self, moves, kind):
        """Infos je Datei (Genres, Sprache, Darsteller …) für Bibliothekswahl und Gegenprüfung."""
        res = {}
        for m in moves:
            h = self.info.get((m["from"], kind))
            if not h:
                continue
            d = self.details(kind, h["id"])
            res[m["from"]] = {"n": h["n"], "primary": h["primary"], "third": h["third"], "genres": [g["name"] for g in d.get("genres") or []],
                              "lang": d.get("original_language") or "", "id": str(h["id"]), "y": h["y"], "aka": h.get("aka"),
                              "actors": [a["name"] for a in ((d.get("credits") or {}).get("cast") or [])[:8]]}
        return res
