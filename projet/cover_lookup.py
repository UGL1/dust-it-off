"""Find the cover art of an audio file: embedded, or searched online.

The online search and the scoring come from the "Pochettes" apps (core.py of
_appli_pochettes): Apple Music (1400 px) then Deezer (1000 px), each candidate
scored 0..1 on title (version / mix included) and on having an artist in common.
"""

from __future__ import annotations

import difflib
import io
import json
import re
import struct
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import mutagen

_USER_AGENT = "stems-batch-app"


# --- Names ------------------------------------------------------------------------

def normalize(name: str) -> str:
    """Lower case, no accents, letters and digits only (any script)."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return "".join(c for c in s if c.isalnum())


def split_artist_title(name: str) -> tuple[str, str]:
    name = re.sub(r"^\d+\.\s*", "", name)  # "1. Artist - Title"
    if " - " in name:
        a, t = name.split(" - ", 1)
        return a.strip(), t.strip()
    return "", name.strip()


def artist_tokens(s: str) -> set[str]:
    parts = re.split(r",|&| feat\.? | ft\.? | x | and |/", s, flags=re.I)
    return {normalize(p) for p in parts if normalize(p)}


def ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _clean_title(t: str) -> str:
    """Remove generic versions (Original Mix, Extended Mix...) often missing from stores."""
    t = re.sub(r"\s*[\(\[](original mix|original|extended mix|extended|extended version|clean extended|clean)"
               r"[\)\]]", "", t, flags=re.I)
    return t.replace("_", "/")


def score(artist: str, title: str, c_artist: str, c_title: str) -> float:
    """0..1: title similarity (with version / mix), halved if no artist in common."""
    ta, tb = normalize(_clean_title(title)), normalize(_clean_title(c_title))
    # Title without any brackets: same track, but maybe another version
    base_a = normalize(re.sub(r"\(.*?\)|\[.*?\]", "", title))
    base_b = normalize(re.sub(r"\(.*?\)|\[.*?\]", "", c_title))
    t = max(ratio(ta, tb), 0.85 * ratio(base_a, base_b))
    aa, ab = artist_tokens(artist), artist_tokens(c_artist)
    a_ok = bool(aa & ab) or any(x in normalize(c_artist) for x in aa if len(x) > 3)
    return t if a_ok else t * 0.5


# --- Reading the file ---------------------------------------------------------------

def _riff_info(path: Path) -> tuple[str, str]:
    """Artist / title of the RIFF INFO tags (IART / INAM) of a wav file."""
    values = {}
    try:
        with open(path, "rb") as f:
            if f.read(12)[8:12] != b"WAVE":
                return "", ""
            while header := f.read(8):
                if len(header) < 8:
                    break
                cid, size = header[:4], struct.unpack("<I", header[4:])[0]
                if cid == b"LIST":
                    body = f.read(size)
                    if body[:4] == b"INFO":
                        pos = 4
                        while pos + 8 <= len(body):
                            sid, ssize = body[pos:pos + 4], struct.unpack("<I", body[pos + 4:pos + 8])[0]
                            values[sid] = body[pos + 8:pos + 8 + ssize].split(b"\0")[0].decode("utf-8", "replace").strip()
                            pos += 8 + ssize + (ssize & 1)
                    f.seek(size & 1, 1)
                else:
                    f.seek(size + (size & 1), 1)
    except OSError:
        pass
    return values.get(b"IART", ""), values.get(b"INAM", "")


def artist_title(path: Path) -> tuple[str, str]:
    """From the tags, else from a file name like "Artist - Title (Mix).ext"."""
    artist = title = ""
    try:
        f = mutagen.File(path, easy=True)
        if f is not None and f.tags:
            artist = (f.tags.get("artist") or [""])[0]
            title = (f.tags.get("title") or [""])[0]
    except Exception:
        pass
    if not (artist and title) and path.suffix.lower() == ".wav":
        a, t = _riff_info(path)
        artist, title = artist or a, title or t
    fa, ft = split_artist_title(path.stem)
    title = re.sub(r"\)\s*\d{2,3}(\.\d)?$", ")", title or ft)  # "(Extended Mix) 124": a BPM
    return artist or fa, title


def embedded_cover(path: Path) -> bytes | None:
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    pictures = getattr(f, "pictures", None)  # FLAC
    if pictures:
        front = [p for p in pictures if p.type == 3]
        return (front or pictures)[0].data
    tags = f.tags
    if tags is None:
        return None
    if hasattr(tags, "getall"):  # ID3 (mp3, wav, aiff)
        apic = tags.getall("APIC")
        if apic:
            front = [a for a in apic if a.type == 3]
            return (front or apic)[0].data
    covr = tags.get("covr") if hasattr(tags, "get") else None
    return bytes(covr[0]) if covr else None


# --- Online search --------------------------------------------------------------------

def http_get(url: str, timeout: int = 20) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def search_online(artist: str, title: str) -> list[dict]:
    """Candidates sorted best first: {source, artist, title, album, url, score}."""
    first = re.split(r",|&| feat", artist)[0].strip()
    full = re.sub(r"[()\[\]_]", " ", _clean_title(title).replace("/", " "))
    short = re.sub(r"\(.*?\)|\[.*?\]", "", title)
    queries = [" ".join(f"{artist} {full}".split()), " ".join(f"{first} {short}".split())]
    found = []
    for query in dict.fromkeys(queries):
        try:
            d = json.loads(http_get("https://itunes.apple.com/search?entity=song&limit=10&term="
                                    + urllib.parse.quote(query)))
            for x in d.get("results", []):
                url = re.sub(r"/\d+x\d+bb\.(jpg|png)$", "/1400x1400bb.jpg", x.get("artworkUrl100", ""))
                found.append(dict(source="Apple Music", artist=x.get("artistName", ""),
                                  title=x.get("trackName", ""), album=x.get("collectionName", ""), url=url))
        except Exception:
            pass
        try:
            d = json.loads(http_get("https://api.deezer.com/search?q=" + urllib.parse.quote(query)))
            for x in d.get("data", [])[:10]:
                found.append(dict(source="Deezer", artist=x["artist"]["name"], title=x["title"],
                                  album=x["album"]["title"], url=x["album"].get("cover_xl", "")))
        except Exception:
            pass
        if found:
            break
    seen, results = set(), []
    for c in found:
        if not c["url"] or c["url"] in seen:
            continue
        seen.add(c["url"])
        c["score"] = score(artist, title, c["artist"], c["title"])
        results.append(c)
    # Same score: Apple Music (1400 px) before Deezer (1000 px)
    results.sort(key=lambda c: (round(c["score"], 2), c["source"] == "Apple Music"), reverse=True)
    return results


@dataclass
class CoverResult:
    data: bytes | None   # image bytes (embedded or found online)
    embedded: bool       # True if the file already has it
    score: float = 0.0   # 0..1, online results only
    match: str = ""      # "Artist – Title (source)" of the online result
    query: str = ""      # "Artist – Title" searched for


def find_cover(path: Path, search: bool) -> CoverResult:
    """Embedded cover if any, else (if search) the best online candidate."""
    if data := embedded_cover(path):
        return CoverResult(data, True)
    if not search:
        return CoverResult(None, False)
    artist, title = artist_title(path)
    query = f"{artist} – {title}" if artist else title
    if not title:
        return CoverResult(None, False, query=query)
    candidates = search_online(artist, title)
    if not candidates:
        return CoverResult(None, False, query=query)
    best = candidates[0]
    return CoverResult(http_get(best["url"]), False, best["score"],
                       f"{best['artist']} – {best['title']} ({best['source']})", query)


def thumbnail(data: bytes, path: Path, side: int = 128) -> bool:
    """Write a PNG of the image, at most side x side; False if it can't be read."""
    try:
        from PIL import Image
        image = Image.open(io.BytesIO(data)).convert("RGB")
        image.thumbnail((side, side))
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path, "PNG")
        return True
    except Exception:
        return False


def image_mime(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return None
