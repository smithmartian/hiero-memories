#!/usr/bin/env python3
"""Hiero Memories: video memories from your Immich library.

Pulls photos/videos for selected people, groups or places, picks a
quality-filtered, time-spread sample while avoiding duplicates, and renders an
MP4 with face-aware Ken Burns motion, chapter captions, music, optional upload
back to Immich and notifications. Runs as a one-shot or scheduled job, or with
a small web page. Configuration comes from environment variables; the web form
can override a safe subset per run.
"""
import base64
import hmac
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

RESAMPLE = Image.Resampling.LANCZOS
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
MUSIC_EXT = (".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}")
LOGBUF = deque(maxlen=600)
JOB_CANCEL = threading.Event()

PRESETS = {
    "landscape": {},
    "short": {"TARGET_SECONDS": "60", "PHOTO_SECONDS": "3", "VIDEO_CLIP_SECONDS": "4"},
    "reel": {"WIDTH": "720", "HEIGHT": "1280", "TARGET_SECONDS": "30", "PHOTO_SECONDS": "2",
             "VIDEO_CLIP_SECONDS": "3", "TITLE_SECONDS": "2", "TRANSITION": "cut",
             "CHAPTERS": "none", "VIDEO_SHARE": "0.35"},
    "film": {"WIDTH": "1920", "HEIGHT": "1080", "TARGET_SECONDS": "180", "PHOTO_SECONDS": "4",
             "VIDEO_CLIP_SECONDS": "6"},
}
# settings the web form may override for a single run (never URLs or keys)
MAX_PEOPLE = 12
WEB_KEYS = {"PERSON_NAME", "PERSON_ID", "CITY", "STATE", "LOCATION_ONLY", "LOCATION_FILTERS_SET", "PEOPLE_MODE", "GROUP_MIN_PERCENT", "MEMORY_MODE", "PRESET", "YEAR", "DATE_FROM",
            "DATE_TO", "LAST_DAYS", "TARGET_SECONDS", "SAMPLE_SIZE", "SAMPLE_MODE", "VIDEO_SHARE",
            "CHAPTERS", "DRY_RUN", "FAVORITES_ONLY", "SEED", "TITLE", "ORDER", "FACE_AWARE",
            "SKIP_CLOSED_EYES", "ON_THIS_DAY_WINDOW", "MUSIC_FILE", "NAME_LABELS", "MUSIC_PLACEMENT",
            "MUSIC_START_SECONDS", "MUSIC_DELAY_SECONDS", "MUSIC_VOLUME", "MUSIC_FADE_IN_SECONDS",
            "MUSIC_FADE_OUT_SECONDS", "MUSIC_LOOP", "PREVIEW_EXTRA_PERCENT"}


class UserError(Exception):
    pass


def log(msg):
    line = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " " + str(msg)
    LOGBUF.append(line)
    print(line, flush=True)
    job = globals().get("JOB")
    if job and job.get("running"):
        job["stage"] = str(msg)[:240]
        persist = globals().get("persist_job_status")
        if persist:
            error = persist()
            if error and not job.get("persist_error_logged"):
                warning = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + \
                    " WARNING: could not persist job status: " + error
                LOGBUF.append(warning)
                print(warning, flush=True)
                job["persist_error_logged"] = True


class JobCancelled(Exception):
    pass


def check_cancelled():
    if JOB_CANCEL.is_set():
        raise JobCancelled("Job cancelled.")


def truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def location_values(raw):
    if isinstance(raw, (list, tuple)):
        values = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        values = decoded if isinstance(decoded, list) else [text]
    seen, out = set(), []
    for value in values:
        if isinstance(value, str) and value.strip():
            value = value.strip()
            key = value.casefold()
            if key not in seen:
                seen.add(key)
                out.append(value)
    return out


def location_json(values):
    return json.dumps(location_values(values), ensure_ascii=False)


class Cfg:
    """Settings: this run > its format > saved on the web page > environment > default format > default."""

    def __init__(self, overrides=None):
        self.o = {str(k).upper(): str(v).strip() for k, v in (overrides or {}).items()
                  if v is not None and str(v).strip() != ""}
        self.o_preset = PRESETS.get(self.o.get("PRESET", "").lower(), {})
        base = (SAVED.get("PRESET") or os.environ.get("PRESET") or "landscape").strip().lower()
        self.e_preset = {} if self.o.get("PRESET") else PRESETS.get(base, {})
        g, gi, gf, gb = self.g, self.gi, self.gf, self.gb
        self.url, self.key = g("IMMICH_URL"), g("IMMICH_API_KEY")
        self.person_name, self.person_id = ("", "") if truthy(self.o.get("LOCATION_ONLY")) else \
            (g("PERSON_NAME"), g("PERSON_ID"))
        if truthy(self.o.get("LOCATION_FILTERS_SET")):
            city, state = self.o.get("CITY", ""), self.o.get("STATE", "")
        else:
            city, state = g("CITY"), g("STATE")
        self.cities, self.states = location_values(city), location_values(state)
        self.people_mode = g("PEOPLE_MODE", "together").lower()
        self.group_percent = gf("GROUP_MIN_PERCENT", 0)
        self.memory_mode = g("MEMORY_MODE", "range").lower()
        self.on_this_day_window = gi("ON_THIS_DAY_WINDOW", 3)
        self.years_back = gi("YEARS_BACK", 25)
        self.year, self.date_from, self.date_to = g("YEAR"), g("DATE_FROM"), g("DATE_TO")
        self.last_days = gi("LAST_DAYS", 0)
        self.target_seconds = gf("TARGET_SECONDS", 120)
        self.sample_size = gi("SAMPLE_SIZE", 0)
        self.sample_mode = g("SAMPLE_MODE", "spread").lower()
        self.seed = g("SEED")
        self.photo_seconds = gf("PHOTO_SECONDS", 3.5)
        self.video_seconds = gf("VIDEO_CLIP_SECONDS", 5)
        self.min_video_seconds = gf("MIN_VIDEO_SECONDS", 2)
        self.max_video_mb = gf("MAX_VIDEO_MB", 300)
        self.video_share = min(1.0, max(0.0, gf("VIDEO_SHARE", 0.25)))
        self.favorites_only = gb("FAVORITES_ONLY", "false")
        self.include_archived = gb("INCLUDE_ARCHIVED", "false")
        self.min_gap_minutes = gf("MIN_GAP_MINUTES", 20)
        self.phash_distance = gi("PHASH_DISTANCE", 8)
        self.avoid_reuse = gb("AVOID_REUSE", "true")
        self.reset_when_exhausted = gb("RESET_WHEN_EXHAUSTED", "true")
        self.order = g("ORDER", "chronological").lower()
        # quality
        self.face_aware = gb("FACE_AWARE", "true")
        self.face_zoom = gf("FACE_ZOOM", 0.22)
        self.min_face_fraction = gf("MIN_FACE_FRACTION", 0.06)
        self.min_sharpness = gf("MIN_SHARPNESS", 20)
        self.min_megapixels = gf("MIN_MEGAPIXELS", 0.8)
        self.favorite_boost = gf("FAVORITE_BOOST", 3)
        self.skip_closed_eyes = gb("SKIP_CLOSED_EYES", "false")
        self.verbose = gb("VERBOSE", "false")
        # chapters
        self.chapters = g("CHAPTERS", "auto").lower()
        self.max_chapters = gi("MAX_CHAPTERS", 8)
        self.chapter_gap_days = gf("CHAPTER_GAP_DAYS", 3)
        self.chapter_seconds = gf("CHAPTER_CAPTION_SECONDS", 2.5)
        self.hemisphere = g("HEMISPHERE", "north").lower()
        # look
        self.width = gi("WIDTH", 1280) // 2 * 2
        self.height = gi("HEIGHT", 720) // 2 * 2
        self.fps = gi("FPS", 25)
        self.crf = g("CRF", "23")
        self.preset_x264 = g("X264_PRESET", "veryfast")
        self.threads = gi("FFMPEG_THREADS", 2)
        self.zoom = gf("ZOOM", 0.10)
        self.transition = g("TRANSITION", "fade").lower()
        self.title = g("TITLE")
        self.title_seconds = gf("TITLE_SECONDS", 3)
        self.music_dir, self.music_file = g("MUSIC_DIR", "/music"), g("MUSIC_FILE")
        self.name_labels = g("NAME_LABELS", "title").lower()
        self.music_placement = g("MUSIC_PLACEMENT", "start").lower()
        self.music_start, self.music_delay = gf("MUSIC_START_SECONDS", 0), gf("MUSIC_DELAY_SECONDS", 0)
        self.music_volume = gf("MUSIC_VOLUME", 100)
        self.music_fade_in, self.music_fade_out = gf("MUSIC_FADE_IN_SECONDS", 1.5), gf("MUSIC_FADE_OUT_SECONDS", 3)
        self.music_loop = gb("MUSIC_LOOP", "true")
        # io
        self.output_dir, self.data_dir = g("OUTPUT_DIR", "/output"), g("DATA_DIR", "/data")
        self.output_uid, self.output_gid = g("OUTPUT_UID"), g("OUTPUT_GID")
        self.upload = gb("UPLOAD_TO_IMMICH", "false")
        self.upload_album = g("UPLOAD_ALBUM_ID")
        self.dry_run = gb("DRY_RUN", "false")
        self.list_people = gb("LIST_PEOPLE", "false")
        self.max_candidates = gi("MAX_CANDIDATES", 30000)
        # rejection list
        self.reject_ids = g("REJECT_IDS")
        self.reject_album_id, self.reject_album_name = g("REJECT_ALBUM_ID"), g("REJECT_ALBUM_NAME")
        # notifications
        self.ntfy_url, self.ntfy_token = g("NTFY_URL"), g("NTFY_TOKEN")
        self.tg_token, self.tg_chat = g("TELEGRAM_BOT_TOKEN"), g("TELEGRAM_CHAT_ID")
        self.tg_api = g("TELEGRAM_API", "https://api.telegram.org")
        self.tg_video = gb("TELEGRAM_SEND_VIDEO", "false")
        self.webhook_url = g("WEBHOOK_URL")
        self.notify_on = g("NOTIFY_ON", "success,failure").lower()
        self.public_url = g("PUBLIC_URL")
        # schedule / web
        self.run_mode = g("RUN_MODE", "once").lower()
        self.interval_hours = gf("INTERVAL_HOURS", 0)
        self.run_at = g("RUN_AT")
        if self.run_at and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", self.run_at):
            log("Ignoring RUN_AT=%r (use HH:MM, 24-hour)" % self.run_at)
            self.run_at = None
        self.web_port = gi("WEB_PORT", 8099)
        self.web_password = g("WEB_PASSWORD")
        self.max_upload_mb = gi("MAX_UPLOAD_MB", 100)
        self.keep_films = gi("KEEP_LAST_FILMS", 0)
        self.preview_extra = gi("PREVIEW_EXTRA_PERCENT", 50)
        self.photo_quality = g("PHOTO_QUALITY", "auto").lower()

    def g(self, name, default=None):
        if name in self.o:
            return self.o[name]
        if name in self.o_preset:
            return self.o_preset[name]
        if name in SAVED and name not in ENV_ONLY:
            return SAVED[name]
        v = os.environ.get(name)
        if v is not None and v.strip() != "":
            return v.strip()
        if name in self.e_preset:
            return self.e_preset[name]
        return default

    def gi(self, name, default):
        return int(float(self.g(name, default)))

    def gf(self, name, default):
        return float(self.g(name, default))

    def gb(self, name, default):
        return truthy(self.g(name, default))


# ----------------------------------------------------------------- immich
class Immich:
    def __init__(self, url, key):
        url = url.rstrip("/")
        self.base = url if url.endswith("/api") else url + "/api"
        self.visibility, self.use_exif, self._major = "timeline", True, None
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": key, "Accept": "application/json"})
        retry = Retry(total=4, backoff_factor=1.0, status_forcelist=[429, 500, 502, 503, 504],
                      allowed_methods=None)
        self.s.mount("http://", HTTPAdapter(max_retries=retry))
        self.s.mount("https://", HTTPAdapter(max_retries=retry))

    def get(self, path, **kw):
        r = self.s.get(self.base + path, timeout=(10, 120), **kw)
        r.raise_for_status()
        return r

    def post(self, path, body):
        r = self.s.post(self.base + path, json=body, timeout=(10, 120))
        r.raise_for_status()
        return r

    def list_people(self):
        out, page = [], 1
        while True:
            data = self.get("/people", params={"size": 500, "page": page, "withHidden": "false"}).json()
            out.extend(data.get("people", []))
            if not data.get("hasNextPage"):
                return out
            page += 1

    def find_person(self, name):
        people = self.get("/search/person", params={"name": name, "withHidden": "false"}).json()
        exact = [p for p in people if (p.get("name") or "").strip().lower() == name.lower()]
        return exact or people

    def search(self, person_ids, kind, after, before, cap, exif=True, city=None, state=None):
        out, page = [], 1
        while True:
            check_cancelled()
            body = {"type": kind, "size": 1000, "page": page}
            if person_ids:
                body["personIds"] = person_ids
            if self.use_exif and exif:
                body["withExif"] = True
            if self.visibility:
                body["visibility"] = self.visibility
            if city:
                body["city"] = city
            if state:
                body["state"] = state
            if after:
                body["takenAfter"] = after
            if before:
                body["takenBefore"] = before
            try:
                data = self.post("/search/metadata", body).json().get("assets", {})
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 400 and (self.use_exif or self.visibility):
                    log("Immich rejected the optional search fields (visibility/withExif); retrying without them")
                    self.use_exif, self.visibility = False, None
                    continue
                raise
            items = data.get("items", [])
            out.extend(items)
            nxt = data.get("nextPage")
            if cap > 0 and len(out) >= cap:
                log("Warning: search reached MAX_CANDIDATES (%d); results may be incomplete. "
                    "Raise the limit to include more of your library." % cap)
            if not nxt or not items or len(out) >= cap:
                return out
            page = int(nxt)

    def server_major(self):
        if self._major is None:
            try:
                self._major = int(self.get("/server/version").json().get("major"))
            except Exception:
                self._major = 0
        return self._major

    def asset(self, asset_id):
        return self.get("/assets/" + asset_id).json()

    def faces(self, asset_id):
        return self.get("/faces", params={"id": asset_id}).json()

    def album_assets(self, album_id):
        return self.get("/albums/" + album_id).json().get("assets", [])

    def find_album(self, name):
        for a in self.get("/albums").json():
            if (a.get("albumName") or "").strip().lower() == name.lower():
                return a["id"]
        return None

    def preview(self, asset_id, size="preview"):
        return self.get("/assets/" + asset_id + "/thumbnail", params={"size": size}).content

    def fullsize(self, asset_id, dest):
        r = self.get("/assets/" + asset_id + "/thumbnail", params={"size": "fullsize"})
        if not (r.headers.get("Content-Type") or "").startswith("image/"):
            raise ValueError("Immich did not return an image")
        with open(dest, "wb") as f:
            f.write(r.content)

    def download_video(self, asset_id, dest, max_mb):
        for path in ("/assets/" + asset_id + "/video/playback", "/assets/" + asset_id + "/original"):
            check_cancelled()
            try:
                with self.s.get(self.base + path, stream=True, timeout=(10, 300)) as r:
                    if r.status_code != 200:
                        continue
                    size = int(r.headers.get("Content-Length") or 0)
                    if size and size > max_mb * 1024 * 1024:
                        log("  skip video %s (%.0f MB > limit)" % (asset_id[:8], size / 1048576))
                        return False
                    with open(dest, "wb") as f:
                        for chunk in r.iter_content(1 << 20):
                            check_cancelled()
                            f.write(chunk)
                    return True
            except requests.RequestException as e:
                log("  video download failed (%s): %s" % (path.split("/")[-1], e))
        return False

    def upload_file(self, path, created):
        st = os.stat(path)
        iso = created.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        base = os.path.basename(path)
        data = {"fileCreatedAt": iso, "fileModifiedAt": iso, "isFavorite": "false"}
        if self.server_major() < 3:  # Immich 3+ no longer takes device ids
            data.update({"deviceAssetId": "hiero-memories-%s-%d" % (base, int(st.st_mtime)),
                         "deviceId": "hiero-memories"})
        with open(path, "rb") as f:
            r = self.s.post(self.base + "/assets", data=data,
                            files={"assetData": (base, f, "video/mp4")}, timeout=(10, 900))
        r.raise_for_status()
        return r.json().get("id")

    def add_to_album(self, album_id, asset_id):
        r = self.s.put(self.base + "/albums/" + album_id + "/assets", json={"ids": [asset_id]},
                       timeout=(10, 60))
        r.raise_for_status()


# ------------------------------------------------------------- candidates
def parse_duration(s):
    """Seconds. Immich 2 sends "H:MM:SS.ffff"; Immich 3+ sends a number of milliseconds."""
    if s is None or s == "":
        return 0.0
    if isinstance(s, (int, float)):
        return float(s) / 1000.0
    if ":" not in str(s):
        try:
            return float(s) / 1000.0
        except ValueError:
            return 0.0
    try:
        parts = str(s).split(":")
        parts = ["0"] * (3 - len(parts)) + parts
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except (ValueError, IndexError):
        return 0.0


class Cand:
    def __init__(self, a, kind):
        self.id, self.kind = a["id"], kind
        stamp = a.get("localDateTime") or a.get("fileCreatedAt") or "1970-01-01T00:00:00Z"
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        self.t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        self.duration = parse_duration(a.get("duration"))
        stack = a.get("stack") or {}
        self.group = a.get("duplicateId") or (stack.get("id") if isinstance(stack, dict) else None)
        self.fav = bool(a.get("isFavorite"))
        self.hits, self.share = 1, 1.0  # how many of the chosen people appear, and that as a share
        self.spare = False  # an extra candidate offered for manual review
        self.load_exif(a.get("exifInfo") or {})
        self.preview_path = self.hash = self.box = self.sharp = self.face_frac = None

    def load_exif(self, ex):
        w, h = ex.get("exifImageWidth"), ex.get("exifImageHeight")
        self.mp = (float(w) * float(h) / 1e6) if w and h else getattr(self, "mp", None)
        self.city = ex.get("city") or getattr(self, "city", None)
        self.state = ex.get("state") or getattr(self, "state", None)
        self.country = ex.get("country") or getattr(self, "country", None)

    @property
    def place(self):
        return ", ".join(x for x in (self.city, self.state, self.country) if x)


def dhash(img):
    px = img.convert("L").resize((9, 8), RESAMPLE).tobytes()
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if px[row * 9 + col] > px[row * 9 + col + 1] else 0)
    return bits


def hamming(a, b):
    return bin(a ^ b).count("1")


LAPLACIAN = ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128)


def lap_var(im, limit):
    g = im.convert("L")
    g.thumbnail((limit, limit))
    return ImageStat.Stat(g.filter(LAPLACIAN)).var[0]


def sharpness(img, box):
    """Variance of the Laplacian. Takes the better of the whole frame and the face crop, so a sharp
    face with a soft background (portrait mode) and a sharp scene with a small face both pass."""
    best = lap_var(img, 512)
    if box:
        w, h = img.size
        px, py = (box[2] - box[0]) * 0.1, (box[3] - box[1]) * 0.1
        crop = img.crop((int(max(0, box[0] - px) * w), int(max(0, box[1] - py) * h),
                         int(min(1, box[2] + px) * w), int(min(1, box[3] + py) * h)))
        best = max(best, lap_var(crop, 256))
    return best


_EYE = None


def eyes_visible(img, box):
    """Experimental Haar-cascade check. True/False, or None when it cannot tell."""
    global _EYE
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    if _EYE is None:
        _EYE = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_eye_tree_eyeglasses.xml")
    w, h = img.size
    fw = (box[2] - box[0]) * w
    if fw < 90:
        return None
    px = (box[2] - box[0]) * 0.1
    crop = img.crop((int(max(0, box[0] - px) * w), int(box[1] * h),
                     int(min(1, box[2] + px) * w), int((box[1] + (box[3] - box[1]) * 0.62) * h)))
    gray = np.array(crop.convert("L"))
    eyes = _EYE.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5,
                                 minSize=(max(8, int(fw * 0.1)),) * 2)
    return len(eyes) > 0


def norm_box(f):
    try:
        w, h = float(f.get("imageWidth") or 0), float(f.get("imageHeight") or 0)
        if w <= 0 or h <= 0:
            return None
        return (max(0.0, f["boundingBoxX1"] / w), max(0.0, f["boundingBoxY1"] / h),
                min(1.0, f["boundingBoxX2"] / w), min(1.0, f["boundingBoxY2"] / h))
    except (KeyError, TypeError, ValueError):
        return None


def group_need(cfg, n):
    """How many of the n chosen people must appear in a clip."""
    if n <= 1:
        return 1
    if cfg.group_percent > 0:
        return min(n, max(1, int(math.ceil(cfg.group_percent / 100.0 * n - 1e-9))))
    return 1 if cfg.people_mode == "any" else n


def people_title(names):
    if len(names) <= 3:
        return " & ".join(names) if len(names) < 3 else "%s, %s & %s" % tuple(names)
    return "%s, %s, %s & %d more" % (names[0], names[1], names[2], len(names) - 3)


def location_title(cfg):
    def label(values):
        if len(values) > 2:
            return "%s, %s +%d more" % (values[0], values[1], len(values) - 2)
        return ", ".join(values)
    return " - ".join(x for x in (label(cfg.cities), label(cfg.states)) if x)


def memory_title(names, cfg):
    people = people_title(names) if names else ""
    place = location_title(cfg)
    return " - ".join(x for x in (people, place) if x) or "Memories"


def history_key(pids, cfg):
    key = "+".join(sorted(pids))
    if cfg.cities or cfg.states:
        cities = sorted(x.casefold() for x in cfg.cities)
        states = sorted(x.casefold() for x in cfg.states)
        if len(cities) <= 1 and len(states) <= 1:
            key += "|city=%s|state=%s" % (cities[0] if cities else "", states[0] if states else "")
        else:
            key += "|locations=" + json.dumps([cities, states], ensure_ascii=True, separators=(",", ":"))
    return key


def location_search_plan(cfg):
    cities, states = cfg.cities, cfg.states
    if cities and states:
        if len(cities) == 1 and len(states) == 1:
            return [(cities[0], states[0])]
        if len(cities) <= len(states):
            return [(city, None) for city in cities]
        return [(None, state) for state in states]
    if cities:
        return [(city, None) for city in cities]
    if states:
        return [(None, state) for state in states]
    return [(None, None)]


def location_matches(asset, cities, states):
    exif = asset.get("exifInfo") or {}
    city = str(exif.get("city") or "").strip().casefold()
    state = str(exif.get("state") or "").strip().casefold()
    return (not cities or city in cities) and (not states or state in states)


def search_location_assets(cfg, api, person_ids, kind, after, before, cap, exif=True):
    found = {}
    with_exif = exif or bool(cfg.cities or cfg.states)
    city_values = {x.casefold() for x in cfg.cities}
    state_values = {x.casefold() for x in cfg.states}
    for city, state in location_search_plan(cfg):
        check_cancelled()
        for asset in api.search(person_ids, kind, after, before, cap, exif=with_exif, city=city, state=state):
            check_cancelled()
            if location_matches(asset, city_values, state_values):
                found[asset["id"]] = asset
    return list(found.values())


def weight(cfg, c):
    w = max(1.0, cfg.favorite_boost) if c.fav else 1.0
    w *= 0.6 + 0.8 * c.share  # clips with more of the group in them are favored
    return w * min(1.5, max(0.5, (c.mp or 8.0) / 8.0))


def wshuffle(items, rng, cfg):
    keyed = [(rng.random() ** (1.0 / weight(cfg, c)), c) for c in items]
    keyed.sort(key=lambda kc: kc[0], reverse=True)
    return [c for _, c in keyed]


def spread_order(cands, rng, buckets, cfg):
    """Order candidates so early picks land in different slices of the timeline."""
    if not cands:
        return []
    mode = cfg.sample_mode
    if mode in ("random", "coverage"):
        return wshuffle(cands, rng, cfg)
    cs = sorted(cands, key=lambda c: c.t)
    t0 = cs[0].t
    span = (cs[-1].t - t0).total_seconds()
    k = max(1, min(buckets, len(cs)))
    groups = [[] for _ in range(k)]
    for c in cs:
        i = 0 if span <= 0 else min(k - 1, int((c.t - t0).total_seconds() / span * k))
        groups[i].append(c)
    groups = [g for g in groups if g]
    shuffle = mode != "even"
    groups = [wshuffle(g, rng, cfg)[::-1] if shuffle else g[::-1] for g in groups]
    out = []
    while any(groups):
        order = list(range(len(groups)))
        if shuffle:
            rng.shuffle(order)
        for i in order:
            if groups[i]:
                out.append(groups[i].pop())
    return out


class Chooser:
    """Greedy picker: groups, time gap, face size, sharpness, eyes, visual similarity."""

    def __init__(self, cfg, api, work, rng, target_ids):
        self.cfg, self.api, self.work, self.rng = cfg, api, work, rng
        self.target = set(target_ids)
        self.times, self.hashes, self.groups = [], [], set()
        self.rejected = Counter()
        self.need = group_need(cfg, len(self.target))
        self.verify_group = len(self.target) > 1 and self.need > 1
        self.need_faces = bool(self.target) and (
            cfg.face_aware or cfg.min_face_fraction > 0 or cfg.skip_closed_eyes or self.verify_group
            or (cfg.name_labels in ("clips", "both") and len(self.target) > 1))
        self.faces_seen = self.faces_missing = 0
        self.eyes_on, self.eyes_checked, self.eyes_failed = cfg.skip_closed_eyes, 0, 0

    def gap_ok(self, t):
        gap = self.cfg.min_gap_minutes * 60
        return all(abs((t - x).total_seconds()) >= gap for x in self.times)

    def face_boxes(self, c):
        """Normalised boxes of the target people; None when Immich gives no face data."""
        boxes, known = [], False
        c.present = None
        try:
            d = self.api.asset(c.id)
            c.load_exif(d.get("exifInfo") or {})
            if d.get("people") is not None:
                c.present = {p.get("id") for p in d.get("people") or []}
            for p in d.get("people") or []:
                for f in p.get("faces") or []:
                    known = True
                    if p.get("id") in self.target:
                        boxes.append(norm_box(f))
        except Exception as e:
            if self.cfg.verbose:
                log("  asset detail failed for %s: %s" % (c.id[:8], e))
        if not known:
            try:
                for f in self.api.faces(c.id) or []:
                    known = True
                    if (f.get("person") or {}).get("id") in self.target:
                        boxes.append(norm_box(f))
            except Exception:
                pass
        boxes = [b for b in boxes if b]
        return boxes if (known and boxes) else None

    def reject(self, why, c, extra=""):
        self.rejected[why] += 1
        if self.cfg.verbose:
            log("  reject %s %s %s" % (why, c.id[:8], extra))

    def pick(self, cands, quota):
        chosen = []
        if quota <= 0:
            return chosen
        cfg = self.cfg
        attempts, limit = 0, max(quota * 12, 40)
        for c in spread_order(cands, self.rng, quota, cfg):
            if len(chosen) >= quota or attempts >= limit:
                break
            if c.group and c.group in self.groups:
                self.reject("group", c)
                continue
            if not self.gap_ok(c.t):
                self.reject("gap", c)
                continue
            attempts += 1
            boxes = self.face_boxes(c) if self.need_faces else None
            present = getattr(c, "present", None)
            if present is not None and len(self.target) > 1:
                c.hits = len(self.target & present)
                c.share = c.hits / float(len(self.target))
                if self.verify_group and c.hits < self.need:
                    self.reject("too_few_people", c, "%d of %d" % (c.hits, len(self.target)))
                    continue
            box = None
            if boxes:
                self.faces_seen += 1
                box = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                       max(b[2] for b in boxes), max(b[3] for b in boxes))
                c.face_frac = max(b[3] - b[1] for b in boxes)
                if cfg.min_face_fraction > 0 and c.face_frac < cfg.min_face_fraction:
                    self.reject("small_face", c, "%.3f" % c.face_frac)
                    continue
            elif self.need_faces:
                self.faces_missing += 1
            try:
                tmp = os.path.join(self.work, "p_%s.jpg" % c.id)
                with open(tmp, "wb") as f:
                    f.write(self.api.preview(c.id))
                with Image.open(tmp) as im:
                    img = ImageOps.exif_transpose(im).convert("RGB")
                    img.load()
            except Exception as e:
                self.reject("error", c, str(e))
                continue
            h = dhash(img)
            if any(hamming(h, o) <= cfg.phash_distance for o in self.hashes):
                self.reject("similar", c)
                os.remove(tmp)
                continue
            c.sharp = sharpness(img, box)
            if cfg.min_sharpness > 0 and c.sharp < cfg.min_sharpness:
                self.reject("blurry", c, "%.1f" % c.sharp)
                os.remove(tmp)
                continue
            if self.eyes_on and box:
                seen = eyes_visible(img, box)
                if seen is not None:
                    self.eyes_checked += 1
                    self.eyes_failed += 0 if seen else 1
                    if self.eyes_checked >= 12 and self.eyes_failed > 0.7 * self.eyes_checked:
                        self.eyes_on = False
                        log("SKIP_CLOSED_EYES rejected %d of %d faces, which is too many to be real closed eyes. "
                            "Turning the eye check off for this run." % (self.eyes_failed, self.eyes_checked))
                    elif not seen:
                        self.reject("eyes", c)
                        os.remove(tmp)
                        continue
            c.preview_path, c.hash, c.box = tmp, h, box
            self.hashes.append(h)
            self.times.append(c.t)
            if c.group:
                self.groups.add(c.group)
            chosen.append(c)
        return chosen


# ---------------------------------------------------- history / rejections
def hist_path(cfg):
    return os.path.join(cfg.data_dir, "history.json")


def rej_path(cfg):
    return os.path.join(cfg.data_dir, "rejected.json")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def as_list(v):
    return v if isinstance(v, list) else []


def validate_clip_captions(raw, clip_ids):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise UserError("Clip captions must be an object.")
    allowed = set(clip_ids)
    captions = {}
    for clip_id, text in raw.items():
        if not isinstance(clip_id, str) or clip_id not in allowed:
            raise UserError("A clip caption refers to a clip outside your selection.")
        if not isinstance(text, str):
            raise UserError("Clip captions must be text.")
        text = text.strip()
        if len(text) > 100:
            raise UserError("Clip captions must be 100 characters or fewer.")
        if any(ord(char) < 32 for char in text):
            raise UserError("Clip captions cannot contain control characters.")
        if text:
            captions[clip_id] = text
    return captions


def add_rejected(cfg, ids):
    data = load_json(rej_path(cfg), {"ids": {}})
    now = datetime.now(timezone.utc).isoformat()
    for i in ids:
        if ID_RE.fullmatch(i):
            data["ids"].setdefault(i, now)
    save_json(rej_path(cfg), data)
    return len(data["ids"])


def remove_rejected(cfg, ids):
    data = load_json(rej_path(cfg), {"ids": {}})
    for i in ids:
        data["ids"].pop(i, None)
    save_json(rej_path(cfg), data)


def load_rejected(cfg, api):
    ids = set(load_json(rej_path(cfg), {"ids": {}}).get("ids", {}))
    if cfg.reject_ids:
        ids |= {x.strip() for x in cfg.reject_ids.split(",") if x.strip()}
    try:
        album = cfg.reject_album_id or (api.find_album(cfg.reject_album_name) if cfg.reject_album_name else None)
        if album:
            ids |= {a["id"] for a in api.album_assets(album)}
    except Exception as e:
        log("Could not read the reject album: %s" % e)
    return ids


# -------------------------------------------------------------- selection
def date_windows(cfg):
    """List of (after, before) ISO strings; one window, or one per past year for on-this-day."""
    if cfg.memory_mode == "on_this_day":
        today, w, out = datetime.now().date(), cfg.on_this_day_window, []
        for y in range(today.year - 1, today.year - 1 - cfg.years_back, -1):
            try:
                d = date(y, today.month, today.day)
            except ValueError:
                d = date(y, 2, 28)
            out.append(((d - timedelta(days=w)).isoformat() + "T00:00:00.000Z",
                        (d + timedelta(days=w)).isoformat() + "T23:59:59.999Z"))
        return out
    after = before = None
    if cfg.year:
        after, before = cfg.year + "-01-01T00:00:00.000Z", cfg.year + "-12-31T23:59:59.999Z"
    if cfg.date_from:
        after = cfg.date_from + "T00:00:00.000Z"
    if cfg.date_to:
        before = cfg.date_to + "T23:59:59.999Z"
    if cfg.last_days:
        d = datetime.now(timezone.utc).timestamp() - cfg.last_days * 86400
        after = datetime.fromtimestamp(d, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return [(after, before)]


def location_options(cfg, api):
    """Distinct city and state metadata available in the selected date windows."""
    api.visibility = None if cfg.include_archived else "timeline"
    cities, states, limited = {}, {}, False
    for after, before in date_windows(cfg):
        for kind in ("IMAGE", "VIDEO"):
            check_cancelled()
            assets = api.search([], kind, after, before, cfg.max_candidates)
            limited = limited or len(assets) >= cfg.max_candidates
            for asset in assets:
                check_cancelled()
                exif = asset.get("exifInfo") or {}
                city, state = exif.get("city"), exif.get("state")
                if isinstance(city, str) and city.strip():
                    city = city.strip()
                    entry = cities.setdefault(city.casefold(), {"name": city, "states": set(), "count": 0})
                    entry["count"] += 1
                    if isinstance(state, str) and state.strip():
                        entry["states"].add(state.strip())
                if isinstance(state, str) and state.strip():
                    state = state.strip()
                    entry = states.setdefault(state.casefold(), {"name": state, "count": 0})
                    entry["count"] += 1
    city_options = [{"name": entry["name"], "states": sorted(entry["states"], key=str.casefold),
                     "count": entry["count"]} for entry in cities.values()]
    state_options = [{"name": entry["name"], "count": entry["count"]} for entry in states.values()]
    return {"cities": sorted(city_options, key=lambda entry: entry["name"].casefold()),
            "states": sorted(state_options, key=lambda entry: entry["name"].casefold()), "limited": limited}


def search_pool(cfg, api, pids, kind, windows, need):
    """Photos or videos with at least `need` of the chosen people in them."""
    n, cap = len(pids), cfg.max_candidates
    if not n or n == 1 or need >= n:  # one search: Immich returns assets matching all supplied filters
        found = {}
        for after, before in windows:
            for a in search_location_assets(cfg, api, pids, kind, after, before, cap):
                found[a["id"]] = a
        cands = [Cand(a, kind) for a in found.values()]
        for c in cands:
            c.hits, c.share = max(1, n), 1.0
        return cands
    found, seen = {}, set()
    hits = Counter()  # how many people's searches returned each asset
    for k, pid in enumerate(pids, 1):
        check_cancelled()
        log("  searching Immich for %s, person %d of %d" % ("photos" if kind == "IMAGE" else "videos", k, n))
        for after, before in windows:
            for a in search_location_assets(cfg, api, [pid], kind, after, before, cap):
                found[a["id"]] = a
                if (pid, a["id"]) not in seen:
                    seen.add((pid, a["id"]))
                    hits[a["id"]] += 1
    cands = []
    for aid, a in found.items():
        if hits[aid] >= need:
            c = Cand(a, kind)
            c.hits, c.share = hits[aid], hits[aid] / float(n)
            cands.append(c)
    return cands


def group_counts(cfg, api, pids):
    """counts[k-1] = number of photos and videos with at least k of the chosen people in them."""
    windows, hits, seen = date_windows(cfg), Counter(), set()
    for pid in pids:
        check_cancelled()
        for kind in ("IMAGE", "VIDEO"):
            for after, before in windows:
                for a in search_location_assets(cfg, api, [pid], kind, after, before, cfg.max_candidates,
                                                exif=False):
                    if (pid, a["id"]) not in seen:
                        seen.add((pid, a["id"]))
                        hits[a["id"]] += 1
    by = Counter(hits.values())
    return [sum(c for k2, c in by.items() if k2 >= k) for k in range(1, len(pids) + 1)]


def clip_location_keys(clip):
    found = set()
    city, state = (clip.city or "").strip().casefold(), (clip.state or "").strip().casefold()
    if city:
        found.add(("city", city))
    if state:
        found.add(("state", state))
    return found


def select_location_coverage(cfg, chooser, candidates, rng, max_clips, budget=None):
    required = {("city", value.casefold()) for value in cfg.cities}
    required.update(("state", value.casefold()) for value in cfg.states)
    uncovered = set(required)
    available = list(candidates)
    selected, spent = [], 0.0

    def seconds(clip):
        return cfg.photo_seconds if clip.kind == "IMAGE" else min(
            cfg.video_seconds, clip.duration or cfg.video_seconds)

    while uncovered and len(selected) < max_clips:
        matching = []
        for clip in available:
            locations = clip_location_keys(clip) & uncovered
            duration = seconds(clip)
            if locations and (budget is None or spent + duration <= budget):
                matching.append((clip, locations, duration))
        if not matching:
            break
        best = max(len(locations) for _, locations, _ in matching)
        choices = [(clip, locations, duration) for clip, locations, duration in matching
                   if len(locations) == best]
        clip, locations, duration = rng.choice(choices)
        available.remove(clip)
        picked = chooser.pick([clip], 1)
        if not picked:
            continue
        selected.append(picked[0])
        spent += duration
        uncovered.difference_update(locations)
    return selected, uncovered


def select_all(cfg, api, pids, rng, work, used_ids, rejected, extra=0.0):
    windows = date_windows(cfg)
    if cfg.memory_mode == "on_this_day":
        log("Searching Immich: this week (+/-%d days) across %d past years" % (cfg.on_this_day_window, len(windows)))
    else:
        log("Searching Immich (window: %s -> %s)" % (windows[0][0] or "any", windows[0][1] or "any"))
    need = group_need(cfg, len(pids))
    imgs = search_pool(cfg, api, pids, "IMAGE", windows, need)
    vids = search_pool(cfg, api, pids, "VIDEO", windows, need) if cfg.video_share > 0 else []
    total_found = len(imgs) + len(vids)
    drop = Counter()

    def keep(c):
        if c.id in rejected:
            drop["on reject list"] += 1
        elif c.id in used_ids:
            drop["used in earlier films"] += 1
        elif cfg.favorites_only and not c.fav:
            drop["not favorite"] += 1
        elif c.mp is not None and c.mp < cfg.min_megapixels:
            drop["low resolution"] += 1
        elif c.kind == "VIDEO" and c.duration < cfg.min_video_seconds:
            drop["video too short"] += 1
        else:
            return True
        return False

    imgs, vids = [c for c in imgs if keep(c)], [c for c in vids if keep(c)]
    log("Pool: %d photos, %d videos (of %d matched). Excluded: %s"
        % (len(imgs), len(vids), total_found, dict(drop) or "none"))

    avg = (1 - cfg.video_share) * cfg.photo_seconds + cfg.video_share * cfg.video_seconds
    if cfg.sample_size:
        n_total, budget = cfg.sample_size, cfg.sample_size * avg
    else:
        budget = max(cfg.target_seconds - cfg.title_seconds, cfg.photo_seconds)
        n_total = max(1, int(budget / avg))
    n_vid = min(int(round(n_total * cfg.video_share)), len(vids))

    chooser = Chooser(cfg, api, work, rng, pids)
    got_vids, got_imgs = [], []
    if cfg.sample_mode == "coverage" and (cfg.cities or cfg.states):
        reserved, _ = select_location_coverage(
            cfg, chooser, imgs + vids, rng, n_total, None if cfg.sample_size else budget)
        got_vids = [c for c in reserved if c.kind == "VIDEO"]
        got_imgs = [c for c in reserved if c.kind == "IMAGE"]
    chosen_ids = {c.id for c in got_vids + got_imgs}
    video_slots = max(0, n_vid - len(got_vids))
    if cfg.sample_size:
        video_slots = min(video_slots, max(0, n_total - len(got_vids) - len(got_imgs)))
    got_vids += chooser.pick([c for c in vids if c.id not in chosen_ids], video_slots)
    vid_secs = sum(min(cfg.video_seconds, c.duration) for c in got_vids)
    n_img = max(0, n_total - len(got_vids)) if cfg.sample_size else \
        int(max(0.0, budget - vid_secs) / cfg.photo_seconds + 0.999)
    chosen_ids = {c.id for c in got_vids + got_imgs}
    got_imgs += chooser.pick([c for c in imgs if c.id not in chosen_ids],
                             max(0, n_img - len(got_imgs)))
    if cfg.sample_mode == "coverage" and (cfg.cities or cfg.states):
        required = {("city", value.casefold()) for value in cfg.cities}
        required.update(("state", value.casefold()) for value in cfg.states)
        covered = set()
        for clip in got_vids + got_imgs:
            covered.update(clip_location_keys(clip))
        missing = required - covered
        if missing:
            labels = {("city", value.casefold()): "city " + value for value in cfg.cities}
            labels.update({("state", value.casefold()): "state " + value for value in cfg.states})
            missed = ", ".join(labels[key] for key in sorted(missing))
            log("Warning: best-effort location coverage could not include: %s." % missed)
    main_secs = sum(cfg.photo_seconds if c.kind == "IMAGE" else min(cfg.video_seconds, c.duration)
                    for c in got_vids + got_imgs)
    if extra > 0:  # spares: more candidates of the same kinds, chosen the same way, for manual review
        taken = {c.id for c in got_vids + got_imgs}
        sp_vid = chooser.pick([c for c in vids if c.id not in taken], int(round(len(got_vids) * extra)))
        sp_img = chooser.pick([c for c in imgs if c.id not in taken], int(math.ceil(len(got_imgs) * extra)))
        for c in sp_vid + sp_img:
            c.spare = True
        got_vids, got_imgs = got_vids + sp_vid, got_imgs + sp_img
        log("Added %d spare candidates (%d%% extra)" % (len(sp_vid) + len(sp_img), round(extra * 100)))
    log("Rejected while picking: %s" % (dict(chooser.rejected) or "none"))
    if chooser.need_faces and chooser.faces_seen == 0 and chooser.faces_missing:
        log("Note: Immich returned no face boxes, so face-aware zoom and face filters were skipped "
            "(if your API key is restricted, it needs the person.read permission).")

    chosen = got_vids + got_imgs
    if cfg.order == "shuffle":
        rng.shuffle(chosen)
    else:
        chosen.sort(key=lambda c: c.t)
    secs = main_secs
    return chosen, secs, budget


# --------------------------------------------------------------- chapters
def season_key(c, hemi):
    idx = {12: 0, 1: 0, 2: 0, 3: 1, 4: 1, 5: 1, 6: 2, 7: 2, 8: 2}.get(c.t.month, 3)
    # December belongs to the following year's winter (or summer in the south)
    return ((idx + 2) % 4 if hemi == "south" else idx, c.t.year + (1 if c.t.month == 12 else 0))


def level_key(cfg, level, c):
    if level == "year":
        return c.t.year
    if level == "month":
        return (c.t.year, c.t.month)
    return season_key(c, cfg.hemisphere)


def chapter_groups(cfg, chosen, level):
    groups, prev = [], None
    for i, c in enumerate(chosen):
        if prev is None:
            new = True
        elif level == "event":
            new = (c.t - prev.t).total_seconds() > cfg.chapter_gap_days * 86400
        else:
            new = level_key(cfg, level, c) != level_key(cfg, level, prev)
        if new:
            groups.append([i])
        else:
            groups[-1].append(i)
        prev = c
    return groups


def date_range_text(t0, t1):
    if t0.date() == t1.date():
        return "%d %s %d" % (t0.day, t0.strftime("%b"), t0.year)
    if (t0.year, t0.month) == (t1.year, t1.month):
        return "%d-%d %s %d" % (t0.day, t1.day, t0.strftime("%b"), t0.year)
    if t0.year == t1.year:
        return "%d %s - %d %s %d" % (t0.day, t0.strftime("%b"), t1.day, t1.strftime("%b"), t0.year)
    return "%d %s %d - %d %s %d" % (t0.day, t0.strftime("%b"), t0.year, t1.day, t1.strftime("%b"), t1.year)


def chapter_label(cfg, level, clips):
    t0, t1 = clips[0].t, clips[-1].t
    if level == "year":
        if cfg.memory_mode == "on_this_day":
            ago = datetime.now().year - t0.year
            return "%d - %s" % (t0.year, "1 year ago" if ago == 1 else "%d years ago" % ago)
        return str(t0.year)
    if level == "month":
        return t0.strftime("%B %Y")
    if level == "season":
        idx, yr = season_key(clips[0], cfg.hemisphere)
        return "%s %d" % (["Winter", "Spring", "Summer", "Autumn"][idx], yr)
    places = Counter(c.place for c in clips if c.place)
    if places:
        return "%s - %s" % (places.most_common(1)[0][0], t0.strftime("%b %Y"))
    return date_range_text(t0, t1)


def plan_chapters(cfg, chosen):
    """Return chapter captions and the chosen level. Event labels are rendered per clip."""
    mode = cfg.chapters
    if mode in ("none", "") or not chosen:
        return {}, None
    if cfg.order != "chronological":
        return ({}, "event") if mode == "event" else ({}, None)
    if cfg.memory_mode == "on_this_day" and mode == "auto":
        mode = "year"
    levels = ["event", "month", "season", "year"] if mode == "auto" else [mode]
    for lv in levels:
        if lv not in ("event", "month", "season", "year"):
            continue
        groups = chapter_groups(cfg, chosen, lv)
        if mode == "auto" and not (2 <= len(groups) <= cfg.max_chapters and len(groups) <= len(chosen) // 2):
            continue
        if len(groups) < 2 and mode not in ("year", "event"):
            continue
        return {g[0]: chapter_label(cfg, lv, [chosen[i] for i in g]) for g in groups}, lv
    return {}, None


# ---------------------------------------------------------------- render
def ff(cfg, args):
    check_cancelled()
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-threads", str(cfg.threads)] + args
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    while True:
        try:
            _, stderr = p.communicate(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if JOB_CANCEL.is_set():
                p.terminate()
                try:
                    p.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.communicate()
                raise JobCancelled("Job cancelled.")
    if p.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + stderr[-800:])


def enc_args(cfg):
    return ["-c:v", "libx264", "-preset", cfg.preset_x264, "-crf", str(cfg.crf), "-pix_fmt", "yuv420p",
            "-r", str(cfg.fps), "-video_track_timescale", "12800", "-an"]


def fade_chain(cfg, secs):
    if cfg.transition != "fade" or secs < 1.2:
        return ""
    return ",fade=t=in:st=0:d=0.35,fade=t=out:st=%.2f:d=0.35" % (secs - 0.35)


FONT_FALLBACK = "/usr/share/fonts/opentype/unifont/unifont.otf"  # wide coverage: Chinese, Japanese, Korean and more


def font(path, size, text=None):
    """The normal font, or the wide-coverage one when `text` has characters the normal font cannot draw."""
    try:
        f = ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()
    if text and os.path.exists(FONT_FALLBACK):
        notdef = bytes(f.getmask("\uffff"))
        if any(ch.strip() and bytes(f.getmask(ch)) == notdef for ch in text):
            try:
                return ImageFont.truetype(FONT_FALLBACK, size)
            except OSError:
                pass
    return f


def make_canvas(src, dst, cfg, box=None, scale=1.5):
    """Photo fitted onto a blurred copy of itself. Returns focus (fx, fy, bw, bh) when a face box is known."""
    cw, ch = int(cfg.width * scale) // 2 * 2, int(cfg.height * scale) // 2 * 2
    with Image.open(src) as raw:
        im = ImageOps.exif_transpose(raw).convert("RGB")
    small = ImageOps.fit(im, (cw // 8, ch // 8), RESAMPLE).filter(ImageFilter.GaussianBlur(4))
    bg = Image.blend(small.resize((cw, ch), Image.Resampling.BILINEAR), Image.new("RGB", (cw, ch), (0, 0, 0)), 0.25)
    fg = ImageOps.contain(im, (cw, ch), RESAMPLE)
    ox, oy = (cw - fg.width) // 2, (ch - fg.height) // 2
    bg.paste(fg, (ox, oy))
    bg.save(dst, "JPEG", quality=92)
    if not box:
        return None
    return ((ox + (box[0] + box[2]) / 2 * fg.width) / cw, (oy + (box[1] + box[3]) / 2 * fg.height) / ch,
            (box[2] - box[0]) * fg.width / cw, (box[3] - box[1]) * fg.height / ch)


def make_caption(cfg, text, dst):
    """Transparent full-frame PNG with a small lower-left caption pill."""
    w, h = cfg.width, cfg.height
    f = font(FONT_BOLD, max(18, min(w, h) // 20), text)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    box = d.textbbox((0, 0), text, font=f)
    tw, th, pad = box[2] - box[0], box[3] - box[1], max(10, h // 70)
    x, y = int(w * 0.05), int(h * 0.88) - th
    d.rounded_rectangle((x - pad * 1.5, y - pad, x + tw + pad * 1.5, y + th + pad * 1.6), radius=pad * 1.4,
                        fill=(0, 0, 0, 150))
    d.text((x - box[0], y - box[1]), text, font=f, fill=(255, 255, 255, 255))
    layer.save(dst, "PNG")


def make_name_label(cfg, text, dst):
    """Small name pill: bottom-right on landscape, top-left on vertical video (chapter captions use bottom-left)."""
    w, h = cfg.width, cfg.height
    d0 = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    size = max(16, min(w, h) // 24)
    f = font(FONT_BOLD, size, text)
    while d0.textbbox((0, 0), text, font=f)[2] > w * 0.5 and size > 12:
        size -= 2
        f = font(FONT_BOLD, size, text)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    box = d.textbbox((0, 0), text, font=f)
    tw, th, pad = box[2] - box[0], box[3] - box[1], max(8, h // 90)
    x = int(w * 0.05) + pad if w < h else int(w * 0.95) - tw - pad
    y = int(h * 0.07) if w < h else int(h * 0.88) - th
    d.rounded_rectangle((x - pad * 1.5, y - pad, x + tw + pad * 1.5, y + th + pad * 1.6), radius=pad * 1.4,
                        fill=(0, 0, 0, 140))
    d.text((x - box[0], y - box[1]), text, font=f, fill=(255, 255, 255, 255))
    layer.save(dst, "PNG")


def overlay_filters(overlays, label_in="v0"):
    """Chain PNG overlays (path, from, to) onto a labelled video stream; returns (filter text, extra -i args)."""
    fc, extra = "", []
    for k, (path, t0, t1) in enumerate(overlays):
        extra += ["-i", path]
        fc += ";[%s][%d:v]overlay=0:0:enable='between(t,%.2f,%.2f)'[v%d]" % (
            label_in if k == 0 else "v%d" % k, k + 1, t0, t1, k + 1)
    return fc + ";[v%d]format=yuv420p[v]" % len(overlays), extra


def render_still(cfg, canvas, out, secs, rng, zoom=None, focus=None, overlays=None):
    n = max(1, int(round(secs * cfg.fps)))
    if focus:
        fx, fy, bw, bh = focus
        zmax = max(0.03, min(cfg.face_zoom, 1.0 / (1.5 * max(bw, bh, 0.01)) - 1.0))
        zexpr = "1+%.4f*on/%d" % (zmax, n)
        xexpr = "max(0,min(iw-iw/zoom,%.4f*iw-iw/zoom/2))" % fx
        yexpr = "max(0,min(ih-ih/zoom,%.4f*ih-ih/zoom/2))" % fy
    else:
        z = cfg.zoom if zoom is None else zoom
        zexpr = ("1+%s*on/%d" % (z, n)) if rng.random() < 0.5 else ("1+%s-%s*on/%d" % (z, z, n))
        xexpr, yexpr = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    chain = ("zoompan=z='%s':x='%s':y='%s':d=%d:s=%dx%d:fps=%d"
             % (zexpr, xexpr, yexpr, n, cfg.width, cfg.height, cfg.fps)) + fade_chain(cfg, secs)
    if overlays:
        tail, extra = overlay_filters(overlays)
        args = ["-i", canvas] + extra + ["-filter_complex", "[0:v]%s[v0]%s" % (chain, tail), "-map", "[v]"]
    else:
        args = ["-i", canvas, "-vf", chain + ",format=yuv420p"]
    ff(cfg, args + ["-frames:v", str(n)] + enc_args(cfg) + [out])


def render_clip(cfg, src, out, start, secs, overlays=None):
    w, h = cfg.width, cfg.height
    base = ("[0:v]split=2[a][b];"
            "[a]scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,boxblur=20:2[bg];"
            "[b]scale=%d:%d:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=%d,setsar=1%s"
            % (w, h, w, h, w, h, cfg.fps, fade_chain(cfg, secs)))
    inputs = ["-ss", "%.2f" % start, "-i", src]
    if overlays:
        tail, extra = overlay_filters(overlays)
        fc = base + "[v0]" + tail
        inputs += extra
    else:
        fc = base + ",format=yuv420p[v]"
    ff(cfg, inputs + ["-t", "%.2f" % secs, "-filter_complex", fc, "-map", "[v]"] + enc_args(cfg) + [out])


def make_title(cfg, text, sub, dst):
    w, h = cfg.width * 3 // 2 // 2 * 2, cfg.height * 3 // 2 // 2 * 2
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    for y in range(h):
        k = y / h
        d.line([(0, y), (w, y)], fill=(int(18 + 22 * k), int(24 + 30 * k), int(48 + 50 * k)))

    def centered(txt, f, y, fill):
        box = d.textbbox((0, 0), txt, font=f)
        d.text(((w - (box[2] - box[0])) // 2, y), txt, font=f, fill=fill)

    big = font(FONT_BOLD, min(w, h) // 8, text)
    while d.textbbox((0, 0), text, font=big)[2] > w * 0.85 and big.size > 20:
        big = font(FONT_BOLD, big.size - 4, text)
    centered(text, big, h // 2 - big.size, (255, 255, 255))
    if sub:
        small = font(FONT_REG, min(w, h) // 14, sub)
        while d.textbbox((0, 0), sub, font=small)[2] > w * 0.85 and small.size > 16:
            small = font(FONT_REG, small.size - 2, sub)
        centered(sub, small, h // 2 + h // 14, (190, 200, 225))
    img.save(dst, "JPEG", quality=92)


def probe_duration(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                              "default=nw=1:nk=1", path], capture_output=True, text=True, timeout=60).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
               ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg"}


def safe_music_name(name):
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", os.path.basename(name or "").strip())
    ok = name.lower().endswith(MUSIC_EXT) and 0 < len(name) <= 120 and not name.startswith(".")
    return name if ok else None


def list_music(cfg):
    try:
        names = sorted(os.listdir(cfg.music_dir), key=str.lower)
    except OSError:
        return []
    return [{"name": n, "size": os.path.getsize(os.path.join(cfg.music_dir, n))}
            for n in names if n.lower().endswith(MUSIC_EXT) and os.path.isfile(os.path.join(cfg.music_dir, n))]


def pick_music(cfg):
    if cfg.music_file and cfg.music_file.lower() == "none":
        return None
    if cfg.music_file:
        for cand in (cfg.music_file, os.path.join(cfg.music_dir or "", os.path.basename(cfg.music_file))):
            if os.path.isfile(cand):
                return cand
        log("Chosen music file %r not found, using a random one" % cfg.music_file)
    if cfg.music_dir and os.path.isdir(cfg.music_dir):
        files = [os.path.join(cfg.music_dir, f) for f in os.listdir(cfg.music_dir) if f.lower().endswith(MUSIC_EXT)]
        if files:
            return random.choice(files)
    return None


def prune_films(cfg):
    """Keep only the newest KEEP_LAST_FILMS films (0 = keep everything)."""
    if cfg.keep_films <= 0:
        return
    try:
        films = sorted((n for n in os.listdir(cfg.output_dir) if n.endswith(".mp4")),
                       key=lambda n: os.path.getmtime(os.path.join(cfg.output_dir, n)), reverse=True)
    except OSError:
        return
    for n in films[cfg.keep_films:]:
        for q in (os.path.join(cfg.output_dir, n), os.path.join(cfg.output_dir, n[:-4] + ".json")):
            try:
                os.remove(q)
            except OSError:
                pass
        log("Removed old film %s (KEEP_LAST_FILMS=%d)" % (n, cfg.keep_films))


def music_bed(cfg, music, total, rng):
    """Audio filter graph and input options that place the song in the film."""
    delay = cfg.music_delay + (cfg.title_seconds if cfg.music_placement == "after_title" else 0)
    delay = min(max(0.0, delay), max(0.0, total - 1.0))
    heard = max(0.5, total - delay)
    dur, start = probe_duration(music), max(0.0, cfg.music_start)
    if cfg.music_placement == "random" and dur > 1:
        # a long song can start anywhere that still covers the film; a short looping one anywhere in its first 3/4
        room = (dur - heard) if dur > heard else (dur * 0.75 if cfg.music_loop else 0.0)
        start = rng.uniform(0, max(0.0, room))
    if dur and start >= dur - 1:
        start = 0.0  # asked to start past the end of the song
    fin, fout = min(cfg.music_fade_in, heard / 2), min(cfg.music_fade_out, heard / 2)
    chain = []
    if start > 0:
        chain.append("atrim=start=%.3f,asetpts=PTS-STARTPTS" % start)
    if abs(cfg.music_volume - 100) > 0.01:
        chain.append("volume=%.3f" % (cfg.music_volume / 100.0))
    if delay > 0:
        chain.append("adelay=%d:all=1" % int(delay * 1000))
    if fin > 0:
        chain.append("afade=t=in:st=%.2f:d=%.2f" % (delay, fin))
    if fout > 0:
        chain.append("afade=t=out:st=%.2f:d=%.2f" % (max(0.0, total - fout), fout))
    if delay > 0:
        chain.append("aresample=async=1:first_pts=0")  # fill the gap with real silence so every player agrees
    opts = ["-stream_loop", "-1"] if cfg.music_loop else []
    return opts, "[1:a]%s[a]" % (",".join(chain) or "anull"), delay, start


def period_label(cfg, chosen):
    if cfg.memory_mode == "on_this_day":
        return "This week in history - %s" % datetime.now().strftime("%b %d")
    years = sorted({c.t.year for c in chosen})
    if not years:
        return ""
    return str(years[0]) if len(years) == 1 else "%d - %d" % (years[0], years[-1])


def clip_names(cfg, c, pids, names):
    """Names of the chosen people who appear in this clip, or '' when unknown."""
    if len(pids) == 1:
        ids = list(pids)
    else:
        present = getattr(c, "present", None)
        ids = [p for p in pids if present and p in present]
    got = [names[pids.index(p)] for p in ids]
    return ", ".join(got) if len(got) <= 3 else "%s +%d" % (", ".join(got[:3]), len(got) - 3)


def render_all(cfg, api, chosen, names, rng, work, captions, pids, clip_captions=None, chapter_level=None):
    segs, total, rendered, carry = [], 0.0, [], None
    clip_captions = clip_captions or {}
    want_full = cfg.photo_quality == "fullsize" or (cfg.photo_quality == "auto" and cfg.width >= 1600)
    full_noted = False
    title_names = cfg.name_labels in ("title", "both")
    clip_labels = cfg.name_labels in ("clips", "both")

    def add(path, secs):
        nonlocal total
        segs.append(path)
        total += secs

    person_title = memory_title(names, cfg)
    label = period_label(cfg, chosen)
    if cfg.title_seconds > 0:
        tp, tc, ts = [os.path.join(work, n) for n in ("title.jpg", "title_c.jpg", "seg_title.mp4")]
        if cfg.title:
            make_title(cfg, cfg.title, "", tp)
        elif title_names or not names:
            make_title(cfg, person_title, label, tp)
        else:
            make_title(cfg, label or "Memories", "", tp)
        make_canvas(tp, tc, cfg)
        render_still(cfg, tc, ts, cfg.title_seconds, rng, zoom=0.04)
        add(ts, cfg.title_seconds)

    for i, c in enumerate(chosen):
        check_cancelled()
        seg = os.path.join(work, "seg_%03d.mp4" % i)
        chapter_lab = (chapter_label(cfg, "event", [c]) if chapter_level == "event"
                       else captions.get(i) or carry)
        cap, lab = None, clip_captions.get(c.id) or chapter_lab
        ov = []
        if lab:
            cap = os.path.join(work, "cap_%03d.png" % i)
            make_caption(cfg, lab, cap)
            ov.append((cap, 0.4, 0.4 + cfg.chapter_seconds))

        def name_overlay(secs, i=i, c=c):
            text = clip_names(cfg, c, pids, names) if clip_labels else ""
            if not text:
                return []
            c.label = text
            path = os.path.join(work, "name_%03d.png" % i)
            make_name_label(cfg, text, path)
            return [(path, 0.3, max(0.8, secs - 0.3))]
        try:
            if c.kind == "IMAGE":
                canvas = os.path.join(work, "canvas_%03d.jpg" % i)
                source = c.preview_path
                if want_full:
                    big = os.path.join(work, "full_%03d.jpg" % i)
                    try:
                        api.fullsize(c.id, big)
                        source = big
                        if not full_noted:
                            log("Using full-size photos (PHOTO_QUALITY=%s)" % cfg.photo_quality)
                            full_noted = True
                    except JobCancelled:
                        raise
                    except Exception as e:
                        want_full = False
                        log("Full-size photos are not available (%s). Using Immich previews instead." % e)
                focus = make_canvas(source, canvas, cfg, c.box if cfg.face_aware else None)
                if source != c.preview_path:
                    os.remove(source)
                render_still(cfg, canvas, seg, cfg.photo_seconds, rng, focus=focus,
                             overlays=ov + name_overlay(cfg.photo_seconds))
                os.remove(canvas)
                add(seg, cfg.photo_seconds)
                rendered.append(c)
                carry = None
            else:
                src = os.path.join(work, "src_%03d.mp4" % i)
                if not api.download_video(c.id, src, cfg.max_video_mb):
                    log("  [%d/%d] video %s unavailable, skipped" % (i + 1, len(chosen), c.id[:8]))
                    carry = chapter_lab
                    continue
                real = probe_duration(src) or c.duration
                if real < 0.5:
                    raise RuntimeError("video has no usable length")
                secs = min(cfg.video_seconds, real)
                start = rng.uniform(0, max(0.0, real - secs))
                render_clip(cfg, src, seg, start, secs, overlays=ov + name_overlay(secs))
                os.remove(src)
                add(seg, secs)
                rendered.append(c)
                carry = None
        except JobCancelled:
            raise
        except Exception as e:
            log("  [%d/%d] %s %s failed: %s" % (i + 1, len(chosen), c.kind.lower(), c.id[:8], e))
            carry = chapter_lab
            continue
        if (i + 1) % 10 == 0 or i + 1 == len(chosen):
            log("  rendered %d/%d clips" % (i + 1, len(chosen)))

    if not segs:
        raise UserError("no clips rendered")
    listing = os.path.join(work, "list.txt")
    with open(listing, "w") as f:
        for s in segs:
            f.write("file '%s'\n" % s)
    safe_names = names[:3] + (["plus%d" % (len(names) - 3)] if len(names) > 3 else [])
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", "+".join(safe_names) if safe_names else person_title)
    safe = safe[:80].rstrip("_") or "memories"
    tag = "on-this-day" if cfg.memory_mode == "on_this_day" else (re.sub(r"[^0-9A-Za-z]+", "-", period_label(cfg, chosen)).strip("-") or "memories")
    out = os.path.join(cfg.output_dir, "%s_%s_%s.mp4" % (safe, tag, datetime.now().strftime("%Y%m%d-%H%M%S")))
    os.makedirs(cfg.output_dir, exist_ok=True)

    music = pick_music(cfg)
    args = ["-f", "concat", "-safe", "0", "-i", listing]
    if music:
        opts, graph, delay, start = music_bed(cfg, music, total, rng)
        log("Music: %s (song starts at %s, enters %.1fs into the film, volume %d%%%s)" % (
            os.path.basename(music), "%d:%02d" % divmod(int(start), 60), delay, round(cfg.music_volume),
            "" if cfg.music_loop else ", no loop"))
        args += opts + ["-i", music, "-filter_complex", graph, "-map", "0:v", "-map", "[a]", "-c:v", "copy",
                        "-c:a", "aac", "-b:a", "192k", "-t", "%.2f" % total]
    else:
        log("Music is turned off for this film" if (cfg.music_file or "").lower() == "none"
            else "No music found (upload some on the web page, or put .mp3/.m4a files in %s)" % cfg.music_dir)
        args += ["-map", "0:v", "-c:v", "copy"]
    partial = out + ".part"
    final = ["-movflags", "+faststart", "-f", "mp4", partial]
    try:
        try:
            ff(cfg, args + final)
        except RuntimeError:
            if not music:
                raise
            log("The music file %s could not be used. Rendering this film without music." % os.path.basename(music))
            ff(cfg, ["-f", "concat", "-safe", "0", "-i", listing, "-map", "0:v", "-c:v", "copy"] + final)
        check_cancelled()
        os.replace(partial, out)
    except Exception:
        if os.path.exists(partial):
            os.remove(partial)
        raise
    return out, total, rendered


# ---------------------------------------------------------- notifications
def notify(cfg, event, title, text, info=None, video=None):
    """Send to every configured channel. Returns (channels that worked, error messages)."""
    if event != "test" and event not in cfg.notify_on:
        return [], []
    info, sent, errors = info or {}, [], []

    def attempt(name, fn):
        try:
            fn()
            sent.append(name)
        except Exception as e:
            errors.append("%s: %s" % (name, e))
            log("Notification failed (%s): %s" % (name, e))

    def send_ntfy():
        h = {"Title": title.encode("utf-8"), "Tags": "movie_camera" if event != "failure" else "warning"}
        if cfg.ntfy_token:
            h["Authorization"] = "Bearer " + cfg.ntfy_token
        if cfg.public_url and info.get("file"):
            h["Click"] = cfg.public_url.rstrip("/") + "/films/" + os.path.basename(info["file"])
        requests.post(cfg.ntfy_url, data=text.encode("utf-8"), headers=h, timeout=20).raise_for_status()

    def send_telegram():
        base = "%s/bot%s" % (cfg.tg_api.rstrip("/"), cfg.tg_token)
        if cfg.tg_video and video and os.path.getsize(video) <= 49 * 1048576:
            with open(video, "rb") as f:
                requests.post(base + "/sendVideo", data={"chat_id": cfg.tg_chat, "caption": title + "\n" + text},
                              files={"video": f}, timeout=300).raise_for_status()
        else:
            requests.post(base + "/sendMessage", json={"chat_id": cfg.tg_chat, "text": title + "\n" + text},
                          timeout=20).raise_for_status()

    def send_webhook():
        requests.post(cfg.webhook_url, json=dict(info, event=event, title=title, message=text),
                      timeout=20).raise_for_status()

    if cfg.ntfy_url:
        attempt("ntfy", send_ntfy)
    if cfg.tg_token and cfg.tg_chat:
        attempt("Telegram", send_telegram)
    if cfg.webhook_url:
        attempt("webhook", send_webhook)
    return sent, errors


# ------------------------------------------------------------------- main
def dedupe(ids, names):
    seen, out_i, out_n = set(), [], []
    for i, n in zip(ids, names):
        if i not in seen:
            seen.add(i)
            out_i.append(i)
            out_n.append(n)
    return out_i, out_n


def resolve_people(cfg, api):
    names_in = [x.strip() for x in (cfg.person_name or "").split(",") if x.strip()]
    ids_in = [x.strip() for x in (cfg.person_id or "").split(",") if x.strip()]
    if len(ids_in) > MAX_PEOPLE or len(names_in) > MAX_PEOPLE:
        log("Only the first %d people are used." % MAX_PEOPLE)
    if ids_in:
        ids_in = ids_in[:MAX_PEOPLE]
        return dedupe(ids_in, names_in[:len(ids_in)] if len(names_in) >= len(ids_in) else ids_in)
    if not names_in:
        if cfg.cities or cfg.states:
            return [], []
        raise UserError("Set PERSON_NAME (or PERSON_ID). Use LIST_PEOPLE=true to list people.")
    ids, names = [], []
    for nm in names_in[:MAX_PEOPLE]:
        found = api.find_person(nm)
        if not found:
            raise UserError("No person named %r found (LIST_PEOPLE=true shows names)." % nm)
        if len(found) > 1:
            raise UserError("Several people match %r; set PERSON_ID to one of: %s" % (nm, ", ".join(
                "%s (%s)" % (p.get("name") or "unnamed", p["id"]) for p in found)))
        ids.append(found[0]["id"])
        names.append(found[0].get("name") or nm)
    return dedupe(ids, names)


def validate_cfg(cfg):
    if cfg.year and not re.fullmatch(r"\d{4}", cfg.year):
        raise UserError("YEAR must be a 4-digit year, e.g. 2024.")
    for nm, v in (("DATE_FROM", cfg.date_from), ("DATE_TO", cfg.date_to)):
        if v:
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                raise UserError("%s must look like 2024-06-30." % nm)
    if cfg.date_from and cfg.date_to and cfg.date_from > cfg.date_to:
        raise UserError("DATE_FROM is later than DATE_TO.")
    for nm, v, ok in (("SAMPLE_MODE", cfg.sample_mode, ("spread", "random", "even", "coverage")),
                      ("PEOPLE_MODE", cfg.people_mode, ("together", "any")),
                      ("MEMORY_MODE", cfg.memory_mode, ("range", "on_this_day")),
                      ("ORDER", cfg.order, ("chronological", "shuffle")),
                      ("TRANSITION", cfg.transition, ("fade", "cut")),
                      ("NAME_LABELS", cfg.name_labels, ("off", "title", "clips", "both")),
                      ("MUSIC_PLACEMENT", cfg.music_placement, ("start", "after_title", "random")),
                      ("PHOTO_QUALITY", cfg.photo_quality, ("auto", "preview", "fullsize"))):
        if v not in ok:
            raise UserError("%s must be one of: %s (got %r)." % (nm, ", ".join(ok), v))
    if not (0 <= cfg.preview_extra <= 300):
        raise UserError("PREVIEW_EXTRA_PERCENT must be between 0 and 300.")
    if not (0 <= cfg.group_percent <= 100):
        raise UserError("GROUP_MIN_PERCENT must be between 0 and 100.")
    if cfg.photo_seconds <= 0 or cfg.video_seconds <= 0 or cfg.target_seconds <= 0:
        raise UserError("TARGET_SECONDS, PHOTO_SECONDS and VIDEO_CLIP_SECONDS must be above 0.")
    if cfg.width < 160 or cfg.height < 160:
        raise UserError("WIDTH and HEIGHT must be at least 160.")
    if cfg.run_at and not re.fullmatch(r"\d{1,2}:\d{2}", cfg.run_at):
        raise UserError("RUN_AT must look like 07:30.")


def explain_error(e):
    """Turn network/API exceptions into something a person can act on."""
    if isinstance(e, UserError):
        return str(e)
    if isinstance(e, requests.HTTPError) and e.response is not None:
        code = e.response.status_code
        msg = "Immich answered HTTP %d for %s" % (code, e.response.url.split("/api/")[-1].split("?")[0])
        if code in (401, 403):
            msg += ". Check IMMICH_API_KEY and that the key has the permissions this needs."
        return msg
    if isinstance(e, requests.exceptions.RetryError):
        return "Immich kept answering with server errors (HTTP 5xx). Check its logs, then try again."
    if isinstance(e, requests.ConnectionError):
        return "Cannot reach Immich. Check IMMICH_URL (it must be reachable from inside the container)."
    if isinstance(e, requests.Timeout):
        return "Immich took too long to answer."
    return repr(e)


TOKEN_RE = re.compile(r"[0-9a-f]{12}")


def preview_dir(cfg):
    return os.path.join(cfg.data_dir, "previews")


def load_preview(cfg, token):
    if not TOKEN_RE.fullmatch(token or ""):
        raise UserError("That preview is not valid. Run Preview selection again.")
    data = load_json(os.path.join(preview_dir(cfg), token + ".json"), None)
    if not data:
        raise UserError("That preview has expired. Run Preview selection again.")
    return data


def clip_seconds(cfg, c):
    return cfg.photo_seconds if c.kind == "IMAGE" else min(cfg.video_seconds, c.duration or cfg.video_seconds)


def preview_item(cfg, c):
    return {"id": c.id, "kind": c.kind, "taken": c.t.isoformat(), "duration": round(c.duration, 1),
            "place": c.place, "city": c.city, "state": c.state, "country": c.country, "fav": c.fav, "hits": c.hits,
            "group": c.group, "sharp": None if c.sharp is None else round(c.sharp, 1),
            "face_frac": c.face_frac, "box": list(c.box) if c.box else None,
            "present": sorted(c.present) if getattr(c, "present", None) is not None else None,
            "spare": c.spare, "secs": round(clip_seconds(cfg, c), 2),
            "hash": None if c.hash is None else "%016x" % c.hash}


def extend_preview(cfg, api, session):
    """Add more spare candidates to an existing preview without disturbing what is already there."""
    validate_cfg(cfg)
    api.visibility = None if cfg.include_archived else "timeline"
    pids = session["person_ids"]
    existing = {it["id"] for it in session["items"]}
    hist, hkey = load_json(hist_path(cfg), {}), history_key(pids, cfg)
    used = (set(hist.get(hkey, {})) if cfg.avoid_reuse else set()) | existing
    rejected = load_rejected(cfg, api)
    work = os.path.join(cfg.data_dir, "work_preview")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        chosen, _, _ = select_all(cfg, api, pids, random.Random(random.SystemRandom().randrange(1 << 30)),
                                  work, used, rejected)
        gap = cfg.min_gap_minutes * 60
        ex_times = [datetime.fromisoformat(it["taken"]) for it in session["items"]]
        ex_hashes = [int(it["hash"], 16) for it in session["items"] if it.get("hash")]
        fresh = []
        for c in chosen:  # drop anything that is a near-duplicate of a clip already on offer
            if any(abs((c.t - t).total_seconds()) < gap for t in ex_times):
                continue
            if c.hash is not None and any(hamming(c.hash, h) <= cfg.phash_distance for h in ex_hashes):
                continue
            fresh.append(c)
        if not fresh:
            raise UserError("No more suitable candidates were found for this selection.")
        for c in fresh:
            c.spare = True
        session["items"] = sorted(session["items"] + [preview_item(cfg, c) for c in fresh], key=lambda it: it["taken"])
        save_json(os.path.join(preview_dir(cfg), session["token"] + ".json"), session)
        log("Added %d more candidates (now %d in total)." % (len(fresh), len(session["items"])))
        return {"ok": True, "preview": session["token"], "added": len(fresh)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def make_preview(cfg, api):
    """Pick the film's clips plus extra candidates and save them for manual review. Renders nothing."""
    validate_cfg(cfg)
    api.visibility = None if cfg.include_archived else "timeline"
    pids, names = resolve_people(cfg, api)
    need = group_need(cfg, len(pids))
    log("Preview for: %s%s" % (memory_title(names, cfg), "" if len(pids) <= 1 else
        " - clips need at least %d of these %d people" % (need, len(pids))))
    seed = int(cfg.seed) if cfg.seed else random.SystemRandom().randrange(1 << 30)
    rng = random.Random(seed)
    hist, hkey = load_json(hist_path(cfg), {}), history_key(pids, cfg)
    used = set(hist.get(hkey, {})) if cfg.avoid_reuse else set()
    rejected = load_rejected(cfg, api)
    work = os.path.join(cfg.data_dir, "work_preview")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    extra = cfg.preview_extra / 100.0
    try:
        chosen, secs, budget = select_all(cfg, api, pids, rng, work, used, rejected, extra)
        if used and cfg.reset_when_exhausted and secs < 0.75 * budget:
            log("Not enough unused media (%.0fs of %.0fs). Ignoring history for this preview." % (secs, budget))
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work)
            chosen, secs, budget = select_all(cfg, api, pids, rng, work, set(), rejected, extra)
        if not chosen:
            raise UserError("Nothing to preview: no matching photos/videos after filtering.")
        chosen.sort(key=lambda c: c.t)  # the review grid is always in date order; ORDER applies when rendering
        items = [preview_item(cfg, c) for c in chosen]
        token = "%012x" % random.SystemRandom().randrange(1 << 48)
        session = {"token": token, "created": datetime.now(timezone.utc).isoformat(), "people": names,
                   "city": cfg.cities, "state": cfg.states,
                   "person_ids": pids, "need": need, "seed": seed, "extra_percent": cfg.preview_extra,
                   "main": sum(1 for it in items if not it["spare"]), "target_seconds": round(secs, 1),
                   "title_seconds": cfg.title_seconds, "photo_seconds": cfg.photo_seconds,
                   "video_seconds": cfg.video_seconds, "params": dict(cfg.o), "items": items}
        save_json(os.path.join(preview_dir(cfg), token + ".json"), session)
        old = sorted((n for n in os.listdir(preview_dir(cfg)) if n.endswith(".json")),
                     key=lambda n: os.path.getmtime(os.path.join(preview_dir(cfg), n)), reverse=True)
        for n in old[5:]:  # keep the last five previews
            os.remove(os.path.join(preview_dir(cfg), n))
        log("Preview ready: %d candidates (%d suggested for the film, %d spares)." % (
            len(items), session["main"], len(items) - session["main"]))
        return {"ok": True, "preview": token, "items": len(items), "main": session["main"]}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def clips_from_session(cfg, api, session, ids, work):
    """Rebuild candidate clips for the photos and videos the user ticked in the review."""
    wanted, items, out = set(ids), session["items"], []
    for it in items:
        if it["id"] not in wanted:
            continue
        stamp = {"id": it["id"], "localDateTime": it["taken"], "isFavorite": it["fav"], "duplicateId": it.get("group"),
                 "duration": "0:00:%06.3f" % (it.get("duration") or 0) if it["kind"] == "VIDEO" else "0:00:00.000",
                 "exifInfo": {"city": it.get("city"), "state": it.get("state"), "country": it.get("country")}}
        c = Cand(stamp, it["kind"])
        c.hits = it.get("hits") or 1
        c.share = c.hits / float(max(1, len(session["person_ids"])))
        c.sharp, c.face_frac = it.get("sharp"), it.get("face_frac")
        c.box = tuple(it["box"]) if it.get("box") else None
        c.present = set(it["present"]) if it.get("present") is not None else None
        if c.kind == "IMAGE":
            try:
                path = os.path.join(work, "p_%s.jpg" % c.id)
                with open(path, "wb") as f:
                    f.write(api.preview(c.id))
                c.preview_path = path
            except Exception as e:
                log("  could not load %s, skipped: %s" % (c.id[:8], explain_error(e)))
                continue
        out.append(c)
    if cfg.order == "shuffle":
        random.shuffle(out)
    else:
        out.sort(key=lambda c: c.t)
    return out


def run_once(cfg, api, picked=None):
    check_cancelled()
    validate_cfg(cfg)
    api.visibility = None if cfg.include_archived else "timeline"
    pids, names = resolve_people(cfg, api)
    need = group_need(cfg, len(pids))
    if names:
        log("People: %s (%s)%s" % (", ".join(names), ", ".join(pids), "" if len(pids) == 1 else
            " - clips need at least %d of these %d people (%d%%)" % (
                need, len(pids), round(100.0 * need / len(pids)))))
    else:
        log("Location: %s" % memory_title(names, cfg))
    seed = int(cfg.seed) if cfg.seed else random.SystemRandom().randrange(1 << 30)
    rng = random.Random(seed)
    log("Seed: %d (set SEED=%d to reproduce this selection)" % (seed, seed))

    hist, hkey = load_json(hist_path(cfg), {}), history_key(pids, cfg)
    used = set(hist.get(hkey, {})) if cfg.avoid_reuse else set()
    rejected = load_rejected(cfg, api)
    work = os.path.join(cfg.data_dir, "work")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        if picked:
            session, ids = picked[:2]
            clip_captions = picked[2] if len(picked) > 2 else {}
            check_cancelled()
            chosen = clips_from_session(cfg, api, session, ids, work)
            secs = sum(clip_seconds(cfg, c) for c in chosen)
            log("Using your selection: %d of the %d previewed clips." % (len(chosen), len(session["items"])))
        else:
            clip_captions = {}
            chosen, secs, budget = select_all(cfg, api, pids, rng, work, used, rejected)
            if used and cfg.reset_when_exhausted and secs < 0.75 * budget:
                log("Not enough unused media (%.0fs of %.0fs). Resetting history and retrying." % (secs, budget))
                hist.pop(hkey, None)
                shutil.rmtree(work, ignore_errors=True)
                os.makedirs(work)
                chosen, secs, budget = select_all(cfg, api, pids, rng, work, set(), rejected)
        if not chosen:
            raise UserError("Nothing to render: no matching photos/videos after filtering.")
        if cfg.chapters == "none":
            clip_captions = {}
        n_v = sum(1 for c in chosen if c.kind == "VIDEO")
        captions, chapter_level = plan_chapters(cfg, chosen)
        log("Selected %d clips (%d photos, %d videos), about %.0fs of footage%s"
            % (len(chosen), len(chosen) - n_v, n_v, secs, ", %d chapters" % len(captions) if captions else ""))
        if cfg.dry_run:
            for i, c in enumerate(chosen):
                match = "people=%d/%d" % (c.hits, len(pids)) if pids else \
                    "location=%s" % (c.place or location_title(cfg))
                chapter_caption = clip_captions.get(c.id) or (
                    chapter_label(cfg, "event", [c]) if chapter_level == "event" else captions.get(i))
                log("  %s  %-5s  %s  %s sharp=%s face=%s%s%s" % (
                    c.t.strftime("%Y-%m-%d %H:%M"), c.kind, c.id, match,
                    "-" if c.sharp is None else "%.0f" % c.sharp,
                    "-" if c.face_frac is None else "%.2f" % c.face_frac,
                    "  fav" if c.fav else "",
                    "  [chapter: %s]" % chapter_caption if chapter_caption else ""))
            log("DRY_RUN: nothing rendered, history not updated.")
            return {"ok": True, "dry_run": True, "clips": len(chosen)}
        out, total, chosen = render_all(
            cfg, api, chosen, names, rng, work, captions, pids, clip_captions, chapter_level)
        log("Done: %s (%.0fs, %.1f MB)" % (out, total, os.path.getsize(out) / 1048576))

        manifest = {"people": names, "person_ids": pids, "city": cfg.cities, "state": cfg.states,
                    "group_need": need, "seed": seed, "seconds": round(total, 1),
                    "created": datetime.now(timezone.utc).isoformat(), "memory_mode": cfg.memory_mode,
                    "chapters": list(captions.values()),
                    "assets": [{"id": c.id, "type": c.kind, "taken": c.t.isoformat(), "place": c.place,
                                "favorite": c.fav, "members": c.hits, "label": getattr(c, "label", None),
                                "chapter_caption": clip_captions.get(c.id) or
                                (chapter_label(cfg, "event", [c]) if chapter_level == "event" else None),
                                "sharpness": None if c.sharp is None else round(c.sharp, 1)}
                               for c in chosen]}
        save_json(out[:-4] + ".json", manifest)
        if cfg.output_uid:
            for p in (out, out[:-4] + ".json"):
                os.chown(p, int(cfg.output_uid), int(cfg.output_gid or cfg.output_uid))
        stamp = datetime.now(timezone.utc).isoformat()
        hist.setdefault(hkey, {}).update({c.id: stamp for c in chosen})
        save_json(hist_path(cfg), hist)

        new_id, warn = None, ""
        if cfg.upload:
            try:
                new_id = api.upload_file(out, datetime.now(timezone.utc))
                log("Uploaded to Immich as asset %s" % new_id)
                if cfg.upload_album and new_id:
                    api.add_to_album(cfg.upload_album, new_id)
                    log("Added to album %s" % cfg.upload_album)
            except Exception as e:
                warn = " (upload to Immich failed: %s)" % explain_error(e)
                log("Film is saved, but the upload to Immich failed: %s" % explain_error(e))
        prune_films(cfg)
        info = {"ok": True, "file": out, "seconds": round(total), "clips": len(chosen),
                "people": names, "city": cfg.cities, "state": cfg.states, "uploaded_asset_id": new_id}
        notify(cfg, "success", "Memory ready: " + memory_title(names, cfg),
               "%d clips, %ds. %s%s" % (len(chosen), round(total), os.path.basename(out), warn), info, out)
        return info
    finally:
        shutil.rmtree(work, ignore_errors=True)


JOB = {"lock": threading.Lock(), "state_lock": threading.Lock(), "running": False, "result": None,
       "started": None, "stage": "Ready", "status": "idle", "status_path": None,
       "last_persist": 0.0, "persist_error_logged": False}


def persist_job_status(force=False):
    path = JOB.get("status_path")
    if not path:
        return ""
    now = time.monotonic()
    if not force and (not JOB["running"] or now - JOB["last_persist"] < 2):
        return ""
    payload = {"running": JOB["running"], "status": JOB["status"], "stage": JOB["stage"],
               "started": JOB["started"], "result": JOB["result"], "updated": datetime.now(timezone.utc).isoformat()}
    try:
        with JOB["state_lock"]:
            save_json(path, payload)
            os.chmod(path, 0o600)
            JOB["last_persist"] = now
    except OSError as e:
        return str(e)
    return ""


def initialize_job_status(cfg):
    JOB["status_path"] = os.path.join(cfg.data_dir, "job-status.json")
    previous = load_json(JOB["status_path"], {})
    if previous.get("running"):
        JOB["status"] = "interrupted"
        JOB["stage"] = "Interrupted while: " + str(previous.get("stage") or "working")
        JOB["result"] = {"ok": False, "interrupted": True,
                         "error": "The previous job was interrupted by a container restart."}
        log(JOB["result"]["error"])
    elif previous:
        JOB["status"] = previous.get("status", "idle")
        JOB["stage"] = previous.get("stage", "Ready")
        JOB["result"] = previous.get("result")
        JOB["started"] = previous.get("started")
    error = persist_job_status(force=True)
    if error:
        log("WARNING: could not persist job status: " + error)


def run_job(overrides=None, strict=False, mode="film", picked=None):
    """Run one generation. Only one at a time. Returns the result dict (never raises unless strict)."""
    if not JOB["lock"].acquire(blocking=False):
        raise RuntimeError("busy")
    JOB_CANCEL.clear()
    JOB.update(running=True, result=None, started=time.time(), stage="Starting",
               status="running", persist_error_logged=False)
    error = persist_job_status(force=True)
    if error:
        JOB["persist_error_logged"] = True
        log("WARNING: could not persist job status: " + error)
    cfg = None
    res = None
    try:
        try:
            cfg = Cfg(overrides)
        except ValueError as e:
            raise UserError("A setting that should be a number is not: %s" % e)
        if not cfg.url or not cfg.key:
            raise UserError("IMMICH_URL and IMMICH_API_KEY are required.")
        client = Immich(cfg.url, cfg.key)
        if mode == "preview":
            res = make_preview(cfg, client)
        elif mode == "more":
            res = extend_preview(cfg, client, picked)
        else:
            res = run_once(cfg, client, picked)
    except Exception as e:
        if isinstance(e, JobCancelled):
            msg = str(e)
            log("Job cancelled.")
            res = {"ok": False, "cancelled": True, "error": msg}
        else:
            msg = explain_error(e)
            log("%s failed: %s" % ("Run" if mode == "film" else "Preview", msg))
            res = {"ok": False, "error": msg}
            if cfg and mode == "film":
                notify(cfg, "failure", "Memory generation failed", msg, res)
        if strict:
            raise
    finally:
        JOB["result"] = res or {"ok": False, "error": "Job ended without a result."}
        JOB["running"] = False
        JOB["status"] = ("cancelled" if JOB["result"].get("cancelled") else
                         "succeeded" if JOB["result"].get("ok") else "failed")
        JOB["stage"] = "Cancelled" if JOB["result"].get("cancelled") else "Finished"
        JOB_CANCEL.clear()
        error = persist_job_status(force=True)
        if error and not JOB.get("persist_error_logged"):
            warning = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + \
                " WARNING: could not persist job status: " + error
            LOGBUF.append(warning)
            print(warning, flush=True)
        JOB["lock"].release()
    return res


def next_delay(cfg, first):
    if cfg.run_at:
        hh, mm = [int(x) for x in cfg.run_at.split(":")[:2]]
        now = datetime.now()
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()
    return 0 if first else cfg.interval_hours * 3600


POLL = 30  # seconds between schedule re-checks, so a change made on the web page applies quickly


def scheduler_loop(first_immediately):
    first = first_immediately
    while True:
        try:
            cfg = Cfg()
        except ValueError:
            time.sleep(POLL)
            continue
        if not (cfg.run_at or cfg.interval_hours > 0):
            time.sleep(POLL)
            continue
        sig, delay, changed = (cfg.run_at, cfg.interval_hours), next_delay(cfg, first), False
        first = False
        if delay > 0:
            log("Next scheduled run in %.1f hours" % (delay / 3600))
            end = time.time() + delay
            while time.time() < end:
                time.sleep(min(POLL, max(0.0, end - time.time())))
                try:
                    now = Cfg()
                except ValueError:
                    continue
                if (now.run_at, now.interval_hours) != sig:
                    changed = True
                    break
            if changed:
                log("Schedule changed, recalculating")
                continue
        try:
            run_job({})
        except RuntimeError:
            log("Scheduled run skipped: another job is running")


# ------------------------------------------------- settings editable on the web page
SAVED = {}  # values saved from the web page; they beat the environment and live in settings.json
ENV_ONLY = {"RUN_MODE", "WEB_PORT", "WEB_PASSWORD", "TZ", "DATA_DIR", "OUTPUT_DIR", "MUSIC_DIR",
            "LIST_PEOPLE", "OUTPUT_UID", "OUTPUT_GID", "RESET_SAVED_SETTINGS"}
G_CONN, G_PEOPLE, G_TIME = "Connection", "People", "Timeframe"
G_FORMAT, G_ENC, G_SAMPLE = "Format and length", "Video encoding, zoom and music", "Random sample and duplicates"
G_QUAL, G_EXCL, G_NOTE = "Quality", "Exclusions", "Notifications"
G_DELIV, G_PERF, G_CONT = "Delivery and schedule", "Performance and limits", "Container (change in Dockhand)"
SEL_TRANS, SEL_CHAP = ["", "fade", "cut"], ["", "auto", "none", "year", "season", "month", "event"]
SEL_X264 = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"]
INT_KEYS = {"PREVIEW_EXTRA_PERCENT", "KEEP_LAST_FILMS", "GROUP_MIN_PERCENT", "LAST_DAYS", "ON_THIS_DAY_WINDOW", "YEARS_BACK", "MAX_CANDIDATES", "SAMPLE_SIZE", "WIDTH", "HEIGHT",
            "FPS", "MAX_CHAPTERS", "PHASH_DISTANCE", "FFMPEG_THREADS", "MAX_UPLOAD_MB", "MAX_VIDEO_MB", "CRF"}
RANGES = {"PREVIEW_EXTRA_PERCENT": (0, 300), "MUSIC_VOLUME": (0, 200), "MUSIC_START_SECONDS": (0, 36000), "MUSIC_DELAY_SECONDS": (0, 600),
          "MUSIC_FADE_IN_SECONDS": (0, 60), "MUSIC_FADE_OUT_SECONDS": (0, 60), "GROUP_MIN_PERCENT": (0, 100), "WIDTH": (160, 4096), "HEIGHT": (160, 4096), "FPS": (5, 60), "CRF": (0, 51), "VIDEO_SHARE": (0, 1),
          "FFMPEG_THREADS": (1, 16), "MAX_UPLOAD_MB": (1, 2000), "FAVORITE_BOOST": (1, 50),
          "PHASH_DISTANCE": (0, 64), "MIN_FACE_FRACTION": (0, 1), "FACE_ZOOM": (0, 1), "ZOOM": (0, 1),
          "TARGET_SECONDS": (5, 3600), "PHOTO_SECONDS": (0.5, 60), "VIDEO_CLIP_SECONDS": (0.5, 120),
          "TITLE_SECONDS": (0, 30), "YEARS_BACK": (1, 100), "ON_THIS_DAY_WINDOW": (0, 60), "MAX_CHAPTERS": (1, 30)}
RX = {"RUN_AT": (r"([01]?\d|2[0-3]):[0-5]\d", "a time like 07:30"), "YEAR": (r"\d{4}", "a 4-digit year"),
      "DATE_FROM": (r"\d{4}-\d{2}-\d{2}", "a date like 2024-06-30"), "DATE_TO": (r"\d{4}-\d{2}-\d{2}", "a date like 2024-06-30"),
      "OUTPUT_UID": (r"\d+", "a number"), "OUTPUT_GID": (r"\d+", "a number"), "SEED": (r"\d+", "a whole number")}
URL_KEYS = {"IMMICH_URL", "PUBLIC_URL", "NTFY_URL", "WEBHOOK_URL", "TELEGRAM_API"}


def S(group, key, kind, default, help_text, choices=None, flags=""):
    return {"group": group, "key": key, "kind": kind, "default": default, "help": help_text,
            "choices": choices, "flags": flags}


SETTINGS = [
    S(G_CONN, "IMMICH_URL", "text", "", "Address of your Immich server as this container sees it, e.g. http://192.168.0.20:2283", flags="pw"),
    S(G_CONN, "IMMICH_API_KEY", "secret", "", "Immich API key. Needs read access to assets and people, plus upload access if you use upload.", flags="pw"),
    S(G_CONN, "PUBLIC_URL", "text", "", "Address you use to open this page, e.g. http://192.168.0.20:8099. Adds a link to notifications."),
    S(G_PEOPLE, "PERSON_NAME", "text", "", "Default people, exactly as named in Immich, separated by commas, up to 12. Example: Emma, Liam, Ava"),
    S(G_PEOPLE, "PERSON_ID", "text", "", "Use instead of the names when people share a name. Comma-separated, up to 12."),
    S(G_PEOPLE, "CITY", "text", "", "Only use photos and videos from this city. Can be combined with a person or used by itself."),
    S(G_PEOPLE, "STATE", "text", "", "Only use photos and videos from this state or region. Can be combined with a person or used by itself."),
    S(G_PEOPLE, "GROUP_MIN_PERCENT", "number", "0", "With several people: only clips where at least this percent of them appear together (100 = everyone, 50 of 6 people = at least 3). Clips with more of the group are favored. 0 = use PEOPLE_MODE."),
    S(G_PEOPLE, "PEOPLE_MODE", "select", "together", "Older shortcut used when GROUP_MIN_PERCENT is 0: together = everyone must appear, any = at least one.", ["together", "any"]),
    S(G_TIME, "MEMORY_MODE", "select", "range", "range = a timeframe. on_this_day = this week in every past year.", ["range", "on_this_day"]),
    S(G_TIME, "YEAR", "text", "", "Only this year, e.g. 2024."),
    S(G_TIME, "DATE_FROM", "text", "", "Start date, e.g. 2024-06-01."),
    S(G_TIME, "DATE_TO", "text", "", "End date, e.g. 2024-08-31."),
    S(G_TIME, "LAST_DAYS", "number", "0", "Only the last N days, e.g. 365. 0 = off."),
    S(G_TIME, "ON_THIS_DAY_WINDOW", "number", "3", "On this day: days before and after today to include."),
    S(G_TIME, "YEARS_BACK", "number", "25", "On this day: how many past years to search."),
    S(G_TIME, "FAVORITES_ONLY", "bool", "false", "Only use photos and videos you marked as favorites in Immich."),
    S(G_TIME, "INCLUDE_ARCHIVED", "bool", "false", "Also use photos you archived in Immich."),
    S(G_TIME, "MAX_CANDIDATES", "number", "30000", "Safety cap on how many photos or videos are fetched per search."),
    S(G_FORMAT, "PRESET", "select", "landscape", "landscape = 2 min, short = 1 min, reel = 30 s vertical, film = 3 min 1080p.", ["landscape", "short", "reel", "film"]),
    S(G_FORMAT, "TARGET_SECONDS", "number", "", "Length of the film in seconds. Blank = from the format."),
    S(G_FORMAT, "SAMPLE_SIZE", "number", "0", "Exactly this many clips instead of a length. 0 = off."),
    S(G_FORMAT, "PHOTO_SECONDS", "number", "", "How long each photo stays on screen. Blank = from the format."),
    S(G_FORMAT, "VIDEO_CLIP_SECONDS", "number", "", "Longest piece taken from each video. Blank = from the format."),
    S(G_FORMAT, "VIDEO_SHARE", "number", "", "Share of clips that are videos, 0 to 1. 0 = photos only. Blank = from the format."),
    S(G_FORMAT, "MIN_VIDEO_SECONDS", "number", "2", "Ignore videos shorter than this many seconds."),
    S(G_FORMAT, "MAX_VIDEO_MB", "number", "300", "Skip videos larger than this many MB."),
    S(G_FORMAT, "WIDTH", "number", "", "Video width in pixels. Blank = from the format."),
    S(G_FORMAT, "HEIGHT", "number", "", "Video height in pixels. Blank = from the format."),
    S(G_FORMAT, "FPS", "number", "25", "Frames per second."),
    S(G_FORMAT, "ORDER", "select", "chronological", "chronological = oldest first, shuffle = random order (no chapters).", ["chronological", "shuffle"]),
    S(G_FORMAT, "NAME_LABELS", "select", "title", "Names on screen. title = on the title card, clips = a small name label on each clip, both, or off = no names anywhere (the title card then shows only the years).", ["off", "title", "clips", "both"]),
    S(G_FORMAT, "TITLE", "text", "", "Custom title text. Blank = the person's name and years."),
    S(G_FORMAT, "TITLE_SECONDS", "number", "", "Title card length. 0 = no title card. Blank = from the format."),
    S(G_FORMAT, "TRANSITION", "select", "", "fade = dip to black between clips, cut = straight cuts. Blank = from the format.", SEL_TRANS),
    S(G_FORMAT, "CHAPTERS", "select", "", "Small captions such as Summer 2023. auto picks the level, none turns them off. Blank = from the format.", SEL_CHAP),
    S(G_FORMAT, "MAX_CHAPTERS", "number", "8", "Auto chapters: the most captions to show."),
    S(G_FORMAT, "CHAPTER_GAP_DAYS", "number", "3", "Event chapters: a gap longer than this many days starts a new chapter."),
    S(G_FORMAT, "CHAPTER_CAPTION_SECONDS", "number", "2.5", "How long each chapter caption stays on screen."),
    S(G_FORMAT, "HEMISPHERE", "select", "north", "Used for season names such as Summer.", ["north", "south"]),
    S(G_ENC, "CRF", "number", "23", "Video quality: lower is better and bigger (18 to 28 is typical)."),
    S(G_ENC, "X264_PRESET", "select", "veryfast", "Slower presets give smaller files but use more CPU.", SEL_X264),
    S(G_ENC, "ZOOM", "number", "0.10", "Zoom amount when the face position is unknown, 0 to 1."),
    S(G_ENC, "PHOTO_QUALITY", "select", "auto", "Photo source: preview = Immich's roughly 1440 px previews (fast), fullsize = the full-size image (sharper at 1080p), auto = fullsize only when the film is 1600 px wide or more.", ["auto", "preview", "fullsize"]),
    S(G_ENC, "MUSIC_FILE", "text", "", "A file name from the music library, none for no music, or blank for a random track."),
    S(G_ENC, "MUSIC_PLACEMENT", "select", "start", "Where the song sits: start = from the beginning of the song at the start of the film, after_title = the song comes in when the first clip begins, random = start at a random point in the song.", ["start", "after_title", "random"]),
    S(G_ENC, "MUSIC_START_SECONDS", "number", "0", "Start this many seconds into the song, to skip a slow intro. Ignored when placement is random."),
    S(G_ENC, "MUSIC_DELAY_SECONDS", "number", "0", "Let the film run this many seconds before the music comes in."),
    S(G_ENC, "MUSIC_VOLUME", "number", "100", "Music volume in percent, 0 to 200."),
    S(G_ENC, "MUSIC_FADE_IN_SECONDS", "number", "1.5", "Fade the music in over this many seconds."),
    S(G_ENC, "MUSIC_FADE_OUT_SECONDS", "number", "3", "Fade the music out over the last this many seconds of the film."),
    S(G_ENC, "MUSIC_LOOP", "bool", "true", "Repeat the song if it is shorter than the film. Off = the music simply ends with the song."),
    S(G_SAMPLE, "PREVIEW_EXTRA_PERCENT", "number", "50", "Preview selection: how many more candidates than the film needs to offer for manual review. 50 = one and a half times as many, 100 = double.", flags=""),
    S(G_SAMPLE, "SAMPLE_MODE", "select", "spread", "spread = random but evenly spread over time, random = pure random, even = no randomness, coverage = random with selected cities/states represented when possible.", ["spread", "random", "even", "coverage"]),
    S(G_SAMPLE, "SEED", "text", "", "A number that repeats the same selection. Each run logs its seed."),
    S(G_SAMPLE, "AVOID_REUSE", "bool", "true", "Never reuse a photo or video from an earlier film."),
    S(G_SAMPLE, "RESET_WHEN_EXHAUSTED", "bool", "true", "Forget the history when too little unused media is left."),
    S(G_SAMPLE, "MIN_GAP_MINUTES", "number", "20", "Skip shots taken within this many minutes of one already chosen (bursts)."),
    S(G_SAMPLE, "PHASH_DISTANCE", "number", "8", "How alike two photos must look to count as duplicates, 0 to 64. Higher removes more look-alikes."),
    S(G_QUAL, "FACE_AWARE", "bool", "true", "Zoom toward the person's face."),
    S(G_QUAL, "FACE_ZOOM", "number", "0.22", "Largest face-aware zoom, 0 to 1."),
    S(G_QUAL, "MIN_FACE_FRACTION", "number", "0.06", "Skip photos where the face is smaller than this share of the picture height. 0 = off."),
    S(G_QUAL, "MIN_SHARPNESS", "number", "20", "Blur cutoff. Higher drops more soft photos. 0 = off. Tune with a dry run."),
    S(G_QUAL, "MIN_MEGAPIXELS", "number", "0.8", "Skip photos smaller than this many megapixels."),
    S(G_QUAL, "FAVORITE_BOOST", "number", "3", "Favorites are this many times likelier to be picked. 1 = no preference."),
    S(G_QUAL, "SKIP_CLOSED_EYES", "bool", "false", "EXPERIMENTAL. Skip photos where eyes are not found. May also drop profile shots and sunglasses."),
    S(G_QUAL, "VERBOSE", "bool", "false", "Log every rejected photo and the reason."),
    S(G_EXCL, "REJECT_ALBUM_NAME", "text", "", "Name of an Immich album. Anything you add to it is never used."),
    S(G_EXCL, "REJECT_ALBUM_ID", "text", "", "The same, by album ID."),
    S(G_EXCL, "REJECT_IDS", "text", "", "Comma-separated asset IDs that are never used."),
    S(G_NOTE, "NOTIFY_ON", "text", "success,failure", "Which events send a notification: success, failure, or both."),
    S(G_NOTE, "NTFY_URL", "text", "", "ntfy topic address, e.g. https://ntfy.sh/my-topic", flags="pw"),
    S(G_NOTE, "NTFY_TOKEN", "secret", "", "ntfy access token, if your topic needs one.", flags="pw"),
    S(G_NOTE, "TELEGRAM_BOT_TOKEN", "secret", "", "Telegram bot token.", flags="pw"),
    S(G_NOTE, "TELEGRAM_CHAT_ID", "text", "", "Telegram chat ID to message."),
    S(G_NOTE, "TELEGRAM_SEND_VIDEO", "bool", "false", "Attach the film to the Telegram message if it is under 49 MB."),
    S(G_NOTE, "TELEGRAM_API", "text", "https://api.telegram.org", "Telegram API address. Leave as is unless you use a proxy.", flags="pw"),
    S(G_NOTE, "WEBHOOK_URL", "secret", "", "Webhook to call, e.g. a Home Assistant webhook. Treated as a secret.", flags="pw"),
    S(G_DELIV, "KEEP_LAST_FILMS", "number", "0", "Keep only the newest N films and delete older ones after each new film. 0 = keep everything."),
    S(G_DELIV, "UPLOAD_TO_IMMICH", "bool", "false", "Upload each finished film back to Immich."),
    S(G_DELIV, "UPLOAD_ALBUM_ID", "text", "", "Album ID to add uploaded films to."),
    S(G_DELIV, "RUN_AT", "text", "", "Make a film every day at this time, e.g. 07:30. Takes effect within a minute."),
    S(G_DELIV, "INTERVAL_HOURS", "number", "0", "Or make a film every N hours, e.g. 168 for weekly. 0 = off."),
    S(G_DELIV, "DRY_RUN", "bool", "false", "Only show what would be picked, render nothing."),
    S(G_DELIV, "OUTPUT_UID", "text", "", "Legacy runtime user ID override (numbers only).", flags="env"),
    S(G_DELIV, "OUTPUT_GID", "text", "", "Legacy runtime group ID override (numbers only).", flags="env"),
    S(G_PERF, "FFMPEG_THREADS", "number", "2", "CPU threads for video encoding."),
    S(G_PERF, "MAX_UPLOAD_MB", "number", "100", "Largest music file this page accepts."),
    S(G_CONT, "RUN_MODE", "select", "web", "web = this page (the compose file default). once = make one film and exit (the default for plain docker run).", ["web", "once"], "env"),
    S(G_CONT, "WEB_PORT", "number", "8099", "Port this page listens on. The compose file publishes the same number, so change it here (.env or Dockhand) and redeploy.", flags="env"),
    S(G_CONT, "WEB_PASSWORD", "secret", "", "Password for this page.", flags="env"),
    S(G_CONT, "TZ", "text", "America/New_York", "Time zone for schedules and dates.", flags="env"),
    S(G_CONT, "OUTPUT_DIR", "text", "/output", "Where films are written inside the container. Change only together with the volume mounts.", flags="env"),
    S(G_CONT, "DATA_DIR", "text", "/data", "Where history and saved settings are kept.", flags="env"),
    S(G_CONT, "MUSIC_DIR", "text", "/music", "Where the music library lives inside the container.", flags="env"),
    S(G_CONT, "LIST_PEOPLE", "bool", "false", "Print the people in Immich and exit. Not used by this page.", flags="env"),
    S(G_CONT, "RESET_SAVED_SETTINGS", "bool", "false", "Set to true for one start to forget everything saved on this page.", flags="env"),
]
SPEC = {s["key"]: s for s in SETTINGS}


def settings_path():
    return os.path.join(os.environ.get("DATA_DIR") or "/data", "settings.json")


def clean_value(key, raw):
    """Validate one value from the web page and return it as the string the app stores."""
    sp, v = SPEC[key], str(raw).strip()
    if v == "":
        return ""
    if len(v) > 500 or any(ord(ch) < 32 for ch in v):
        raise ValueError("value is too long or has control characters")
    kind = sp["kind"]
    if kind == "bool":
        if v.lower() in ("true", "1", "yes", "on"):
            return "true"
        if v.lower() in ("false", "0", "no", "off"):
            return "false"
        raise ValueError("must be true or false")
    if kind == "number":
        try:
            n = float(v)
        except ValueError:
            raise ValueError("must be a number")
        lo, hi = RANGES.get(key, (0, 10 ** 9))
        if not (lo <= n <= hi):
            raise ValueError("must be between %s and %s" % (lo, hi))
        if key in INT_KEYS:
            if n != int(n):
                raise ValueError("must be a whole number")
            return str(int(n))
        return v
    if kind == "select":
        if v.lower() not in [c for c in sp["choices"] if c]:
            raise ValueError("must be one of: " + ", ".join(c for c in sp["choices"] if c))
        return v.lower()
    if key in RX and not re.fullmatch(RX[key][0], v):
        raise ValueError("must be " + RX[key][1])
    if key in URL_KEYS and not re.fullmatch(r"https?://\S+", v):
        raise ValueError("must start with http:// or https://")
    if key == "NOTIFY_ON" and not all(p.strip() in ("success", "failure") for p in v.split(",")):
        raise ValueError("use success, failure, or success,failure")
    if key == "MUSIC_FILE" and v.lower() != "none" and not safe_music_name(v):
        raise ValueError("must be an audio file name from the music library, or none")
    return v


def load_saved():
    SAVED.clear()
    for k, v in load_json(settings_path(), {}).items():
        if k in SPEC and k not in ENV_ONLY:
            try:
                val = clean_value(k, v)
            except ValueError:
                continue
            if val != "":
                SAVED[k] = val


def effective_setting(key):
    if key in SAVED and key not in ENV_ONLY:
        return "web", SAVED[key]
    v = os.environ.get(key)
    if v is not None and v.strip() != "":
        return "env", v.strip()
    return "default", SPEC[key]["default"]


def settings_view(password_set):
    groups, index = [], {}
    for sp in SETTINGS:
        key = sp["key"]
        source, value = effective_setting(key)
        secret = sp["kind"] == "secret"
        locked = ""
        if "env" in sp["flags"]:
            locked = "Set in Dockhand. Needs a restart to change."
        elif "pw" in sp["flags"] and not password_set:
            locked = "Set WEB_PASSWORD in Dockhand to edit this here."
        item = {"key": key, "kind": sp["kind"], "help": sp["help"], "choices": sp["choices"],
                "default": sp["default"], "source": source, "locked": locked, "secret": secret,
                "set": bool(value) if secret else None, "value": None if secret else value}
        if sp["group"] not in index:
            index[sp["group"]] = {"name": sp["group"], "items": []}
            groups.append(index[sp["group"]])
        index[sp["group"]]["items"].append(item)
    return groups


def apply_settings(password_set, to_set, to_reset):
    to_set = to_set if isinstance(to_set, dict) else {}
    to_reset = [k for k in as_list(to_reset) if isinstance(k, str)]
    errors, new = [], dict(SAVED)
    for key, raw in (to_set or {}).items():
        sp = SPEC.get(key)
        if not sp:
            errors.append("Unknown setting %s" % key)
        elif key in ENV_ONLY:
            errors.append("%s can only be changed in Dockhand" % key)
        elif "pw" in sp["flags"] and not password_set:
            errors.append("%s: set WEB_PASSWORD in Dockhand before editing connection or secret settings here" % key)
        elif sp["kind"] == "secret" and str(raw).strip() == "":
            continue
        else:
            try:
                val = clean_value(key, raw)
            except ValueError as e:
                errors.append("%s %s" % (key, e))
                continue
            if val == "":
                new.pop(key, None)
            else:
                new[key] = val
    for key in to_reset or []:
        new.pop(key, None)
    if errors:
        raise UserError("; ".join(errors))
    old = dict(SAVED)
    SAVED.clear()
    SAVED.update(new)
    try:
        validate_cfg(Cfg())
    except (UserError, ValueError) as e:
        SAVED.clear()
        SAVED.update(old)
        raise UserError("Not saved: %s" % e)
    save_json(settings_path(), dict(SAVED))
    try:
        os.chmod(settings_path(), 0o600)  # it can hold tokens
    except OSError:
        pass


_API = {"key": None, "obj": None}


def web_api(cfg):
    """One Immich client for the web page, rebuilt when the saved URL or key changes."""
    k = (cfg.url, cfg.key)
    if _API["key"] != k:
        _API["key"], _API["obj"] = k, (Immich(cfg.url, cfg.key) if cfg.url and cfg.key else None)
    return _API["obj"]


# -------------------------------------------------------------------- web
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hiero Memories</title>
<style>
:root{color-scheme:light dark;--bg:#f6f7f9;--fg:#1b1f24;--card:#fff;--bd:#d8dce3;--acc:#3b6df0;--mut:#69707d}
@media (prefers-color-scheme:dark){:root{--bg:#12151a;--fg:#e6e8eb;--card:#1b1f26;--bd:#323843;--acc:#6d93ff;--mut:#9aa3b2}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
main{max-width:900px;margin:0 auto;padding:16px}h1{font-size:20px;margin:8px 0 14px}h2{font-size:16px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px}
label{display:block;font-size:12px;color:var(--mut);margin-bottom:3px}
select,input{width:100%;padding:8px;border:1px solid var(--bd);border-radius:8px;background:var(--bg);color:var(--fg);font:inherit}
button{padding:9px 16px;border:0;border-radius:8px;background:var(--acc);color:#fff;font:inherit;cursor:pointer}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--bd)}button:disabled{opacity:.5}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible,[tabindex]:focus-visible{outline:3px solid var(--acc);outline-offset:2px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:12px}
pre{background:var(--bg);border:1px solid var(--bd);border-radius:8px;padding:10px;max-height:260px;overflow:auto;font-size:12px;white-space:pre-wrap;margin:10px 0 0}
video{width:100%;border-radius:8px;background:#000;margin-top:8px}.mut{color:var(--mut);font-size:13px}
.thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:8px;margin-top:10px}
.thumbs div{position:relative}.thumbs img{width:100%;aspect-ratio:1;object-fit:cover;border-radius:8px;display:block}
.thumbs button{position:absolute;left:4px;bottom:4px;padding:3px 7px;font-size:11px;background:#000b}
.hide{display:none}.film{border-top:1px solid var(--bd);padding-top:12px;margin-top:12px}
.plist{max-height:170px;overflow:auto;border:1px solid var(--bd);border-radius:8px;padding:6px;margin-top:4px;display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:2px 10px}
.plist label{display:flex;gap:6px;align-items:center;font-size:14px;color:var(--fg);margin:0}.plist input{width:auto}
.gbar{display:grid;grid-template-columns:120px 1fr 56px;gap:8px;align-items:center;padding:3px 4px;border-radius:6px;cursor:pointer;font-size:13px}
.gbar.sel{background:var(--bg);outline:1px solid var(--acc)}.gtrack{height:10px;border-radius:5px;background:var(--bd);overflow:hidden}.gfill{height:100%;background:var(--acc)}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.tile{position:relative;border:2px solid transparent;border-radius:10px;overflow:hidden;background:var(--bg)}.tile.on{border-color:var(--acc)}
.tile img{width:100%;aspect-ratio:1;object-fit:cover;display:block;cursor:pointer;opacity:.5}.tile.on img{opacity:1}
.tile input{position:absolute;top:6px;right:6px;width:18px;height:18px}
.tile .tag{position:absolute;top:6px;left:6px;padding:1px 7px;border-radius:9px;font-size:11px;background:#000b;color:#fff;margin-right:4px}
.tile .tag.sp{background:var(--acc)}.tile .meta{font-size:11px;padding:3px 6px 0;color:var(--mut)}
.tile .acts{display:flex;gap:10px;padding:2px 6px 6px;font-size:11px}.tile .acts a,.tile .acts span{color:var(--mut);cursor:pointer}
.tile .clip-caption{display:block;font-size:11px;padding:4px 6px 0;color:var(--mut)}
.tile .clip-caption input{position:static;width:100%;height:auto;display:block;margin-top:3px;padding:5px;font-size:12px}
details.grp{border-top:1px solid var(--bd);padding:6px 0}details.grp>summary{cursor:pointer;font-weight:600;padding:6px 0}
.set{display:grid;grid-template-columns:minmax(160px,1fr) 1.4fr;gap:6px 14px;padding:8px 0;border-top:1px solid var(--bd)}
@media (max-width:640px){.set{grid-template-columns:1fr}}
.set code{font-size:12.5px;font-weight:600}.badge{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:9px;font-size:11px;border:1px solid var(--bd);color:var(--mut)}
.badge.web{background:var(--acc);color:#fff;border-color:var(--acc)}.lock{color:var(--mut);font-size:12px;margin-top:3px}
.savebar{position:sticky;bottom:0;background:var(--card);padding:10px 0;border-top:1px solid var(--bd);margin-top:8px}
</style></head><body><main>
<h1>Hiero Memories</h1>
<div class="card"><h2>Make a film</h2>
<div class="row" aria-label="Quick start timeframes"><span class="mut">Quick start:</span>
<button id="quick-year" class="sec" type="button">Previous year</button>
<button id="quick-30" class="sec" type="button">Past 30 days</button>
<button id="quick-day" class="sec" type="button">On this day</button></div>
<div class="grid">
<div style="grid-column:1/-1"><label>People: pick one or several, or leave blank for a location memory</label>
<input id="pq" placeholder="Search people...">
<div id="plist" class="plist"></div><div id="psel" class="mut" style="margin-top:4px"></div>
<div id="pgroup" class="hide" style="margin-top:10px"><label id="gpl"></label>
<input id="gp" type="range" min="1" max="100" value="100" style="padding:0">
<div class="row" style="margin-top:6px"><button id="gcount" class="sec">Show how many clips match</button><span id="gcmsg" class="mut"></span></div>
<div id="gbars"></div></div></div>
<div class="grid" style="grid-column:1/-1"><div><label>City (optional; select any number)</label>
<div class="row" style="margin-top:0"><button id="cityall" class="sec">Select all</button><button id="citynone" class="sec">Clear</button></div>
<div id="city-list" class="plist">Loading cities...</div></div>
<div><label>State or region (optional; select any number)</label>
<div class="row" style="margin-top:0"><button id="stateall" class="sec">Select all</button><button id="statenone" class="sec">Clear</button></div>
<div id="state-list" class="plist">Loading states...</div></div>
<div id="locmsg" class="mut" style="grid-column:1/-1">City and state lists are based on the selected timeframe.</div></div>
<div><label>Type</label><select id="mm"><option value="range">Timeframe</option><option value="on_this_day">On this day (past years)</option></select></div>
<div><label>Format</label><select id="preset"><option value="landscape">Landscape, 2 min</option><option value="short">Landscape, 1 min</option><option value="reel">Phone reel, 30 s vertical</option><option value="film">Film, 3 min 1080p</option></select></div>
<div><label>Selection</label><select id="sm"><option value="spread">Random, spread over time</option><option value="random">Fully random</option><option value="coverage">Random, cover selected city/state (best effort)</option><option value="even">Evenly spaced, no randomness</option></select></div>
</div>
<div class="grid range" style="margin-top:10px">
<div><label>Year</label><input id="year" placeholder="e.g. 2024"></div>
<div><label>From</label><input id="from" type="date"></div>
<div><label>To</label><input id="to" type="date"></div>
<div><label>Or last N days</label><input id="last" type="number" min="0" placeholder="e.g. 365"></div>
</div>
<div class="grid" style="margin-top:10px">
<div><label>Length in seconds (optional)</label><input id="len" type="number" min="10" placeholder="preset default"></div>
<div><label>Chapter captions</label><select id="ch"><option value="">Format default</option><option value="auto">Auto</option><option value="none">Off</option><option value="year">By year</option><option value="season">By season</option><option value="month">By month</option><option value="event">By event / place</option></select>
<div id="chapter-caption-hint" class="mut hide">After previewing, set an optional caption for each photo or video. Leave blank to use the chapter caption.</div></div>
<div><label>Music</label><select id="mus"><option value="">Random from my library</option><option value="none">No music</option></select></div>
<div><label>Music starts</label><select id="mpl"><option value="">Setting default</option><option value="start">From the beginning</option><option value="after_title">After the title card</option><option value="random">At a random point in the song</option></select></div>
<div><label>Music volume %</label><input id="mvol" type="number" min="0" max="200" placeholder="100"></div>
<div><label>Skip the first N seconds of the song</label><input id="mst" type="number" min="0" placeholder="0"></div>
<div><label>Names on screen</label><select id="nl"><option value="">Setting default (title card)</option><option value="title">Title card only</option><option value="clips">Under each clip</option><option value="both">Title card and each clip</option><option value="off">No names</option></select></div>
<div><label>Videos in the mix</label><select id="vs"><option value="">preset default</option><option value="0">Photos only</option><option value="0.25">Some (25%)</option><option value="0.5">Half</option></select></div>
<div><label>Seed (optional)</label><input id="seed" placeholder="repeat a selection"></div>
</div>
<div class="row"><label style="margin:0">Choose clips yourself: offer <select id="xp" style="width:auto;display:inline-block"><option value="25">25% more</option><option value="50">50% more</option><option value="100">100% more (double)</option><option value="150">150% more</option><option value="200">200% more (triple)</option><option value="300">300% more</option></select> candidates than the film needs</label><button id="prev" class="sec">Preview selection</button></div>
<div class="row"><label style="margin:0"><input type="checkbox" id="fav" style="width:auto"> favorites only</label>
<label style="margin:0"><input type="checkbox" id="dry" style="width:auto"> log the selection only, render nothing</label>
<span style="flex:1"></span><span id="jobstage" class="mut" role="status" aria-live="polite"></span>
<button id="cancel" class="sec" disabled>Cancel job</button><button id="go">Generate</button></div>
<pre id="log" class="hide"></pre></div>
<div class="card hide" id="revcard"><h2>Review selection</h2>
<div id="revsum" class="mut"></div>
<div class="row"><button id="revreset" class="sec">Suggested only</button><button id="revall" class="sec">Tick all</button><button id="revnone" class="sec">Untick all</button>
<select id="revview" style="width:auto"><option value="all">Show all</option><option value="on">Show ticked</option><option value="off">Show unticked</option><option value="spare">Show spares only</option></select>
<button id="revmore" class="sec">Add more candidates</button><span style="flex:1"></span><button id="revgo">Generate film from my selection</button></div>
<div id="revgrid" class="tiles" style="margin-top:10px"></div></div>
<div class="card"><h2>Music library</h2>
<div class="row" style="margin-top:0"><input id="mfile" type="file" accept=".mp3,.m4a,.aac,.flac,.wav,.ogg,.opus,audio/*" multiple style="flex:1">
<button id="mup">Upload</button></div>
<div id="mprog" class="mut"></div><div id="mlist" class="mut" style="margin-top:8px"></div></div>
<div class="card"><h2>Excluded clips</h2><div id="rejinfo" class="mut"></div><div id="rej" class="thumbs hide"></div></div>
<div class="card"><h2>Films</h2><div id="films" class="mut">Loading...</div></div>
<div class="card"><h2>Settings</h2>
<div class="mut">Every option from the environment variables. Values saved here are kept in the data volume and win over Dockhand's variables until you reset them. Blank means: use the environment or the default.</div>
<div class="row"><input id="setq" placeholder="Search settings..." style="flex:1"><button id="setsave">Save changes</button></div>
<div class="row" style="margin-top:8px"><button id="settest" class="sec">Test Immich connection</button><button id="setnote" class="sec">Send a test notification</button></div>
<div id="setmsg" class="mut" style="margin-top:6px"></div><div id="setbox" style="margin-top:8px"></div>
<div class="savebar row" style="margin-top:0"><button id="setsave2">Save changes</button><button id="setreset" class="sec">Forget all saved settings</button></div></div>
</main>
<script>
var el = function (id) { return document.getElementById(id); };
function api(path, body) {
  var opt = body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {};
  return fetch(path, opt).then(function (r) { return r.json().then(function (j) { j._status = r.status; return j; }); });
}
function quickTimeframe(mode) {
  if (mode === "year") {
    el("mm").value = "range"; el("year").value = new Date().getFullYear() - 1;
    el("from").value = ""; el("to").value = ""; el("last").value = "";
  } else if (mode === "30") {
    el("mm").value = "range"; el("year").value = "";
    el("from").value = ""; el("to").value = ""; el("last").value = "30";
  } else {
    el("mm").value = "on_this_day"; el("year").value = "";
    el("from").value = ""; el("to").value = ""; el("last").value = "";
  }
  toggle(); scheduleLocations();
}
el("quick-year").onclick = function () { quickTimeframe("year"); };
el("quick-30").onclick = function () { quickTimeframe("30"); };
el("quick-day").onclick = function () { quickTimeframe("day"); };
var allPeople = [], chosen = {}, maxPeople = 12;
function fillPeople(people) {
  var seen = {}; allPeople = [];
  people.forEach(function (p) {
    seen[p.name] = (seen[p.name] || 0) + 1;
    allPeople.push({id: p.id, name: p.name, label: seen[p.name] > 1 ? p.name + " (" + seen[p.name] + ")" : p.name});
  });
  renderPeople();
}
function renderPeople() {
  var q = el("pq").value.trim().toLowerCase(), box = el("plist"); box.textContent = "";
  allPeople.forEach(function (p) {
    if (q && p.label.toLowerCase().indexOf(q) < 0 && !chosen[p.id]) { return; }
    var l = document.createElement("label"), cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = !!chosen[p.id];
    cb.onchange = function () {
      if (cb.checked) {
        if (Object.keys(chosen).length >= maxPeople) { cb.checked = false; alert("Up to " + maxPeople + " people."); return; }
        chosen[p.id] = p;
      } else { delete chosen[p.id]; }
      updateGroup();
    };
    l.appendChild(cb); l.appendChild(document.createTextNode(p.label)); box.appendChild(l);
  });
  updateGroup();
}
function neededOf(n, pct) { return Math.min(n, Math.max(1, Math.ceil(pct / 100 * n - 1e-9))); }
function updateGroup() {
  var ids = Object.keys(chosen), n = ids.length;
  if (gcounts && gcounts.n !== n) { gcounts = null; el("gbars").textContent = ""; el("gcmsg").textContent = ""; }
  el("psel").textContent = n ? n + " selected: " + ids.map(function (k) { return chosen[k].name; }).join(", ") : "Nobody selected yet.";
  el("pgroup").classList.toggle("hide", n < 2);
  if (n >= 2) {
    var pct = parseInt(el("gp").value, 10), k = neededOf(n, pct);
    el("gpl").textContent = "Group presence " + pct + "%: only clips with at least " + k + " of the " + n + " people" + (k === n ? " (everyone)" : "");
  }
}
var gcounts = null;
function markBars() {
  if (!gcounts) { return; }
  var k = neededOf(gcounts.n, parseInt(el("gp").value, 10));
  document.querySelectorAll("#gbars .gbar").forEach(function (r, i) { r.classList.toggle("sel", i + 1 === k); });
}
el("pq").oninput = renderPeople; el("gp").oninput = function () { updateGroup(); markBars(); };
el("gcount").onclick = function () {
  el("gcmsg").textContent = "Counting..."; el("gbars").textContent = ""; gcounts = null;
  api("/api/group-count", form()).then(function (r) {
    if (r.error) { el("gcmsg").textContent = r.error; return; }
    gcounts = r; var box = el("gbars"), max = Math.max.apply(null, r.counts.concat([1]));
    el("gcmsg").textContent = "Photos and videos in the timeframe, by how many of the " + r.n + " people appear (before quality filters). Click a bar to use it.";
    r.counts.forEach(function (c, i) {
      var k = i + 1, row = document.createElement("div"); row.className = "gbar";
      row.setAttribute("role", "button"); row.tabIndex = 0;
      row.setAttribute("aria-label", "Use threshold: at least " + k + " of " + r.n + ", " + c + " matching clips");
      var lab = document.createElement("span"); lab.textContent = "at least " + k + (k === r.n ? " (all)" : " of " + r.n);
      var tr = document.createElement("div"), fl = document.createElement("div"); tr.className = "gtrack"; fl.className = "gfill"; fl.style.width = Math.max(1, Math.round(c / max * 100)) + "%"; tr.appendChild(fl);
      var num = document.createElement("span"); num.textContent = c;
      function chooseThreshold() { el("gp").value = Math.floor(k / r.n * 100); updateGroup(); markBars(); }
      row.onclick = chooseThreshold;
      row.onkeydown = function (event) {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); chooseThreshold(); }
      };
      row.appendChild(lab); row.appendChild(tr); row.appendChild(num); box.appendChild(row);
    });
    markBars();
  });
};
function toggle() { var otd = el("mm").value === "on_this_day"; document.querySelectorAll(".range").forEach(function (e) { e.classList.toggle("hide", otd); }); }
el("mm").onchange = function () { toggle(); scheduleLocations(); };
function form() {
  var ps = Object.keys(chosen).map(function (k) { return chosen[k]; });
  var cities = selectedLocationValues("city-list"), states = selectedLocationValues("state-list");
  return {PERSON_ID: ps.map(function (x) { return x.id; }).join(","), PERSON_NAME: ps.map(function (x) { return x.name; }).join(", "),
    CITY: JSON.stringify(cities), STATE: JSON.stringify(states),
    LOCATION_ONLY: !ps.length && (cities.length || states.length) ? "true" : "",
    LOCATION_FILTERS_SET: "true",
    GROUP_MIN_PERCENT: ps.length > 1 ? el("gp").value : "", MEMORY_MODE: el("mm").value, PRESET: el("preset").value,
    SAMPLE_MODE: el("sm").value, YEAR: el("year").value, DATE_FROM: el("from").value, DATE_TO: el("to").value, LAST_DAYS: el("last").value,
    TARGET_SECONDS: el("len").value, MUSIC_FILE: el("mus").value, MUSIC_PLACEMENT: el("mpl").value, MUSIC_VOLUME: el("mvol").value,
    MUSIC_START_SECONDS: el("mst").value, NAME_LABELS: el("nl").value, CHAPTERS: el("ch").value, VIDEO_SHARE: el("vs").value, SEED: el("seed").value,
    FAVORITES_ONLY: el("fav").checked ? "true" : "false", DRY_RUN: el("dry").checked ? "true" : "false"};
}
var timer = null, rev = null, wantPreview = false, wantMore = false;
var locationTimer = null, locationRequest = 0;
var defaultCities = [], defaultStates = [], cityTouched = false, stateTouched = false;
function selectedLocationValues(id) {
  var selected = [];
  el(id).querySelectorAll("input[type=checkbox]").forEach(function (cb) {
    if (cb.checked) { selected.push(cb.value); }
  });
  return selected;
}
function locationDefaults(value) { return Array.isArray(value) ? value : (value ? [value] : []); }
function locationName(entry) { return typeof entry === "string" ? entry : entry.name; }
function locationLabel(entry, isCity) {
  if (typeof entry === "string") { return entry; }
  var details = [];
  if (isCity && entry.states && entry.states.length) { details.push(entry.states.join(", ")); }
  if (entry.count != null) { details.push(entry.count + " assets"); }
  return entry.name + (details.length ? " — " + details.join(" · ") : "");
}
function fillLocationOptions(id, values) {
  var list = el(id), isCity = id === "city-list";
  var touched = isCity ? cityTouched : stateTouched;
  var selected = selectedLocationValues(id), defaults = isCity ? defaultCities : defaultStates;
  function matching(wanted) {
    var wantedSet = {};
    wanted.forEach(function (value) { wantedSet[value.toLowerCase()] = true; });
    return values.filter(function (entry) { return wantedSet[locationName(entry).toLowerCase()]; });
  }
  selected = matching(selected);
  if (!selected.length && !touched) { selected = matching(defaults); }
  list.textContent = "";
  if (!values.length) { list.textContent = isCity ? "No cities found for this timeframe." : "No states found for this timeframe."; return; }
  values.forEach(function (entry) {
    var value = locationName(entry), description = locationLabel(entry, isCity);
    var label = document.createElement("label"), cb = document.createElement("input");
    cb.type = "checkbox"; cb.value = value;
    cb.checked = selected.some(function (item) { return item.toLowerCase() === value.toLowerCase(); });
    cb.setAttribute("aria-label", description);
    cb.onchange = function () { if (isCity) { cityTouched = true; } else { stateTouched = true; } };
    label.appendChild(cb); label.appendChild(document.createTextNode(description)); list.appendChild(label);
  });
}
function refreshLocations() {
  var request = ++locationRequest;
  el("locmsg").textContent = "Loading locations for this timeframe...";
  api("/api/locations", form()).then(function (r) {
    if (request !== locationRequest) { return; }
    if (r.error) {
      fillLocationOptions("city-list", []); fillLocationOptions("state-list", []);
      el("locmsg").textContent = "Could not load city/state lists: " + r.error; return;
    }
    fillLocationOptions("city-list", r.cities || []);
    fillLocationOptions("state-list", r.states || []);
    var summary = (r.cities || []).length + " cities and " + (r.states || []).length + " states found for this timeframe.";
    el("locmsg").textContent = r.limited ? summary + " The list may be incomplete; raise MAX_CANDIDATES in Settings." : summary;
  }).catch(function (e) {
    if (request === locationRequest) {
      fillLocationOptions("city-list", []); fillLocationOptions("state-list", []);
      el("locmsg").textContent = "Could not load city/state lists: " + e;
    }
  });
}
function scheduleLocations() {
  clearTimeout(locationTimer);
  locationRequest++;
  locationTimer = setTimeout(refreshLocations, 500);
}
function setAllLocations(id, checked) {
  el(id).querySelectorAll("input[type=checkbox]").forEach(function (cb) { cb.checked = checked; });
  if (id === "city-list") { cityTouched = true; } else { stateTouched = true; }
}
el("cityall").onclick = function () { setAllLocations("city-list", true); };
el("citynone").onclick = function () { setAllLocations("city-list", false); };
el("stateall").onclick = function () { setAllLocations("state-list", true); };
el("statenone").onclick = function () { setAllLocations("state-list", false); };
["year", "from", "to", "last"].forEach(function (id) { el(id).addEventListener("input", scheduleLocations); });
function fmtTime(sec) { var m = Math.floor(sec / 60), s = Math.round(sec % 60); if (s === 60) { m += 1; s = 0; } return m + ":" + (s < 10 ? "0" : "") + s; }
function estimateSeconds(items, on, titleSec) {
  var t = 0; items.forEach(function (it) { if (on[it.id]) { t += it.secs; } });
  return t > 0 ? t + titleSec : 0;
}
function checkedIds() { return rev ? rev.items.filter(function (it) { return rev.on[it.id]; }).map(function (it) { return it.id; }) : []; }
function viewOk(it) {
  var v = el("revview").value;
  if (v === "on") { return !!rev.on[it.id]; }
  if (v === "off") { return !rev.on[it.id]; }
  if (v === "spare") { return it.spare; }
  return true;
}
function chapterCaptionsActive() {
  return ["auto", "year", "season", "month", "event"].indexOf(el("ch").value) >= 0;
}
function updateChapterCaptionFields() {
  var active = chapterCaptionsActive();
  el("chapter-caption-hint").classList.toggle("hide", !active);
  document.querySelectorAll("#revgrid .clip-caption").forEach(function (field) {
    field.classList.toggle("hide", !active);
  });
}
el("ch").onchange = updateChapterCaptionFields;
function updateReview() {
  if (!rev) { return; }
  updateChapterCaptionFields();
  var n = checkedIds().length, secs = estimateSeconds(rev.items, rev.on, rev.title);
  el("revsum").textContent = "Showing " + rev.items.length + " candidates (" + rev.main + " suggested, " + (rev.items.length - rev.main) +
    " spares). Ticked: " + n + ", about " + fmtTime(secs) + " of film. The suggested set is about " + fmtTime(rev.suggested) + ".";
  el("revgo").disabled = n === 0;
  document.querySelectorAll("#revgrid .tile").forEach(function (t) {
    var it = rev.byId[t.dataset.id], on = !!rev.on[it.id];
    t.classList.toggle("on", on); t.querySelector("input").checked = on; t.style.display = viewOk(it) ? "" : "none";
  });
}
function makeTile(it, npeople) {
  var d = document.createElement("div"); d.className = "tile"; d.dataset.id = it.id;
  var im = document.createElement("img"); im.loading = "lazy"; im.src = "/thumb/" + it.id + "?s=thumb";
  im.alt = (it.kind === "VIDEO" ? "Video" : "Photo") + " from " + it.taken.slice(0, 10);
  im.onclick = function () { rev.on[it.id] = !rev.on[it.id]; updateReview(); };
  var cb = document.createElement("input"); cb.type = "checkbox";
  cb.setAttribute("aria-label", "Include " + (it.kind === "VIDEO" ? "video" : "photo") +
    " from " + it.taken.slice(0, 10));
  cb.onchange = function () { rev.on[it.id] = cb.checked; updateReview(); };
  d.appendChild(im); d.appendChild(cb);
  if (it.spare) { var sp = document.createElement("span"); sp.className = "tag sp"; sp.textContent = "spare"; d.appendChild(sp); }
  var meta = document.createElement("div"); meta.className = "meta";
  meta.textContent = it.taken.slice(0, 10) + (it.place ? " - " + it.place : "") + (it.kind === "VIDEO" ? " - video " + fmtTime(it.duration) : "") +
    (npeople > 1 ? " - " + it.hits + "/" + npeople + " people" : "");
  var caption = document.createElement("label"); caption.className = "clip-caption hide";
  caption.textContent = "Caption for this " + (it.kind === "VIDEO" ? "video" : "photo");
  var captionInput = document.createElement("input"); captionInput.type = "text"; captionInput.maxLength = 100;
  captionInput.placeholder = "Use chapter caption";
  captionInput.value = it.caption || "";
  captionInput.setAttribute("aria-label", "Chapter caption for " + (it.kind === "VIDEO" ? "video" : "photo") +
    " from " + it.taken.slice(0, 10));
  captionInput.oninput = function () { it.caption = captionInput.value; };
  caption.appendChild(captionInput);
  var acts = document.createElement("div"); acts.className = "acts";
  var vw = document.createElement("a"); vw.textContent = it.kind === "VIDEO" ? "Play" : "View"; vw.target = "_blank";
  vw.href = (it.kind === "VIDEO" ? "/video/" : "/thumb/") + it.id;
  var nv = document.createElement("button"); nv.className = "sec"; nv.type = "button"; nv.textContent = "Never use";
  nv.onclick = function () { api("/api/reject", {ids: [it.id]}).then(function () { rev.on[it.id] = false; nv.textContent = "Excluded"; updateReview(); loadRejected(); }); };
  acts.appendChild(vw); acts.appendChild(nv); d.appendChild(meta); d.appendChild(caption); d.appendChild(acts);
  return d;
}
function showPreview(token) {
  api("/api/preview/" + token).then(function (s) {
    if (s.error) { alert(s.error); return; }
    rev = {token: token, items: s.items, main: s.main, title: s.title_seconds, on: {}, byId: {}};
    s.items.forEach(function (it) { rev.byId[it.id] = it; if (!it.spare) { rev.on[it.id] = true; } });
    rev.suggested = estimateSeconds(rev.items, rev.on, rev.title);
    var g = el("revgrid"); g.textContent = "";
    s.items.forEach(function (it) { g.appendChild(makeTile(it, s.person_ids.length)); });
    el("revcard").classList.remove("hide"); updateReview(); el("revcard").scrollIntoView({behavior: "smooth"});
  });
}
function mergePreview(token) {
  api("/api/preview/" + token).then(function (s) {
    if (s.error || !rev) { return; }
    var g = el("revgrid"), nodes = {};
    s.items.forEach(function (it) { if (!rev.byId[it.id]) { rev.byId[it.id] = it; rev.items.push(it); g.appendChild(makeTile(it, s.person_ids.length)); } });
    document.querySelectorAll("#revgrid .tile").forEach(function (n) { nodes[n.dataset.id] = n; });
    rev.items.sort(function (a, b) { return a.taken < b.taken ? -1 : (a.taken > b.taken ? 1 : 0); });
    rev.items.forEach(function (it) { g.appendChild(nodes[it.id]); });
    updateReview();
  });
}
function poll() {
  api("/api/status").then(function (s) {
    var box = el("log"); box.classList.remove("hide"); box.textContent = s.log.join("\n"); box.scrollTop = box.scrollHeight;
    el("jobstage").textContent = s.running ? (s.cancel_requested ? "Cancelling…" : s.stage || "Working…") :
      (s.status === "interrupted" ? s.stage : s.status === "cancelled" ? "Cancelled." :
      (s.result && s.result.error ? s.result.error : s.status === "succeeded" ? "Finished." : ""));
    el("cancel").disabled = !s.running || s.cancel_requested;
    el("go").disabled = s.running; el("go").textContent = s.running ? "Working..." : "Generate"; el("prev").disabled = s.running;
    el("revmore").disabled = s.running;
    if (rev) { el("revgo").disabled = s.running || !checkedIds().length; }
    if (s.running) { timer = setTimeout(poll, 2000); return; }
    loadFilms();
    if (wantMore) {
      wantMore = false;
      if (s.result && s.result.added) { mergePreview(rev.token); } else if (s.result && s.result.error) { alert(s.result.error); }
    }
    if (wantPreview) { wantPreview = false; if (s.result && s.result.preview) { showPreview(s.result.preview); } }
  });
}
el("cancel").onclick = function () {
  api("/api/cancel", {}).then(function (r) {
    if (r.error) { el("jobstage").textContent = r.error; }
    else { el("jobstage").textContent = "Cancellation requested…"; }
  });
};
function hasMemoryTarget() {
  return Object.keys(chosen).length || selectedLocationValues("city-list").length || selectedLocationValues("state-list").length;
}
el("prev").onclick = function () {
  if (!hasMemoryTarget()) { alert("Select a person, city, or state."); return; }
  var f = form(); f.PREVIEW_EXTRA_PERCENT = el("xp").value; f.DRY_RUN = "false";
  wantPreview = true;
  api("/api/preview", f).then(function (r) { if (r._status === 409) { wantPreview = false; alert("A job is already running."); } poll(); });
};
el("revmore").onclick = function () {
  wantMore = true;
  api("/api/preview/more", {PREVIEW_TOKEN: rev.token, PREVIEW_EXTRA_PERCENT: el("xp").value}).then(function (r) {
    if (r._status === 409) { wantMore = false; alert("A job is already running."); }
    if (r._status === 404) { wantMore = false; alert(r.error); }
    poll();
  });
};
el("revview").onchange = updateReview;
el("revreset").onclick = function () { rev.on = {}; rev.items.forEach(function (it) { if (!it.spare) { rev.on[it.id] = true; } }); updateReview(); };
el("revall").onclick = function () { rev.items.forEach(function (it) { rev.on[it.id] = true; }); updateReview(); };
el("revnone").onclick = function () { rev.on = {}; updateReview(); };
el("revgo").onclick = function () {
  var ids = checkedIds(); if (!ids.length) { return; }
  var f = form(); f.PREVIEW_TOKEN = rev.token; f.PICK_IDS = ids;
  if (chapterCaptionsActive()) {
    f.PICK_CAPTIONS = {};
    rev.items.forEach(function (it) {
      var caption = (it.caption || "").trim();
      if (rev.on[it.id] && caption) { f.PICK_CAPTIONS[it.id] = caption; }
    });
  }
  api("/api/run", f).then(function (r) {
    if (r._status === 404 || r._status === 400) { alert(r.error); return; }
    if (r._status === 409) { alert("A job is already running."); }
    poll();
  });
};
el("go").onclick = function () {
  if (!hasMemoryTarget()) { alert("Select a person, city, or state."); return; }
  api("/api/run", form()).then(function (r) { if (r._status === 409) { alert("A job is already running."); } poll(); });
};
function fmt(n) { return (n / 1048576).toFixed(1) + " MB"; }
function loadFilms() {
  api("/api/films").then(function (list) {
    var box = el("films"); box.textContent = "";
    if (!list.length) { box.textContent = "No films yet."; return; }
    list.forEach(function (f) {
      var d = document.createElement("div"); d.className = "film";
      var t = document.createElement("div"); t.innerHTML = "<b></b> <span class='mut'></span>";
      var title = f.people.join(" & ");
      var place = locationDefaults(f.city).concat(locationDefaults(f.state)).join(", ");
      if (place) { title += (title ? " - " : "") + place; }
      t.querySelector("b").textContent = (title || f.name.split("_")[0]) +
        (f.chapters.length ? " - " + f.chapters.length + " chapters" : "");
      t.querySelector("span").textContent = f.created.slice(0, 16).replace("T", " ") + " - " + Math.round(f.seconds) + " s - " + f.clips + " clips - " + fmt(f.size);
      var v = document.createElement("video"); v.controls = true; v.preload = "metadata"; v.src = "/films/" + encodeURIComponent(f.name);
      var row = document.createElement("div"); row.className = "row";
      var dl = document.createElement("a"); dl.href = v.src + "?dl=1"; dl.download = f.name; dl.textContent = "Download";
      dl.className = "btn"; dl.style.cssText = "padding:9px 16px;border-radius:8px;background:var(--acc);color:#fff;text-decoration:none";
      var del = document.createElement("button"); del.className = "sec"; del.textContent = "Delete";
      del.onclick = function () { if (confirm("Delete this film?")) { api("/api/film/delete", {name: f.name}).then(loadFilms); } };
      var rv = document.createElement("button"); rv.className = "sec"; rv.textContent = "Review clips";
      var th = document.createElement("div"); th.className = "thumbs hide";
      rv.onclick = function () { if (th.childNodes.length) { th.classList.toggle("hide"); return; } th.classList.remove("hide"); loadClips(f.name, th); };
      row.appendChild(dl); row.appendChild(rv); row.appendChild(del);
      d.appendChild(t); d.appendChild(v); d.appendChild(row); d.appendChild(th); box.appendChild(d);
    });
  });
}
function loadClips(name, th) {
  api("/api/film/" + encodeURIComponent(name)).then(function (m) {
    m.assets.forEach(function (a) {
      var c = document.createElement("div"); var im = document.createElement("img");
      im.loading = "lazy"; im.src = "/thumb/" + a.id + "?s=thumb"; im.title = a.taken.slice(0, 10) + (a.place ? " - " + a.place : "");
      var b = document.createElement("button"); b.textContent = "Never use";
      b.onclick = function () { api("/api/reject", {ids: [a.id]}).then(function () { b.textContent = "Excluded"; b.disabled = true; im.style.opacity = .4; loadRejected(); }); };
      c.appendChild(im); c.appendChild(b); th.appendChild(c);
    });
  });
}
function loadRejected() {
  api("/api/rejected").then(function (r) {
    var info = el("rejinfo"), box = el("rej"); box.textContent = "";
    info.textContent = r.total ? r.total + " clip(s) will never be used. " : "Nothing excluded yet. Use Review clips on a film to exclude photos.";
    if (!r.total) { return; }
    var tg = document.createElement("button"); tg.className = "sec"; tg.textContent = "Show";
    tg.onclick = function () { box.classList.toggle("hide"); tg.textContent = box.classList.contains("hide") ? "Show" : "Hide"; };
    info.appendChild(tg); box.classList.add("hide");
    r.ids.forEach(function (id) {
      var c = document.createElement("div"), im = document.createElement("img"), b = document.createElement("button");
      im.loading = "lazy"; im.src = "/thumb/" + id + "?s=thumb"; b.textContent = "Restore";
      b.onclick = function () { api("/api/unreject", {ids: [id]}).then(loadRejected); };
      c.appendChild(im); c.appendChild(b); box.appendChild(c);
    });
  });
}
var setCtl = [];
function settingRow(it) {
  var row = document.createElement("div"); row.className = "set";
  row.dataset.text = (it.key + " " + it.help).toLowerCase();
  var left = document.createElement("div");
  var nm = document.createElement("code"); nm.textContent = it.key;
  var bd = document.createElement("span"); bd.className = "badge" + (it.source === "web" ? " web" : "");
  bd.textContent = it.source === "web" ? "set here" : (it.source === "env" ? "from Dockhand" : "default");
  var hp = document.createElement("div"); hp.className = "mut"; hp.textContent = it.help;
  left.appendChild(nm); left.appendChild(bd); left.appendChild(hp);
  var right = document.createElement("div"), c;
  if (it.kind === "select" || it.kind === "bool") {
    c = document.createElement("select");
    (it.kind === "bool" ? ["true", "false"] : it.choices).forEach(function (v) {
      var o = document.createElement("option"); o.value = v; o.textContent = v === "" ? "(blank: environment or default)" : v; c.appendChild(o);
    });
    c.value = it.value;
  } else {
    c = document.createElement("input"); c.type = it.secret ? "password" : "text"; c.autocomplete = "off";
    if (it.secret) { c.placeholder = it.set ? "hidden, type to replace" : "not set"; } else { c.value = it.value; c.placeholder = it.default || "blank"; }
  }
  c.dataset.key = it.key; c._orig = c.value; c.disabled = !!it.locked;
  right.appendChild(c);
  if (it.locked) { var lk = document.createElement("div"); lk.className = "lock"; lk.textContent = it.locked; right.appendChild(lk); }
  if (it.source === "web" && !it.locked) {
    var rs = document.createElement("button"); rs.className = "sec"; rs.style.marginTop = "6px"; rs.textContent = "Reset to environment";
    rs.onclick = function () { api("/api/settings", {reset: [it.key]}).then(function (r) { setMsg(r.error ? r.error : it.key + " reset."); loadSettings(); }); };
    right.appendChild(rs);
  }
  setCtl.push(c); row.appendChild(left); row.appendChild(right); return row;
}
function setMsg(t) { el("setmsg").textContent = t; }
function loadSettings() {
  api("/api/settings").then(function (s) {
    var box = el("setbox"); box.textContent = ""; setCtl = [];
    s.groups.forEach(function (g) {
      var d = document.createElement("details"); d.className = "grp";
      var sm = document.createElement("summary"); sm.textContent = g.name + " (" + g.items.length + ")"; d.appendChild(sm);
      g.items.forEach(function (it) { d.appendChild(settingRow(it)); });
      box.appendChild(d);
    });
    filterSettings();
  });
}
function filterSettings() {
  var q = el("setq").value.trim().toLowerCase();
  document.querySelectorAll("#setbox details").forEach(function (d) {
    var any = false;
    d.querySelectorAll(".set").forEach(function (r) { var ok = !q || r.dataset.text.indexOf(q) >= 0; r.style.display = ok ? "" : "none"; any = any || ok; });
    d.style.display = any ? "" : "none"; d.open = !!q && any;
  });
}
function saveSettings() {
  var ch = {};
  setCtl.forEach(function (c) { if (!c.disabled && c.value !== c._orig) { ch[c.dataset.key] = c.value; } });
  if (!Object.keys(ch).length) { setMsg("Nothing changed."); return; }
  api("/api/settings", {set: ch}).then(function (r) {
    if (r.error) { setMsg("Not saved: " + r.error); return; }
    setMsg("Saved " + Object.keys(ch).length + " setting(s). Schedule changes apply within a minute; everything else on the next film.");
    loadSettings(); api("/api/people").then(function (p) {
      if (p.people && p.people.length) { fillPeople(p.people); }
      defaultCities = locationDefaults(p.city); defaultStates = locationDefaults(p.state);
      if (Object.prototype.hasOwnProperty.call(ch, "CITY")) {
        cityTouched = false;
        el("city-list").querySelectorAll("input[type=checkbox]").forEach(function (cb) { cb.checked = false; });
      }
      if (Object.prototype.hasOwnProperty.call(ch, "STATE")) {
        stateTouched = false;
        el("state-list").querySelectorAll("input[type=checkbox]").forEach(function (cb) { cb.checked = false; });
      }
      refreshLocations();
    });
  });
}
el("settest").onclick = function () {
  setMsg("Testing...");
  api("/api/test/immich", {}).then(function (r) { setMsg(r.error ? "Immich: " + r.error : "Connected to Immich. " + r.named + " named people found."); });
};
el("setnote").onclick = function () {
  setMsg("Sending...");
  api("/api/test/notify", {}).then(function (r) {
    if (r.error) { setMsg(r.error); return; }
    setMsg((r.sent.length ? "Sent to: " + r.sent.join(", ") + ". " : "") + (r.errors.length ? "Failed: " + r.errors.join("; ") : ""));
  });
};
el("setq").oninput = filterSettings;
el("setsave").onclick = saveSettings; el("setsave2").onclick = saveSettings;
el("setreset").onclick = function () {
  if (confirm("Forget every setting saved on this page and go back to the Dockhand variables?")) { api("/api/settings/reset", {}).then(function () { setMsg("All saved settings forgotten."); loadSettings(); }); }
};
function fmtSize(n) { return n > 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.round(n / 1024) + " KB"; }
var musicInfo = {max_mb: 100, writable: true};
function loadMusic() {
  api("/api/music").then(function (m) {
    musicInfo = m;
    var sel = el("mus"), keep = sel.value;
    while (sel.options.length > 2) { sel.remove(2); }
    var box = el("mlist"); box.textContent = "";
    if (!m.files.length) { box.textContent = "No music yet. Upload an mp3 or m4a and films will use it."; }
    m.files.forEach(function (f) {
      var o = document.createElement("option"); o.value = f.name; o.textContent = f.name; sel.appendChild(o);
      var row = document.createElement("div"); row.className = "row"; row.style.marginTop = "6px";
      var nm = document.createElement("span"); nm.style.flex = "1"; nm.style.minWidth = "140px"; nm.textContent = f.name + "  (" + fmtSize(f.size) + ")";
      var au = document.createElement("audio"); au.controls = true; au.preload = "none"; au.src = "/music/" + encodeURIComponent(f.name); au.style.height = "32px";
      var rm = document.createElement("button"); rm.className = "sec"; rm.textContent = "Remove";
      rm.onclick = function () { if (confirm("Remove " + f.name + "?")) { api("/api/music/delete", {name: f.name}).then(loadMusic); } };
      row.appendChild(nm); row.appendChild(au); row.appendChild(rm); box.appendChild(row);
    });
    sel.value = keep;
    if (!m.writable) { el("mprog").textContent = "The music folder is read-only, so uploads will fail. Mount it without :ro."; }
  });
}
function uploadNext(files, i) {
  if (i >= files.length) { el("mprog").textContent = "Done."; el("mup").disabled = false; el("mfile").value = ""; loadMusic(); return; }
  var f = files[i];
  if (f.size > musicInfo.max_mb * 1048576) { el("mprog").textContent = f.name + " is over the " + musicInfo.max_mb + " MB limit."; el("mup").disabled = false; return; }
  var x = new XMLHttpRequest();
  x.open("POST", "/api/music/upload?name=" + encodeURIComponent(f.name));
  x.upload.onprogress = function (e) { if (e.lengthComputable) { el("mprog").textContent = "Uploading " + f.name + " (" + (i + 1) + "/" + files.length + "): " + Math.round(e.loaded / e.total * 100) + "%"; } };
  x.onload = function () {
    if (x.status === 200) { uploadNext(files, i + 1); return; }
    var msg = x.status; try { msg = JSON.parse(x.responseText).error; } catch (e) {}
    el("mprog").textContent = "Upload failed for " + f.name + ": " + msg; el("mup").disabled = false;
  };
  x.onerror = function () { el("mprog").textContent = "Upload failed for " + f.name + " (connection closed - a reverse proxy may limit upload size)."; el("mup").disabled = false; };
  x.send(f);
}
el("mup").onclick = function () {
  var files = el("mfile").files;
  if (!files.length) { el("mprog").textContent = "Choose one or more audio files first."; return; }
  el("mup").disabled = true; uploadNext(files, 0);
};
loadMusic();
api("/api/people").then(function (p) {
  fillPeople(p.people || []);
  if (p.max_people) { maxPeople = p.max_people; }
  defaultCities = locationDefaults(p.city); defaultStates = locationDefaults(p.state);
  var want = p.default || [];
  allPeople.forEach(function (a) { if (want.indexOf(a.name) >= 0 && !chosen[a.id]) { chosen[a.id] = a; } });
  if (p.default_percent) { el("gp").value = p.default_percent; }
  if (p.preview_extra !== undefined) {
    var xs = el("xp"), has = false;
    for (var q = 0; q < xs.options.length; q++) { if (String(xs.options[q].value) === String(p.preview_extra)) { has = true; } }
    if (!has) { var xo = document.createElement("option"); xo.value = p.preview_extra; xo.textContent = p.preview_extra + "% more"; xs.appendChild(xo); }
    xs.value = p.preview_extra;
  }
  renderPeople();
  refreshLocations();
  if (p.error) { el("films").textContent = p.error; }
});
loadRejected(); loadSettings();
toggle(); loadFilms(); api("/api/status").then(function (s) { if (s.running) { poll(); } });
</script></body></html>
"""


def list_films(cfg):
    out = []
    try:
        names = sorted((n for n in os.listdir(cfg.output_dir) if n.endswith(".mp4")),
                       key=lambda n: os.path.getmtime(os.path.join(cfg.output_dir, n)), reverse=True)
    except OSError:
        return out
    for n in names:
        if not n.endswith(".mp4"):
            continue
        p = os.path.join(cfg.output_dir, n)
        m = load_json(p[:-4] + ".json", {})
        cities, states = location_values(m.get("city")), location_values(m.get("state"))
        place = ", ".join(cities + states)
        people = m.get("people") or ([] if place else [n.split("_")[0]])
        out.append({"name": n, "size": os.path.getsize(p), "people": people,
                    "city": cities, "state": states,
                    "seconds": m.get("seconds", 0), "clips": len(m.get("assets", [])),
                    "chapters": m.get("chapters", []),
                    "created": m.get("created") or datetime.fromtimestamp(os.path.getmtime(p)).isoformat()})
    return out


class Web(BaseHTTPRequestHandler):
    cfg = None
    api = None

    def log_message(self, *a):
        pass

    def sec_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; media-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")

    def send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else (json.dumps(body) if not isinstance(body, str) else body).encode()
        self.send_response(code)
        self.sec_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        pw = self.cfg.web_password
        if not pw:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:]).decode("utf-8", "replace").split(":", 1)[-1]
                if hmac.compare_digest(given.encode(), pw.encode()):
                    return True
            except ValueError:
                pass
            time.sleep(1.0)  # a password was tried and was wrong
        self.send(401, "Password required", "text/plain", {"WWW-Authenticate": 'Basic realm="Hiero Memories"'})
        return False

    def serve_file(self, path, ctype, download_as=None):
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end, code = min(end, size - 1), 206
        self.send_response(code)
        self.sec_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if download_as:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % download_as.replace('"', ""))
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def fresh_cfg(self):
        try:
            self.cfg = Cfg()
            return True
        except ValueError as e:
            self.send(500, {"error": "A saved or environment setting is not valid: %s" % e})
            return False

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == "/health":
            return self.send(200, {"ok": True, "running": JOB["running"]})
        if not self.fresh_cfg() or not self.authed():
            return
        cfg = self.cfg
        if path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/people":
            try:
                api = web_api(cfg)
                if api is None:
                    return self.send(200, {"people": [], "error": "Set the Immich address and API key in Settings below."})
                people = [{"id": p["id"], "name": p["name"]} for p in api.list_people() if p.get("name")]
                defaults = [x.strip() for x in (cfg.person_name or "").split(",") if x.strip()]
                pct = int(cfg.group_percent) if cfg.group_percent > 0 else (1 if cfg.people_mode == "any" else 100)
                return self.send(200, {"people": sorted(people, key=lambda p: p["name"].lower()), "default": defaults,
                                       "default_percent": pct, "max_people": MAX_PEOPLE,
                                       "preview_extra": cfg.preview_extra, "city": cfg.cities, "state": cfg.states})
            except Exception as e:
                return self.send(200, {"people": [], "error": "Could not reach Immich: %s" % e})
        if path == "/api/status":
            return self.send(200, {"running": JOB["running"], "status": JOB["status"], "stage": JOB["stage"],
                                   "cancel_requested": JOB_CANCEL.is_set(), "result": JOB["result"],
                                   "started": JOB["started"], "log": list(LOGBUF)[-150:]})
        if path == "/api/films":
            return self.send(200, list_films(cfg))
        if path.startswith("/api/film/"):
            name = os.path.basename(path[len("/api/film/"):])
            m = load_json(os.path.join(cfg.output_dir, name[:-4] + ".json"), None) if name.endswith(".mp4") else None
            return self.send(200 if m else 404, m or {"error": "not found"})
        if path.startswith("/films/"):
            name = os.path.basename(path[len("/films/"):])
            p = os.path.join(cfg.output_dir, name)
            if name.endswith(".mp4") and os.path.isfile(p):
                dl = "dl=1" in (urlparse(self.path).query or "")
                return self.serve_file(p, "video/mp4", name if dl else None)
            return self.send(404, {"error": "not found"})
        if path == "/api/settings":
            return self.send(200, {"groups": settings_view(bool(cfg.web_password)), "password_set": bool(cfg.web_password),
                                   "path": settings_path()})
        if path == "/api/rejected":
            ids = load_json(rej_path(cfg), {"ids": {}}).get("ids", {})
            return self.send(200, {"ids": sorted(ids, key=lambda i: ids[i], reverse=True)[:300], "total": len(ids)})
        if path == "/api/music":
            writable = os.path.isdir(cfg.music_dir) and os.access(cfg.music_dir, os.W_OK)
            return self.send(200, {"files": list_music(cfg), "max_mb": cfg.max_upload_mb, "writable": writable})
        if path.startswith("/music/"):
            name = safe_music_name(path[len("/music/"):])
            p = os.path.join(cfg.music_dir, name) if name else ""
            if name and os.path.isfile(p):
                return self.serve_file(p, AUDIO_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream"))
            return self.send(404, {"error": "not found"})
        if path.startswith("/api/preview/"):
            try:
                return self.send(200, load_preview(cfg, path[len("/api/preview/"):]))
            except UserError as e:
                return self.send(404, {"error": str(e)})
        if path.startswith("/video/"):
            aid = path[len("/video/"):]
            if not ID_RE.fullmatch(aid):
                return self.send(400, {"error": "bad id"})
            api = web_api(cfg)
            if api is None:
                return self.send(400, {"error": "Immich is not configured"})
            r = None
            try:
                hdr = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
                r = api.s.get(api.base + "/assets/" + aid + "/video/playback", headers=hdr, stream=True, timeout=(10, 60))
                if r.status_code not in (200, 206):
                    return self.send(404, {"error": "video not available"})
                self.send_response(r.status_code)
                self.sec_headers()
                for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    if r.headers.get(h):
                        self.send_header(h, r.headers[h])
                self.end_headers()
                for chunk in r.iter_content(1 << 18):
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                self.close_connection = True
            finally:
                if r is not None:
                    r.close()
            return
        if path.startswith("/thumb/"):
            aid = path[len("/thumb/"):]
            if not ID_RE.fullmatch(aid) or "/" in aid:
                return self.send(400, {"error": "bad id"})
            try:
                small = parse_qs(urlparse(self.path).query).get("s") == ["thumb"]
                return self.send(200, web_api(cfg).preview(aid, "thumbnail" if small else "preview"), "image/jpeg",
                                 {"Cache-Control": "max-age=3600"})
            except Exception:
                return self.send(404, {"error": "no preview"})
        self.send(404, {"error": "not found"})

    def upload_music(self):
        cfg = self.cfg
        name = safe_music_name((parse_qs(urlparse(self.path).query).get("name") or [""])[0])
        size = int(self.headers.get("Content-Length") or 0)
        if not name:
            self.close_connection = True
            return self.send(400, {"error": "Unsupported file type. Use " + ", ".join(MUSIC_EXT)})
        if size <= 0 or size > cfg.max_upload_mb * 1048576:
            self.close_connection = True
            return self.send(413, {"error": "File is larger than the %d MB limit (MAX_UPLOAD_MB)" % cfg.max_upload_mb})
        dest = os.path.join(cfg.music_dir, name)
        try:
            os.makedirs(cfg.music_dir, exist_ok=True)
            with open(dest + ".part", "wb") as f:
                left = size
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left > 0:
                os.remove(dest + ".part")
                return self.send(400, {"error": "Upload was cut off, try again"})
            os.replace(dest + ".part", dest)
            if cfg.output_uid:
                os.chown(dest, int(cfg.output_uid), int(cfg.output_gid or cfg.output_uid))
        except OSError as e:
            return self.send(500, {"error": "Cannot write to the music folder (is the volume mounted read-only?): %s" % e})
        log("Music uploaded: %s (%.1f MB)" % (name, size / 1048576))
        self.send(200, {"name": name, "size": size})

    def same_site(self):
        origin = self.headers.get("Origin")
        if not origin:
            return not bool(self.cfg.web_password)

        def origin_key(value):
            try:
                parsed = urlparse(value)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
                    return None
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                return parsed.scheme.lower(), parsed.hostname.casefold(), port
            except ValueError:
                return None

        expected = set()
        host = self.headers.get("Host")
        if host:
            expected.add(origin_key("http://" + host))
        if self.cfg.public_url:
            expected.add(origin_key(self.cfg.public_url))
        expected.discard(None)
        return self.headers.get("Sec-Fetch-Site") != "cross-site" and origin_key(origin) in expected

    def do_POST(self):
        if not self.fresh_cfg() or not self.authed():
            return
        if not self.same_site():
            self.close_connection = True
            return self.send(403, {"error": "cross-site request refused"})
        if urlparse(self.path).path == "/api/music/upload":
            return self.upload_music()
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = 0
        if size > 1000000:
            self.close_connection = True
            return self.send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(size) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "expected a JSON object"})
        path = urlparse(self.path).path
        if path == "/api/cancel":
            if not JOB["running"]:
                return self.send(409, {"error": "no job is running"})
            JOB_CANCEL.set()
            log("Cancellation requested.")
            return self.send(200, {"ok": True})
        if path == "/api/preview/more":
            if JOB["running"]:
                return self.send(409, {"error": "a job is already running"})
            try:
                session = load_preview(self.cfg, str(body.get("PREVIEW_TOKEN")))
            except UserError as e:
                return self.send(404, {"error": str(e)})
            try:
                pct = max(1, min(300, int(float(body.get("PREVIEW_EXTRA_PERCENT") or self.cfg.preview_extra or 50))))
            except ValueError:
                pct = 50
            ov = {k: v for k, v in (session.get("params") or {}).items() if k in WEB_KEYS}
            ov.update({"SAMPLE_SIZE": str(max(1, int(round(session["main"] * pct / 100.0)))),
                       "PERSON_ID": ",".join(session["person_ids"]), "PERSON_NAME": ", ".join(session["people"]),
                       "CITY": location_json(session.get("city")), "STATE": location_json(session.get("state")),
                       "LOCATION_ONLY": "true" if not session["person_ids"] else "",
                       "LOCATION_FILTERS_SET": "true"})
            ov.pop("SEED", None)
            LOGBUF.clear()
            threading.Thread(target=lambda: _safe_job(ov, "more", session), daemon=True).start()
            return self.send(200, {"started": True})
        if path in ("/api/run", "/api/preview"):
            if JOB["running"]:
                return self.send(409, {"error": "a job is already running"})
            ov = {k: v for k, v in body.items() if k in WEB_KEYS}
            if ov.get("MUSIC_FILE") and ov["MUSIC_FILE"].lower() != "none":
                ov["MUSIC_FILE"] = safe_music_name(ov["MUSIC_FILE"]) or ""
            mode, picked = ("preview" if path == "/api/preview" else "film"), None
            if path == "/api/run" and body.get("PREVIEW_TOKEN"):
                try:
                    session = load_preview(self.cfg, str(body["PREVIEW_TOKEN"]))
                except UserError as e:
                    return self.send(404, {"error": str(e)})
                ids = [i for i in as_list(body.get("PICK_IDS")) if isinstance(i, str) and ID_RE.fullmatch(i)]
                if not ids:
                    return self.send(400, {"error": "Tick at least one clip to use."})
                valid_ids = {it["id"] for it in session["items"] if it["id"] in ids}
                try:
                    clip_captions = validate_clip_captions(body.get("PICK_CAPTIONS"), valid_ids)
                except UserError as e:
                    return self.send(400, {"error": str(e)})
                ov["PERSON_ID"], ov["PERSON_NAME"] = ",".join(session["person_ids"]), ", ".join(session["people"])
                ov["CITY"], ov["STATE"] = location_json(session.get("city")), location_json(session.get("state"))
                ov["LOCATION_ONLY"] = "true" if not session["person_ids"] else ""
                ov["LOCATION_FILTERS_SET"] = "true"
                picked = (session, ids, clip_captions)
            LOGBUF.clear()
            threading.Thread(target=lambda: _safe_job(ov, mode, picked), daemon=True).start()
            return self.send(200, {"started": True})
        if path == "/api/music/delete":
            name = safe_music_name(str(body.get("name", "")))
            p = os.path.join(self.cfg.music_dir, name) if name else ""
            if name and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError as e:
                    return self.send(500, {"error": str(e)})
                return self.send(200, {"deleted": name})
            return self.send(404, {"error": "not found"})
        if path == "/api/film/delete":
            name = os.path.basename(str(body.get("name", "")))
            p = os.path.join(self.cfg.output_dir, name)
            if name.endswith(".mp4") and os.path.isfile(p):
                for q in (p, p[:-4] + ".json"):
                    if os.path.isfile(q):
                        os.remove(q)
                return self.send(200, {"deleted": name})
            return self.send(404, {"error": "not found"})
        if path == "/api/settings":
            try:
                apply_settings(bool(self.cfg.web_password), body.get("set"), body.get("reset"))
            except UserError as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, {"ok": True, "saved": len(SAVED)})
        if path == "/api/locations":
            api = web_api(self.cfg)
            if api is None:
                return self.send(400, {"error": "Set the Immich address and API key in Settings first."})
            try:
                keys = {"MEMORY_MODE", "YEAR", "DATE_FROM", "DATE_TO", "LAST_DAYS"}
                loc_cfg = Cfg({k: v for k, v in body.items() if k in keys})
                validate_cfg(loc_cfg)
                return self.send(200, location_options(loc_cfg, api))
            except Exception as e:
                return self.send(400, {"error": explain_error(e)})
        if path == "/api/group-count":
            api = web_api(self.cfg)
            if api is None:
                return self.send(400, {"error": "Set the Immich address and API key in Settings first."})
            try:
                gcfg = Cfg({k: v for k, v in body.items() if k in WEB_KEYS})
                pids, names = resolve_people(gcfg, api)
                if len(pids) < 2:
                    return self.send(400, {"error": "Pick at least two people to count a group."})
                return self.send(200, {"n": len(pids), "names": names, "counts": group_counts(gcfg, api, pids)})
            except Exception as e:
                return self.send(400, {"error": explain_error(e)})
        if path == "/api/test/immich":
            api = web_api(self.cfg)
            if api is None:
                return self.send(400, {"error": "Set the Immich address and API key first."})
            try:
                people = api.list_people()
                return self.send(200, {"ok": True, "people": len(people),
                                       "named": sum(1 for x in people if x.get("name"))})
            except Exception as e:
                return self.send(400, {"error": explain_error(e)})
        if path == "/api/test/notify":
            c = self.cfg
            if not (c.ntfy_url or (c.tg_token and c.tg_chat) or c.webhook_url):
                return self.send(400, {"error": "No notification service is set up. Fill in ntfy, Telegram or a webhook above."})
            sent, errors = notify(c, "test", "Test from Hiero Memories", "If you can read this, notifications work.")
            return self.send(200, {"sent": sent, "errors": errors})
        if path == "/api/settings/reset":
            old = dict(SAVED)
            SAVED.clear()
            try:
                os.remove(settings_path())
            except OSError:
                pass
            return self.send(200, {"ok": True, "cleared": len(old)})
        if path == "/api/unreject":
            remove_rejected(self.cfg, [i for i in as_list(body.get("ids")) if isinstance(i, str)])
            return self.send(200, {"ok": True})
        if path == "/api/reject":
            ids = [i for i in as_list(body.get("ids")) if isinstance(i, str) and ID_RE.fullmatch(i)]
            return self.send(200, {"rejected_total": add_rejected(self.cfg, ids)})
        self.send(404, {"error": "not found"})


def _safe_job(ov, mode="film", picked=None):
    try:
        run_job(ov, mode=mode, picked=picked)
    except RuntimeError:
        pass


def serve_web(cfg, api):
    Web.cfg, Web.api = cfg, api
    if not cfg.web_password:
        log("WARNING: WEB_PASSWORD is not set. Anyone on your network can use this page. Set it, or keep the port LAN-only.")
    log("Web page on port %d (open http://<this machine>:%d)" % (cfg.web_port, cfg.web_port))
    ThreadingHTTPServer(("0.0.0.0", cfg.web_port), Web).serve_forever()


def main():
    if truthy(os.environ.get("RESET_SAVED_SETTINGS", "")):
        try:
            os.remove(settings_path())
            log("RESET_SAVED_SETTINGS: forgot the settings saved on the web page")
        except OSError:
            pass
    load_saved()
    try:
        cfg = Cfg()
    except ValueError as e:
        log("ERROR: a setting that should be a number is not: %s" % e)
        sys.exit(2)
    if not cfg.url or not cfg.key:
        log("ERROR: IMMICH_URL and IMMICH_API_KEY are required.")
        sys.exit(2)
    try:
        validate_cfg(cfg)
    except UserError as e:
        log("ERROR: %s" % e)
        sys.exit(2)
    initialize_job_status(cfg)
    for sig in (signal.SIGTERM, signal.SIGINT):  # as PID 1 the default would ignore SIGTERM
        signal.signal(sig, lambda *_: sys.exit(0))
    api = Immich(cfg.url, cfg.key)
    if cfg.list_people:
        for p in api.list_people():
            print("%-30s %s" % (p.get("name") or "(unnamed)", p["id"]))
        return
    scheduled = bool(cfg.run_at) or cfg.interval_hours > 0
    if cfg.run_mode == "web" and not (1 <= cfg.web_port <= 65535):
        log("ERROR: WEB_PORT must be a number from 1 to 65535 (got %s)." % cfg.web_port)
        sys.exit(2)
    if cfg.run_mode == "web":
        threading.Thread(target=scheduler_loop, args=(False,), daemon=True).start()
        serve_web(cfg, api)
        return
    if scheduled:
        scheduler_loop(True)
        return
    try:
        res = run_job({}, strict=True)
    except UserError:
        sys.exit(2)
    except Exception:
        sys.exit(1)
    if not res.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
