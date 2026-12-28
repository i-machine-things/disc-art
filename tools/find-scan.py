#!/usr/bin/env python3
"""Find a disc scan on the Internet Archive, and for music also in the Cover Art Archive.

    tools/find-scan.py "my game"                   list disc images, Dreamcast ones first
    tools/find-scan.py "my game" --system "PlayStation"      the same for another system
    tools/find-scan.py "artist album" --system "Music CD"    music
    tools/find-scan.py "my film" --system DVD
    tools/find-scan.py "my game" --get 2 my-game   save number 2 of the last list as work/my-game/scan.*

For pictures elsewhere on the web:

    tools/find-scan.py --url ADDRESS my-game       a picture: save it as work/my-game/scan.*
                                                   a web page: list the pictures on it
    tools/find-scan.py --url ADDRESS my-game --as emblem
                                                   save it as work/my-game/emblem.* instead, to use
                                                   as a logo or picture in the recipe. SVG works too.

Only images are listed or downloaded, never games.
"""
import argparse
import fcntl
import html
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

WORK = Path(__file__).resolve().parent.parent / "work"
API = "https://archive.org"
IMAGE = re.compile(r"\.(png|jpe?g|tiff?|webp)$", re.I)
DISC = re.compile(r"dis[ck]|label|gd-?rom|(?<![a-z])cd(?![a-z])", re.I)
SKIP = re.compile(r"_thumb|__ia|spine|matrix|data.?side|dis[ck][ _-]*back", re.I)
BACK = re.compile(r"\bback\b|matrix|identifier|data.?side", re.I)     # comments on pictures of the other side
NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
TAKEN = {"scan", "straight", "grid", "compare", "zoom", "disc", "photo", "recipe", "square"}     # files of make-disc.py
MUSIC = re.compile(r"music|audio|album|soundtrack|^cd$", re.I)
SYSTEMS = {k: re.compile(v, re.I) for k, v in {     # how each one is written in titles and file names
    "dreamcast": r"dreamcast", "playstation": r"playstation(?! ?([2-5]|portable))|\bps[1x]\b|\bpsx",
    "playstation 2": r"playstation ?2|\bps2", "playstation 3": r"playstation ?3|\bps3", "psp": r"\bpsp\b",
    "xbox": r"xbox", "gamecube": r"game ?cube|\bgcn?\b", "wii": r"\bwii\b", "saturn": r"saturn",
    "sega cd": r"(sega|mega)[ -]?cd", "pc": r"\bpc\b|windows|ms-?dos"}.items()}


def fetch(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": "disc-art"})
    return urllib.request.urlopen(req, timeout=timeout)


def pattern(system):
    """What to look for in names to recognise a system. The longest name wins: PlayStation 2, not PlayStation."""
    known = [k for k in SYSTEMS if re.search(rf"\b{k}\b", system.lower())]
    return SYSTEMS[max(known, key=len)] if known else re.compile(re.escape(system), re.I)


def images(item):
    """Disc images in one archive item."""
    ident, title = item
    try:
        files = json.load(fetch(f"{API}/metadata/{ident}")).get("files", [])
    except Exception:
        return []
    out = {}
    for f in files:
        name, size = f["name"], int(f.get("size") or 0)
        if not IMAGE.search(name) or not DISC.search(name) or SKIP.search(name) or size < 100_000:
            continue
        # A huge TIFF usually has a full-size JPEG next to it. Keep the smaller one.
        stem = IMAGE.sub("", name)
        if size < 60e6 and (stem not in out or f.get("source") == "original"):
            out[stem] = (name, size)
    return [{"id": ident, "title": title, "name": n, "size": s} for n, s in out.values()]


def covers(release):
    """Pictures of the disc itself in the Cover Art Archive, for one MusicBrainz release."""
    try:
        found = json.load(fetch(f"https://coverartarchive.org/release/{release['id']}", 20)).get("images", [])
    except Exception:     # most often: no pictures of this one
        return []
    artist = "".join(a.get("name", "") + a.get("joinphrase", "") for a in release.get("artist-credit", []))
    about = " ".join(str(v) for v in (release.get("date"), release.get("country"), release.get("disambiguation")) if v)
    return [{"id": release["id"], "title": f"{artist} - {release['title']} ({about})", "size": 0,
             "name": " ".join(filter(None, ("Disc", i.get("comment")))),
             "url": i["image"].replace("http://", "https://", 1),
             "page": f"https://musicbrainz.org/release/{release['id']}"} for i in found
            if "Medium" in i.get("types", []) and not BACK.search(i.get("comment") or "")]


def search_music(title):
    """Album discs. MusicBrainz knows the releases, the Cover Art Archive has their pictures."""
    url = "https://musicbrainz.org/ws/2/release/?" + urllib.parse.urlencode(
        {"query": title, "dismax": "true", "fmt": "json", "limit": 20})
    for wait in (2, 4, 6, 8, None):
        try:
            releases = json.load(fetch(url, 12))["releases"]
            break
        except Exception as e:     # it's often too busy for a moment
            if wait is None:
                print(f"MusicBrainz isn't answering ({e}), so this list may miss albums. Try again later.")
                return []
            time.sleep(wait)
    with ThreadPoolExecutor(10) as pool:
        return [f for group in pool.map(covers, releases) for f in group]


def search(title, system):
    if MUSIC.search(system):
        with ThreadPoolExecutor(1) as pool:     # both at once
            albums = pool.submit(search_music, title)
            rest = search_archive(title, None)
            return (albums.result() + rest)[:30]
    return search_archive(title, system)


def search_archive(title, system):
    words = " AND ".join(re.findall(r"\w+", title.lower()))
    scans = "(scan OR scans OR disc)"
    if system:
        on = "(" + " AND ".join(re.findall(r"\w+", system.lower())) + ")"
        queries = [f"title:({words}) AND {on} AND {scans}", f"title:({words}) AND {on}"]
    else:
        queries = [f"title:({words}) AND {scans}"]
    items = {}
    for q in (*queries, f"title:({words}) AND mediatype:(image OR texts)"):
        url = f"{API}/advancedsearch.php?" + urllib.parse.urlencode(
            {"q": q, "fl[]": ["identifier", "title"], "rows": 50, "output": "json"}, doseq=True)
        for d in json.load(fetch(url))["response"]["docs"]:
            items.setdefault(d["identifier"], str(d.get("title", "")))
    with ThreadPoolExecutor(8) as pool:
        found = [f for group in pool.map(images, items.items()) for f in group]

    mine = pattern(system) if system else None

    def rank(f):
        text = f"{f['title']} {f['name']} {f['id']}"
        own = bool(mine and mine.search(text))
        return own or not any(p.search(text) for p in SYSTEMS.values() if p is not mine), own, f["size"]
    return sorted(found, key=rank, reverse=True)[:30]


def save(data, game, name="scan"):
    """Check that it really is a picture, then save it in the disc's work folder."""
    if not NAME.fullmatch(game) or not NAME.fullmatch(name):
        sys.exit("Names should look like my-game: lower case letters, numbers and dashes.")
    if name in TAKEN - {"scan"}:
        sys.exit(f"{name} is already used for something else. Pick another name.")
    if name != "scan" and b"<svg" in data[:5000]:
        try:
            if not ET.fromstring(data).tag.endswith("svg"):
                raise ValueError
        except (ET.ParseError, ValueError):
            sys.exit("That SVG is broken. Look for another one, or a PNG.")
        ext, size = ".svg", "a drawing that stays sharp at any size"
    else:
        try:
            im = Image.open(io.BytesIO(data))
            im.verify()
        except Exception:
            sys.exit("That isn't a picture." if b"<svg" not in data[:5000] else "A scan can't be an SVG. Add --as.")
        ext = {"JPEG": ".jpg", "PNG": ".png", "TIFF": ".tif", "WEBP": ".webp"}.get(im.format)
        if not ext:
            sys.exit(f"Can't use {im.format} pictures. Find a JPEG or PNG.")
        size = f"{im.width} x {im.height} pixels"
    folder = WORK / game
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{name}{ext}"
    # Two saves of the same name, say a JPEG and a PNG, take turns, or each could delete the other's
    # file. The old scan stays until the new one is safely written.
    with open(folder / f".{name}.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with tempfile.NamedTemporaryFile(dir=folder, prefix=f".{name}-", suffix=f"{ext}.new", delete=False) as f:
            temp = Path(f.name)
        try:
            temp.write_bytes(data)
            temp.chmod(0o644)     # NamedTemporaryFile makes it private
            os.replace(temp, out)
        finally:
            temp.unlink(missing_ok=True)
        for old in folder.glob(f"{name}.*"):
            if old != out:
                old.unlink(missing_ok=True)
    print(f"Saved {out.relative_to(WORK.parent)}, {size}")


def from_web(url, game, name):
    if not url.startswith(("http://", "https://")):
        sys.exit("The address should start with http:// or https://")
    try:
        with fetch(url) as r:
            kind, url, data = r.headers.get_content_type(), r.url, r.read(80_000_000)
    except Exception as e:
        sys.exit(f"Couldn't open it: {e}")
    if kind != "text/html":
        save(data, game, name)
        return
    text = html.unescape(data.decode("utf-8", "replace"))
    found = re.findall(r"""["'(\s,]([^"'()\s,<>]+\.(?:jpe?g|png|webp|tiff?|svg)(?:\?[^"'()\s,<>]*)?)""", text, re.I)
    if name == "scan":
        found = [f for f in found if not re.search(r"\.svg(\?|$)", f, re.I)]
    links = list(dict.fromkeys(urllib.parse.urljoin(url, f.replace("\\/", "/")) for f in found))
    links.sort(key=lambda u: not DISC.search(u.rsplit("/", 1)[-1]))
    print("\n".join(["That's a web page. Pictures on it:"] + links[:40]) if links else "No pictures on that page.")


def page(f):
    """The web page a picture comes from."""
    return f.get("page") or f"{API}/details/{f['id']}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("title", nargs="?")
    ap.add_argument("--system", default="Dreamcast", help="the system or type of disc, like PlayStation, DVD or Music CD")
    ap.add_argument("--get", nargs=2, metavar=("NUMBER", "GAME"))
    ap.add_argument("--url", nargs=2, metavar=("ADDRESS", "GAME"))
    ap.add_argument("--as", metavar="NAME", dest="name", default="scan")
    a = ap.parse_args()
    if a.url:
        from_web(*a.url, a.name)
        return
    if not a.title:
        ap.error("give the name of the disc")
    cache = WORK / ".scans" / (re.sub(r"\W+", "-", a.title.lower()) + ".json")
    if a.get and cache.exists():
        found = json.loads(cache.read_text())
    else:
        found = search(a.title, a.system)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(found))
    if not found:
        sys.exit("No disc images found here. Search the web for a scan or a straight-on photo of the disc.")
    if not a.get:
        for i, f in enumerate(found, 1):
            size = f"  ({f['size'] / 1e6:.1f} MB)" if f["size"] else ""
            print(f"{i:2}. {f['name']}{size}\n      {f['title'][:90]}\n      {page(f)}")
        return
    n = int(a.get[0])
    if not 1 <= n <= len(found):
        sys.exit(f"Pick a number from 1 to {len(found)}")
    f = found[n - 1]
    with fetch(f.get("url") or f"{API}/download/{f['id']}/{urllib.parse.quote(f['name'])}") as r:
        save(r.read(), a.get[1])
    print(f"Source: {page(f)}")


if __name__ == "__main__":
    main()
