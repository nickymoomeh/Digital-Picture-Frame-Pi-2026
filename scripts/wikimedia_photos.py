#!/usr/bin/env python3
"""Maintain a small, attributed Wikimedia Commons photo collection for picframe3.

Run as the frame user, not root. Requires Pillow (python3-pil) and Internet access.
All managed images live in a dedicated subfolder. Only files listed in our
own manifest can be removed; the existing photo library is never modified.
"""
import argparse
import collections
import fcntl
import hashlib
import io
import json
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps

API = "https://commons.wikimedia.org/w/api.php"
UA = "Picframe3-Wikimedia-Photos/1.0 (https://github.com/nickymoomeh/Digital-Picture-Frame-Pi-2026)"
BASE = "Commons:Featured pictures/"
GROUPS = {
    "landscapes": (100, BASE + "Places/Natural", None),
    "auroras": (30, BASE + "Natural phenomena", "Aurora"),
    "astronomy": (30, BASE + "Astronomy", None),
    "weather": (20, BASE + "Natural phenomena/Weather", None),
    "ice": (20, BASE + "Natural phenomena", "Ice"),
}
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


class RetryLater(Exception):
    pass


def fetch(url, cap=24 * 1024 * 1024):
    for attempt in range(3):
        time.sleep(1)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=45) as reply:
                data = reply.read(cap + 1)
                if len(data) > cap:
                    raise ValueError("response too large")
                return data
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                raise
            try:
                delay = int(e.headers.get("Retry-After", "30"))
            except ValueError:
                delay = 30
            if attempt == 2 or delay > 120:
                raise RetryLater("Wikimedia is busy; retaining existing pictures") from e
            time.sleep(max(15, delay))
    raise RetryLater("Wikimedia temporarily unavailable")


def api(**params):
    params.update(format="json", formatversion=2, maxlag=5)
    data = json.loads(fetch(API + "?" + urllib.parse.urlencode(params)))
    if "error" in data:
        if data["error"].get("code") == "maxlag":
            raise RetryLater("Wikimedia database lag; try next scheduled run")
        raise ValueError(data["error"])
    return data


def candidates(page, section):
    params = {"action": "parse", "page": page, "prop": "images"}
    if section:
        sections = api(action="parse", page=page, prop="sections")["parse"]["sections"]
        match = next((x for x in sections if x["line"].strip().casefold() == section.casefold()), None)
        if match is None:
            raise ValueError("Missing gallery section: " + section)
        params["section"] = match["index"]
    items = api(**params)["parse"]["images"]
    names = {x.replace("_", " ") for x in items if re.search(r"\.(jpe?g|png)$", x, re.I)}
    return ["File:" + x.removeprefix("File:") for x in names]


def image_info(titles):
    result = api(action="query", titles="|".join(titles),
                 prop="imageinfo|categories", redirects=1,
                 clcategories="Category:Featured pictures on Wikimedia Commons",
                 iiprop="url|size|mime|extmetadata", iiurlwidth=1920,
                 iiextmetadatafilter="Artist|Attribution|Credit|LicenseShortName|LicenseUrl|UsageTerms|Restrictions|ObjectName|ImageDescription",
                 iiextmetadatalanguage="en")
    return result["query"]["pages"]


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def clean(value):
    parser = PlainText()
    parser.feed(str(value or ""))
    return " ".join(" ".join(parser.parts).split())


def metadata(page):
    if not page.get("categories") or not page.get("imageinfo"):
        return None
    info = page["imageinfo"][0]
    w, h = info.get("width", 0), info.get("height", 0)
    if w < 1600 or h < 800 or not 1.20 <= w / h <= 3.0:
        return None
    if info.get("mime") not in ("image/jpeg", "image/png"):
        return None
    url = info.get("thumburl")
    if not url or urllib.parse.urlparse(url).hostname != "upload.wikimedia.org":
        return None
    raw = info.get("extmetadata", {})
    def get(key):
        return clean(raw.get(key, {}).get("value", ""))
    licence = get("LicenseShortName")
    licence_url = get("LicenseUrl")
    artist = get("Attribution") or get("Artist")
    if not re.fullmatch(r"CC BY(?:-SA)? [0-9.]+|CC0(?: 1\.0)?|Public domain|PDM", licence, re.I):
        return None
    if get("Restrictions") or (licence.upper().startswith("CC BY") and (not artist or not licence_url)):
        return None
    if not artist:
        artist = "Public-domain source"
    title = get("ObjectName") or page["title"].removeprefix("File:").rsplit(".", 1)[0]
    return dict(file_title=page["title"], title=title, artist=artist,
                licence=licence, licence_url=licence_url,
                source=info.get("descriptionurl", ""), original=info.get("url", ""),
                credit=get("Credit"), description=get("ImageDescription"), thumb=url,
                raw_metadata=raw, changes="Display-size copy; attribution band added.")


def wrap(draw, line, font, max_width):
    lines, part = [], ""
    for word in line.split():
        trial = (part + " " + word).strip()
        if part and draw.textlength(trial, font=font) > max_width:
            lines.append(part)
            part = word
        else:
            part = trial
    if part:
        lines.append(part)
    return lines


def render(meta, destination):
    data = fetch(meta["thumb"])
    with Image.open(io.BytesIO(data)) as src:
        src.load()
        img = ImageOps.exif_transpose(src).convert("RGB")
        img.thumbnail((1920, 1440))
        w, h = img.size
        if w < 1200 or h < 600 or w / h < 1.2:
            raise ValueError("thumbnail too small or not landscape")
        font = ImageFont.truetype(FONT, max(15, round(w * 0.012)))
        tmp_draw = ImageDraw.Draw(img)
        title = meta["title"]
        credit = f'{meta["artist"]} · Wikimedia Commons · {meta["licence"]}'
        lines = wrap(tmp_draw, title, font, w - 36) + wrap(tmp_draw, credit, font, w - 36)
        if len(lines) > 8 or any(tmp_draw.textlength(x, font=font) > w - 36 for x in lines):
            raise ValueError("attribution too long for display")
        step = font.size + 5
        canvas = Image.new("RGB", (w, h + 16 + step * len(lines)), (19, 19, 19))
        canvas.paste(img, (0, 0))
        draw = ImageDraw.Draw(canvas)
        for i, line in enumerate(lines):
            draw.text((18, h + 8 + i * step), line, font=font, fill=(230, 230, 230))
        exif = Image.Exif()
        exif[270] = (title + " | " + credit).encode("ascii", "replace").decode("ascii")
        exif[315] = meta["artist"].encode("ascii", "replace").decode("ascii")
        exif[33432] = (meta["licence"] + " " + meta["licence_url"]).encode("ascii", "replace").decode("ascii")
        exif[37510] = b"UNICODE\x00" + json.dumps({k: meta[k] for k in ("title", "artist", "licence", "licence_url", "source", "changes")}, ensure_ascii=False).encode("utf-16-be")
        temp = destination.with_suffix(".part")
        try:
            canvas.save(temp, format="JPEG", quality=90, exif=exif, icc_profile=src.info.get("icc_profile"))
            temp.replace(destination)
        finally:
            temp.unlink(missing_ok=True)


def save_manifest(path, records):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    args.state.mkdir(parents=True, exist_ok=True)
    manifest = args.state / "credits.json"
    with (args.state / "run.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another refresh is running.")
            return
        records = json.loads(manifest.read_text()) if manifest.exists() else {}
        # Never trust a manifest filename that escapes our generated naming scheme.
        records = {key: r for key, r in records.items()
                   if r.get("group") in GROUPS
                   and re.fullmatch(r"(landscapes|auroras|astronomy|weather|ice)-[0-9a-f]{20}\.jpg", key)
                   and (args.output / key).is_file()}
        counts = collections.Counter(r["group"] for r in records.values())
        jobs = collections.Counter()
        planned = counts.copy()
        for _ in range(args.limit):
            room = [g for g in GROUPS if planned[g] < GROUPS[g][0]]
            if room:
                group = min(room, key=lambda g: (planned[g] / GROUPS[g][0], random.random()))
                planned[group] += 1
            else:
                group = random.choices(list(GROUPS), weights=[v[0] for v in GROUPS.values()])[0]
            jobs[group] += 1

        total_added = 0
        for group, needed in jobs.items():
            quota, page, section = GROUPS[group]
            # No old image is removed until a new image is safely on disk.
            try:
                seen = {r["file_title"] for r in records.values()}
                pool = [x for x in candidates(page, section) if x not in seen]
                random.shuffle(pool)
                added = 0
                for start in range(0, min(len(pool), max(60, needed * 20)), 15):
                    if added >= needed:
                        break
                    for item in image_info(pool[start:start + 15]):
                        if added >= needed:
                            break
                        try:
                            meta = metadata(item)
                            if not meta or meta["file_title"] in seen:
                                continue
                            digest = hashlib.sha256(meta["file_title"].encode()).hexdigest()[:20]
                            filename = f"{group}-{digest}.jpg"
                            if (args.output / filename).exists():
                                continue
                            render(meta, args.output / filename)
                            meta.update(group=group, added=time.time())
                            records[filename] = meta
                            seen.add(meta["file_title"])
                            save_manifest(manifest, records)
                            old = sorted((r["added"], key) for key, r in records.items() if r["group"] == group)
                            for _, key in old[:max(0, len(old) - quota)]:
                                (args.output / key).unlink(missing_ok=True)
                                del records[key]
                            save_manifest(manifest, records)
                            added += 1
                            total_added += 1
                            print(f"{group}: {meta['title']}", flush=True)
                        except (ValueError, OSError) as e:
                            print(f"Skipping {item.get('title')}: {e}", flush=True)
                print(f"{group}: added {added}/{needed}.", flush=True)
            except RetryLater:
                raise
            except (ValueError, OSError, KeyError) as e:
                print(f"{group}: {e}; keeping existing pictures.", flush=True)
        print(f"Managed pictures: {len(records)}. Attribution: {manifest}", flush=True)
        if total_added == 0 and not records:
            raise SystemExit("No pictures downloaded; check the messages above.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, default=Path.home() / "Pictures/Wikimedia")
    p.add_argument("--state", type=Path, default=Path.home() / ".local/share/wikimedia-photos")
    p.add_argument("--limit", type=int, default=10, help="Maximum new pictures this run")
    args = p.parse_args()
    if not 1 <= args.limit <= 100:
        p.error("--limit must be 1–100")
    try:
        run(args)
    except RetryLater as e:
        print(e)
        raise SystemExit(75)


if __name__ == "__main__":
    main()

