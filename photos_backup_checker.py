"""
Photos Backup Checker
Finds files that Google Photos can't back up, and makes lossless copies of the
ones that only fail because of their format (TIFF, BMP and so on).

Nothing is ever deleted. Originals can be moved out of the photos folder after
converting, and put back again.

Needs Python 3.10+ and: pillow numpy tifffile imagecodecs
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import threading
import time
import warnings
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import imagecodecs
import numpy as np
import tifffile
from PIL import Image, ImageCms, ImageOps

import logging

logging.getLogger("tifffile").setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore")
Image.init()                   # load every format now; doing it lazily isn't thread-safe
Image.MAX_IMAGE_PIXELS = None  # these are your own files, so allow big scans

# --------------------------------------------------------------------------
# Google's rules: https://support.google.com/photos/answer/6193313
# (checked December 2026). Edit here if Google changes them.
# --------------------------------------------------------------------------
PHOTO_OK = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".gif", ".avif"}
VIDEO_OK = {".mpg", ".mod", ".mmv", ".tod", ".wmv", ".asf", ".avi", ".divx", ".mov",
            ".m4v", ".3gp", ".3g2", ".mp4", ".m2t", ".m2ts", ".mts", ".mkv"}
MPEG_ODD = {".mpeg", ".mpe"}   # same format as .mpg, but not on the list
MAX_PHOTO_BYTES = 200 * 1000 * 1000
MAX_PHOTO_PIXELS = 200 * 1000 * 1000
MAX_VIDEO_BYTES = 10 * 1000 ** 3
MIN_SIDE = 256  # has to be larger than this

RAW = {".arw", ".srf", ".sr2", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".dng", ".raf",
       ".orf", ".ori", ".rw2", ".raw", ".rwl", ".pef", ".srw", ".x3f", ".3fr", ".fff",
       ".iiq", ".mrw", ".kdc", ".dcr", ".erf", ".mef", ".mos", ".gpr"}
# Cameras on Google's RAW list, as they name themselves inside the file. Only the ones
# checked against the help page are here, so add yours if it's listed there.
RAW_LISTED = {"ILCE-3000", "ILCE-5000", "ILCE-5100", "ILCE-6000", "ILCE-QX1"}
JPEG_ODD = {".jfif", ".jpe", ".jif", ".jfi", ".mpo", ".jps"}
IMAGE_NO = {".tif", ".tiff", ".bmp", ".dib", ".psd", ".psb", ".tga", ".pcx", ".ppm", ".pgm",
            ".pbm", ".pnm", ".jp2", ".j2k", ".jpf", ".jpx", ".ico", ".cur", ".svg", ".eps",
            ".ai", ".xcf", ".exr", ".hdr", ".jxl", ".jxr", ".wdp", ".wmf", ".emf", ".afphoto",
            ".cpt", ".pct", ".pict", ".sgi", ".dcm", ".fits"}
VIDEO_NO = {".flv", ".f4v", ".webm", ".ogv", ".vob", ".rm", ".rmvb", ".m2v",
            ".mxf", ".dv", ".ts", ".lrv", ".insv", ".360", ".swf", ".qt", ".m1v", ".ogm"}
NOT_MEDIA = {".xmp", ".aae", ".thm", ".ini", ".db", ".json", ".txt", ".xml", ".html", ".htm",
             ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".zip", ".7z", ".rar", ".lnk",
             ".url", ".exe", ".dll", ".dat", ".log", ".md", ".pp3", ".dop", ".cos", ".on1",
             ".lrcat", ".lrprev", ".lrdata", ".ctg", ".cpi", ".mpl", ".bdm", ".wav", ".mp3",
             ".m4a", ".aac", ".flac", ".scad", ".stl", ".py", ".js", ".css", ".tmp", ".bak",
             ".picasa", ".info", ".nfo", ".ds_store", ".ffs_db", ".part", ".pptx", ".ppt"}
SKIP_DIRS = {"$recycle.bin", "system volume information"}
# Files other programs own. Moving these can break a catalog or delete photos from iCloud.
APP_DIR_ENDS = (".lrdata", ".lrcat-data", ".lrlibrary", ".photoslibrary", ".cocatalog")
APP_DIRS = {"cache", "previewcache", "cachedocuments", "thumbnails"}
APP_EXT = {".lrcat", ".lrcat-wal", ".lrcat-shm", ".lrcat-lock", ".lrprev", ".luminar", ".luminarneo",
           ".luminarbackup", ".cocatalogdb", ".ffs_db", ".ffs_lock", ".lrtpreview"}


def folder_owner(name: str) -> str:
    """Who a folder belongs to, if it isn't the person's own."""
    n = name.lower()
    if n == "icloud photos":
        return "Synced by iCloud; moving it out could delete it from iCloud"
    if n.endswith(APP_DIR_ENDS) or ("luminar" in n and "catalog" in n) or n in APP_DIRS \
            or (n.startswith(".") and n != ".picasaoriginals"):
        return f"In another program's folder ({name})"
    return ""


FMT_EXT = {"JPEG": ".jpg", "MPO": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif",
           "AVIF": ".avif"}
CONVERTIBLE = {"TIFF", "BMP", "DIB", "PSD", "TGA", "PCX", "PPM", "JPEG2000"}
SNIFF = [f for f in ("JPEG", "PNG", "GIF", "BMP", "TIFF", "WEBP", "AVIF", "PSD", "JPEG2000")
         if f in Image.OPEN]
SNIFF_ALL = SNIFF + [f for f in ("TGA", "PCX", "PPM", "DIB") if f in Image.OPEN]

# key: (section, title)
GROUPS = {
    "type":     ("no", "Photo format Google doesn't accept"),
    "vtype":    ("no", "Video format Google doesn't accept"),
    "small":    ("no", "Too small (256 x 256 or less)"),
    "mp":       ("no", "Over 200 megapixels"),
    "mb":       ("no", "Photo over 200 MB"),
    "vmb":      ("no", "Video over 10 GB"),
    "empty":    ("no", "Empty (0 bytes)"),
    "bad":      ("no", "Damaged or unreadable"),
    "raw":      ("maybe", "RAW (depends on camera model)"),
    "mismatch": ("maybe", "Contents don't match the extension"),
    "jpegext":  ("maybe", "JPEG with an unusual extension"),
    "vext":     ("maybe", "MPEG video with an unlisted extension"),
    "thin":     ("maybe", "One side is 256 pixels or less"),
    "online":   ("maybe", "Online-only, so not checked"),
    "other":    ("other", "Not a photo or video"),
    "app":      ("app", "Belongs to another program"),
    "done":     ("done", "Already converted"),
}
# Subfolder names for files moved without converting
ASIDE = {"type": "Unsupported format", "vtype": "Unsupported video", "small": "Too small", "mp": "Over 200 MP",
         "mb": "Over 200 MB", "vmb": "Over 10 GB", "empty": "Empty", "bad": "Unreadable", "raw": "RAW",
         "mismatch": "Wrong extension", "jpegext": "Unusual extension", "vext": "Unusual extension",
         "thin": "One side too small", "online": "Online-only", "other": "Not photos", "app": "Other programs", "done": "Already converted"}
SECTIONS = {
    "no": "Can't be backed up",
    "maybe": "Might not be backed up",
    "other": "Not photos or videos",
    "app": "Other programs' files (left alone)",
    "done": "Already converted by this tool",
}

IS_WIN = os.name == "nt"
APPDIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "PhotosBackupChecker"
LOG_FIELDS = ["when", "source", "source_size", "source_mtime", "outputs", "exact", "note", "moved_to"]


def lp(path) -> str:
    """Windows long-path form, so paths over 260 characters still open."""
    p = os.path.abspath(str(path))
    if not IS_WIN or p.startswith("\\\\?\\"):
        return p
    return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return ""


# ==========================================================================
# Scanning
# ==========================================================================
@dataclass
class Item:
    path: str
    size: int
    mtime: float
    ext: str
    attrs: int = 0
    group: str = "ok"
    action: str = ""      # "convert", "copy" or ""
    dims: str = ""
    detail: str = ""
    twin: str = ""        # same-named file next to it that Google does accept
    real_ext: str = ""
    status: str = ""
    done_in: str = ""     # folder holding a copy made earlier
    done_png: bool = False
    owner: str = ""       # set if the file belongs to another program


def walk(root: str, stop: threading.Event, errors: list):
    stack = [(os.path.abspath(root), "")]
    while stack and not stop.is_set():
        folder, owner = stack.pop()
        try:
            entries = list(os.scandir(lp(folder)))
        except OSError as e:
            errors.append(f"{folder}: {e.strerror or e}")
            continue
        for e in entries:
            full = os.path.join(folder, e.name)
            try:
                st = e.stat(follow_symlinks=False)
                if e.is_symlink() or getattr(st, "st_reparse_tag", 0) == 0xA0000003:
                    continue  # links and junctions point at files found elsewhere
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in SKIP_DIRS:
                        stack.append((full, owner or folder_owner(e.name)))
                elif e.is_file(follow_symlinks=False):
                    ext = os.path.splitext(e.name)[1].lower()
                    if not ext and e.name.startswith("."):
                        ext = e.name.lower()
                    yield Item(full, st.st_size, st.st_mtime, ext, getattr(st, "st_file_attributes", 0),
                               owner=owner or ("Catalog, preview or sync file" if ext in APP_EXT else ""))
            except OSError as err:
                errors.append(f"{full}: {err.strerror or err}")


def raw_model(path: str) -> str:
    """Camera model from the first TIFF-style directory of a RAW file."""
    try:
        with open(lp(path), "rb") as f:
            head = f.read(8)
            en = {b"II": "<", b"MM": ">"}.get(head[:2])
            if not en:
                return ""
            f.seek(struct.unpack(en + "I", head[4:8])[0])
            count = struct.unpack(en + "H", f.read(2))[0]
            if count > 500:
                return ""
            table = f.read(count * 12)
            for i in range(0, len(table) - 11, 12):
                tag, typ, n = struct.unpack(en + "HHI", table[i:i + 8])
                if tag == 272 and typ == 2 and n < 200:
                    if n <= 4:
                        raw = table[i + 8:i + 8 + n]
                    else:
                        f.seek(struct.unpack(en + "I", table[i + 8:i + 12])[0])
                        raw = f.read(n)
                    return raw.split(b"\0")[0].decode("ascii", "replace").strip()
    except (OSError, struct.error):
        pass
    return ""


def sniff(path: str, formats) -> tuple[str, tuple[int, int]] | None:
    try:
        with open(lp(path), "rb") as f, Image.open(f, formats=formats) as im:
            return im.format, im.size
    except OSError as e:
        if isinstance(e, PermissionError):
            raise
    except Exception:
        pass
    try:  # TIFFs that Pillow doesn't know (float, unusual channel layouts)
        with open(lp(path), "rb") as f, tifffile.TiffFile(f) as tf:
            page = tf.pages[0]
            return "TIFF", (page.imagewidth, page.imagelength)
    except Exception:
        return None


def check(it: Item, done: dict) -> Item:
    """Decide which group a file belongs to."""
    classify(it)
    if it.owner:
        if it.group != "ok":
            it.group, it.action, it.detail = "app", "", it.owner
        return it
    prev = done.get(os.path.normcase(it.path))
    if prev and int(prev["source_size"]) == it.size and abs(float(prev["source_mtime"]) - it.mtime) < 3 \
            and all(os.path.exists(lp(o)) for o in prev["outputs"].split("|")):
        outs = prev["outputs"].split("|")
        it.group, it.detail = "done", "Copy: " + ", ".join(os.path.basename(o) for o in outs)
        it.done_in, it.done_png = os.path.dirname(outs[0]), outs[0].lower().endswith(".png")
    return it


def classify(it: Item) -> Item:
    ext = it.ext
    if ext in NOT_MEDIA:
        it.group = "other"
        return it
    if it.size == 0:
        it.group = "empty" if ext in PHOTO_OK | VIDEO_OK | MPEG_ODD | RAW | IMAGE_NO | VIDEO_NO | JPEG_ODD else "other"
        return it
    if ext in MPEG_ODD and it.size <= MAX_VIDEO_BYTES:
        it.group, it.action, it.real_ext, it.detail = "vext", "copy", ".mpg", "Copying it as .mpg is enough"
        if it.attrs & (0x400000 | 0x1000):
            it.group, it.action, it.detail = "online", "", "Right-click > Always keep on this device, then rescan"
        return it
    if ext in VIDEO_OK | MPEG_ODD:
        if it.size > MAX_VIDEO_BYTES:
            it.group = "vmb"
        return it
    if ext in VIDEO_NO:
        it.group, it.detail = "vtype", "Convert to MP4 with HandBrake or ffmpeg"
        return it
    if it.attrs & (0x400000 | 0x1000):
        # OneDrive placeholder: opening it would download it
        it.group, it.detail = "online", "Right-click > Always keep on this device, then rescan"
        return it
    if ext in RAW:
        if it.size > MAX_PHOTO_BYTES:
            it.group = "mb"
        else:
            it.detail = raw_model(it.path) or "Camera model not readable"
            if not (ext == ".arw" and it.detail in RAW_LISTED):
                it.group = "raw"
        return it

    try:
        found = sniff(it.path, SNIFF_ALL if ext in IMAGE_NO else SNIFF)
    except OSError as e:
        it.group, it.detail = "bad", f"Windows wouldn't open it: {e.strerror}"
        return it

    if not found:
        if ext in (".heic", ".heif"):
            try:
                with open(lp(it.path), "rb") as f:
                    ok = f.read(12)[4:8] == b"ftyp"
            except OSError:
                ok = False
            if not ok:
                it.group = "bad"
            elif it.size > MAX_PHOTO_BYTES:
                it.group = "mb"
        elif ext in PHOTO_OK | JPEG_ODD | {".tif", ".tiff", ".bmp"}:
            it.group = "bad"
        elif ext in IMAGE_NO:
            it.group, it.detail = "type", "This tool can't convert this format"
        else:
            it.group = "other"
        return it

    fmt, (w, h) = found
    it.dims = f"{w} x {h}"
    if w <= MIN_SIDE and h <= MIN_SIDE:
        it.group = "small"
        return it
    if w * h > MAX_PHOTO_PIXELS:
        it.group, it.detail = "mp", f"{w * h / 1e6:.0f} MP; needs shrinking or cropping"
        return it

    real = FMT_EXT.get(fmt)
    if not real:  # genuinely a format Google doesn't list
        it.group = "type"
        it.detail = fmt if ext in IMAGE_NO else f"Named {ext or '(nothing)'} but really {fmt}"
        if fmt in CONVERTIBLE:
            it.action = "convert"
        return it
    if it.size > MAX_PHOTO_BYTES:
        it.group = "mb"
        if fmt == "PNG":
            it.action = "convert"
        return it
    same = real == ext or (real == ".jpg" and ext in (".jpg", ".jpeg"))
    if not same:
        it.real_ext, it.action = real, "copy"
        if real == ".jpg" and ext in JPEG_ODD:
            it.group, it.detail = "jpegext", "Copying it as .jpg is enough"
        else:
            it.group, it.detail = "mismatch", f"Named {ext or '(nothing)'} but really {real}"
        return it
    if min(w, h) <= MIN_SIDE:
        it.group = "thin"
    return it


def scan(root: str, stop: threading.Event, progress=lambda n, p: None):
    """Returns (flagged items, counter of fine files by extension, folder errors)."""
    errors: list[str] = []
    done = read_log()
    files = []
    for it in walk(root, stop, errors):
        files.append(it)
        if len(files) % 500 == 0:
            progress(len(files), None)
    accepted: dict = defaultdict(list)
    for it in files:
        if it.ext in PHOTO_OK and it.size:
            stem = os.path.splitext(it.path)[0]
            accepted[os.path.normcase(stem)].append(os.path.basename(it.path))
    flagged, fine = [], Counter()

    def safe(it):
        if stop.is_set():
            return None
        try:
            return check(it, done)
        except Exception as e:
            it.group, it.detail = "bad", str(e) or type(e).__name__
            return it

    with ThreadPoolExecutor(8) as pool:
        for n, it in enumerate(pool.map(safe, files), 1):
            if it is None:
                break
            if it.group == "ok":
                fine[it.ext] += 1
            else:
                if it.group not in ("other", "done", "app"):
                    names = [n2 for n2 in accepted.get(os.path.normcase(os.path.splitext(it.path)[0]), [])
                             if n2 != os.path.basename(it.path)]
                    it.twin = names[0] if names else ""
                flagged.append(it)
            if n % 100 == 0 or n == len(files):
                progress(n, len(files))
    flagged.sort(key=lambda i: i.path.lower())
    return flagged, fine, errors


# ==========================================================================
# Log of finished conversions
# ==========================================================================
_log_lock = threading.Lock()


def read_log() -> dict:
    out = {}
    try:
        with open(APPDIR / "converted.csv", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row.get("source") and row.get("outputs"):
                    out[os.path.normcase(row["source"])] = row
    except (OSError, csv.Error):
        pass
    return out


def write_log(row: dict):
    with _log_lock:
        APPDIR.mkdir(parents=True, exist_ok=True)
        path = APPDIR / "converted.csv"
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
            w = csv.DictWriter(f, LOG_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)


def file_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(lp(path), "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def log_created(path: str):
    """Remembers exactly what this tool wrote, so undo can't delete anything else."""
    with _log_lock:
        APPDIR.mkdir(parents=True, exist_ok=True)
        with open(APPDIR / "created.csv", "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([path, os.path.getsize(lp(path)), file_hash(path)])


def read_rows(name: str, columns: int) -> list[list[str]]:
    try:
        with open(APPDIR / name, newline="", encoding="utf-8-sig") as f:
            return [row for row in csv.reader(f) if len(row) == columns]
    except (OSError, csv.Error):
        return []


# ==========================================================================
# Converting
# ==========================================================================
class Skip(Exception):
    """A reason, in plain words, for not converting a file."""


class Retry(Skip):
    """A reason that could go away (disk space, settings), so the original stays put."""


@dataclass
class Frame:
    arr: np.ndarray               # uint8 or uint16; HxW (grey) or HxWx2/3/4
    icc: bytes | None = None
    exif: dict = field(default_factory=dict)
    xmp: bytes | None = None
    exact: bool = True            # False if the pixels can't all be carried over
    notes: list = field(default_factory=list)


IFD0_KEEP = (270, 271, 272, 282, 283, 296, 305, 306, 315, 316, 33432, 18246, 40091, 40092,
             40093, 40094, 40095)


EXIF_IFD, GPS_IFD = 34665, 34853


def copy_exif(src) -> dict:
    """Camera, date and GPS tags only; a TIFF's layout tags must not be copied.
    Returns a plain dict, with the Exif and GPS blocks as nested dicts."""
    out: dict = {}
    if src is None:
        return out
    for tag in IFD0_KEEP:
        if tag in src:
            out[tag] = src[tag]
    for ifd in (EXIF_IFD, GPS_IFD):
        try:
            block = dict(src.get_ifd(ifd))
        except Exception:
            block = {}
        block.pop(40965, None)
        if block:
            out[ifd] = block
    return out


def _exif_bytes(tags: dict) -> bytes:
    e = Image.Exif()
    for tag, val in tags.items():
        e[tag] = val
    return e.tobytes()


def exif_bytes(tags: dict, notes: list) -> bytes | None:
    if not tags:
        return None
    try:
        return _exif_bytes(tags)
    except Exception:
        pass

    def usable(wrapped):
        try:
            _exif_bytes(wrapped)
            return True
        except Exception:
            return False
    # One malformed tag shouldn't cost the rest, so keep those that work alone
    good: dict = {}
    for tag, val in tags.items():
        if isinstance(val, dict):
            val = {k: v for k, v in val.items() if usable({tag: {k: v}})}
        if val != {} and usable({tag: val}):
            good[tag] = val
    notes.append("some metadata skipped")
    try:
        return _exif_bytes(good) if good else None
    except Exception:
        notes.append("metadata not copied")
        return None


DATE_RE = re.compile(r"^(19|20)\d\d:[01]\d:[0-3]\d [0-2]\d:[0-5]\d:[0-5]\d")


def ensure_date(exif: dict, xmp: bytes | None, mtime: float, use_mtime: bool, notes: list):
    """Google Photos sorts by 'date taken'; fill it in if the file has none."""
    sub = dict(exif.get(EXIF_IFD, {}))
    if DATE_RE.match(str(sub.get(36867, ""))):
        return
    when, modified = None, time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(mtime))
    if xmp:
        m = re.search(rb'(?:exif:DateTimeOriginal|photoshop:DateCreated)(?:="|>)'
                      rb'(\d{4})(?:-(\d\d)(?:-(\d\d)(?:T(\d\d):(\d\d)(?::(\d\d))?)?)?)?', xmp)
        if m:
            y, mo, d, hh, mm, ss = [x.decode() if x else None for x in m.groups()]
            known = ":".join(x for x in (y, mo, d) if x and x != "00")
            if hh:
                when = f"{y}:{mo}:{d} {hh}:{mm}:{ss or '00'}"
            elif modified.startswith(known):
                when = modified          # agrees with what's known, and has a time
            else:
                # A partial date still beats the day the file was scanned or edited.
                # Noon, so a time zone shift can't push it onto another day.
                when = f"{y}:{mo if mo and mo != '00' else '01'}:{d if d and d != '00' else '01'} 12:00:00"
                if DATE_RE.match(when):
                    notes.append(f"only a partial date was recorded ({known.replace(':', '-')}), "
                                 "so the rest was filled in")
    if not (when and DATE_RE.match(when)):
        if not use_mtime:
            return
        when = modified
        notes.append("date taken set from the file's modified date")
    sub[36867] = when
    exif[EXIF_IFD] = sub


def orient(arr: np.ndarray, o) -> np.ndarray:
    if o == 2: return arr[:, ::-1]
    if o == 3: return arr[::-1, ::-1]
    if o == 4: return arr[::-1]
    if o == 5: return arr.swapaxes(0, 1)
    if o == 6: return arr[::-1].swapaxes(0, 1)
    if o == 7: return arr[::-1, ::-1].swapaxes(0, 1)
    if o == 8: return arr[:, ::-1].swapaxes(0, 1)
    return arr


def from_pillow(im: Image.Image) -> tuple[np.ndarray, bytes | None, bool, list]:
    """Turn any Pillow image into an 8-bit array (or 16-bit grey)."""
    im.load()
    icc = im.info.get("icc_profile") or None
    im2 = ImageOps.exif_transpose(im) or im
    mode, notes, exact = im2.mode, [], True
    if mode in ("L", "RGB", "RGBA"):
        pass
    elif mode == "1":
        im2 = im2.convert("L")
    elif mode in ("P", "PA"):
        im2 = im2.convert("RGBA" if mode == "PA" or "transparency" in im2.info else "RGB")
    elif mode == "LA":
        im2 = im2.convert("RGBA")
    elif mode == "RGBX":
        im2 = im2.convert("RGB")
        exact = False
        notes.append("extra channel (infrared?) left out")
    elif mode.startswith("I;16"):
        return np.asarray(im2).astype(np.uint16), icc, True, notes
    elif mode in ("CMYK", "LAB", "YCbCr"):
        exact = False
        notes.append(f"colours converted from {mode}")
        done = False
        if icc and mode != "YCbCr":
            try:
                im2 = ImageCms.profileToProfile(
                    im2, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                    ImageCms.createProfile("sRGB"), outputMode="RGB")
                done = True
            except Exception:
                pass
        if not done and mode == "LAB":
            im2 = ImageCms.profileToProfile(im2, ImageCms.createProfile("LAB"),
                                            ImageCms.createProfile("sRGB"), outputMode="RGB")
        elif not done:
            im2 = im2.convert("RGB")
        icc = None
    else:
        raise Skip(f"unusual pixel type ({mode})")
    return np.asarray(im2), icc, exact, notes


def tiff_frames(path: str):
    """Yields each full-size page of a TIFF, using the tifffile decoder where the
    values must come through untouched, and Pillow for palettes, fax and JPEG data."""
    with open(lp(path), "rb") as fh, tifffile.TiffFile(fh) as tf:
        pages = [(i, p.aspage()) for i, p in enumerate(tf.pages)]
        main = [(i, p) for i, p in pages if not (int(p.subfiletype or 0) & 5)] or pages[:1]
        # Scanner previews aren't always marked as such: drop much smaller pages
        biggest = max(p.imagewidth * p.imagelength for _, p in main)
        full = [(i, p) for i, p in main if p.imagewidth * p.imagelength * 10 >= biggest]
        with open(lp(path), "rb") as fh2:
            try:
                im = Image.open(fh2, formats=["TIFF"])
            except Exception:
                im = None
            for i, page in full:
                yield len(full), tiff_page(page, im, i, len(pages) - len(full))


def second_opinion(im: Image.Image, arr: np.ndarray, premultiplied: bool = False) -> bool:
    """Decodes a compressed TIFF page again with libtiff and compares the two."""
    try:
        im.load()
        ref = np.asarray(ImageOps.exif_transpose(im) or im)
    except Exception:
        return False
    if ref.ndim == 3 and arr.ndim == 3:
        n = 3 if ref.shape[-1] != arr.shape[-1] or im.mode == "RGBX" else arr.shape[-1]
        ref, arr = ref[..., :n], arr[..., :n]
    if ref.shape != arr.shape:
        return False
    if arr.dtype == np.uint16 and ref.dtype == np.uint8:   # libtiff route keeps the top 8 bits
        arr = arr >> 8
    if premultiplied:      # both undo the multiplication, but round it differently
        return bool(np.abs(ref.astype(np.int32) - arr.astype(np.int32)).max() <= 1)
    return np.array_equal(ref, arr)


def tiff_page(page, im, index: int, dropped: int) -> Frame:
    def tag(code):
        t = page.tags.get(code)
        return t.value if t is not None else None

    notes, exact, exif, premultiplied = [], True, {}, False
    if im is not None:
        try:
            im.seek(index)
            exif = copy_exif(im.getexif())
        except Exception:
            notes.append("metadata not copied")
    if tag(37724):
        notes.append("flattened; Photoshop layers stay in the original")
    bits = page.bitspersample
    bits = max(bits) if isinstance(bits, (tuple, list)) else bits
    photometric = int(page.photometric)
    sampleformat = page.sampleformat
    if isinstance(sampleformat, (tuple, list)):
        sampleformat = max(sampleformat)
    icc, xmp = tag(34675), tag(700)
    icc = bytes(icc) if icc else None
    if isinstance(xmp, str):
        xmp = xmp.encode("utf-8")
    xmp = bytes(xmp).strip(b"\0 \r\n") if xmp else None

    # The decoder fills missing data with black instead of complaining, so check first
    size = page.parent.filehandle.size
    if not page.dataoffsets or any(c <= 0 or o + c > size for o, c in
                                   zip(page.dataoffsets, page.databytecounts)):
        raise Skip("damaged: part of the image data is missing")

    if bits in (8, 16) and photometric in (0, 1, 2) and int(sampleformat or 1) == 1:
        try:
            arr = page.asarray()
        except MemoryError:
            raise
        except Exception:
            raise Skip("damaged or in an unsupported compression")
        n = page.samplesperpixel
        if arr.ndim > 2 and n > 1 and int(page.planarconfig or 1) == 2:
            arr = np.moveaxis(arr, 0, -1)
        arr = arr.reshape(page.imagelength, page.imagewidth, n) if n > 1 else \
            arr.reshape(page.imagelength, page.imagewidth)
        if arr.dtype not in (np.uint8, np.uint16):
            raise Skip(f"unusual pixel type ({arr.dtype})")
        if photometric == 0:
            if n > 1:
                raise Skip("unusual channel layout")
            arr = np.iinfo(arr.dtype).max - arr
        colour = 3 if photometric == 2 else 1
        if n > colour:
            extra = page.extrasamples or ()
            first = int(extra[0]) if len(extra) else 0
            keep_alpha = first in (1, 2)
            if n > colour + (1 if keep_alpha else 0):
                exact = False
                notes.append("extra channel (infrared?) left out")
            if keep_alpha:
                arr = arr[..., :colour + 1]
                top = np.iinfo(arr.dtype).max
                if first == 1 and (arr[..., -1] != top).any():
                    a = arr[..., -1:].astype(np.float64)
                    rgb = np.where(a > 0, arr[..., :-1] * float(top) / np.maximum(a, 1), 0)
                    arr = np.concatenate([np.clip(np.rint(rgb), 0, top).astype(arr.dtype), arr[..., -1:]], -1)
                    exact, premultiplied = False, True
                    notes.append("premultiplied transparency converted")
            else:
                arr = arr[..., :colour]
                arr = arr[..., 0] if colour == 1 else arr
        arr = orient(arr, int(tag(274) or 1))
        if int(page.compression) != 1 and im is not None and photometric != 0 \
                and not (premultiplied and arr.dtype == np.uint16) \
                and not second_opinion(im, arr, premultiplied):
            exact = False
            notes.append("possible damage: two decoders disagree, so compare this copy by eye")
    elif bits <= 8:
        if im is None:
            raise Skip("couldn't decode this TIFF")
        try:
            arr, icc, exact, more = from_pillow(im)
        except Skip:
            raise
        except Exception as e:
            raise Skip(f"couldn't decode this TIFF ({e})")
        notes += more
    elif int(sampleformat or 1) == 3 or bits == 32:
        raise Skip(f"{bits}-bit HDR/float TIFF; export it from a photo editor instead")
    else:
        raise Skip(f"unusual TIFF type ({bits}-bit, photometric {photometric})")
    if dropped:
        notes.append("embedded preview left out")
    if xmp:
        xmp = re.sub(rb'(tiff:Orientation(?:="|>))\d', rb"\g<1>1", xmp)
    return Frame(arr, icc, exif, xmp, exact, notes)


def other_frames(path: str):
    with open(lp(path), "rb") as fh:
        head = fh.read(32)
        fh.seek(0)
        im = Image.open(fh, formats=SNIFF_ALL)
        fmt, exact, notes = im.format, True, []
        exif = im.getexif()
        xmp = im.info.get("xmp")
        if fmt == "PSD":
            exact = False
            notes.append("flattened; layers stay in the original")
            for code, _name, data in getattr(im, "resources", []):
                if code == 1058:
                    exif = Image.Exif()
                    exif.load(data)
                elif code == 1060:
                    xmp = data
        if fmt == "JPEG2000":
            fh.seek(0)
            arr = imagecodecs.jpeg2k_decode(fh.read())
            if arr.dtype != np.uint8 or not (arr.ndim == 2 or arr.shape[-1] in (3, 4)):
                raise Skip("high bit-depth JPEG 2000; export it from a photo editor instead")
            yield 1, Frame(arr, im.info.get("icc_profile"), copy_exif(exif), xmp, True, notes)
            return
        if fmt == "PPM":
            fh.seek(0)     # comments can make this header long
            vals = re.findall(rb"\d+", re.sub(rb"#[^\n]*", b"", fh.read(65536))[2:])
            if head[1:2] not in (b"1", b"4") and (len(vals) < 3 or vals[2] != b"255"):
                raise Skip("high bit-depth PPM; export it from a photo editor instead")
        if fmt == "PNG" and head[24] == 16:
            fh.seek(0)
            arr = imagecodecs.png_decode(fh.read())
            fr = Frame(arr, im.info.get("icc_profile"), copy_exif(exif), xmp, True, notes)
            fr.arr = orient(to8(fr), exif.get(274, 1))
            yield 1, fr
            return
        arr, icc, ok, more = from_pillow(im)
        yield 1, Frame(arr, icc, copy_exif(exif), xmp, exact and ok, notes + more)


def to8(fr: Frame) -> np.ndarray:
    a = fr.arr
    if not (a % 257).any():          # 8-bit data stored in a 16-bit file
        return (a // 257).astype(np.uint8)
    fr.exact = False
    fr.notes.append("reduced from 16 to 8 bits per colour")
    return ((a.astype(np.uint32) + 128) // 257).astype(np.uint8)


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def encode(fr: Frame, keep16: bool) -> tuple[bytes, str]:
    arr = fr.arr
    if arr.dtype == np.uint16:
        if not keep16 or not (arr % 257).any():
            arr = to8(fr)
    arr = np.ascontiguousarray(arr)
    fr.arr = arr
    exif = exif_bytes(fr.exif, fr.notes)
    space = fr.icc[16:20] if fr.icc else b""
    grey = arr.ndim == 2 or arr.shape[-1] == 2
    if fr.icc and space != (b"GRAY" if grey else b"RGB "):
        if not (grey and space == b"RGB "):
            fr.icc, space = None, b""
            fr.notes.append("mismatched colour profile dropped")
    # WebP is always RGB, so it can't carry a greyscale colour profile; those go to PNG.
    # 16383 is the longest side a WebP can have.
    if arr.dtype == np.uint8 and max(arr.shape[:2]) <= 16383 and space != b"GRAY":
        img = Image.fromarray(arr if arr.ndim == 2 or arr.shape[-1] != 2
                              else np.dstack([arr[..., :1]] * 3 + [arr[..., 1:]]))
        if img.mode == "L":
            img = img.convert("RGB")
        buf, extra = io.BytesIO(), {}
        if fr.icc: extra["icc_profile"] = fr.icc
        if exif: extra["exif"] = exif
        if fr.xmp: extra["xmp"] = fr.xmp
        img.save(buf, "WEBP", lossless=True, quality=50, method=3, exact=True, **extra)
        return buf.getvalue(), ".webp"
    data = imagecodecs.png_encode(arr, level=6)
    chunks = b""
    if fr.icc and not (grey and space == b"RGB "):
        chunks += png_chunk(b"iCCP", b"ICC profile\0\0" + zlib.compress(fr.icc))
    if exif:
        chunks += png_chunk(b"eXIf", exif[6:] if exif.startswith(b"Exif\0\0") else exif)
    if fr.xmp:
        chunks += png_chunk(b"iTXt", b"XML:com.adobe.xmp\0\0\0\0\0" + fr.xmp)
    return data[:33] + chunks + data[33:], ".png"


def same_pixels(path: str, arr: np.ndarray) -> bool:
    """Reads a finished file back from disk and compares every pixel."""
    with open(lp(path), "rb") as f:
        data = f.read()
    if data[:4] == b"\x89PNG":
        got = imagecodecs.png_decode(data)
        return got.dtype == arr.dtype and got.shape == arr.shape and np.array_equal(got, arr)
    if arr.dtype != np.uint8:
        return False
    with Image.open(io.BytesIO(data)) as im:
        if im.size != (arr.shape[1], arr.shape[0]):
            return False
        n = 1 if arr.ndim == 2 else arr.shape[-1]
        got = np.asarray(im.convert("RGBA" if n in (2, 4) else "RGB"))
    if n in (1, 2):
        g = arr if n == 1 else arr[..., 0]
        ok = all(np.array_equal(got[..., c], g) for c in range(3))
        return ok and (n == 1 or np.array_equal(got[..., 3], arr[..., 1]))
    return np.array_equal(got, arr)


@dataclass
class Options:
    root: str
    outdir: str = ""        # empty: next to the original
    movedir: str = ""       # empty: leave originals alone
    move_failed: bool = True  # also move files that can't be converted
    keep16: bool = True
    fill_date: bool = True


_names_lock = threading.Lock()
_names_taken: set[str] = set()


def place(tmp: str, folder: str, stem: str, src_ext: str, ext: str, is_same) -> tuple[str, bool]:
    """Moves tmp to a free name. Never overwrites. Returns (path, was already there)."""
    n = 1
    while True:
        name = stem + ext if n == 1 else f"{stem} ({src_ext.lstrip('.') or 'copy'}{'' if n == 2 else f' {n - 1}'}){ext}"
        target = os.path.join(folder, name)
        key = os.path.normcase(target)
        with _names_lock:
            free = key not in _names_taken and not os.path.exists(lp(target))
            if free:
                _names_taken.add(key)
        if free:
            try:
                os.rename(lp(tmp), lp(target))
            finally:
                with _names_lock:
                    _names_taken.discard(key)
            return target, False
        try:
            if is_same(target):
                os.remove(lp(tmp))
                return target, True
        except Exception:
            pass
        n += 1


def same_bytes(a: str, b: str) -> bool:
    if os.path.getsize(lp(a)) != os.path.getsize(lp(b)):
        return False
    with open(lp(a), "rb") as x, open(lp(b), "rb") as y:
        while True:
            p, q = x.read(1 << 20), y.read(1 << 20)
            if p != q:
                return False
            if not p:
                return True


_move_lock = threading.Lock()
NOT_CONVERTED = "_Could not convert"
MOVED_ASIDE = "_Moved without converting"


def safe_move(src: str, dest: str):
    """Moves a file without overwriting. Between drives, the source is only removed
    after the copy has been compared with it."""
    if os.path.exists(lp(dest)):
        raise FileExistsError(17, "that name is taken", dest)
    os.makedirs(lp(os.path.dirname(dest)), exist_ok=True)
    try:
        os.rename(lp(src), lp(dest))
        return
    except FileExistsError:
        raise
    except OSError:
        pass   # most likely a different drive
    part = dest + ".part"
    try:
        shutil.copy2(lp(src), lp(part))
        if not same_bytes(src, part):
            raise OSError(5, "the moved copy didn't match")
        os.rename(lp(part), lp(dest))
    finally:
        if os.path.exists(lp(part)):
            os.remove(lp(part))
    try:
        os.remove(lp(src))
    except OSError:
        os.remove(lp(dest))   # source is locked or read-only: leave it as the only one
        raise


def sidecars(path: str, outputs: list[str]) -> list[str]:
    """Edit files (.xmp, .pp3) that belong to this photo and to nothing else."""
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    found = [n for n in (name + ".xmp", name + ".pp3") if os.path.exists(lp(os.path.join(folder, n)))]
    if os.path.exists(lp(os.path.join(folder, stem + ".xmp"))):
        made = {os.path.normcase(os.path.basename(o)) for o in outputs}
        others = {os.path.splitext(n)[1].lower() for n in os.listdir(lp(folder))
                  if os.path.splitext(n)[0].lower() == stem.lower() and n.lower() != name.lower()
                  and os.path.normcase(n) not in made} - {".xmp"}
        # A RAW file owns the .xmp; otherwise only take it if no other photo could
        if not others & RAW and (ext.lower() in RAW or not others):
            found.append(stem + ".xmp")
    return [os.path.join(folder, n) for n in found]


def move_out(it: Item, opt: Options, sub: str, outputs=()) -> tuple[str, str]:
    """Moves an original and its edit files to the archive folder, keeping subfolders.
    Returns (new path, problem)."""
    if it.owner:
        return "", "it belongs to another program"
    extra = sidecars(it.path, list(outputs))
    moved, problem = move_one(it.path, opt, sub)
    if moved:
        for side in extra:
            move_one(side, opt, sub)
    return moved, problem


def move_one(path: str, opt: Options, sub: str) -> tuple[str, str]:
    rel = os.path.relpath(path, opt.root)
    base, ext = os.path.splitext(os.path.normpath(os.path.join(opt.movedir, sub, rel)))
    with _move_lock:
        n, dest = 1, base + ext
        while os.path.exists(lp(dest)):
            n += 1
            dest = f"{base} ({n}){ext}"
        try:
            APPDIR.mkdir(parents=True, exist_ok=True)
            with open(APPDIR / "moves.csv", "a", newline="", encoding="utf-8") as f:
                # logged first, so a crash can't leave a moved file unrecorded
                csv.writer(f).writerow([time.strftime("%Y-%m-%d %H:%M:%S"), path, dest])
            safe_move(path, dest)
            return dest, ""
        except OSError as e:
            return "", e.strerror or str(e)


def moved_files(root: str) -> tuple[list[tuple[str, str]], list[str]]:
    """[(original path, where it is now)] for moved files that can go back under root,
    and a line about each one that can't."""
    top = os.path.normcase(os.path.abspath(root)).rstrip("\\/") + os.sep
    found = {row[2]: row[1] for row in read_rows("moves.csv", 3)
             if os.path.normcase(row[1]).startswith(top)}
    pairs, problems = [], []
    for now, src in found.items():
        here, there = os.path.exists(lp(src)), os.path.exists(lp(now))
        if there and not here:
            pairs.append((src, now))
        elif there:
            problems.append(f"Not put back, because another file now has its name: {src}  (original: {now})")
        elif not here and not any(o != now and os.path.exists(lp(o)) for o, x in found.items() if x == src):
            problems.append(f"Not found in either place: {src}  (was moved to: {now})")
    return pairs, problems


def remove_empty_folders(src: str, now: str):
    """Removes the subfolders this tool made for one file, if they're empty. Only goes up
    as far as the folder names match the original's, so nothing else is touched."""
    a, b = os.path.dirname(src), os.path.dirname(now)
    while os.path.basename(b) and os.path.normcase(os.path.basename(a)) == os.path.normcase(os.path.basename(b)):
        try:
            os.rmdir(lp(b))   # fails unless the folder is empty
        except OSError:
            return
        a, b = os.path.dirname(a), os.path.dirname(b)
    for _ in range(2):        # "_Moved without converting/Too small" and the like
        if os.path.basename(b) in {NOT_CONVERTED, MOVED_ASIDE} or \
                os.path.basename(os.path.dirname(b)) == MOVED_ASIDE:
            try:
                os.rmdir(lp(b))
            except OSError:
                return
            b = os.path.dirname(b)


def put_back_all(pairs, delete_copies: bool, stop: threading.Event, progress=lambda n: None):
    """Returns (number restored, number of copies deleted, problems)."""
    restored, problems = [], []
    for n, (src, now) in enumerate(pairs, 1):
        if stop.is_set():
            break
        try:
            safe_move(now, src)
            restored.append(src)
            remove_empty_folders(src, now)
        except OSError as e:
            problems.append(f"Not put back ({e.strerror or e}): {src}  (original: {now})")
        progress(n)
    deleted = 0
    if delete_copies:
        made = {os.path.normcase(p): (size, digest) for p, size, digest in read_rows("created.csv", 3)}
        sources = defaultdict(set)      # copy -> every original it stands in for
        for row in read_rows("converted.csv", len(LOG_FIELDS))[1:]:
            for o in row[4].split("|"):
                sources[o].add(row[1])
        back = {os.path.normcase(x) for x in restored}
        for copy, froms in sources.items():
            if not any(os.path.normcase(x) in back for x in froms) or not os.path.exists(lp(copy)):
                continue
            if not all(os.path.exists(lp(x)) for x in froms):
                problems.append(f"Copy kept, because another original still relies on it: {copy}")
                continue
            try:
                known = made.get(os.path.normcase(copy))
                if not known or (str(os.path.getsize(lp(copy))), file_hash(copy)) != known:
                    problems.append("Copy kept, because it has changed or this tool can't be sure it "
                                    f"made it: {copy}")
                    continue
                os.remove(lp(copy))
                deleted += 1
            except OSError as e:
                problems.append(f"Copy not deleted ({e.strerror or e}): {copy}")
    return len(restored), deleted, problems


def process(it: Item, opt: Options) -> dict:
    """Converts one file. Returns {'outputs', 'exact', 'note', 'bytes'}; raises Skip if it can't."""
    st = os.stat(lp(it.path))
    src_dir, name = os.path.split(it.path)
    stem, src_ext = os.path.splitext(name)
    rel = os.path.relpath(src_dir, opt.root)
    folder = os.path.normpath(os.path.join(opt.outdir, rel)) if opt.outdir else src_dir
    keep16 = opt.keep16
    if it.done_in:   # check the earlier copy again instead of making another
        folder, keep16 = it.done_in, it.done_png
    os.makedirs(lp(folder), exist_ok=True)
    try:
        free = shutil.disk_usage(lp(folder)).free
    except OSError:
        free = None   # some network drives don't say
    # A plain copy needs its own size; a converted one can come out bigger than a compressed source.
    # The extra 500 MB keeps the drive from filling up completely.
    need = st.st_size * (1 if it.action == "copy" else 2) + 500_000_000
    if free is not None and free < need:
        raise Retry("not enough free disk space")
    outputs, exact, notes, total = [], True, [], 0
    tmp = os.path.join(folder, f".{name}.{threading.get_ident()}.part")
    try:
        if it.action == "copy":
            shutil.copyfile(lp(it.path), lp(tmp))
            if not same_bytes(it.path, tmp):
                raise Retry("copy didn't match the original")
            os.utime(lp(tmp), (st.st_atime, st.st_mtime))
            out, reused = place(tmp, folder, stem, src_ext, it.real_ext, lambda t: same_bytes(t, it.path))
            if not reused:
                log_created(out)
            outputs, total = [out], st.st_size
        else:
            with open(lp(it.path), "rb") as f:
                magic = f.read(4)
            is_tiff = magic[:2] in (b"II", b"MM") and magic[2:] in (b"*\0", b"\0*", b"+\0", b"\0+")
            for i, (count, fr) in enumerate((tiff_frames if is_tiff else other_frames)(it.path), 1):
                ensure_date(fr.exif, fr.xmp, st.st_mtime, opt.fill_date, fr.notes)
                data, ext = encode(fr, keep16)
                if len(data) > MAX_PHOTO_BYTES:
                    hint = "; try the 8-bit option" if fr.arr.dtype == np.uint16 else ""
                    raise Retry(f"still {human(len(data))} after converting{hint}")
                with open(lp(tmp), "wb") as f:
                    f.write(data)
                if not same_pixels(tmp, fr.arr):
                    raise Retry("the check failed: pixels didn't match")
                os.utime(lp(tmp), (st.st_atime, st.st_mtime))
                page = f"{stem}_p{i}" if count > 1 else stem
                out, reused = place(tmp, folder, page, src_ext, ext, lambda t, a=fr.arr: same_pixels(t, a))
                if not reused:
                    log_created(out)
                outputs.append(out)
                exact &= fr.exact
                total += len(data)
                notes += [n for n in fr.notes if n not in notes]
    except MemoryError:
        raise Retry("not enough memory for this image")
    finally:
        if os.path.exists(lp(tmp)):
            os.remove(lp(tmp))

    moved = ""
    if opt.movedir:
        moved, problem = move_out(it, opt, "", outputs)
        notes.append("original moved" if moved else f"original not moved: {problem}")
    it.done_in, it.done_png = folder, outputs[0].lower().endswith(".png")
    write_log({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "source": it.path, "source_size": st.st_size,
               "source_mtime": st.st_mtime, "outputs": "|".join(outputs),
               "exact": "yes" if exact else "no", "note": "; ".join(notes), "moved_to": moved})
    return {"outputs": outputs, "exact": exact, "note": "; ".join(notes), "bytes": total}


_big = threading.Lock()


def convert_many(items: list[Item], opt: Options, stop: threading.Event, report):
    """Runs process() over items; report(item, result or None, error text) per file."""
    def one(it):
        if stop.is_set():
            return it, None, "stopped"
        try:
            w, _, h = it.dims.partition(" x ")
            if w and int(w) * int(h) > 40_000_000:   # huge scans one at a time, to spare memory
                with _big:
                    return it, process(it, opt), ""
            return it, process(it, opt), ""
        except Retry as e:
            return it, None, str(e)
        except Skip as e:
            if not (opt.movedir and opt.move_failed):
                return it, None, str(e)
            moved, problem = move_out(it, opt, NOT_CONVERTED)
            return it, None, f"{e}; " + ("original moved" if moved else f"original not moved: {problem}")
        except Exception as e:
            return it, None, f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max(1, min(4, (os.cpu_count() or 2) // 2))) as pool:
        for fut in as_completed([pool.submit(one, it) for it in items]):
            report(*fut.result())


def save_csv(path: str, items: list[Item]):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Verdict", "Reason", "File", "Folder", "Type", "Size (bytes)", "Dimensions",
                    "Details", "Same-named photo beside it", "This tool can fix it", "Result"])
        for i in items:
            sec, title = GROUPS[i.group]
            w.writerow([SECTIONS[sec], title, os.path.basename(i.path), os.path.dirname(i.path), i.ext,
                        i.size, i.dims, i.detail, i.twin, "yes" if i.action and i.group != "done" else "", i.status])


# ==========================================================================
# Window
# ==========================================================================
def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    import tkinter.font as tkfont

    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    LIMIT = 20000  # rows shown at once

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("Photos Backup Checker")
            self.q: queue.Queue = queue.Queue()
            self.stop = threading.Event()
            self.items: list[Item] = []
            self.shown: dict[str, Item] = {}
            self.rows: dict[int, str] = {}
            self.filter = ("section", "no")
            self.sort = ("path", False)
            self.busy = ""
            self.settings = self.load_settings()
            self.build()
            self.after(100, self.pump)
            self.protocol("WM_DELETE_WINDOW", self.close)

        # ---- settings
        def load_settings(self):
            try:
                return json.loads((APPDIR / "settings.json").read_text("utf-8"))
            except (OSError, ValueError):
                return {}

        def save_settings(self):
            try:
                APPDIR.mkdir(parents=True, exist_ok=True)
                (APPDIR / "settings.json").write_text(json.dumps({
                    "folder": self.folder.get(), "keep16": self.keep16.get(),
                    "fill_date": self.fill.get(), "move_on": self.use_move.get(),
                    "move_failed": self.move_bad.get(),
                    "move_to": "" if self.move.get() == self.suggested else self.move.get()}), "utf-8")
            except OSError:
                pass

        # ---- layout
        def build(self):
            f = tkfont.nametofont("TkDefaultFont")
            em = f.measure("0")
            st = ttk.Style(self)
            st.configure("Treeview", rowheight=int(f.metrics("linespace") * 1.45))
            st.configure("Big.TLabel", font=(f.actual("family"), f.actual("size") + 3, "bold"))
            self.geometry(f"{min(em * 170, self.winfo_screenwidth() - 80)}x"
                          f"{min(em * 100, self.winfo_screenheight() - 120)}")
            self.minsize(em * 110, em * 70)
            pad = {"padx": 10, "pady": 5}

            top = ttk.Frame(self)
            top.pack(fill="x", **pad)
            ttk.Label(top, text="Photos folder").pack(side="left")
            default = self.settings.get("folder") or str(Path.home() / "Pictures")
            self.folder = tk.StringVar(value=default)
            ttk.Entry(top, textvariable=self.folder).pack(side="left", fill="x", expand=True, padx=8)
            ttk.Button(top, text="Browse...", command=self.browse).pack(side="left")
            self.scan_btn = ttk.Button(top, text="Scan", command=self.start_scan)
            self.scan_btn.pack(side="left", padx=(8, 0))

            self.headline = ttk.Label(self, style="Big.TLabel",
                                      text="Choose the folder that Google Photos backs up, then press Scan.")
            self.headline.pack(fill="x", padx=10, pady=(8, 0))
            self.sub = ttk.Label(self, text="Scanning only reads files. It doesn't change anything.")
            self.sub.pack(fill="x", padx=10, pady=(0, 6))

            # bottom parts first, so they keep their space in a small window
            bar = ttk.Frame(self)
            bar.pack(side="bottom", fill="x", **pad)
            self.status = ttk.Label(bar, text="")
            self.status.pack(side="left", fill="x", expand=True)
            self.prog = ttk.Progressbar(bar, length=em * 35)
            self.prog.pack(side="left", padx=8)
            self.stop_btn = ttk.Button(bar, text="Stop", command=self.request_stop, state="disabled")
            self.stop_btn.pack(side="left")

            box = ttk.LabelFrame(self, text="Make copies Google Photos accepts")
            box.pack(side="bottom", fill="x", **pad)
            self.keep16 = tk.BooleanVar(value=self.settings.get("keep16", True))
            self.fill = tk.BooleanVar(value=self.settings.get("fill_date", True))
            self.skip_twin = tk.BooleanVar(value=False)
            self.use_out, self.out = tk.BooleanVar(), tk.StringVar()
            self.use_move = tk.BooleanVar(value=self.settings.get("move_on", True))
            self.move_bad = tk.BooleanVar(value=self.settings.get("move_failed", True))
            self.suggested = self.suggest(default)
            self.move = tk.StringVar(value=self.settings.get("move_to") or self.suggested)
            g = ttk.Frame(box)
            g.pack(fill="x", padx=8, pady=4)
            g.columnconfigure(1, weight=1)
            ttk.Label(g, text="8-bit photos become lossless WebP. 16-bit photos become:").grid(row=0, column=0, sticky="w")
            r = ttk.Frame(g)
            r.grid(row=0, column=1, columnspan=2, sticky="w", padx=8)
            ttk.Radiobutton(r, text="16-bit PNG (fully lossless, large)", variable=self.keep16, value=True).pack(side="left")
            ttk.Radiobutton(r, text="8-bit WebP (smaller, not fully lossless)", variable=self.keep16,
                            value=False).pack(side="left", padx=12)
            ttk.Checkbutton(g, text="If a photo has no date taken, use the file's modified date",
                            variable=self.fill).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 0))
            ttk.Checkbutton(g, text="Skip files that already have a same-named JPG, PNG or HEIC beside them",
                            variable=self.skip_twin, command=self.update_buttons).grid(
                row=2, column=0, columnspan=3, sticky="w")
            self.path_row(g, 3, "Save copies in a separate folder instead of beside the originals", self.use_out, self.out)
            self.path_row(g, 4, "After converting, move the originals out of the photos folder to", self.use_move, self.move)
            self.bad_chk = ttk.Checkbutton(g, text="Also move files that can't be converted (into a "
                                           f'"{NOT_CONVERTED}" subfolder)', variable=self.move_bad)
            self.bad_chk.grid(row=5, column=0, columnspan=3, sticky="w", padx=(em * 3, 0))
            b = ttk.Frame(box)
            b.pack(fill="x", padx=8, pady=(2, 8))
            self.sel_btn = ttk.Button(b, text="Convert selected", command=lambda: self.start_convert(True), state="disabled")
            self.sel_btn.pack(side="left")
            self.all_btn = ttk.Button(b, text="Convert all", command=lambda: self.start_convert(False), state="disabled")
            self.all_btn.pack(side="left", padx=8)
            self.back_btn = ttk.Button(b, text="Put originals back...", command=self.put_back)
            self.back_btn.pack(side="right")
            ttk.Label(b, text="Tip: try a few first, and check their dates in Google Photos.").pack(side="left", padx=8)

            mid = ttk.PanedWindow(self, orient="horizontal")
            mid.pack(fill="both", expand=True, **pad)
            left = ttk.Frame(mid)
            mid.add(left, weight=0)
            self.tree = ttk.Treeview(left, columns=("n", "size"), selectmode="browse")
            self.tree.heading("#0", text="Reason", anchor="w")
            self.tree.heading("n", text="Files", anchor="e")
            self.tree.heading("size", text="Size", anchor="e")
            self.tree.column("#0", width=em * 46)
            self.tree.column("n", width=em * 9, anchor="e", stretch=False)
            self.tree.column("size", width=em * 11, anchor="e", stretch=False)
            self.tree.pack(side="left", fill="both", expand=True)
            self.tree.bind("<<TreeviewSelect>>", self.pick_group)

            right = ttk.Frame(mid)
            mid.add(right, weight=1)
            cols = [("path", "File", 26), ("folder", "Folder", 18), ("detail", "Details", 24), ("status", "Result", 34),
                    ("size", "Size", 10), ("dims", "Dimensions", 15), ("twin", "Same name beside it", 22)]
            self.list = ttk.Treeview(right, columns=[c[0] for c in cols], show="headings", selectmode="extended")
            for key, text, w in cols:
                side = "e" if key == "size" else "w"
                self.list.heading(key, text=text, anchor=side, command=lambda k=key: self.sort_by(k))
                self.list.column(key, width=em * w, anchor=side, stretch=key in ("path", "status"))
            vs = ttk.Scrollbar(right, orient="vertical", command=self.list.yview)
            hs = ttk.Scrollbar(right, orient="horizontal", command=self.list.xview)
            self.list.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
            tools = ttk.Frame(right)
            tools.pack(side="bottom", fill="x", pady=(4, 0))
            self.csv_btn = ttk.Button(tools, text="Save report (CSV)...", command=self.export, state="disabled")
            self.csv_btn.pack(side="left")
            ttk.Button(tools, text="Show in folder", command=self.reveal).pack(side="left", padx=8)
            self.aside_btn = ttk.Button(tools, text="Move selected without converting...", command=self.move_aside,
                                        state="disabled")
            self.aside_btn.pack(side="right")
            self.count = ttk.Label(tools, text="")
            self.count.pack(side="left")
            hs.pack(side="bottom", fill="x")
            vs.pack(side="right", fill="y")
            self.list.pack(side="left", fill="both", expand=True)
            self.list.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())
            self.list.bind("<Double-1>", lambda e: self.list.identify_region(e.x, e.y) == "cell" and self.reveal())
            self.menu = tk.Menu(self, tearoff=0)
            for key in ("<Button-3>", "<Shift-F10>", "<App>", "<Menu>"):   # right-click, menu key
                try:
                    self.list.bind(key, self.popup)
                except tk.TclError:   # the menu key has a different name on each system
                    pass
            self.list.bind("<Control-a>", lambda e: (self.list.selection_set(self.list.get_children()), "break")[1])

        def path_row(self, parent, row, text, flag, var):
            state = "normal" if flag.get() else "disabled"
            entry = ttk.Entry(parent, textvariable=var, state=state)
            btn = ttk.Button(parent, text="Browse...", state=state,
                             command=lambda: self.pick_into(var))

            def toggle():
                s = "normal" if flag.get() else "disabled"
                entry.configure(state=s)
                btn.configure(state=s)
                if flag.get() and not var.get():
                    self.pick_into(var)
                self.update_buttons()
            ttk.Checkbutton(parent, text=text, variable=flag, command=toggle).grid(row=row, column=0, sticky="w")
            entry.grid(row=row, column=1, sticky="ew", padx=8)
            btn.grid(row=row, column=2, pady=1)

        def suggest(self, root):
            """A folder next to the photos folder, so it's outside it."""
            root = os.path.abspath(root)
            parent = os.path.dirname(root)
            return "" if parent == root else os.path.join(parent, os.path.basename(root) + " - originals")

        def put_back(self):
            root = os.path.abspath(self.folder.get().strip().strip('"'))
            pairs, problems = moved_files(root)
            if not pairs:
                messagebox.showinfo("Nothing to put back", "There are no moved files to put back in:\n" + root
                                    + self.save_problems(problems), parent=self)
                return
            answer = messagebox.askyesnocancel(
                "Put originals back", f"Move {len(pairs):,} originals back to where they were in:\n{root}\n\n"
                "Also delete the converted copies of those files?\n\n"
                "Yes: put originals back and delete their copies\n"
                "No: put originals back and keep the copies\n\n"
                "Only unchanged copies made by this tool are deleted. "
                "This doesn't remove anything from Google Photos.", default="no", parent=self)
            if answer is None:
                return
            self.set_busy("back")
            self.prog.configure(mode="determinate", maximum=len(pairs), value=0)

            def work():
                try:
                    ok, gone, more = put_back_all(pairs, answer, self.stop,
                                                  lambda n: self.q.put(("back", n, len(pairs))))
                    self.q.put(("restored", ok, gone, problems + more))
                except Exception as e:
                    self.q.put(("failed", f"{type(e).__name__}: {e}"))
            threading.Thread(target=work, daemon=True).start()

        def save_problems(self, problems):
            """Writes every problem to a file, and returns a sentence about it for a message box."""
            if not problems:
                return ""
            path = APPDIR / "put back problems.txt"
            try:
                APPDIR.mkdir(parents=True, exist_ok=True)
                path.write_text("\n".join(problems) + "\n", "utf-8")
            except OSError:
                return f"\n\n{len(problems):,} files need a look:\n" + "\n".join(problems[:5])
            return f"\n\n{len(problems):,} files need a look. They're listed in:\n{path}"

        def move_aside(self):
            picked = [self.shown[i] for i in self.list.selection() if i in self.shown]
            if picked and all(i.owner for i in picked):
                messagebox.showinfo("Left alone", "These files belong to another program, so this tool won't move "
                                    "them. Move them with that program, or move its whole folder while it's closed.",
                                    parent=self)
                return
            items = [self.shown[i] for i in self.list.selection() if i in self.shown and not self.shown[i].owner
                     and not self.shown[i].status.endswith(("original moved", "original moved)"))]
            if not self.move.get().strip():
                self.pick_into(self.move)
            mv = self.move.get().strip()
            if not items or not mv or not self.move_ok(mv, ""):
                return
            if not messagebox.askokcancel(
                    "Move without converting", f"Move {len(items):,} selected files out of the photos folder, to:\n"
                    f"{os.path.join(mv, MOVED_ASIDE)}\n\nNo copies are made, so Google Photos won't back these up. "
                    '"Put originals back" undoes this.' + self.move_warnings(), icon="warning", parent=self):
                return
            opt = Options(self.root_dir, movedir=os.path.abspath(mv))
            self.save_settings()
            self.set_busy("move")
            self.prog.configure(mode="determinate", maximum=len(items), value=0)

            def work():
                ok = 0
                for n, it in enumerate(items, 1):
                    if self.stop.is_set():
                        break
                    if not os.path.exists(lp(it.path)):   # an .xmp that went with its photo
                        ok += 1
                        self.q.put(("aside", it, "Not converted; original moved", n, len(items)))
                        continue
                    moved, problem = move_out(it, opt, os.path.join(MOVED_ASIDE, ASIDE[it.group]))
                    ok += bool(moved)
                    self.q.put(("aside", it, "Not converted; original moved" if moved
                                else f"Not moved: {problem}", n, len(items)))
                self.q.put(("asided", ok, len(items)))
            threading.Thread(target=work, daemon=True).start()

        def move_warnings(self):
            """Other programs that will notice originals disappearing."""
            exts, text = {i.ext for i in self.items}, ""
            if ".lrcat" in exts:
                text += ("\n\nLightroom: there's a catalog in this folder. Any moved photo that's in it will show "
                         "as missing until you point Lightroom at the new folder.")
            if ".ffs_db" in exts:
                text += ("\n\nFreeFileSync: this folder looks like it's synced. The next sync may delete the moved "
                         "originals from the other side.")
            return text

        def move_ok(self, mv, out):
            try:
                inside = os.path.normcase(os.path.commonpath([os.path.abspath(mv), self.root_dir])) == \
                    os.path.normcase(self.root_dir)
            except ValueError:
                inside = False
            if inside:
                messagebox.showerror("Choose another folder",
                                     "The folder for originals has to be outside the photos folder. "
                                     "Otherwise Google Photos will keep finding them.", parent=self)
                return False
            a, c = (os.path.normcase(os.path.abspath(x)).rstrip("\\/") + os.sep for x in (mv, out or self.root_dir))
            if out and c.startswith(a):
                messagebox.showerror("Choose another folder",
                                     "The copies and the originals need separate folders.", parent=self)
                return False
            return True

        def pick_into(self, var):
            d = filedialog.askdirectory(parent=self)
            if d:
                var.set(os.path.normpath(d))

        def browse(self):
            d = filedialog.askdirectory(parent=self, initialdir=self.folder.get())
            if d:
                self.folder.set(os.path.normpath(d))

        # ---- background work
        def set_busy(self, what):
            self.busy = what
            self.stop.clear()
            self.scan_btn.configure(state="disabled" if what else "normal")
            self.stop_btn.configure(state="normal" if what else "disabled")
            self.csv_btn.configure(state="normal" if self.items and not what else "disabled")
            self.update_buttons()

        def request_stop(self):
            self.stop.set()
            self.status.configure(text="Stopping after the current files...")

        def start_scan(self):
            root = self.folder.get().strip().strip('"')
            if not os.path.isdir(root):
                messagebox.showerror("Folder not found", f"This folder doesn't exist:\n{root}", parent=self)
                return
            self.root_dir = os.path.abspath(root)
            if self.move.get() in ("", self.suggested):
                self.move.set(self.suggest(root))
            self.suggested = self.suggest(root)
            self.save_settings()
            self.items = []
            self.set_busy("scan")
            self.status.configure(text="Listing files...")
            self.prog.configure(mode="indeterminate")
            self.prog.start(15)

            def work():
                try:
                    res = scan(self.root_dir, self.stop, lambda n, total: self.q.put(("scan", n, total)))
                    self.q.put(("scanned", *res))
                except Exception as e:
                    self.q.put(("failed", f"{type(e).__name__}: {e}"))
            threading.Thread(target=work, daemon=True).start()

        def candidates(self, selected):
            src = [self.shown[i] for i in self.list.selection() if i in self.shown] if selected else self.items
            out = []
            for i in src:
                if not i.action or i.status.endswith(("original moved", "original moved)")) or (self.skip_twin.get() and i.twin):
                    continue
                finished = i.group == "done" or i.status.startswith(("Done", "Copy made"))
                if not finished or (self.use_move.get() and i.done_in):
                    out.append(i)
            return out

        def update_buttons(self):
            self.back_btn.configure(state="disabled" if self.busy else "normal")
            self.aside_btn.configure(state="normal" if self.list.selection() and not self.busy else "disabled")
            if self.busy:
                self.sel_btn.configure(state="disabled")
                self.all_btn.configure(state="disabled")
                return
            a, s = len(self.candidates(False)), len(self.candidates(True))
            self.all_btn.configure(text=f"Convert all {a:,}" if a else "Convert all", state="normal" if a else "disabled")
            self.sel_btn.configure(text=f"Convert selected ({s:,})" if s else "Convert selected",
                                   state="normal" if s else "disabled")

        def start_convert(self, selected):
            items = self.candidates(selected)
            out = self.out.get().strip() if self.use_out.get() else ""
            mv = self.move.get().strip() if self.use_move.get() else ""
            if (self.use_out.get() and not out) or (self.use_move.get() and not mv):
                messagebox.showerror("Folder needed", "Choose a folder for each option you ticked.", parent=self)
                return
            if mv and not self.move_ok(mv, out):
                return
            msg = f"Make copies of {len(items):,} files ({human(sum(i.size for i in items))} of originals)?\n\n"
            msg += f"Copies go in:\n{out}\n" if out else "Copies go beside the originals.\n"
            msg += (f"\nOriginals then move to:\n{mv}\n" + (
                "This includes files that can't be converted." if self.move_bad.get() else
                "Files that can't be converted stay where they are.")) if mv else "\nOriginals stay where they are."
            if mv:
                msg += self.move_warnings()
            if not messagebox.askokcancel("Convert", msg, parent=self):
                return
            opt = Options(self.root_dir, os.path.abspath(out) if out else "", os.path.abspath(mv) if mv else "",
                          self.move_bad.get(), self.keep16.get(), self.fill.get())
            self.save_settings()
            self.tally = {"n": 0, "total": len(items), "ok": 0, "exact": 0, "bad": 0, "moved": 0, "in": 0, "out": 0}
            self.set_busy("convert")
            self.prog.configure(mode="determinate", maximum=len(items), value=0)

            def work():
                try:
                    convert_many(items, opt, self.stop, lambda *r: self.q.put(("file", *r)))
                finally:
                    self.q.put(("converted",))
            threading.Thread(target=work, daemon=True).start()

        def pump(self):
            end = time.time() + 0.05
            try:
                while time.time() < end:
                    self.handle(self.q.get_nowait())
            except queue.Empty:
                pass
            self.after(60, self.pump)

        def handle(self, m):
            kind = m[0]
            if kind == "scan":
                _, n, total = m
                if total is None:
                    self.status.configure(text=f"Listing files... {n:,}")
                else:
                    if str(self.prog.cget("mode")) == "indeterminate":
                        self.prog.stop()
                        self.prog.configure(mode="determinate")
                    self.prog.configure(maximum=total, value=n)
                    self.status.configure(text=f"Checking {n:,} of {total:,}")
            elif kind == "scanned":
                _, self.items, fine, errors = m
                self.prog.stop()
                self.prog.configure(mode="determinate", value=0)
                stopped = self.stop.is_set()
                self.set_busy("")
                self.show_summary(fine)
                self.status.configure(text=("Scan stopped early, so these counts are partial. " if stopped else "Scan finished. ")
                                      + (f"{len(errors):,} folders or files couldn't be opened." if errors else ""))
            elif kind == "failed":
                self.prog.stop()
                self.prog.configure(mode="determinate", value=0)
                self.set_busy("")
                self.status.configure(text="Stopped.")
                messagebox.showerror("Something went wrong", m[1], parent=self)
            elif kind == "file":
                _, it, res, err = m
                t = self.tally
                t["n"] += 1
                if res:
                    t["ok"] += 1
                    t["exact"] += res["exact"]
                    t["in"] += it.size
                    t["out"] += res["bytes"]
                    head = "Done, exact" if res["exact"] else "Copy made, not exact"
                    it.status = head + (f" ({res['note']})" if res["note"] else "")
                elif err != "stopped":
                    t["bad"] += 1
                    it.status = "Not converted: " + err
                t["moved"] += it.status.endswith("original moved)") or it.status.endswith("original moved")
                row = self.rows.get(id(it))
                if row and self.list.exists(row):
                    self.list.set(row, "status", it.status)
                self.prog.configure(value=t["n"])
                if not self.stop.is_set():
                    self.status.configure(text=f"Converting {t['n']:,} of {t['total']:,}")
            elif kind == "back":
                self.prog.configure(value=m[1])
                self.status.configure(text=f"Putting back {m[1]:,} of {m[2]:,}")
            elif kind == "aside":
                _, it, it.status, n, total = m
                row = self.rows.get(id(it))
                if row and self.list.exists(row):
                    self.list.set(row, "status", it.status)
                self.prog.configure(value=n)
                self.status.configure(text=f"Moving {n:,} of {total:,}")
            elif kind == "asided":
                self.set_busy("")
                self.prog.configure(value=0)
                self.status.configure(text=f"{m[1]:,} of {m[2]:,} files moved out."
                                      + (" The Result column says why the rest weren't." if m[1] < m[2] else ""))
            elif kind == "restored":
                self.set_busy("")
                self.prog.configure(value=0)
                self.status.configure(text=f"{m[1]:,} originals put back.")
                text = f"{m[1]:,} originals are back in the photos folder."
                if m[2]:
                    text += f"\n{m[2]:,} converted copies deleted."
                text += self.save_problems(m[3])
                messagebox.showinfo("Originals put back", text, parent=self)
                self.start_scan()
            elif kind == "converted":
                t = self.tally
                self.set_busy("")
                self.prog.configure(value=0)
                self.status.configure(text="Conversion stopped early." if t["n"] and t["ok"] + t["bad"] < t["total"]
                                      else "Conversion finished.")
                text = f"{t['ok']:,} copies made, {t['exact']:,} of them checked as exact."
                if t["ok"]:
                    text += f"\nOriginals {human(t['in'])}, copies {human(t['out'])}."
                if t["moved"]:
                    text += f"\n{t['moved']:,} originals moved out of the photos folder."
                if t["bad"]:
                    text += f"\n\n{t['bad']:,} couldn't be converted. The Result column says why."
                messagebox.showinfo("Conversion", text, parent=self)

        # ---- results
        def show_summary(self, fine):
            no = [i for i in self.items if GROUPS[i.group][0] == "no"]
            maybe = sum(GROUPS[i.group][0] == "maybe" for i in self.items)
            other = sum(i.group == "other" for i in self.items)
            fix = sum(bool(i.action) and i.group != "done" for i in self.items)
            self.headline.configure(text=f"{len(no):,} files can't be backed up, and {maybe:,} more might not be")
            self.sub.configure(text=f"This tool can fix {fix:,} of them.   {sum(fine.values()):,} photos and videos look fine.   "
                                    f"{other:,} files aren't photos or videos.")
            self.tree.delete(*self.tree.get_children())
            by = defaultdict(list)
            for i in self.items:
                by[i.group].append(i)
            first = None
            for sec, title in SECTIONS.items():
                members = [i for g in by for i in by[g] if GROUPS[g][0] == sec]
                if not members:
                    continue
                s = self.tree.insert("", "end", iid=f"section|{sec}", text=title, open=sec in ("no", "maybe"),
                                     values=(f"{len(members):,}", human(sum(i.size for i in members))))
                first = first or s
                groups = sorted((g for g in by if GROUPS[g][0] == sec), key=lambda g: -len(by[g]))
                for g in groups:
                    parent = s
                    if len(groups) > 1 or sec in ("no", "maybe"):
                        parent = self.tree.insert(s, "end", iid=f"group|{g}", text=GROUPS[g][1],
                                                  open=g in ("type", "raw"),
                                                  values=(f"{len(by[g]):,}", human(sum(i.size for i in by[g]))))
                    kinds = defaultdict(list)
                    for i in by[g]:
                        kinds[i.detail if g == "raw" else (i.ext or "(no extension)")].append(i)
                    for k, v in sorted(kinds.items(), key=lambda kv: -len(kv[1])):
                        self.tree.insert(parent, "end", iid=f"kind|{g}|{k}", text=k,
                                         values=(f"{len(v):,}", human(sum(i.size for i in v))))
            if first:
                self.tree.selection_set(first)
            else:
                self.fill_list([])

        def pick_group(self, _=None):
            sel = self.tree.selection()
            if not sel:
                return
            kind, _, rest = sel[0].partition("|")
            if kind == "section":
                chosen = [i for i in self.items if GROUPS[i.group][0] == rest]
            elif kind == "group":
                chosen = [i for i in self.items if i.group == rest]
            else:
                g, _, k = rest.partition("|")
                chosen = [i for i in self.items if i.group == g
                          and (i.detail if g == "raw" else (i.ext or "(no extension)")) == k]
            self.fill_list(chosen)

        def sort_by(self, key):
            self.sort = (key, not self.sort[1] if self.sort[0] == key else False)
            self.fill_list(self.current)

        def fill_list(self, items):
            key, rev = self.sort

            def k(i):
                if key == "size": return i.size
                if key == "dims":
                    w, _, h = i.dims.partition(" x ")
                    return int(w) * int(h) if w else 0
                if key == "folder": return os.path.dirname(i.path).lower()
                if key == "path": return os.path.basename(i.path).lower()
                return getattr(i, key).lower()
            self.current = sorted(items, key=k, reverse=rev)
            self.list.delete(*self.list.get_children())
            self.shown, self.rows = {}, {}
            for i in self.current[:LIMIT]:
                rel = os.path.relpath(os.path.dirname(i.path), self.root_dir)
                row = self.list.insert("", "end", values=(os.path.basename(i.path), "" if rel == "." else rel,
                                                          i.detail, i.status, human(i.size), i.dims, i.twin))
                self.shown[row], self.rows[id(i)] = i, row
            self.count.configure(text=f"{len(items):,} files" + (
                f" (first {LIMIT:,} shown; the CSV has all of them)" if len(items) > LIMIT else ""))
            self.update_buttons()

        def where(self, it):
            """Where a listed file is now: in place, or wherever this tool moved it."""
            if os.path.exists(lp(it.path)):
                return it.path
            for _, src, now in reversed(read_rows("moves.csv", 3)):
                if os.path.normcase(src) == os.path.normcase(it.path) and os.path.exists(lp(now)):
                    return now
            return ""

        def copy_of(self, it):
            row = read_log().get(os.path.normcase(it.path))
            outs = [o for o in (row["outputs"].split("|") if row else []) if os.path.exists(lp(o))]
            return outs[0] if outs else ""

        def show(self, path):
            if not path:
                messagebox.showinfo("Not found", "That file isn't where this tool last saw it.", parent=self)
            elif IS_WIN:
                subprocess.Popen(f'explorer /select,"{path}"')

        def open_file(self, path):
            try:
                if IS_WIN:
                    os.startfile(path)
            except OSError as e:
                messagebox.showerror("Couldn't open it", e.strerror or str(e), parent=self)

        def reveal(self):
            sel = self.list.selection()
            if sel:
                self.show(self.where(self.shown[sel[0]]))

        def popup(self, e):
            if e.keysym in ("App", "Menu", "F10"):        # from the keyboard: use the focused row
                row = self.list.focus() or next(iter(self.list.selection()), "")
                box = self.list.bbox(row) if row else ""
                x, y = (box[0] + 20, box[1] + box[3]) if box else (10, 10)
                x, y = x + self.list.winfo_rootx(), y + self.list.winfo_rooty()
            else:
                row, x, y = self.list.identify_row(e.y), e.x_root, e.y_root
                if row and row not in self.list.selection():
                    self.list.selection_set(row)
            if not row or row not in self.shown:
                return "break"
            self.list.focus(row)
            it, sel = self.shown[row], [self.shown[i] for i in self.list.selection() if i in self.shown]
            here, copy = self.where(it), self.copy_of(it)
            moved = here and os.path.normcase(here) != os.path.normcase(it.path)
            idle = "disabled" if self.busy else "normal"
            m = self.menu
            m.delete(0, "end")
            m.add_command(label="Show moved original in folder" if moved else "Show in folder",
                          command=lambda: self.show(here), state="normal" if here else "disabled")
            m.add_command(label="Open", command=lambda: self.open_file(here), state="normal" if here else "disabled")
            if copy:
                m.add_command(label="Show converted copy in folder", command=lambda: self.show(copy))
                m.add_command(label="Open converted copy", command=lambda: self.open_file(copy))
            m.add_command(label="Copy path" if len(sel) == 1 else f"Copy {len(sel):,} paths",
                          command=lambda: (self.clipboard_clear(),
                                           self.clipboard_append("\n".join(self.where(i) or i.path for i in sel))))
            m.add_separator()
            n = len(self.candidates(True))
            m.add_command(label=f"Convert selected ({n:,})" if n else "Convert selected",
                          command=lambda: self.start_convert(True), state=idle if n else "disabled")
            m.add_command(label="Move selected without converting...", command=self.move_aside, state=idle)
            try:
                m.tk_popup(x, y)
            finally:
                m.grab_release()
            return "break"

        def export(self):
            p = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", initialfile="not backed up.csv",
                                             filetypes=[("CSV", "*.csv")])
            if p:
                try:
                    save_csv(p, self.items)
                    self.status.configure(text=f"Saved {p}")
                except OSError as e:
                    messagebox.showerror("Couldn't save", f"{e.strerror}. Is the file open in Excel?", parent=self)

        def close(self):
            if self.busy in ("convert", "back", "move") and not messagebox.askokcancel(
                    "Still working", "Stop and close? Finished files are kept.", parent=self):
                return
            self.stop.set()
            self.destroy()

    return App()


if __name__ == "__main__":
    main().mainloop()
