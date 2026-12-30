"""Entdecken & Laden: Filme/Serien über TMDB (deutsch) ansehen, Releases bei Usenet-Indexern (Newznab) suchen,
mit der Jellyfin-Bibliothek abgleichen und per SABnzbd laden. Mehrere Indexer, nur deutsche Releases (abschaltbar)."""
import areas
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

UA = {"User-Agent": "bob/1.0 (Box of Bits)"}
NZ = "{http://www.newznab.com/DTD/2010/feeds/attributes/}"
CAT_MOVIE, CAT_TV = "2000", "5000"

# ---------------------------------------------------------------- Release-Namen verstehen

GERMAN = re.compile(r"(^|[._ \-\[(])(german|deutsch|ger)([._ \-\])]|$)", re.I)
DUAL = re.compile(r"(^|[._ \-])(dl|ml|dual)([._ \-]|$)", re.I)
SUBBED = re.compile(r"subbed|\bsubs?\b", re.I)
EPISODE = re.compile(r"S(\d{1,3})[._ ]?E(\d{1,4})(?:[-E]+(\d{1,4}))?", re.I)
SEASON = re.compile(r"(?:^|[._ \-])S(\d{1,3})(?:[._ \-]|$)(?!.*E\d)", re.I)
RES = [(r"2160p|\b4k\b|\buhd\b", "2160p"), (r"1080[pi]", "1080p"), (r"720p", "720p"), (r"576p|480p|\bsd\b|dvdrip|xvid", "SD")]
SRC = [(r"remux", "Remux"), (r"blu-?ray|bdrip|brrip|\bbd\b", "BluRay"), (r"web-?dl", "WEB-DL"), (r"web-?rip", "WEBRip"),
       (r"\bweb\b|amzn|\bnf\b|dsnp", "WEB"), (r"hdtv", "HDTV"), (r"dvd", "DVD")]
CODEC = [(r"x265|h\.?265|hevc", "H.265"), (r"\bav1\b", "AV1"), (r"x264|h\.?264|\bavc\b", "H.264")]
AUDIO = [(r"atmos", "Atmos"), (r"truehd", "TrueHD"), (r"dts-?hd|dts-?x", "DTS-HD"), (r"\bdts\b", "DTS"),
         (r"dd\+|ddp|eac3", "DD+"), (r"\bac3\b|\bdd5|\bdd2", "AC3"), (r"\baac\b", "AAC")]
RES_PTS = {"2160p": 400, "1080p": 300, "720p": 200, "SD": 100, "": 150}
SRC_PTS = {"Remux": 60, "BluRay": 50, "WEB-DL": 45, "WEB": 40, "WEBRip": 35, "HDTV": 20, "DVD": 10, "": 25}


def _first(table, text):
    return next((name for rx, name in table if re.search(rx, text, re.I)), "")


def parse_release(title):
    """Qualität, Sprache, Staffel/Folge und Gruppe aus einem Release-Namen."""
    t = title.replace("_", ".")
    res, src, codec = _first(RES, t), _first(SRC, t), _first(CODEC, t)
    german = bool(GERMAN.search(t))
    dual = german and bool(DUAL.search(t))
    hdr = "DV" if re.search(r"\bdv\b|dolby.?vision", t, re.I) else "HDR" if re.search(r"hdr", t, re.I) else ""
    m = EPISODE.search(t)
    season = episode = None
    pack = False
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
    else:
        s = SEASON.search(t) or re.search(r"(?:staffel|season)[._ ]?(\d{1,3})", t, re.I)
        if s:
            season, pack = int(s.group(1)), True
    group = t.rsplit("-", 1)[1].strip() if "-" in t and len(t.rsplit("-", 1)[1]) <= 20 else ""
    score = RES_PTS[res] + SRC_PTS[src] + (5 if codec == "H.265" else 0) + (15 if dual else 0) + (5 if hdr else 0)
    return {"res": res, "src": src, "codec": codec, "audio": _first(AUDIO, t), "hdr": hdr, "german": german,
            "dual": dual, "subbed": bool(SUBBED.search(t)) and not dual, "season": season, "episode": episode,
            "pack": pack, "group": group, "score": score}


# Qualitätswunsch → bevorzugte Auflösungen in dieser Reihenfolge (nichts Größeres als gewünscht)
QUALITY = {"2160p": ["2160p", "1080p"], "1080p": ["1080p", "720p"], "720p": ["720p", "1080p"], "any": ["2160p", "1080p", "720p", "SD", ""]}


# 1080p in H.265 bevorzugen, innerhalb einer Stufe die KLEINSTE Datei zuerst.
# Stufen: 1080p H.265 → 720p H.265 → 1080p H.264 → 720p H.264 → 4K → SD/unbekannt.
# Verdächtig winzige Dateien (kaputt/Fake) ans Ende.
TIER = {("1080p", True): 0, ("720p", True): 1, ("1080p", False): 2, ("720p", False): 3, ("2160p", True): 4, ("2160p", False): 5}


def tiny(i):
    """Zu klein für die Auflösung → vermutlich kaputt (z. B. 0,2 GB „720p“-Film)."""
    if i.get("res") not in ("720p", "1080p", "2160p") or not i.get("size") or i.get("pack"):
        return False
    return i["size"] < (120e6 if i.get("episode") is not None else 500e6)


def bad_audio(i):
    """LD = Line Dubbed / MD = Mic Dubbed: deutscher Ton aus dem Kino mitgeschnitten – klingt deutlich schlechter."""
    return bool(re.search(r"[._ -](LD|MD)[._ -]", i.get("title") or ""))


def pref_key(i):
    return (tiny(i), TIER.get((i.get("res") or "", i.get("codec") == "H.265"), 6), bad_audio(i), i.get("size") or 1e15,
            -(i.get("date") or 0))


def pick(items, quality):
    """Passende Fassung. Standard (1080p/any): Reihenfolge wie pref_key (1080p H.265 → 720p H.265 → Rest, je kleinste Datei).
    Ausdrücklicher Wunsch 720p/4K: erst diese Auflösung, darin H.265 und kleinste Datei."""
    if quality not in ("720p", "2160p"):
        allowed = QUALITY.get(quality, QUALITY["1080p"])
        cand = [i for i in items if i["res"] in allowed and not tiny(i)]
        return min(cand, key=pref_key) if cand else None
    for res in QUALITY[quality]:
        cand = [i for i in items if i["res"] == res and not tiny(i)]
        if cand:
            return min(cand, key=pref_key)
    return None


def res_from_width(w):
    w = w or 0
    return "2160p" if w >= 3200 else "1080p" if w >= 1800 else "720p" if w >= 1200 else "SD" if w else ""


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def rel_name(title):
    """Name und Erscheinungsjahr aus einem Release-Namen (wie relTitle in der Oberfläche)."""
    m = re.match(r"^(.+?)[._ ]((?:19|20)\d{2})[._ ](?=(?:german|deutsch|dl|ml|\d{3,4}p|s\d{1,3}|complete|uncut|extended|remastered|web|bluray|hdtv)(?:[._ -]|$))", title, re.I)
    if m:
        return m.group(1).replace(".", " ").replace("_", " ").strip(), int(m.group(2))
    m = re.match(r"^(.*?)[._ ](?:S\d{1,3}(?:E\d{1,4})?|german|deutsch|dl|\d{3,4}p)(?=[._ -]|$)", title, re.I)
    return (m.group(1) if m else re.sub(r"-[^-]+$", "", title)).replace(".", " ").replace("_", " ").strip(), None


class DupError(Exception):
    """Schon vorhanden / lädt schon – die Oberfläche fragt dann „trotzdem laden?“."""
    def __init__(self, info):
        super().__init__(info["message"])
        self.info = info


# ---------------------------------------------------------------- Indexer (Newznab)

class Indexers:
    """Mehrere Newznab-Indexer: Zugänge in indexers.json (nur für bob lesbar). Suchen und Downloads (Grabs) werden je Tag
    gezählt; das Limit gilt für Downloads (bei vielen Indexern kostet nur das Laden, das Suchen ist frei)."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.caps = {}          # id -> (Zeit, {"tv": [...], "movie": [...]})
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {"indexers": [], "usage": {}}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def public(self):
        """Für die Oberfläche – ohne API-Schlüssel."""
        day = time.strftime("%Y-%m-%d")
        with self.lock:
            return [{"id": i["id"], "name": i["name"], "url": i["url"], "enabled": i.get("enabled", True),
                     "limit": i.get("limit", 0), "used": self.data["usage"].get(i["id"], {}).get(day, 0),
                     "grabs": self.data.setdefault("grabs", {}).get(i["id"], {}).get(day, 0),
                     "error": i.get("error", ""), "has_key": bool(i.get("apikey"))} for i in self.data["indexers"]]

    def active(self):
        with self.lock:
            return [dict(i) for i in self.data["indexers"] if i.get("enabled", True) and i.get("apikey")]

    def save(self, d):
        name, url = str(d.get("name") or "").strip()[:40], str(d.get("url") or "").strip().rstrip("/")
        if not re.match(r"^https?://[^\s/]+", url):
            raise ValueError("Bitte die Adresse des Indexers angeben (https://…)")
        url = re.sub(r"/api/?$", "", url)
        with self.lock:
            cur = next((i for i in self.data["indexers"] if i["id"] == d.get("id")), None)
            if cur is None:
                if not d.get("apikey"):
                    raise ValueError("Bitte den API-Schlüssel angeben")
                cur = {"id": uuid.uuid4().hex[:8]}
                self.data["indexers"].append(cur)
            cur.update(name=name or urllib.parse.urlparse(url).hostname, url=url, enabled=bool(d.get("enabled", True)),
                       limit=max(0, int(d.get("limit") or 0)), error="")
            if d.get("apikey"):      # leer = alten Schlüssel behalten
                cur["apikey"] = str(d["apikey"]).strip()
            self._save()
            self.caps.pop(cur["id"], None)
            return cur["id"]

    def remove(self, iid):
        with self.lock:
            self.data["indexers"] = [i for i in self.data["indexers"] if i["id"] != iid]
            self._save()

    def move(self, iid, step):
        with self.lock:
            lst = self.data["indexers"]
            k = next((n for n, i in enumerate(lst) if i["id"] == iid), None)
            if k is not None and 0 <= k + step < len(lst):
                lst[k], lst[k + step] = lst[k + step], lst[k]
                self._save()

    def _count(self, iid, field="usage"):
        day = time.strftime("%Y-%m-%d")
        with self.lock:
            u = self.data.setdefault(field, {}).setdefault(iid, {})
            for d in [d for d in u if d != day]:
                del u[d]
            u[day] = u.get(day, 0) + 1
            self._save()
            return u[day]

    def _set_error(self, iid, msg):
        with self.lock:
            for i in self.data["indexers"]:
                if i["id"] == iid and i.get("error") != msg:
                    i["error"] = msg
                    self._save()

    def request(self, ix, **params):
        """Eine Newznab-Abfrage (wird nur gezählt, nicht begrenzt). Gibt den XML-Wurzelknoten zurück."""
        self._count(ix["id"])
        url = f"{ix['url']}/api?" + urllib.parse.urlencode({**params, "apikey": ix["apikey"]})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25) as r:
                root = ET.fromstring(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code}") from None
        except ET.ParseError:
            raise RuntimeError("keine gültige Antwort") from None
        if root.tag == "error":
            raise RuntimeError(root.get("description") or f"Fehler {root.get('code')}")
        return root

    def for_link(self, link):
        """Zu welchem eingerichteten Indexer gehört ein NZB-Link? (gleiche Domain, z. B. api.x.org ↔ x.org)"""
        dom = lambda u: ".".join((urllib.parse.urlparse(u).hostname or "").split(".")[-2:])
        return next((i for i in self.active() if dom(link) == dom(i["url"])), None)

    def take_grab(self, link):
        """Download-Limit prüfen und mitzählen – vor dem Senden an SABnzbd."""
        ix = self.for_link(link)
        if not ix:
            raise ValueError("Link gehört zu keinem eingerichteten Indexer")
        day = time.strftime("%Y-%m-%d")
        used = self.data.setdefault("grabs", {}).get(ix["id"], {}).get(day, 0)
        if ix.get("limit") and used >= ix["limit"]:
            raise RuntimeError(f"{ix['name']}: Download-Limit für heute erreicht ({used}/{ix['limit']})")
        self._count(ix["id"], "grabs")

    def capabilities(self, ix):
        t, c = self.caps.get(ix["id"], (0, None))
        if c is None or time.time() - t > 86400:
            root = self.request(ix, t="caps")
            c = {}
            for kind, tag in (("tv", "tv-search"), ("movie", "movie-search")):
                el = root.find(f"searching/{tag}")
                c[kind] = (el.get("supportedParams") or "").split(",") if el is not None and el.get("available") == "yes" else []
            self.caps[ix["id"]] = (time.time(), c)
        return c

    def test(self, iid):
        ix = next((i for i in self.data["indexers"] if i["id"] == iid), None)
        if not ix:
            raise ValueError("Unbekannter Indexer")
        try:
            self.caps.pop(iid, None)
            c = self.capabilities(ix)
            self._set_error(iid, "")
            return {"ok": True, "message": f"Verbindung ok · Serien-Suche: {'ja' if c['tv'] else 'nein'} · Film-Suche: {'ja' if c['movie'] else 'nein'}"}
        except Exception as e:
            self._set_error(iid, str(e))
            return {"ok": False, "message": str(e)}

    @staticmethod
    def _items(root, ix):
        out = []
        for it in root.iter("item"):
            attrs = {a.get("name"): a.get("value") for a in it.iter(f"{NZ}attr")}
            enc = it.find("enclosure")
            link = (enc.get("url") if enc is not None else None) or it.findtext("link") or ""
            size = int(attrs.get("size") or (enc.get("length") if enc is not None else 0) or 0)
            title = (it.findtext("title") or "").strip()
            if not title or not link:
                continue
            pub = it.findtext("pubDate") or ""
            try:
                from email.utils import parsedate_to_datetime
                ts = parsedate_to_datetime(pub).timestamp()
            except (TypeError, ValueError):
                ts = 0
            out.append({"title": title, "link": link, "size": size, "date": ts, "grabs": int(attrs.get("grabs") or 0),
                        "lang": attrs.get("language") or "", "indexer": ix["name"], "indexer_id": ix["id"],
                        "guid": it.findtext("guid") or link})
        return out

    def _query_all(self, build):
        """build(ix, caps) -> Newznab-Parameter. Alle aktiven Indexer gleichzeitig fragen, Treffer zusammenführen."""
        ixs = self.active()
        if not ixs:
            raise RuntimeError("Noch kein Indexer eingerichtet")

        def one(ix):
            try:
                items = self._items(self.request(ix, **build(ix, self.capabilities(ix))), ix)
                self._set_error(ix["id"], "")
                return items, None
            except Exception as e:
                self._set_error(ix["id"], str(e))
                return [], f"{ix['name']}: {e}"

        with ThreadPoolExecutor(max_workers=min(6, len(ixs))) as ex:
            results = list(ex.map(one, ixs))
        seen, merged, errors = {}, [], [e for _, e in results if e]
        for items, _ in results:
            for it in items:
                key = (_norm(it["title"]), round(it["size"] / 2**20))
                if key in seen:
                    seen[key]["also"].append(it["indexer"])
                    continue
                it.update(parse_release(it["title"]), also=[])
                seen[key] = it
                merged.append(it)
        return merged, errors

    def search(self, kind, title, year=None, season=None, episode=None, ids=None):
        """Suche zu einem bestimmten Film / einer Serie (mit TMDB-Daten), bevorzugt über IDs."""
        ids = ids or {}

        def build(ix, allcaps):
            caps = allcaps.get(kind, [])
            p = {"extended": 1, "limit": 100, "cat": CAT_TV if kind == "tv" else CAT_MOVIE}
            if kind == "tv":
                p["t"] = "tvsearch" if caps else "search"
                idp = {"tvdbid": ids.get("tvdb"), "imdbid": (ids.get("imdb") or "").replace("tt", ""), "tmdbid": ids.get("tmdb")}
                use = {k: v for k, v in idp.items() if v and k in caps}
                if use:
                    p.update(dict([next(iter(use.items()))]))
                else:
                    p["q"] = title
                if season is not None and "season" in caps:
                    p["season"] = season
                    if episode is not None and "ep" in caps:
                        p["ep"] = episode
                elif season is not None:
                    p["q"] = f"{title} S{season:02d}" + (f"E{episode:02d}" if episode is not None else "")
            else:
                p["t"] = "movie" if caps else "search"
                if ids.get("imdb") and "imdbid" in caps:
                    p["imdbid"] = ids["imdb"].replace("tt", "")
                elif ids.get("tmdb") and "tmdbid" in caps:
                    p["tmdbid"] = ids["tmdb"]
                else:
                    p["q"] = f"{title} {year}" if year else title
            return p
        return self._query_all(build)

    def raw(self, q, kind="all", german=True):
        """Freie Suche ohne TMDB (oder neueste Releases, wenn q leer ist)."""
        q = (q or "").strip()
        if german and "german" not in q.lower():
            q = f"{q} german".strip()
        cat = {"movie": CAT_MOVIE, "tv": CAT_TV}.get(kind, f"{CAT_MOVIE},{CAT_TV}")
        return self._query_all(lambda ix, caps: {"t": "search", "q": q, "cat": cat, "extended": 1, "limit": 100})


# ---------------------------------------------------------------- TMDB (deutsch)

class Tmdb:
    def __init__(self, key, cache_dir):
        self.key = (key or "").strip()
        self.cache, self.lock = {}, threading.Lock()
        self.img_dir = Path(cache_dir)

    @property
    def ok(self):
        return bool(self.key)

    def get(self, path, ttl=3600, **params):
        if not self.key:
            raise RuntimeError("Noch kein TMDB-Schlüssel eingetragen")
        params = {"language": "de-DE", **params}
        headers = dict(UA, Accept="application/json")
        if self.key.startswith("eyJ"):      # „API-Lesezugriffstoken“ (v4) statt API-Schlüssel (v3)
            headers["Authorization"] = f"Bearer {self.key}"
        else:
            params["api_key"] = self.key
        url = f"https://api.themoviedb.org/3{path}?" + urllib.parse.urlencode(params)
        ck = path + "?" + urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items() if k != "api_key"))
        with self.lock:
            hit = self.cache.get(ck)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError("TMDB-Schlüssel ungültig" if e.code == 401 else f"TMDB: HTTP {e.code}") from None
        with self.lock:
            if len(self.cache) > 2000:
                self.cache.clear()
            self.cache[ck] = (time.time(), data)
        return data

    def image(self, p, w):
        """TMDB-Bild über bob ausliefern (zwischengespeichert) – das Dashboard lädt nichts von fremden Seiten."""
        if not re.fullmatch(r"/[A-Za-z0-9_-]+\.(jpg|png)", p or "") or w not in ("w92", "w185", "w342", "w500", "w780", "w1280"):
            raise ValueError("Ungültiges Bild")
        f = self.img_dir / f"{w}{p.replace('/', '_')}"
        if not f.exists():
            self.img_dir.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(urllib.request.Request(f"https://image.tmdb.org/t/p/{w}{p}", headers=UA), timeout=20) as r:
                tmp = f.with_suffix(".part")
                tmp.write_bytes(r.read())
                os.replace(tmp, f)
        return f


def _card(x, kind=None):
    kind = kind or x.get("media_type")
    if kind not in ("tv", "movie"):
        return None
    date = x.get("first_air_date") if kind == "tv" else x.get("release_date")
    return {"id": x["id"], "kind": kind, "title": x.get("name") or x.get("title") or "?",
            "original": x.get("original_name") or x.get("original_title") or "", "year": (date or "")[:4],
            "poster": x.get("poster_path"), "backdrop": x.get("backdrop_path"), "rating": round(x.get("vote_average") or 0, 1),
            "overview": x.get("overview") or ""}


# ---------------------------------------------------------------- Zusammenspiel

class Media:
    def __init__(self, cfg, data_dir, dl, jf_get):
        self.ix = Indexers(Path(data_dir) / "indexers.json")
        self.tmdb = Tmdb(cfg.get("TMDB_API_KEY", ""), Path.home() / ".cache/nodemaster-admin/tmdb")
        self.dl, self.jf_get = dl, jf_get
        self.german_only = cfg.get("MEDIA_GERMAN_ONLY", "1") == "1"
        self._lib = (0, {}, {})
        self._lib_lock = threading.Lock()

    def status(self):
        return {"tmdb": self.tmdb.ok, "indexers": self.ix.public(), "german_only": self.german_only}

    # -- Bibliothek (Jellyfin): was ist schon da, in welcher Qualität
    def library(self):
        """Jellyfin-Bestand: Filme (TMDB-ID → beste Auflösung) und Serien (TMDB-ID → Jellyfin-IDs), 10 Min. gemerkt.
        Zusätzlich nach Namen (+Jahr), damit auch freie Releases ohne TMDB-Zuordnung erkannt werden."""
        if time.time() - self._lib[0] <= 600:
            return self._lib[1], self._lib[2]
        # Nur EIN Abruf gleichzeitig (die Startseite lädt 27 Reihen parallel) – die anderen warten und nehmen das Ergebnis.
        # Schlägt er fehl (Jellyfin ausgelastet), bleibt der letzte Stand; neuer Versuch frühestens in 1 Minute.
        with self._lib_lock:
            if time.time() - self._lib[0] <= 600:
                return self._lib[1], self._lib[2]
            movies, series, by_name, sr_name, sr_year = {}, {}, {}, {}, {}
            try:
                # CollapseBoxSetItems=false: sonst ersetzt Jellyfin alle Filme einer Sammlung durch die Sammlung selbst –
                # dann fehlten ~1350 Filme („Kung Fu Panda 4“ usw. als „nicht vorhanden“, 2026-10-23)
                user = "&CollapseBoxSetItems=false"
                for x in self.jf_get("/Items?Recursive=true&IncludeItemTypes=Movie&Fields=ProviderIds,Width,Height,OriginalTitle"
                                     "&EnableImages=false&EnableUserData=false" + user)["Items"]:
                    if x.get("Type") != "Movie":
                        continue        # Jellyfin liefert hier auch Sammlungen („… Filmreihe“, BoxSet) mit
                    res = res_from_width(x.get("Width"))
                    tm = (x.get("ProviderIds") or {}).get("Tmdb")
                    if tm:
                        old = movies.get(tm)
                        if not old or RES_PTS[res] > RES_PTS[old["res"]]:
                            movies[tm] = {"res": res, "jf": x["Id"]}
                    for n in {_norm(x.get("Name") or ""), _norm(x.get("OriginalTitle") or "")} - {""}:
                        k = (n, x.get("ProductionYear"))
                        if k not in by_name or RES_PTS[res] > RES_PTS[by_name[k]]:
                            by_name[k] = res
                for x in self.jf_get("/Items?Recursive=true&IncludeItemTypes=Series&Fields=ProviderIds,OriginalTitle"
                                     "&EnableImages=false&EnableUserData=false" + user)["Items"]:
                    tm = (x.get("ProviderIds") or {}).get("Tmdb")
                    if tm:
                        series.setdefault(tm, []).append(x["Id"])
                    for n in {_norm(re.sub(r"\s*\(\d{4}\)$", "", x.get("Name") or "")), _norm(x.get("OriginalTitle") or "")} - {""}:
                        sr_name.setdefault(n, []).append(x["Id"])
                        sr_year.setdefault(n, set()).add(x.get("ProductionYear"))
                self._lib_names = (by_name, sr_name)
                self._sr_year = sr_year
                self._lib = (time.time(), movies, series)
            except Exception as e:
                print("jellyfin-bibliothek:", e)
                if self._lib[1]:
                    self._lib = (time.time() - 540, self._lib[1], self._lib[2])
        return self._lib[1], self._lib[2]

    def have_episodes(self, tmdb_id=None, jf_ids=None):
        """(Staffel, Folge) -> Auflösung für alle Jellyfin-Serien mit dieser TMDB-ID (oder direkt Jellyfin-IDs)."""
        _, series = self.library()
        have = {}
        for sid in jf_ids if jf_ids is not None else series.get(str(tmdb_id), []):
            try:
                for e in self.jf_get(f"/Shows/{sid}/Episodes?Fields=Width,Height&EnableImages=false&EnableUserData=false")["Items"]:
                    if e.get("LocationType") == "Virtual" or e.get("ParentIndexNumber") is None:
                        continue
                    last = e.get("IndexNumberEnd") or e.get("IndexNumber")
                    for n in range(e.get("IndexNumber") or 0, (last or 0) + 1):
                        have[(e["ParentIndexNumber"], n)] = res_from_width(e.get("Width"))
            except Exception:
                pass
        return have

    def _mark(self, cards):
        """„Hast du schon“: zuerst über die TMDB-Nummer, sonst über Name (deutsch oder Original) + Jahr ±1 –
        für Titel, die in Jellyfin keine oder eine andere TMDB-Nummer haben."""
        movies, series = self.library()
        by_name, sr_name = getattr(self, "_lib_names", ({}, {}))
        sr_year = getattr(self, "_sr_year", {})
        for c in cards:
            names = {_norm(c["title"]), _norm(c.get("original") or "")} - {""}
            y = int(c["year"]) if (c.get("year") or "").isdigit() else None
            if c["kind"] == "movie":
                if str(c["id"]) in movies:
                    c["have"] = movies[str(c["id"])]["res"] or "ja"
                elif y:
                    hit = next((by_name[(n, yy)] for n in names for yy in (y, y - 1, y + 1) if (n, yy) in by_name), None)
                    if hit is not None:
                        c["have"] = hit or "ja"
            elif c["kind"] == "tv":
                if str(c["id"]) in series:
                    c["have"] = "ja"
                elif any(n in sr_name and (not y or any(yy and abs(yy - y) <= 1 for yy in sr_year.get(n, ()))) for n in names):
                    c["have"] = "ja"
        return cards

    # -- Entdecken / Suchen / Details
    # Reihen der Startseite: (Schlüssel, Titel, TMDB-Pfad, Art, Zusatz-Parameter)
    ROWS = [
        ("trend_tv", "Serien im Trend", "/trending/tv/week", "tv", {}),
        ("trend_movie", "Filme im Trend", "/trending/movie/week", "movie", {}),
        ("netflix", "Neu bei Netflix", "/discover/tv", "tv", {"with_watch_providers": 8, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("prime", "Neu bei Prime Video", "/discover/tv", "tv", {"with_watch_providers": 9, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("disney", "Neu bei Disney+", "/discover/tv", "tv", {"with_watch_providers": 337, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("netflix_m", "Filme bei Netflix", "/discover/movie", "movie", {"with_watch_providers": 8, "watch_region": "DE", "sort_by": "popularity.desc"}),
        ("hbo", "Neu bei HBO Max", "/discover/tv", "tv", {"with_watch_providers": 1899, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("hbo_net", "HBO-Serien", "/discover/tv", "tv", {"with_networks": 49, "sort_by": "popularity.desc"}),
        ("apple", "Neu bei Apple TV+", "/discover/tv", "tv", {"with_watch_providers": 350, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("paramount", "Neu bei Paramount+", "/discover/tv", "tv", {"with_watch_providers": 531, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("wow", "Neu bei WOW & Sky", "/discover/tv", "tv", {"with_watch_providers": "30|29", "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("rtl", "Neu bei RTL+", "/discover/tv", "tv", {"with_watch_providers": 2750, "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("joyn", "Neu bei Joyn", "/discover/tv", "tv", {"with_watch_providers": "304|421", "watch_region": "DE", "sort_by": "first_air_date.desc", "vote_count.gte": 20}),
        ("prime_m", "Filme bei Prime Video", "/discover/movie", "movie", {"with_watch_providers": 9, "watch_region": "DE", "sort_by": "popularity.desc"}),
        ("disney_m", "Filme bei Disney+", "/discover/movie", "movie", {"with_watch_providers": 337, "watch_region": "DE", "sort_by": "popularity.desc"}),
        ("hbo_m", "Filme bei HBO Max", "/discover/movie", "movie", {"with_watch_providers": 1899, "watch_region": "DE", "sort_by": "popularity.desc"}),
        ("apple_m", "Filme bei Apple TV+", "/discover/movie", "movie", {"with_watch_providers": 350, "watch_region": "DE", "sort_by": "popularity.desc"}),
        # Kino: deutsches Startdatum, aber nur Filme, die selbst neu sind – sonst kommen Wiederaufführungen (Rocky, Panem …)
        ("new_movie", "Neu im Kino", "/discover/movie", "movie", {"region": "DE", "with_release_type": "3|2", "sort_by": "popularity.desc",
                                                                   "release_date.gte": "heute-42", "release_date.lte": "heute",
                                                                   "primary_release_date.gte": "heute-365"}),
        ("upcoming", "Demnächst im Kino", "/discover/movie", "movie", {"region": "DE", "with_release_type": "3|2", "sort_by": "popularity.desc",
                                                                       "release_date.gte": "heute+1", "release_date.lte": "heute+90",
                                                                       "primary_release_date.gte": "heute-365"}),
        ("air_tv", "Laufen gerade", "/tv/on_the_air", "tv", {}),
        ("pop_tv", "Beliebte Serien", "/tv/popular", "tv", {}),
        ("pop_movie", "Beliebte Filme", "/movie/popular", "movie", {"region": "DE"}),
        ("top_tv", "Bestbewertete Serien", "/tv/top_rated", "tv", {}),
        ("top_movie", "Bestbewertete Filme", "/movie/top_rated", "movie", {}),
        ("g_action", "Action", "/discover/movie", "movie", {"with_genres": 28, "sort_by": "popularity.desc"}),
        ("g_comedy", "Komödien", "/discover/movie", "movie", {"with_genres": 35, "sort_by": "popularity.desc"}),
        ("g_crime_tv", "Krimi-Serien", "/discover/tv", "tv", {"with_genres": 80, "sort_by": "popularity.desc"}),
        ("g_thriller", "Thriller", "/discover/movie", "movie", {"with_genres": 53, "sort_by": "popularity.desc"}),
        ("g_horror", "Horror", "/discover/movie", "movie", {"with_genres": 27, "sort_by": "popularity.desc"}),
        ("g_scifi", "Science-Fiction", "/discover/movie", "movie", {"with_genres": 878, "sort_by": "popularity.desc"}),
        ("g_scifi_tv", "Sci-Fi & Fantasy-Serien", "/discover/tv", "tv", {"with_genres": 10765, "sort_by": "popularity.desc"}),
        ("g_anim", "Animation & Familie", "/discover/movie", "movie", {"with_genres": "16|10751", "sort_by": "popularity.desc"}),
        ("g_kids_tv", "Kinder-Serien", "/discover/tv", "tv", {"with_genres": "16|10762", "sort_by": "popularity.desc"}),
        ("g_doku", "Dokumentationen", "/discover/movie", "movie", {"with_genres": 99, "sort_by": "popularity.desc"}),
        ("g_doku_tv", "Doku-Serien", "/discover/tv", "tv", {"with_genres": 99, "sort_by": "popularity.desc"}),
        ("g_german", "Deutsche Filme", "/discover/movie", "movie", {"with_original_language": "de", "sort_by": "popularity.desc"}),
        ("g_german_tv", "Deutsche Serien", "/discover/tv", "tv", {"with_original_language": "de", "sort_by": "popularity.desc"}),
    ]

    def list(self, key, page=1):
        row = next((r for r in self.ROWS if r[0] == key), None)
        if not row:
            raise ValueError("Unbekannte Liste")
        _, title, path, kind, params = row
        def day(v):       # „heute“, „heute-42“, „heute+90“ → Datum
            m = re.fullmatch(r"heute([+-]\d+)?", str(v))
            return time.strftime("%Y-%m-%d", time.localtime(time.time() + int(m.group(1) or 0) * 86400)) if m else v
        params = {k: day(v) for k, v in params.items()}
        if path.startswith("/discover/") and not any(k.startswith("release_date") for k in params):
            # Streaming-Neuheiten: nur bis heute erschienen (keine Ankündigungen)
            params = {**params, ("first_air_date.lte" if kind == "tv" else "primary_release_date.lte"): time.strftime("%Y-%m-%d")}
        d = self.tmdb.get(path, page=max(1, min(int(page), 50)), **params)
        return {"key": key, "title": title, "page": d.get("page", 1), "pages": min(d.get("total_pages", 1), 50),
                "items": self._mark([c for c in (_card(x, kind) for x in d.get("results", [])) if c and c.get("poster")])}

    def discover(self):
        """Alle Reihen der Startseite gleichzeitig laden (TMDB merkt sie sich 1 Stunde)."""
        def one(r):
            try:
                return self.list(r[0])
            except RuntimeError:
                raise
            except Exception:
                return None
        with ThreadPoolExecutor(max_workers=8) as ex:
            rows = list(ex.map(one, self.ROWS))
        return [r for r in rows if r and r["items"]]

    def search(self, q):
        d = self.tmdb.get("/search/multi", ttl=600, query=q, include_adult="false")
        return self._mark([c for c in (_card(x) for x in d.get("results", [])) if c])

    def tv(self, tid):
        d = self.tmdb.get(f"/tv/{int(tid)}", append_to_response="external_ids")
        card = self._mark([_card(d, "tv")])[0]
        have = self.have_episodes(tid)
        seasons = []
        for s in d.get("seasons", []):
            n = s.get("season_number")
            if n is None:
                continue
            got = sum(1 for (sn, _) in have if sn == n)
            seasons.append({"number": n, "name": s.get("name") or f"Staffel {n}", "episodes": s.get("episode_count") or 0,
                            "have": got, "air": s.get("air_date") or "", "poster": s.get("poster_path")})
        seasons.sort(key=lambda s: (s["number"] == 0, s["number"]))
        return {**card, "genres": [g["name"] for g in d.get("genres", [])], "status": d.get("status"),
                "seasons": seasons, "networks": [n["name"] for n in d.get("networks", [])][:3],
                "next": (d.get("next_episode_to_air") or {}).get("air_date"),
                "ids": {"tvdb": (d.get("external_ids") or {}).get("tvdb_id"), "imdb": (d.get("external_ids") or {}).get("imdb_id")}}

    def german_episodes(self, tid, n):
        """Welche Folgen einer Staffel gibt es schon auf Deutsch? EINE Indexer-Abfrage je Staffel, 1 Stunde gemerkt.
        TMDB kennt nur die (meist US-)Erstausstrahlung – die deutsche Fassung kommt oft Monate später."""
        key = (str(tid), int(n))
        cache = self.__dict__.setdefault("_de_cache", {})
        hit = cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        r = self.releases("tv", tid, int(n))
        eps = set()
        for i in r["items"]:
            if i["pack"]:
                eps.add("pack")
            elif i["episode"] is not None:
                eps.add(i["episode"])
        res = sorted(eps, key=str)
        cache[key] = (time.time(), res)
        return res

    def pending_episodes(self, tid, n, names):
        """Folgen dieser Staffel, die gerade in SABnzbd laden („queue“) oder fertig aufs Einsortieren warten („done“).
        Serie erkannt über den Namen (deutsch/original) oder – über Jellyfin – dieselbe Serie unter anderem Namen."""
        try:
            st = self.dl.sab_status()
        except Exception:
            return {}
        _, series = self.library()
        _, sr_name = getattr(self, "_lib_names", ({}, {}))
        mine = set(series.get(str(tid), []))
        names = {_norm(x) for x in names if x}
        res = {}
        for kind, rows in (("queue", st.get("queue", [])), ("done", [h for h in st.get("history", []) if h.get("status") == "Completed"])):
            for row in rows:
                nm = row.get("name") or ""
                o = parse_release(nm)
                if o["season"] != int(n) or (o["episode"] is None and not o["pack"]):
                    continue
                rn = _norm(rel_name(nm)[0])
                if rn in names or (mine and mine & set(sr_name.get(rn) or [])):
                    for e in ([o["episode"]] if o["episode"] is not None else ["pack"]):
                        res.setdefault(e, kind)
        return res

    def season(self, tid, n, de=True):
        d = self.tmdb.get(f"/tv/{int(tid)}/season/{int(n)}")
        have = self.have_episodes(tid)
        today = time.strftime("%Y-%m-%d")
        missing = any(e.get("air_date") and e["air_date"] <= today and not have.get((int(n), e["episode_number"]))
                      for e in d.get("episodes", []))
        german = None
        if de and missing and self.ix.active():
            try:
                german = self.german_episodes(tid, n)
            except Exception:
                german = None       # Indexer gerade nicht erreichbar → einfach „fehlt“ anzeigen
        info = self.tv(tid) if de else {}
        pending = self.pending_episodes(tid, n, [info.get("title"), info.get("original")]) if de else {}
        return {"number": int(n), "name": d.get("name"), "german": german, "pending": {str(k): v for k, v in pending.items()}, "episodes": [{
            "number": e["episode_number"], "title": e.get("name") or f"Folge {e['episode_number']}", "air": e.get("air_date") or "",
            "aired": bool(e.get("air_date")) and e["air_date"] <= today, "have": have.get((int(n), e["episode_number"])),
            "overview": e.get("overview") or "", "still": e.get("still_path"),
        } for e in d.get("episodes", [])]}

    def movie(self, mid):
        d = self.tmdb.get(f"/movie/{int(mid)}")
        card = self._mark([_card(d, "movie")])[0]
        return {**card, "genres": [g["name"] for g in d.get("genres", [])], "runtime": d.get("runtime"),
                "ids": {"imdb": d.get("imdb_id"), "tmdb": str(d["id"])}}

    # -- Releases
    def releases(self, kind, tid, season=None, episode=None, all_langs=False):
        if kind == "tv":
            info = self.tv(tid)
            ids = {**info["ids"], "tmdb": str(tid)}
            items, errors = self.ix.search("tv", info["original"] or info["title"], season=season, episode=episode, ids=ids)
            have = self.have_episodes(tid)
            mine = have.get((season, episode)) if episode is not None else None
            # Nur passende Staffel/Folge (Staffel-Pakete zählen für jede Folge der Staffel)
            if season is not None:
                items = [i for i in items if i["season"] == season and (episode is None or i["episode"] == episode or i["pack"])]
        else:
            info = self.movie(tid)
            items, errors = self.ix.search("movie", info["original"] or info["title"], year=info["year"], ids=info["ids"])
            mine = info.get("have")
            # Titel muss zum Film passen (Indexer ohne ID-Suche liefern sonst Ähnliches)
            keys = {_norm(info["title"]), _norm(info["original"])} - {""}
            items = [i for i in items if any(k in _norm(i["title"]) for k in keys)] or items
        hidden = 0
        if self.german_only and not all_langs:
            keep = [i for i in items if (i["german"] or "german" in i["lang"].lower()) and not i["subbed"]]
            hidden, items = len(items) - len(keep), keep
        mine_pts = RES_PTS.get(mine or "", 0) if mine else 0
        for i in items:
            i["better"] = bool(mine) and RES_PTS[i["res"]] > mine_pts
        items.sort(key=pref_key)
        return {"items": items[:150], "errors": errors, "hidden": hidden, "have": mine}

    def raw(self, q, kind="all", all_langs=False):
        german = self.german_only and not all_langs
        items, errors = self.ix.raw(q, kind, german)
        hidden = 0
        if german:
            keep = [i for i in items if (i["german"] or "german" in i["lang"].lower()) and not i["subbed"]]
            hidden, items = len(items) - len(keep), keep
        items.sort(key=lambda i: -i["date"])
        return {"items": items[:200], "errors": errors, "hidden": hidden}

    def grab_missing(self, tid, n, quality="1080p"):
        """Alle fehlenden (schon ausgestrahlten) Folgen einer Staffel einzeln laden – wenn es kein Staffel-Paket gibt.
        Je Folge die beste deutsche Fassung im Qualitätswunsch; was du hast oder was schon lädt, wird übersprungen."""
        have = self.have_episodes(tid)
        eps = self.season(tid, n, de=False)["episodes"]
        missing = [e["number"] for e in eps if e["aired"] and not have.get((int(n), e["number"]))]
        if not missing:
            return {"grabbed": [], "skipped": [], "not_german": []}
        items = self.releases("tv", tid, int(n))["items"]
        grabbed, skipped, nde = [], [], []
        for e in missing:
            rel = pick([i for i in items if i["episode"] == e and not i["pack"]], quality if quality in QUALITY else "1080p")
            if not rel:
                nde.append(e)
                continue
            try:
                self.grab(rel["link"], rel["title"])
                grabbed.append({"episode": e, "title": rel["title"], "res": rel["res"], "size": rel["size"]})
            except DupError as x:
                skipped.append({"episode": e, "why": str(x)})
            except Exception as x:
                skipped.append({"episode": e, "why": str(x)})
        return {"grabbed": grabbed, "skipped": skipped, "not_german": nde}

    def check_dup(self, title):
        """Hast du das schon (Jellyfin) oder lädt es gerade / wurde es gerade geladen (SABnzbd)? None = frei."""
        r = parse_release(title)
        name, year = rel_name(title)
        self.library()
        by_name, sr_name = getattr(self, "_lib_names", ({}, {}))
        have = None
        if r["episode"] is not None:
            ids = sr_name.get(_norm(name)) or sr_name.get(_norm(re.sub(r"\s+(19|20)\d{2}$", "", name)))
            if ids:
                h = self.have_episodes(jf_ids=ids)
                if (r["season"], r["episode"]) in h:
                    have = h[(r["season"], r["episode"])] or "ja"
        elif not r["pack"]:
            for y in ([year, year - 1, year + 1] if year else [None]):
                if (_norm(name), y) in by_name:
                    have = by_name[(_norm(name), y)] or "ja"
                    break
            if have is None and not year:
                have = next((v for (n, _), v in by_name.items() if n == _norm(name)), None)
        if have:
            return {"have": have, "better": RES_PTS.get(r["res"], 0) > RES_PTS.get(have, 0),
                    "message": f"Hast du schon{f' in {have}' if have != 'ja' else ''} (laut Jellyfin)."}
        # Läuft schon / gerade fertig geladen? Bei Folgen zählt Serie + SxxEyy (ein anderes Release derselben Folge ist auch doppelt)
        try:
            st = self.dl.sab_status()
            nt = _norm(title)

            def same(name):
                if _norm(name) == nt:
                    return True
                if r["episode"] is None:
                    return False
                o = parse_release(name)
                if o["season"] != r["season"] or o["episode"] != r["episode"]:
                    return False
                other = rel_name(name)[0]
                # gleicher Name – oder in Jellyfin dieselbe Serie (deutscher und Originaltitel, z. B. „Navy CIS“ = „NCIS“)
                return _norm(other) == _norm(name_) or bool(series_ids(other) & series_ids(name_))
            name_ = name

            def series_ids(n):
                return set(sr_name.get(_norm(n)) or sr_name.get(_norm(re.sub(r"\s+(19|20)\d{2}$", "", n))) or [])
            if any(same(q.get("name") or "") for q in st.get("queue", [])):
                return {"pending": True, "message": "Diese Folge lädt gerade schon in SABnzbd."}
            if any(same(h.get("name") or "") and h.get("status") == "Completed" for h in st.get("history", [])):
                return {"pending": True, "message": "Diese Folge wurde gerade erst geladen (wartet aufs Einsortieren)."}
        except Exception:
            pass
        return None

    def grab(self, link, title, force=False):
        if not force:
            dup = self.check_dup(title or "")
            if dup:
                raise DupError(dup)
        self._grab(link, title)

    def _grab(self, link, title):
        if not re.match(r"^https?://", link or ""):
            raise ValueError("Ungültiger Link")
        # nur Links zu eingerichteten Indexern (bob ist kein offener Download-Dienst); zählt fürs Download-Limit
        self.ix.take_grab(link)
        return self.dl.sab("addurl", name=link, nzbname=re.sub(r"[^\w .()\[\]-]", "", title or "")[:200])


# ---------------------------------------------------------------- Abos: neue Folgen / bessere Filmfassung

class Subs:
    """Abonnierte Serien und Filme (subs.json). Prüft regelmäßig, ob es etwas Neues AUF DEUTSCH gibt, das in Jellyfin
    noch fehlt, und gibt Bescheid (Push) oder lädt automatisch. Nie doppelt: Jellyfin-Bestand + bereits geschickte
    Downloads (3 Tage gemerkt) + SABnzbd-Warteschlange werden geprüft."""

    PENDING = 3 * 86400

    def __init__(self, media, path, notify, hours=1):
        self.m, self.path, self.notify, self.hours = media, path, notify, max(1.0, float(hours))
        self.lock = threading.Lock()
        self.running = False
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {"subs": []}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False))
        os.replace(tmp, self.path)

    def list(self):
        with self.lock:
            return [{k: v for k, v in x.items() if k not in ("grabbed", "notified")} for x in self.data["subs"]]

    def get(self, kind, tmdb):
        with self.lock:
            x = next((x for x in self.data["subs"] if x["kind"] == kind and str(x["tmdb"]) == str(tmdb)), None)
            return {k: v for k, v in x.items() if k not in ("grabbed", "notified")} if x else None

    def save(self, d):
        kind, tmdb = d.get("kind"), str(int(d.get("tmdb")))
        if kind not in ("tv", "movie"):
            raise ValueError("Unbekannte Art")
        info = self.m.tv(tmdb) if kind == "tv" else self.m.movie(tmdb)
        with self.lock:
            cur = next((x for x in self.data["subs"] if x["kind"] == kind and str(x["tmdb"]) == tmdb), None)
            if cur is None:
                cur = {"id": uuid.uuid4().hex[:8], "kind": kind, "tmdb": tmdb, "created": time.time(), "grabbed": {}, "notified": {},
                       "last_check": 0, "status": "noch nicht geprüft"}
                self.data["subs"].append(cur)
            cur.update(title=info["title"], year=info["year"], poster=info["poster"],
                       mode="auto" if d.get("mode") == "auto" else "notify",
                       quality=d.get("quality") if d.get("quality") in QUALITY else "1080p",
                       upgrade=bool(d.get("upgrade", True)))
            self._save()
            sid = cur["id"]
        threading.Thread(target=self.check_one, args=(sid,), daemon=True).start()     # gleich einmal prüfen
        return sid

    def remove(self, sid):
        with self.lock:
            self.data["subs"] = [x for x in self.data["subs"] if x["id"] != sid]
            self._save()

    # -- Prüfen
    def loop(self):
        time.sleep(120)
        while True:
            try:
                if areas.on("find"):
                    self.check_all()
            except Exception as e:
                print("abos:", e)
            time.sleep(self.hours * 3600)

    DIGEST_HOUR = 18          # Sammelnachricht einmal am Tag (nicht jede Folge einzeln)

    def _collect(self, what, sub, label, nice):
        with self.lock:
            self.data.setdefault("digest", []).append({"ts": time.time(), "what": what, "kind": sub.get("kind"),
                                                       "title": sub.get("title", ""), "label": label, "nice": nice})
            self._save()

    def digest_loop(self):
        while True:
            now = time.localtime()
            due = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, self.DIGEST_HOUR, 0, 0, 0, 0, -1))
            if due <= time.time():
                due += 86400
            time.sleep(max(30, due - time.time()))
            try:
                if areas.on("find"):
                    self.send_digest()
            except Exception as e:
                print("abo-sammelnachricht:", e)

    def send_digest(self):
        with self.lock:
            items = self.data.get("digest") or []
            self.data["digest"] = []
            self._save()
        if not items:
            return
        neu = [i for i in items if i["what"] == "neu"]
        lad = [i for i in items if i["what"] == "geladen"]

        def lines(lst):
            by = {}
            for i in lst:
                by.setdefault(i["title"], []).append(i)
            out = []
            for t, xs in by.items():
                labels = ", ".join(x["label"] for x in xs if x["label"])
                out.append(f"• {t}{' ' + labels if labels else ''} ({xs[-1]['nice']})" if len(xs) == 1 else f"• {t}: {labels}")
            return out
        body = []
        if neu:
            body += [f"Neu auf Deutsch ({len(neu)}):"] + lines(neu)
        if lad:
            body += ([""] if body else []) + [f"Automatisch geladen ({len(lad)}):"] + lines(lad)
        if neu:
            body += ["", "Laden: bob → Downloads → Entdecken"]
        parts = ([f"{len(neu)} neu"] if neu else []) + ([f"{len(lad)} geladen"] if lad else [])
        self.notify.send("subs", "Abos heute: " + " · ".join(parts), "\n".join(body)[:3500], tags="tv")

    def check_all(self):
        if self.running or not self.m.ix.active() or not self.m.tmdb.ok:
            return
        self.running = True
        try:
            for x in self.list():
                self.check_one(x["id"])
        finally:
            self.running = False

    def _set(self, sid, **kw):
        with self.lock:
            for x in self.data["subs"]:
                if x["id"] == sid:
                    x.update(kw)
            self._save()

    def _remember(self, sid, field, key, value):
        with self.lock:
            for x in self.data["subs"]:
                if x["id"] == sid:
                    x.setdefault(field, {})[key] = value
                    # Altes aufräumen (älter als 60 Tage)
                    for k in [k for k, v in x[field].items() if time.time() - (v.get("ts", 0) if isinstance(v, dict) else v) > 60 * 86400]:
                        del x[field][k]
            self._save()

    def _pending(self, sub, key):
        g = sub.get("grabbed", {}).get(key)
        return bool(g) and time.time() - g.get("ts", 0) < self.PENDING

    def _offer(self, sub, key, label, rel, extra=""):
        """Gefunden: automatisch laden oder Bescheid geben (je Fund nur einmal)."""
        nice = f"{rel['res'] or 'SD'} {rel['src']}".strip() + (" · DE+EN" if rel["dual"] else "") + f" · {rel['size'] / 2**30:.1f} GB"
        if sub["mode"] == "auto":
            try:
                self.m._grab(rel["link"], rel["title"])
                self._remember(sub["id"], "grabbed", key, {"ts": time.time(), "title": rel["title"]})
                self._collect("geladen", sub, label, nice)
                return "geladen"
            except Exception as e:
                self.notify.send("subs", f"Abo: {sub['title']} {label} – Laden fehlgeschlagen", str(e), priority=4, tags="warning")
                return "Fehler"
        if key not in sub.get("notified", {}):
            self._remember(sub["id"], "notified", key, time.time())
            self._collect("neu", sub, label, nice)
        return "gemeldet"

    def check_one(self, sid):
        sub = next((x for x in self.data["subs"] if x["id"] == sid), None)
        if not sub:
            return
        found = 0
        for attempt in (1, 2):
            try:
                msg = self._check_tv(sub) if sub["kind"] == "tv" else self._check_movie(sub)
                if isinstance(msg, tuple):
                    msg, found = msg
                break
            except urllib.error.HTTPError as e:
                msg = f"Fehler: {e}"
                break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                # kurzer Netz-Aussetzer (Indexer/TMDB legt auf) → einmal nachfassen, sonst verständlich melden
                if attempt == 1:
                    time.sleep(10)
                    continue
                msg = "Fehler: Server kurz nicht erreichbar – nächster Versuch bei der nächsten Prüfung"
            except Exception as e:
                msg = f"Fehler: {e}"
                break
        self._set(sid, last_check=time.time(), status=msg, found=found)

    def _check_tv(self, sub):
        tid = sub["tmdb"]
        info = self.m.tv(tid)
        have = self.m.have_episodes(tid)
        today = time.strftime("%Y-%m-%d")
        found, waiting, checked = [], 0, 0
        # nur Staffeln mit fehlenden, schon ausgestrahlten Folgen; höchstens 3 pro Durchlauf (Indexer-Limit schonen), neueste zuerst
        seasons = [s["number"] for s in info["seasons"] if s["number"] > 0][::-1]
        for n in seasons:
            if checked >= 3:
                break
            eps = self.m.season(tid, n, de=False)["episodes"]      # „auf Deutsch?“ ergibt sich gleich aus der Suche
            missing = [e["number"] for e in eps if e["aired"] and not have.get((n, e["number"]))
                       and not self._pending(sub, f"S{n}E{e['number']}")]
            if not missing:
                continue
            checked += 1
            r = self.m.releases("tv", tid, n)
            items = r["items"]
            # Fehlt (fast) die ganze Staffel und gibt es ein Paket → lieber das Paket als viele Einzelfolgen
            pack = pick([i for i in items if i["pack"]], sub["quality"])
            if pack and len(missing) >= 3 and len(missing) >= len([e for e in eps if e["aired"]]) - 1:
                if self._offer(sub, f"S{n}", f"Staffel {n} komplett", pack) == "geladen":
                    for e in missing:
                        self._remember(sub["id"], "grabbed", f"S{n}E{e}", {"ts": time.time(), "title": pack["title"]})
                found.append(f"S{n:02d}")
                continue
            for e in missing:
                rel = pick([i for i in items if i["episode"] == e], sub["quality"])
                if rel:
                    self._offer(sub, f"S{n}E{e}", f"S{n:02d}E{e:02d}", rel)
                    found.append(f"S{n:02d}E{e:02d}")
                else:
                    waiting += 1
        if found:
            return ("geladen: " if sub["mode"] == "auto" else "neu: ") + ", ".join(found[:6]) + (" …" if len(found) > 6 else ""), len(found)
        if waiting:
            return f"aktuell · {waiting} Folge{'n' if waiting > 1 else ''} noch nicht auf Deutsch"
        nxt = info.get("next")
        return "aktuell" + (f" · nächste Folge {nxt[8:10]}.{nxt[5:7]}." if nxt else "")

    def _check_movie(self, sub):
        tid = sub["tmdb"]
        movies, _ = self.m.library()
        mine = (movies.get(str(tid)) or {}).get("res")
        if mine and not sub.get("upgrade"):
            return f"hast du ({mine})"
        if self._pending(sub, "movie"):
            return "wird geladen"
        r = self.m.releases("movie", tid)
        rel = pick(r["items"], sub["quality"])
        if not rel:
            return f"hast du ({mine})" if mine else "noch keine deutsche Fassung"
        if mine:
            if RES_PTS[rel["res"]] <= RES_PTS.get(mine, 0):
                return f"hast du ({mine}) · nichts Besseres"
            key = f"movie:{rel['res']}"
            if key in sub.get("notified", {}) and sub["mode"] != "auto":
                return f"bessere Fassung gemeldet ({rel['res']})"
            self._offer(sub, "movie" if sub["mode"] == "auto" else key, f"in {rel['res']}", rel, extra=f"\nDu hast bisher {mine}.")
            return f"bessere Fassung: {rel['res']}"
        self._offer(sub, "movie", "", rel)
        return "auf Deutsch da: " + (rel["res"] or "SD")
