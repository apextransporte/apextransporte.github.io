import bisect
import hashlib
import io
import json
import os
import re
import time
import unicodedata
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from datetime import datetime, timedelta, timezone

os.environ.setdefault("OMP_THREAD_LIMIT", "1")   # FAST: one Tesseract thread per image, several images run side by side

import numpy as np
import requests
from PIL import Image, ImageOps
from scipy import ndimage
import pytesseract

from net_worth import estimate_net_worth, find_net_worth, fmt_money, load_base, norm, parse_date
from post_joblog import send_joblog, fetch_recent_cards, card_value, edit_card_level
import economy

# FIX: one slow screenshot can no longer freeze the whole run.
# Every OCR call checks this deadline. When an image takes longer than IMAGE_SECONDS,
# it is given up, gets a red X, and the run goes on to the next image.
IMAGE_SECONDS = int(os.environ.get("IMAGE_SECONDS", "50"))
_deadline = {"t": None}
_real_ocr = pytesseract.image_to_string


def _timed_ocr(*args, **kwargs):
    if _deadline["t"] is not None and time.time() > _deadline["t"]:
        raise TimeoutError("image took too long to read")
    return _real_ocr(*args, **kwargs)


pytesseract.image_to_string = _timed_ocr

API = "https://discord.com/api/v10"
MAX_MESSAGES = 1500   # reads far back so older drivers get their first job found
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "170"))   # FIX: the workflow step stops at 5 minutes, so the bot stops itself earlier and saves its progress
SCHEMA = 6   # raised so every old screenshot is read again with the fixed rules
# FIX: a heavy lowboy job burned 695 l over 366 km (1.9 l per km). The old limit of 1.2 cut it to 69 l.
FUEL_MAX_PER_KM = 3.0
MAX_SPEED = 600   # km per hour, the game allows fast average speeds
MAX_LEVEL = 999   # the game has no level above this, anything higher is a misread
LEVEL_DROP = 2    # a reading just below the earlier level is kept as the screenshot showed it
LEVEL_SHIFT = 12  # the last two readings of a driver that agree within this many levels back each other up
LEVEL_SLANT = 0.3  # how far the italic level digits lean
LEVEL_JUMP = 40   # a level this far from the driver's other levels is a misread
MAX_READS = 3     # FIX: a saved job is read again at most this many times, so old jobs never block new ones
READER = 2   # FIX: flagged jobs saved by the old reader are read again once
OCR_WORKERS = 4   # FAST: the fields of one screenshot are read side by side
MAX_FAILS = 2     # FIX: an image that fails this many times is skipped until SCHEMA or FAIL_VERSION changes
FAIL_VERSION = 2  # FIX: raised when the reader is fixed, so images that failed with the old reader are tried again once

# Job cards are posted to the output channel only for messages newer than this ID
MIN_POST_ID = 1559717373542400000
MAX_POSTS_PER_RUN = 10
TURKEY = timezone(timedelta(hours=3))

# Fallback value boxes on a 1600 x 720 job result screenshot
FIXED_BOXES = {
    "distance": (698, 370, 825, 399),
    "time": (689, 408, 816, 437),
    "fuel": (680, 445, 807, 474),
    "damage": (977, 370, 1104, 399),
    "time_penalty": (969, 408, 1097, 437),
    "income": (960, 445, 1086, 473),
}
NAMES = [["distance", "time", "fuel"], ["damage", "time_penalty", "income"]]
VARIANTS = [(4, "auto"), (4, "bin135"), (6, "bin160"), (3, "auto"), (6, "auto"), (5, "bin135"),
            (3, "bin160"), (4, "bin160"), (6, "bin135")]
REACTION_OK = "\u2705"
REACTION_NO = "\u274c"
REACTION_SECONDS = 30

# Repeated job log screenshots are deleted from the channel. Only messages posted after DELETE_FROM are touched,
# so old history is never removed. The bot needs the Manage Messages permission in the joblog channel.
DELETE_REPEATS = True
DELETE_FROM = datetime.fromisoformat("2026-10-27T14:30:00+03:00")
MAX_DELETES_PER_RUN = 10


def request_retry(method, url, token, tries=4):
    """Calls Discord and tries again after a timeout, a network error, or a rate limit."""
    headers = {"Authorization": "Bot " + token}
    for attempt in range(tries):
        try:
            r = requests.request(method, url, headers=headers, timeout=60)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            print("Network problem, try", attempt + 1, "of", tries, e)
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 5))
            except Exception:
                wait = float(r.headers.get("Retry-After", 5))
            time.sleep(min(wait, 60) + 1)
            continue
        if r.status_code >= 500 and attempt < tries - 1:   # Discord server error: wait and try again
            print("Discord server error", r.status_code, "try", attempt + 1, "of", tries)
            time.sleep(2 * (attempt + 1))
            continue
        return r
    return None


def already_reacted(message, emoji):
    return any(x.get("me") and x["emoji"]["name"] == emoji for x in message.get("reactions", []))


def react(message, emoji, token, channel):
    """Returns False when the bot lacks permission, so the caller stops."""
    if already_reacted(message, emoji):
        return True
    url = API + "/channels/" + channel + "/messages/" + message["id"] + "/reactions/" + urllib.parse.quote(emoji) + "/@me"
    r = request_retry("PUT", url, token)
    if r is None:
        print("Reaction skipped, Discord did not answer", message["id"])
        return True
    if r.status_code == 403:
        print("Reaction blocked, give the bot Add Reactions and Read Message History")
        return False
    if r.status_code != 204:
        print("Reaction failed", message["id"], r.status_code)
    time.sleep(0.4)
    return True


def unreact(message, emoji, token, channel):
    """FIX: removes the bot's own reaction, so an old red cross goes away after a job is accepted."""
    if not already_reacted(message, emoji):
        return
    url = API + "/channels/" + channel + "/messages/" + message["id"] + "/reactions/" + urllib.parse.quote(emoji) + "/@me"
    r = request_retry("DELETE", url, token)
    if r is not None and r.status_code != 204:
        print("Reaction removal failed", message["id"], r.status_code)
    time.sleep(0.4)


def delete_message(message, token, channel):
    """Deletes one message. Returns False when the bot lacks Manage Messages, so the caller stops deleting."""
    url = API + "/channels/" + channel + "/messages/" + message["id"]
    r = request_retry("DELETE", url, token)
    if r is None:
        print("Delete skipped, Discord did not answer", message["id"])
        return True
    if r.status_code == 403:
        print("Delete blocked, give the bot Manage Messages in the joblog channel")
        return False
    if r.status_code not in (204, 404):
        print("Delete failed", message["id"], r.status_code)
    else:
        print("Repeated job log deleted", message["id"])
    time.sleep(0.4)
    return True


def is_repeat_message(msg, dup_job_ids):
    """True when every image of the message is a repeat and the message is newer than DELETE_FROM."""
    ids = [msg["id"] + "-" + str(a.get("id")) for a in msg.get("attachments", []) if is_image(a)]
    if not ids or not all(i in dup_job_ids for i in ids):
        return False
    try:
        return datetime.fromisoformat(msg.get("timestamp", "")) > DELETE_FROM
    except ValueError:
        return False


def fingerprint(job):
    # FIX: same driver, distance, time and income is the same job. Fuel and penalties are left out,
    # because a second screenshot of one job can be read with a small difference there, and the job
    # would then count twice, get paid twice and still have its card blocked by post_new_jobs.
    # This is the same key post_new_jobs uses, so every check now agrees.
    return (job["author"], job["km"], job["minutes"], job["income"])


def build_reaction_plan(messages, jobs, nojob_ids):
    """Check mark for a new job log, X for a repeated screenshot or an image with no job log."""
    seen, ok_msgs, dup_msgs = set(), set(), set()
    for j in sorted(jobs, key=lambda x: x.get("ts", "")):
        mid = j["id"].split("-")[0]
        fp = fingerprint(j)
        if fp in seen:
            dup_msgs.add(mid)
        else:
            seen.add(fp)
            ok_msgs.add(mid)
    plan = []
    for msg in messages:
        mid = msg["id"]
        if mid in ok_msgs:
            plan.append((msg, REACTION_OK))
        elif mid in dup_msgs or mid in nojob_ids:
            plan.append((msg, REACTION_NO))
    return plan


# ---------- layout detection ----------

def find_boxes(mn, w_img, h_img):
    """Find the six light value boxes. Works for any screenshot size."""
    lab, _ = ndimage.label(mn > 205)
    cands = []
    for i, sl in enumerate(ndimage.find_objects(lab), 1):
        if sl is None:
            continue
        y1, y2, x1, x2 = sl[0].start, sl[0].stop, sl[1].start, sl[1].stop
        w, h = x2 - x1, y2 - y1
        if h <= 0 or not (3.2 <= w / h <= 5.5) or not (0.04 * w_img <= w <= 0.2 * w_img):
            continue
        if (lab[sl] == i).sum() / float(w * h) < 0.7:
            continue
        cands.append((x1, y1, x2, y2))
    best = []
    for c in cands:
        w, h = c[2] - c[0], c[3] - c[1]
        group = [d for d in cands if abs((d[2] - d[0]) - w) <= 0.06 * w and abs((d[3] - d[1]) - h) <= 0.12 * h]
        if len(group) > len(best):
            best = group
    if len(best) < 6:
        return None
    best = sorted(best, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)[:6]
    best.sort(key=lambda b: b[0] + b[2])
    left = sorted(best[:3], key=lambda b: b[1])
    right = sorted(best[3:], key=lambda b: b[1])
    h = np.median([b[3] - b[1] for b in best])
    for a, b in zip(left, right):
        if abs(a[1] - b[1]) > h:
            return None
    boxes = {}
    for col, names in zip((left, right), NAMES):
        for name, b in zip(names, col):
            boxes[name] = b
    return boxes


def get_layout(mn, w_img, h_img):
    boxes = find_boxes(mn, w_img, h_img)
    found = boxes is not None
    if not found:
        boxes = {k: (int(x1 / 1600 * w_img), int(y1 / 720 * h_img), int(x2 / 1600 * w_img), int(y2 / 720 * h_img))
                 for k, (x1, y1, x2, y2) in FIXED_BOXES.items()}
    h = np.median([b[3] - b[1] for b in boxes.values()])
    s = h / 29.0
    xl, top, xr = boxes["distance"][0], boxes["distance"][1], boxes["damage"][2]
    yc = top - 85 * s
    layout = {
        "boxes": boxes,
        "found": found,
        "level_a": (xl - 312 * s, yc - 17 * s, xl - 250 * s, yc + 17 * s),
        "level_b": (xr + 126 * s, yc - 17 * s, xr + 212 * s, yc + 17 * s),
    }
    return layout


# ---------- OCR helpers ----------

def prep(c, scale, mode):
    im = Image.fromarray(c.astype("uint8"))
    im = im.resize((max(1, im.width * scale), max(1, im.height * scale)), Image.LANCZOS)
    if mode == "auto":
        im = ImageOps.autocontrast(im)
    elif mode == "bin135":
        im = im.point(lambda p: 255 if p > 135 else 0)
    else:
        im = im.point(lambda p: 255 if p > 160 else 0)
    return ImageOps.expand(im, border=25, fill=255)


def inner(mn, box):
    x1, y1, x2, y2 = [int(v) for v in box]
    w, h = x2 - x1, y2 - y1
    return mn[y1 + int(0.1 * h): y2 - int(0.1 * h), x1 + int(0.2 * w): x2 - int(0.2 * w)]


def vote(c, parse, config="--psm 7"):
    """Read the same crop with several settings and keep the value most runs agree on."""
    results = []
    for scale, mode in VARIANTS:
        text = pytesseract.image_to_string(prep(c, scale, mode), config=config).strip()
        value = parse(text)
        if value is not None:
            results.append(value)
        if len(results) >= 3 and len(set(results)) == 1:
            break
    if not results:
        return None
    return Counter(results).most_common(1)[0][0]


def to_int(text):
    digits = re.sub(r"[^0-9]", "", text)
    return int(digits) if digits else None


LOOKALIKE = str.maketrans("Ss$OoBZzlI|!g", "5550082211119")
DIGITISH = "0-9Ss$OoBZzlI|!g"


def parse_km(text):
    """Reads 516 Km. Tesseract often reads the 5 as S or $, so those letters count as digits before the K."""
    m = re.search(r"([" + DIGITISH + r"it]+)\s*[kKhH][mMnN]", text)
    if m:   # FIX: the 1 is often read as i or t, so "Si4km" is 514, never 4
        return to_int(m.group(1).translate(LOOKALIKE).replace("i", "1").replace("t", "1"))
    return to_int(text)


def parse_time(text):
    """Reads 5h 14m. Tesseract often reads the 5 as S or $ and the 1 as i, l, | or !.
    If an h is visible but its hours digit is unreadable, the read is rejected so it is read again.
    It never turns an unreadable hours digit into 0 hours."""
    t = text.strip()
    h_pos = [i for i, ch in enumerate(t) if ch in "hH"]
    hours = None
    rest = t
    if h_pos:
        h = h_pos[0]
        m = re.search(r"([" + DIGITISH + r"]{1,2})\s*$", t[:h])
        if not m:
            return None
        hours = to_int(m.group(1).translate(LOOKALIKE))
        if hours is None:
            return None
        rest = t[h + 1:]
    # FIX: the minutes digits are often read as letters, so 0m comes out as Om. LOOKALIKE turns O into 0, l into 1 and S into 5.
    rest = rest.translate(LOOKALIKE).translate(str.maketrans("itT", "111"))   # FIX: heavy JPEG compression reads 11 as tt
    # FIX: the whole minutes part must be readable, so "fom" is rejected and never becomes 0m
    mins = re.match(r"[\s:.,]*(\d{1,2})\s*m", rest.lower()) if h_pos else re.search(r"(\d{1,2})\s*m", rest.lower())
    if not mins or int(mins.group(1)) > 59 and h_pos:
        return None
    return (hours or 0) * 60 + int(mins.group(1))


def parse_fuel(text):
    # The unit letter l is often read as 1, I, ! or |. Remove it before counting digits.
    t = re.sub(r"[S$](?=\d)", "5", text.strip())   # FIX: "S03l" is 503 litres
    dec = re.search(r"(\d+)[.,](\d{1,2})(?!\d)", t)
    if dec:  # a fraction of a litre, keep the whole litres only
        return int(dec.group(1))
    if t and t[-1] in "lLiI|!":
        return to_int(t[:-1])
    digits = re.sub(r"[^0-9]", "", t)
    if len(digits) >= 3 and t.endswith("1"):
        digits = digits[:-1]
    return int(digits) if digits else None


def parse_money(text):
    """FIX: reads 6,113 or 6.113 or 6 113 as 6113. Every comma, dot and space inside the number is removed.
    Lookalike letters count as digits, and the longest digit group wins, so a split number is never cut."""
    text = re.sub(r"(?<=\u20ac)\s*a(?=[\d" + "OoSl" + r"])", "8", text)   # FIX: "\u20aca091" is 8091
    m = re.search(r"\u20ac\s*([" + DIGITISH + r"][" + DIGITISH + r",.\s]*)", text)
    body = (m.group(1) if m else text).translate(LOOKALIKE)
    groups = re.findall(r"\d[\d,.\s]*", body)
    if not groups:
        return None
    best = max(groups, key=lambda g: len(re.sub(r"\D", "", g)))
    return to_int(best)


def income_fits(value, km):
    """FIX: a real job pays 4 to 120 euro per km. Anything outside is a misread, never a real income."""
    return bool(value) and bool(km) and 4 <= value / km <= 120


def income_doubt(mn, box, km, value):
    """True when other readings show a different believable income. The font makes 8 look like 4."""
    crop = inner(mn, box)
    for scale, mode in VARIANTS:
        other = parse_money(pytesseract.image_to_string(prep(crop, scale, mode), config="--psm 7").strip())
        if other != value and income_fits(other, km):
            return True
    return False


def read_income(mn, box, km):
    """FIX: only readings that match the distance count in the vote, so a cut number like 6 never wins.
    It tries three crop sizes, so the last digits are never trimmed away, and two reading modes.
    Returns 0 when nothing fits. The job is then read again later and its card is held."""
    x1, y1, x2, y2 = [int(v) for v in box]
    w, h = x2 - x1, y2 - y1
    crops = [
        inner(mn, box),
        mn[y1 + int(0.06 * h): y2 - int(0.06 * h), x1 + int(0.08 * w): x2 - int(0.08 * w)],
        mn[y1 + int(0.03 * h): y2 - int(0.03 * h), x1 + int(0.03 * w): x2 - int(0.03 * w)],
    ]

    def fits(text):
        value = parse_money(text)
        return value if income_fits(value, km) else None

    for config in ("--psm 7", "--psm 7 -c tessedit_char_whitelist=0123456789,. "):
        for crop in crops:
            if crop.size == 0:
                continue
            value = vote(crop, fits, config=config)
            if value:
                return value
    raw = [pytesseract.image_to_string(prep(crops[1], sc, mode), config="--psm 7").strip()
           for sc, mode in VARIANTS[:4]]
    print("Income not read for a job with", km, "km. Raw OCR text:", raw)
    return 0


def read_penalty(arr, box):
    """Red penalty text is read from two colour channels and several settings, then voted."""
    x1, y1, x2, y2 = [int(v) for v in box]
    w, h = x2 - x1, y2 - y1
    c = arr[y1 + int(0.08 * h): y2 - int(0.08 * h), x1 + int(0.15 * w): x2 - int(0.15 * w)].astype(int)
    # An empty penalty shows a grey dash, so there is no red in the box
    if ((c[:, :, 0] - np.minimum(c[:, :, 1], c[:, :, 2])) > 70).mean() < 0.004:
        return 0
    results = []
    for chan in (c.min(axis=2), c[:, :, 1]):
        chan = chan.astype("uint8")
        for scale in (4, 5, 6):
            for thr in (115, 128, 140):
                im = Image.fromarray(chan).resize((chan.shape[1] * scale, chan.shape[0] * scale), Image.LANCZOS)
                im = im.point(lambda p, t=thr: 255 if p > t else 0)
                text = pytesseract.image_to_string(ImageOps.expand(im, border=25, fill=255), config="--psm 7")
                value = parse_money(text)
                if value:
                    results.append(value)
                if len(results) >= 3 and len(set(results)) == 1:
                    return results[0]   # FAST: three equal readings are enough
    return Counter(results).most_common(1)[0][0] if results else 0


def read_level_number(gray, box):
    x1, y1, x2, y2 = [max(0, int(v)) for v in box]
    c = gray.crop((x1, y1, x2, y2))
    c = c.resize((c.width * 6, c.height * 6), Image.BICUBIC)
    c = ImageOps.autocontrast(c)
    results = []
    for t in (110, 130, 150, 170, 190):   # FIX: more thresholds so the italic level digits are read
        b = ImageOps.invert(c.point(lambda p, t=t: 255 if p > t else 0))
        b = ImageOps.expand(b, border=40, fill=255)
        # FIX: the level digits are slanted, so straighten them or a 1 is read as 7
        b = b.transform(b.size, Image.AFFINE, (1, -LEVEL_SLANT, LEVEL_SLANT * b.height / 2, 0, 1, 0), fillcolor=255)
        text = pytesseract.image_to_string(b, config="--psm 7 -c tessedit_char_whitelist=0123456789")
        digits = re.sub(r"[^0-9]", "", text)
        if digits:
            results.append(int(digits))
    return Counter(results).most_common(1)[0][0] if results else None


def swaps(n):
    """Every reading of n where the digits 1 and 7 are swapped, with the number of swaps."""
    out = {int(n): 0}
    digits = str(n)
    for mask in range(1, 2 ** len(digits)):
        d, count, ok = list(digits), 0, True
        for i in range(len(d)):
            if mask >> i & 1:
                if d[i] == "1":
                    d[i] = "7"
                elif d[i] == "7":
                    d[i] = "1"
                else:
                    ok = False
                    break
                count += 1
        if ok:
            v = int("".join(d))
            out[v] = min(out.get(v, 99), count)
    return out


def read_level(gray, layout):
    """The bar shows the driver level (left) and the next level (right)."""
    a = read_level_number(gray, layout["level_a"])
    b = read_level_number(gray, layout["level_b"])
    if a is None or b is None:
        # FIX: one number is missing, so both are read again from slightly wider boxes
        def widen(box, grow=0.25):
            x1, y1, x2, y2 = box
            pad_x, pad_y = (x2 - x1) * grow, (y2 - y1) * grow
            return (x1 - pad_x, y1 - pad_y, x2 + pad_x, y2 + pad_y)
        if a is None:
            a = read_level_number(gray, widen(layout["level_a"]))
        if b is None:
            b = read_level_number(gray, widen(layout["level_b"]))
    if a is None and b is None:
        return None
    if a is None:
        return b - 1, b
    if b is None:
        return a, a + 1
    best = None
    for x, cx in swaps(a).items():
        for y, cy in swaps(b).items():
            if y == x + 1:
                cost = cx + cy + (0 if y == b else 0.1)
                if best is None or cost < best[0]:
                    best = (cost, x, y)
    if best:
        return best[1], best[2]
    return b - 1, b  # the right number is the clearer one


# ---------- sanity fixes ----------

def speed(km, minutes):
    return km / (minutes / 60.0) if minutes else 0


def fix_km(km, minutes, fuel=None, income=None):
    """Remove a stray digit read next to the distance when the speed is not believable.
    When the fuel is known, it picks the distance that also matches the fuel use.
    If fuel and income both agree with the distance, the time is the wrong value, so the distance stays."""
    if minutes and 15 <= speed(km, minutes) <= MAX_SPEED and km <= 3000:
        return km, False
    if fuel and income and km <= 3000 and 0.15 <= fuel / km <= FUEL_MAX_PER_KM and 4 <= income / km <= 120:
        return km, False
    s = str(km)
    cands = []
    for cand in (s[1:], s[:-1], s[2:], s[:-2], s[1:-1]):
        if cand and int(cand) > 0 and 15 <= speed(int(cand), minutes) <= MAX_SPEED:
            cands.append(int(cand))
    if not cands:
        return km, False
    if fuel:
        both = [v for v in cands if 0.15 <= fuel / v <= FUEL_MAX_PER_KM]
        if both:
            return min(both, key=lambda v: abs(fuel / v - 0.5)), True
    return min(cands, key=lambda v: abs(speed(v, minutes) - 60)), True


def edits(n):
    """Readings of n with a stray first or last digit removed, or 1 and 7 swapped."""
    d = str(n)
    out = {int(v): 1 for v in (d[1:], d[:-1]) if v and int(v) > 0}
    for v, cost in swaps(n).items():
        if v != n:
            out[v] = min(out.get(v, 99), cost)
    return out


def fix_fuel(fuel, km):
    """A truck burns about 0.15 to 3 litres per km. Heavy lowboy loads burn about 2. Repair a bad reading or return None."""
    if not km or fuel is None:
        return fuel
    if 0.15 <= fuel / km <= FUEL_MAX_PER_KM:
        return fuel
    # The game shows fuel like 28.9 or 244.7 and the dot is often lost, so first try the last digit as the decimal
    d = str(fuel)
    for cut in (1, 2):
        if len(d) > cut and int(d[:-cut]) > 0 and 0.15 <= int(d[:-cut]) / km <= FUEL_MAX_PER_KM:
            return int(d[:-cut])
    options = [(cost, abs(v / km - 0.5), v) for v, cost in edits(fuel).items() if 0.15 <= v / km <= FUEL_MAX_PER_KM]
    if options:
        return min(options)[2]
    return None


def fix_income(income, km):
    """Jobs pay roughly 4 to 120 euro per km. Repair a stray digit when the value is far outside."""
    if not km or not income or 4 <= income / km <= 120:
        return income
    options = [(cost, abs(v / km - 18), v) for v, cost in edits(income).items() if 4 <= v / km <= 120]
    return min(options)[2] if options else income


def apply_fix(job):
    """Staff corrections. job_fixes.json maps "km|minutes" or a job id to the right values."""
    fixes = {"514|616": {"income": 8091}}
    fixes.update(load_json("job_fixes.json", {}))
    fix = fixes.get(job.get("id")) or fixes.get("{}|{}".format(job["km"], job["minutes"]))
    if fix:
        job.update(fix)
        job.pop("income_raw", None)
        job.pop("doubt", None)
        job.pop("check", None)


def sanitize(job):
    """Run on every saved job, so older bad reads are cleaned too. Safe to run many times."""
    raw = job.get("km_raw", job["km"])
    km, changed = fix_km(raw, job["minutes"], job.get("fuel_raw", job.get("fuel")), job.get("income_raw", job["income"]))
    if changed:
        job["km_raw"] = raw
        job["km"] = km
    else:
        job["km"] = raw
        job.pop("km_raw", None)
    raw_inc = job.get("income_raw", job["income"])
    inc = fix_income(raw_inc, job["km"])
    if inc != raw_inc:
        job["income_raw"] = raw_inc
        job["income"] = inc
    else:
        job["income"] = raw_inc
        job.pop("income_raw", None)
    if "fuel" in job or "fuel_raw" in job:
        raw_fuel = job.get("fuel_raw", job.get("fuel"))
        fixed = fix_fuel(raw_fuel, job["km"])
        if fixed is None:
            job["fuel_raw"] = raw_fuel
            job.pop("fuel", None)  # unreadable, so the table stays blank instead of showing a wrong number
            job["check"] = True
        else:
            job["fuel"] = fixed
            if fixed != raw_fuel:
                job["fuel_raw"] = raw_fuel
            else:
                job.pop("fuel_raw", None)
    if not 15 <= speed(job["km"], job["minutes"]) <= MAX_SPEED or job["km"] and not 4 <= job["income"] / job["km"] <= 120:
        job["check"] = True
    else:
        job.pop("check", None)


def read_fuel(mn, box, km):
    """Only readings that match the distance count in the vote, so garbage never wins.
    Pass 1 reads the text with its unit. Pass 2 reads digits only. Returns 0 when nothing fits."""
    crop = inner(mn, box)
    def fits(v):
        return fix_fuel(v, km) if v else None

    value = vote(crop, lambda t: fits(parse_fuel(t)))
    if value:
        return value
    digits_cfg = "--psm 7 -c tessedit_char_whitelist=0123456789lL"
    value = vote(crop, lambda t: fits(to_int(re.sub(r"[lL]$", "", t.strip()))), config=digits_cfg)
    if value:
        return value
    # Wider crop in case the value touches the box edge
    x1, y1, x2, y2 = [int(v) for v in box]
    w, h = x2 - x1, y2 - y1
    wide = mn[y1 + int(0.05 * h): y2 - int(0.05 * h), x1 + int(0.08 * w): x2 - int(0.08 * w)]
    value = vote(wide, lambda t: fits(parse_fuel(t)))
    if not value:
        raw = [pytesseract.image_to_string(prep(crop, sc, mode), config="--psm 7").strip()
               for sc, mode in VARIANTS[:4]]
        print("Fuel not read for a job with", km, "km. Raw OCR text:", raw, "Box size:", box[2] - box[0], "x", box[3] - box[1])
    return value or 0


def parse_job(image_bytes):
    _deadline["t"] = time.time() + IMAGE_SECONDS   # FIX: the clock for this one image starts here
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    arr = np.asarray(img).astype(np.uint8)
    mn = arr.min(axis=2)
    gray = img.convert("L")
    layout = get_layout(mn, img.width, img.height)
    b = layout["boxes"]

    # FAST: distance and time are read side by side
    with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
        f_km = pool.submit(vote, inner(mn, b["distance"]), parse_km)
        f_min = pool.submit(vote, inner(mn, b["time"]), parse_time)
        km, minutes = f_km.result(), f_min.result()
    print("OCR:", {"km": km, "minutes": minutes, "layout_found": layout["found"]})
    if km is None or minutes is None:
        return None

    job = {"km": km, "minutes": minutes, "income": 0}
    # FAST: income, fuel, both penalties and the level are read side by side
    # FIX: the income is read against the distance, so a cut number like 6 is never accepted
    with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
        f_inc = pool.submit(read_income, mn, b["income"], fix_km(km, minutes)[0])
        f_fuel = pool.submit(read_fuel, mn, b["fuel"], fix_km(km, minutes)[0])
        f_dmg = pool.submit(read_penalty, arr, b["damage"])
        f_tp = pool.submit(read_penalty, arr, b["time_penalty"])
        f_lvl = pool.submit(read_level, gray, layout)
        job["income"] = f_inc.result()
        print("OCR income:", job["income"])
        if job["income"] and income_doubt(mn, b["income"], fix_km(km, minutes)[0], job["income"]):
            job["doubt"] = True
        job["fuel"] = f_fuel.result()
        job["damage"] = f_dmg.result()
        job["time_penalty"] = f_tp.result()
        level = f_lvl.result()
    if level and level[0] >= 1:
        job["level"] = "{} to {}".format(level[0], level[1])
        job["level_now"] = level[0]   # the left number on the bar is the driver level
    sanitize(job)
    apply_fix(job)
    return job


# ---------- Discord ----------

def fetch_messages(token, channel, is_done=None):
    messages = []
    before = None
    while len(messages) < MAX_MESSAGES:
        url = API + "/channels/" + channel + "/messages?limit=100"
        if before:
            url += "&before=" + before
        r = request_retry("GET", url, token, tries=8)
        if r is None:
            print("Discord did not answer, using the", len(messages), "messages loaded so far")
            break
        print("Status:", r.status_code)
        if r.status_code >= 500:
            print("Discord is down, using the", len(messages), "messages loaded so far")
            break
        if r.status_code in (401, 403):   # FIX: a clear message when Discord refuses the bot
            print("Discord refused the bot. Check the DISCORD_BOT_TOKEN secret and give the bot "
                  "View Channel and Read Message History in the stats channel.")
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        messages.extend(batch)
        before = batch[-1]["id"]
        if is_done and all(is_done(m) for m in batch):
            break   # FAST: a page with nothing new means the older pages are already saved
        time.sleep(0.3)  # stay under the Discord rate limit
    return messages


def is_image(att):
    ctype = att.get("content_type") or ""
    name = (att.get("filename") or "").lower()
    return ctype.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".webp"))


def atomic_dump(path, obj, **kwargs):
    """Writes to a temp file first and swaps it in at the end, so a stopped or overlapping run
    never leaves a half written file behind."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, **kwargs)
    os.replace(tmp, path)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def fmt_time(minutes):
    return "{} h {} m".format(minutes // 60, minutes % 60)


MAX_PENALTY = 30000      # a damage or time penalty above this is a misread, so it never enters the ranks
MIN_RANKED_JOBS = 5      # a driver needs this many read jobs to enter the clean rank
RANK_SIZE = 10


def job_penalties(j):
    """Returns (damage, time_penalty) or None when the job has no usable penalty reading."""
    if "damage" not in j or "time_penalty" not in j:
        return None
    d, t = j.get("damage", 0), j.get("time_penalty", 0)
    if d > MAX_PENALTY or t > MAX_PENALTY:
        return None
    return d, t


def build_rankings(jobs, table):
    """Level rank, clean delivery rank and worst delivery rank, written to data.json."""
    # 1. Level rank, from the same level the member table shows
    level_rank = []
    for row in table:
        try:
            lvl = int(row.get("level"))
        except (TypeError, ValueError):
            continue
        level_rank.append({"name": row["name"], "level": lvl, "distance": row["distance"]})
    level_rank.sort(key=lambda r: r["level"], reverse=True)

    # 2. Clean delivery rank: jobs with no damage penalty and no time penalty
    stats = {}
    for j in jobs:
        pen = job_penalties(j)
        if pen is None:
            continue
        s = stats.setdefault(j["author"], {"name": j["name"], "jobs": 0, "clean": 0})
        s["name"] = j["name"]
        s["jobs"] += 1
        if pen == (0, 0):
            s["clean"] += 1
    clean_rank = []
    for s in stats.values():
        if s["jobs"] < MIN_RANKED_JOBS:
            continue
        clean_rank.append({"name": s["name"], "clean": s["clean"], "jobs": s["jobs"],
                           "rate": "{}%".format(round(100 * s["clean"] / s["jobs"]))})
    clean_rank.sort(key=lambda r: (r["clean"], r["clean"] / r["jobs"]), reverse=True)

    # 3. Worst driver rank: total damage plus time penalty across ALL of a driver's jobs
    totals = {}
    for j in jobs:
        pen = job_penalties(j)
        if pen is None:
            continue
        t = totals.setdefault(j["author"], {"name": j["name"], "jobs": 0, "km": 0,
                                            "damage": 0, "time": 0, "income": 0, "last": ""})
        t["name"] = j["name"]
        t["jobs"] += 1
        try:
            t["km"] += int(j.get("km", 0))
        except (TypeError, ValueError):
            pass
        t["damage"] += pen[0]
        t["time"] += pen[1]
        try:
            t["income"] += int(j.get("income", 0))
        except (TypeError, ValueError):
            pass
        t["last"] = max(t["last"], j.get("ts", ""))
    worst = []
    for t in totals.values():
        total = t["damage"] + t["time"]
        if t["damage"] == 0:
            continue
        worst.append({"name": t["name"], "date": t["last"], "jobs": t["jobs"],
                      "km": "{:,} km".format(t["km"]),
                      "damage": "\u20ac{:,}".format(t["damage"]),
                      "time_penalty": "\u20ac{:,}".format(t["time"]),
                      "total": "\u20ac{:,}".format(total),
                      "income": t["income"],
                      "damage_value": t["damage"], "time_value": t["time"],
                      "total_value": total})
    worst.sort(key=lambda r: r["damage_value"], reverse=True)

    # Company totals and each driver's share of the company cost
    company_damage = sum(r["damage_value"] for r in worst)
    for r in worst:
        r["share_value"] = round(100 * r["damage_value"] / company_damage, 1) if company_damage else 0
        r["share"] = "{:.1f}%".format(r["share_value"])
    worst_totals = {
        "jobs": sum(r["jobs"] for r in worst),
        "damage": sum(r["damage_value"] for r in worst),
        "time_penalty": sum(r["time_value"] for r in worst),
        "total": sum(r["total_value"] for r in worst),
    }

    return {"level": level_rank[:RANK_SIZE], "clean": clean_rank[:RANK_SIZE], "worst": worst,
            "worst_totals": worst_totals}



DAILY_DAYS = 14   # how many days of daily totals stay in data.json


def build_daily(jobs):
    """Adds every job of a day (Uganda time) per driver. Repeat screenshots are already removed."""
    cutoff = (datetime.now(TURKEY) - timedelta(days=DAILY_DAYS)).date().isoformat()
    days = {}
    for j in sorted(jobs, key=lambda x: x.get("ts", "")):
        try:
            day = datetime.fromisoformat(j["ts"]).astimezone(TURKEY).date().isoformat()
        except Exception:
            continue
        if day < cutoff:
            continue
        row = days.setdefault(day, {}).setdefault(j["author"], {"name": j["name"], "km": 0, "jobs": 0})
        row["name"] = j["name"]
        row["km"] += j["km"]
        row["jobs"] += 1
    return {day: sorted(rows.values(), key=lambda r: r["km"], reverse=True)
            for day, rows in sorted(days.items())}



def clean_name(name):
    """'APEX | Kretek' and '[APEX] Kretek' both become 'kretek'. Used only to compare names."""
    text = re.sub(r"^\s*[\[\(]?\s*apex\s*[\]\)]?\s*[|:\-<>/]*\s*", "", str(name or ""), flags=re.I)
    text = re.sub(r"[\[\(]\s*apex\s*[\]\)]", "", text, flags=re.I)
    return re.sub(r"[^a-z0-9]", "", text.lower())


# Greek and Cyrillic letters that look like plain letters, so a name such as "! Y\u03c3\u0455\u043d\u03b9" matches "yoshi".
LOOKALIKES = str.maketrans({
    "\u03c3": "o", "\u03bf": "o", "\u043e": "o", "\u0455": "s", "\u043d": "h", "\u03b9": "i",
    "\u0456": "i", "\u0430": "a", "\u03b1": "a", "\u0435": "e", "\u0440": "p", "\u0441": "c",
    "\u0445": "x", "\u043a": "k", "\u043c": "m", "\u0442": "t", "\u03c5": "u", "\u03bd": "v",
})


def name_matches(name, wanted):
    """True when the cleaned name equals a wanted name, or starts with one of 4 or more letters.
    Fancy letters are turned into plain ones first, so a name written with bold letters and a TM sign
    still matches 'anas'. 'Apex | Anas', 'Anas TR' and the same name with skulls all match."""
    text = unicodedata.normalize("NFKC", str(name or "").replace("\u2122", ""))
    text = text.translate(LOOKALIKES)
    cleaned = clean_name(text)
    return any(cleaned == w or (len(w) >= 4 and cleaned.startswith(w)) for w in wanted)


# Fixed kilometers added on top of a driver's real total on every run.
# The total is rebuilt from the jobs each run, so an amount never counts twice.
# mrx shows 55,106 km: 4,497 km from his jobs on 2026-11-06 plus 50,609 km.
DISTANCE_ADDITIONS = {
    "mrx": 50609,
}


def distance_extra(name):
    """Extra kilometers for a driver listed in DISTANCE_ADDITIONS, otherwise 0."""
    for key, km in DISTANCE_ADDITIONS.items():
        if name_matches(name, [key]):
            return km
    return 0


# Drivers who start with a fixed net worth. The amount counts from the "since" time.
# Every job income posted after that time is added to it automatically.
START_NET_WORTH = {}  # filled from net_worth_rules.json by merge_rules_file() below


def parse_since(value):
    """Reads a start time such as 2026-11-11T19:30:00+03:00, 2026-11-11 19:30 or 2026-11-11.
    A time without a time zone counts as Uganda time (+03:00)."""
    when = datetime.fromisoformat(str(value).strip().replace(" ", "T", 1))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone(timedelta(hours=3)))
    return when


def merge_rules_file():
    """Adds the drivers typed in net_worth_rules.json to START_NET_WORTH.
    Format: {"Driver name": {"amount": 12345, "since": "2026-11-11 19:30"}}
    The name can be written any way: Apex tag, capitals and symbols are ignored."""
    rules = load_json("net_worth_rules.json", {})
    if not isinstance(rules, dict):
        return
    for label, rule in rules.items():
        try:
            key = clean_name(unicodedata.normalize("NFKC", str(label)))
            amount = float(rule["amount"])
            parse_since(rule["since"])
            if key:
                START_NET_WORTH[key] = {"amount": amount, "since": rule["since"]}
        except Exception as error:
            print("Bad rule in net_worth_rules.json:", label, error)


merge_rules_file()


def apply_start_net_worth(net_worth, jobs):
    """Sets the net worth of each driver in START_NET_WORTH to the start amount
    plus the income of every job posted after the start time."""
    for key, rule in START_NET_WORTH.items():
        since = parse_since(rule["since"])
        total = rule["amount"]
        names = set()
        for j in jobs:
            if not name_matches(j["name"], [key]):
                continue
            names.add(j["name"])
            try:
                when = datetime.fromisoformat(j.get("ts", ""))
            except ValueError:
                continue
            if when > since:
                total += j["income"]
        for name in names:
            net_worth[name] = total
            print("Net worth rule set:", name, "=", total)
        if not names:
            print("Net worth rule found no job for:", key)


def sync_base_with_rules(jobs, path="net_worth_base.json"):
    """Writes every ruled driver into net_worth_base.json, so net_worth.json and the website
    show the same net worth as the bot and the driver never disappears.
    The base is set so that base + every job income after the base date = amount + jobs after the start time."""
    try:
        base_date, base = load_base(path)
        start = parse_date(base_date)
        changed = False
        for key, rule in START_NET_WORTH.items():
            since = parse_since(rule["since"])
            names = {j["name"] for j in jobs if name_matches(j["name"], [key])}
            for name in names:
                spent = 0
                for j in jobs:
                    if norm(j["name"]) != norm(name):
                        continue
                    try:
                        when = datetime.fromisoformat(j.get("ts", ""))
                        if parse_date(j["ts"]) > start and when <= since:
                            spent += j["income"]
                    except (ValueError, KeyError):
                        continue
                target = max(0, round(rule["amount"] - spent))
                existing = next((k for k in base if norm(k) == norm(name)), name)
                if base.get(existing) != target:
                    base[existing] = target
                    changed = True
        if changed:
            atomic_dump(path, {"base_date": base_date, "base": base})
            print("net_worth_base.json updated with the net worth rules")
    except Exception as error:
        print("Could not sync net_worth_base.json:", repr(error))


# Fixed amounts added on top of a driver's net worth on every run.
# The base net worth is rebuilt from scratch each run, so an amount never counts twice.
# Each person has a list of cleaned names (Apex tag removed, lower case). The first match is used.
NET_WORTH_ADDITIONS = {
    "ana": {"amount": 669823, "names": ["ana", "anas"], "since": "2026-10-28T06:33:00+03:00"},
    "noman": {"amount": 545473, "names": ["noman", "norman"], "since": "2026-10-28T06:33:00+03:00"},
}


def apply_net_worth_additions(net_worth, jobs):
    """Adds each fixed amount once to the matching driver in net_worth.
    A driver with no saved net worth starts from the amount and grows with every job posted after the since time.
    One person with two Discord accounts shows the same value on both cards.
    Returns the amount counted twice, so the company total can remove it."""
    extra = 0
    for label, rule in NET_WORTH_ADDITIONS.items():
        wanted = set(rule["names"])
        found = [name for name in list(net_worth) if name_matches(name, wanted)]
        for name in found:
            net_worth[name] += rule["amount"]
            print("Net worth addition:", name, "+", rule["amount"])
        if found:
            continue
        since = datetime.fromisoformat(rule["since"])
        total = rule["amount"]
        names = set()
        for j in jobs:
            if not name_matches(j["name"], wanted):
                continue
            names.add(j["name"])
            try:
                when = datetime.fromisoformat(j.get("ts", ""))
            except ValueError:
                continue
            if when > since:
                total += j["income"]
        for name in names:
            net_worth[name] = total
            print("Net worth start value:", name, "=", total)
        if len(names) > 1:
            extra += total * (len(names) - 1)
        if not names:
            seen = sorted({j["name"] for j in jobs})
            print("Net worth rule found no driver for", sorted(wanted), "| driver names seen:", seen)
    return extra


# People who use two Discord accounts. All their jobs are shown under the account that posted last,
# so the stats, cards and rankings show one driver. Each label is a key of NET_WORTH_ADDITIONS.
MERGE_ACCOUNTS = ["ana"]


def merge_accounts(jobs):
    """Returns the jobs with every account of a merged person turned into the newest account.
    The saved jobs are not changed, only the copies used for the stats."""
    out = list(jobs)
    for label in MERGE_ACCOUNTS:
        wanted = set(NET_WORTH_ADDITIONS[label]["names"])
        mine = [i for i, j in enumerate(out) if name_matches(j["name"], wanted)]
        if len({out[i]["author"] for i in mine}) < 2:
            continue
        newest = max((out[i] for i in mine), key=lambda j: j.get("ts", ""))
        for i in mine:
            if out[i]["author"] != newest["author"]:
                out[i] = dict(out[i], author=newest["author"], name=newest["name"])
        print("Accounts merged for", label, "into", newest["name"])
    return out


def full_money(value):
    """Shows the whole figure, for example $739,200, never $739.2k. An empty or zero value keeps the old look."""
    if not value:
        return fmt_money(value)
    return "\u20ac{:,}".format(int(round(value)))


def auto_net_worth(net_worth, name):
    """The automatic value of a driver who has a start rule (Yusuf) or a fixed addition (Anas, Noman).
    It grows with every new job income, so it always wins over a typed value."""
    for key in START_NET_WORTH:
        if name in net_worth and name_matches(name, [key]):
            return net_worth[name]
    for rule in NET_WORTH_ADDITIONS.values():
        if name in net_worth and name_matches(name, set(rule["names"])):
            return net_worth[name]
    return None


def alias_key(net_worth, author, aliases):
    """The net_worth key saved for this Discord ID, so a renamed driver keeps the value."""
    wanted = (aliases or {}).get(str(author))
    if not wanted:
        return None
    for key in net_worth:
        if norm(key) == norm(wanted) or key == wanted:
            return key
    return None


def learn_alias(net_worth, name, author, aliases):
    """Remembers which net_worth key belongs to a Discord ID the first time the name matches.
    After a rename the ID still finds the value. Returns True when the alias file changed."""
    target = norm(name)
    wanted = clean_name(name)
    for key in net_worth:
        if norm(key) == target or (wanted and clean_name(key) == wanted):
            if aliases.get(str(author)) != key:
                aliases[str(author)] = key
                return True
            return False
    return False


def lookup_net_worth(net_worth, name, author, manual, aliases=None):
    """Order: the automatic value of a ruled driver, then a value typed in net_worth_manual.json
    (by Discord ID or name), then the key saved for the Discord ID in net_worth_aliases.json,
    then the saved base values by exact name, then by cleaned name.
    A driver is never left blank only because of a tag or a new Discord name."""
    auto = auto_net_worth(net_worth, name)
    if auto:
        return auto
    for key in (str(author), name):
        if key in manual:
            return manual[key]
    by_id = alias_key(net_worth, author, aliases)
    if by_id is not None and net_worth.get(by_id):
        return net_worth[by_id]
    value = find_net_worth(net_worth, name)
    if value:
        return value
    wanted = clean_name(name)
    if wanted:
        for key, val in net_worth.items():
            if clean_name(key) == wanted:
                return val
    for key, val in manual.items():
        if clean_name(key) == wanted and wanted:
            return val
    return value


LEVEL_RETRIES = 6  # a job saved with no level is read again, up to this many tries in total


LEVEL_WAIT_MINUTES = 10  # after this, a card goes out without a level so the driver gets paid


def still_waiting_for_level(j):
    """True while a new job with no readable level is still inside the waiting time."""
    try:
        age = datetime.now(TURKEY) - datetime.fromisoformat(j["ts"])
        return age.total_seconds() < LEVEL_WAIT_MINUTES * 60
    except Exception:
        return False


def has_real_level(j):
    """True when the level came from the screenshot and not from an estimate."""
    return bool(j.get("level_now")) and not j.get("level_est")


def lookup_level(manual, name, author):
    """A level typed in levels_manual.json (by Discord ID or name) wins over the screenshot reading."""
    for key in (str(author), name):
        if key in manual and manual[key]:
            return int(manual[key])
    wanted = clean_name(name)
    for key, val in manual.items():
        if wanted and clean_name(key) == wanted and val:
            return int(val)
    return None


def level_from_text(text):
    m = re.match(r"^(\d+) to (\d+)$", text or "")
    return int(m.group(1)) if m and int(m.group(2)) == int(m.group(1)) + 1 else None


def use_left_level(jobs):
    """Every job takes the left number from its level text, so all drivers match the same rule."""
    for j in jobs:
        if not j.get("level_est") and level_from_text(j.get("level")):
            j["level_now"] = level_from_text(j["level"])


def fill_levels(jobs):
    """Jobs with an unreadable level take the level of the same driver's nearest earlier job."""
    for j in jobs:
        if not j.get("level_now") and level_from_text(j.get("level")):
            j["level_now"] = level_from_text(j["level"])
    by_author = {}
    for j in sorted(jobs, key=lambda x: x.get("ts", "")):
        by_author.setdefault(j["author"], []).append(j)
    for items in by_author.values():
        known = [j["level_now"] for j in items if j.get("level_now")]
        for i, j in enumerate(items):
            if j.get("level_now"):
                j.pop("level_est", None)
                continue
            before = [k["level_now"] for k in items[:i] if k.get("level_now")]
            after = [k["level_now"] for k in items[i + 1:] if k.get("level_now")]
            guess = before[-1] if before else (after[0] if after else None)
            if guess:
                j["level_now"] = guess
                j["level_est"] = True


def fill_fuel(jobs):
    """A job whose fuel cannot be read gets an estimate from the driver's own litres per km,
    or from all drivers when he has no reading yet. It is marked with fuel_est and shown with a ~."""
    def ratios(items):
        return [j["fuel"] / j["km"] for j in items if j.get("fuel") and not j.get("fuel_est") and j["km"]]

    everyone = ratios(jobs)
    overall = median(everyone) if everyone else 0.5
    by_author = {}
    for j in jobs:
        by_author.setdefault(j["author"], []).append(j)
    own = {}
    for author, items in by_author.items():
        r = ratios(items)
        if r:
            own[author] = median(r)
    for j in jobs:
        if "fuel" in j or not j["km"]:
            continue
        j["fuel"] = max(1, int(round(j["km"] * own.get(j["author"], overall))))
        j["fuel_est"] = True


def level_candidates(n):
    """Numbers the reader may have turned into n: one stray digit added, or 1 and 7 mixed up."""
    if n < 1:
        return set()
    out = set()
    text = str(n)
    for i in range(len(text)):
        rest = text[:i] + text[i + 1:]
        if rest:
            out.add(int(rest))
    for v in list(out) + [n]:
        out |= set(swaps(v))
    out.discard(n)
    return out


def longest_rising(values):
    """Positions of the longest run of values that never goes down. None values are skipped."""
    tails, tail_pos, prev = [], [], {}
    for i, v in enumerate(values):
        if v is None:
            continue
        k = bisect.bisect_right(tails, v)
        if k == len(tails):
            tails.append(v)
            tail_pos.append(i)
        else:
            tails[k] = v
            tail_pos[k] = i
        prev[i] = tail_pos[k - 1] if k else None
    keep = set()
    i = tail_pos[-1] if tail_pos else None
    while i is not None:
        keep.add(i)
        i = prev[i]
    return keep


def fix_levels_once(jobs):
    """A level never goes down, so a reading that breaks the order for the same driver is a misread.
    Repair it when a nearby number fits, or drop it so fill_levels estimates it from the nearest job."""
    by_author = {}
    for j in sorted(jobs, key=lambda x: x.get("ts", "")):
        if j.get("level_now") is not None and j["level_now"] < 1:
            j["level"] = ""
            j.pop("level_now", None)
        if j.get("level_est"):  # estimates are made again on every run
            j.pop("level_est", None)
            j.pop("level_now", None)
        first = level_from_text(j.get("level_raw")) if j.get("level_raw") else None
        if first and (not j.get("level_now") or j["level_now"] > first):  # an old repair raised the level above the screenshot, so check it again
            j["level"] = j["level_raw"]
            j["level_now"] = first
        by_author.setdefault(j["author"], []).append(j)
    for items in by_author.values():
        vals = [j.get("level_now") or level_from_text(j.get("level")) for j in items]
        vals = [v if v and v <= MAX_LEVEL else None for v in vals]
        keep = longest_rising(vals)
        order = sorted(keep)
        for n, i in enumerate(order):  # a kept level far from its kept neighbours is a misread too
            near = [vals[k] for k in order[max(0, n - 3):n + 4] if k != i]
            tail = order[-2:]
            backed = len(tail) == 2 and i in tail and i >= len(items) - 2 and all(
                k >= len(items) - 2 for k in tail) and 0 <= vals[tail[1]] - vals[tail[0]] <= LEVEL_SHIFT
            if near and not backed and abs(vals[i] - median(near)) > LEVEL_JUMP:
                keep.discard(i)
        for i, j in enumerate(items):
            if i in keep or (not j.get("level_now") and not level_from_text(j.get("level"))):
                continue
            before = [vals[k] for k in range(i - 1, -1, -1) if k in keep][:1]
            after = [vals[k] for k in range(i + 1, len(items)) if k in keep][:1]
            raw = j.get("level_now") or level_from_text(j.get("level"))
            shown = level_from_text(j.get("level_raw")) or raw  # the number the screenshot first gave
            if before and 0 < before[0] - shown <= LEVEL_DROP:  # never invent a higher level for a small drop
                j.setdefault("level_raw", j.get("level"))
                j["level"] = "{} to {}".format(shown, shown + 1)
                j["level_now"] = shown
                continue
            if before and after:
                low, high = before[0], after[0]
            elif before:
                low, high = before[0], before[0] + 8
            elif after:
                low, high = after[0] - 8, after[0]
            else:
                low, high = 1, MAX_LEVEL
            fixes = [c for c in level_candidates(raw) if low <= c <= high]
            j.setdefault("level_raw", j.get("level"))
            if fixes:
                c = min(fixes, key=lambda c: abs(c - low))
                j["level"] = "{} to {}".format(c, c + 1)
                j["level_now"] = c
            elif i == len(items) - 1 and not any(
                    c != shown and before and abs(c - before[0]) <= 10 for c in swaps(shown)
                    ) and 0 < shown <= (before[0] if before else MAX_LEVEL):
                # the newest screenshot is the truth, so a clean lower reading stays when no 1 and 7 swap explains it
                j["level"] = "{} to {}".format(shown, shown + 1)
                j["level_now"] = shown
            else:
                j["level"] = ""
                j.pop("level_now", None)


def fix_levels(jobs):
    """Repeats the repair until the levels stop changing, so one run gives the final answer."""
    for _ in range(5):
        before = [(j.get("level"), j.get("level_now")) for j in jobs]
        fix_levels_once(jobs)
        if before == [(j.get("level"), j.get("level_now")) for j in jobs]:
            break


def mark_duplicates(jobs):
    """The same screenshot posted twice counts once. The repeat stays in the file with a dup flag
    and is left out of every total."""
    seen = set()
    for j in sorted(jobs, key=lambda x: x.get("ts", "")):
        j.pop("dup", None)
        fp = fingerprint(j)
        if fp in seen:
            j["dup"] = True
        else:
            seen.add(fp)


def card_date(ts):
    try:
        return datetime.fromisoformat(ts).astimezone(TURKEY).strftime("%B %d %H:%M")
    except Exception:
        return ts


def post_new_jobs(jobs, plan, messages):
    """Posts each new accepted job to the output channel once, and logs why a job is skipped."""
    if not os.environ.get("DISCORD_OUTPUT_CHANNEL_ID"):
        print("No output channel set, add the DISCORD_OUTPUT_CHANNEL_ID secret, job cards are not posted")
        return
    posted = load_json("posted.json", [])
    posted_set = set(posted)
    ok_ids = {m["id"] for m, emoji in plan if emoji == REACTION_OK}
    urls = {m["id"] + "-" + str(a.get("id")): a.get("url", "")
            for m in messages for a in m.get("attachments", [])}
    sent = 0
    failures = 0
    skipped = {"no check mark": 0, "already posted": 0, "older than MIN_POST_ID": 0, "run limit": 0, "waiting for level": 0,
               "held, income not trusted": 0}
    held = []
    for j in jobs:
        mid = j["id"].split("-")[0]
        if int(mid) <= MIN_POST_ID:
            skipped["older than MIN_POST_ID"] += 1
            continue
        if mid not in ok_ids:
            skipped["no check mark"] += 1
            continue
        # FIX: one card per Discord message. A card is blocked when the message was posted before,
        # when the job is a repeat screenshot, or when the same driver, distance, time and income was posted before,
        # so a screenshot read slightly differently a second time never makes a repeat card
        key = "key:{}|{}|{}|{}".format(j["author"], j["km"], j["minutes"], j["income"])
        msg_key = "msg:" + mid
        if j.get("dup") or msg_key in posted_set or j["id"] in posted_set or key in posted_set:
            skipped["already posted"] += 1
            continue
        if sent >= MAX_POSTS_PER_RUN:
            skipped["run limit"] += 1
            continue
        # FIX: a card with an income outside the believable range is never posted, it waits for a better read
        if j.get("check") or j.get("doubt") or not income_fits(j.get("income", 0), j.get("km", 0)):
            skipped["held, income not trusted"] += 1
            held.append({"id": j["id"], "driver": j["name"], "km": j.get("km"), "income": j.get("income")})
            continue
        # FIX: a level copied from an older job is a guess, so the card waits until the screenshot is read again
        if j.get("level_est") and j.get("level_tries", 0) < LEVEL_RETRIES and still_waiting_for_level(j):
            skipped["waiting for level"] += 1
            continue
        card = {
            "driver": j["name"],
            "company": "Apex",
            "date": card_date(j.get("ts", "")),
            "distance": j["km"],
            "time": "{}h {}m".format(j["minutes"] // 60, j["minutes"] % 60),
            "income": j["income"],
            "level": "-" if j.get("level_est") else j.get("level_now", "-"),
            "dmg": j.get("damage", 0),
            "tmp": j.get("time_penalty", 0),
            "xp": j.get("xp"),
            "image_url": urls.get(j["id"], ""),
            "nonce": hashlib.md5(msg_key.encode()).hexdigest()[:24],   # FIX: Discord drops a second post with the same nonce
        }
        t0 = time.time()
        try:
            send_joblog(card)
            print("Card posted in", round(time.time() - t0, 1), "seconds:", j["name"])
        except Exception as error:
            failures += 1
            print("Post failed for", j["id"], ":", error)
            if failures >= 3:
                print("Three posts failed, the next run tries again")
                break
            continue
        posted.extend([j["id"], key, msg_key])
        posted_set.update([j["id"], key, msg_key])
        sent += 1
        with open("posted.json", "w", encoding="utf-8") as f:   # FIX: saved after every card, so a stopped run never forgets one
            json.dump(posted, f)
        time.sleep(0.5)
    with open("posted.json", "w", encoding="utf-8") as f:
        json.dump(posted, f)
    with open("held_cards.json", "w", encoding="utf-8") as f:   # FIX: staff see which cards wait for a correction
        json.dump(held, f, ensure_ascii=False, indent=1)
    print("Job cards posted:", sent, "| failed:", failures, "| skipped:", skipped)


def report_failure(msg, att, kind, why, tries):
    """Posts one report in the reports channel when an image fails for the last time.
    Needs DISCORD_REPORT_CHANNEL_ID in the workflow, GUILD_ID adds the link. Without it, nothing is posted."""
    channel = os.environ.get("DISCORD_REPORT_CHANNEL_ID", "")
    token = os.environ.get("DISCORD_BOT_TOKEN", "")
    if not channel or not token:
        print("Failure report skipped, DISCORD_REPORT_CHANNEL_ID is not set")
        return
    author = msg.get("author", {})
    guild = os.environ.get("GUILD_ID", "")
    reasons = "- The reader could not read the job card ({})\n- Kind: {}".format(why[:140], kind)
    try:
        per_pixel = float(att.get("size")) / (float(att.get("width")) * float(att.get("height")))
    except (TypeError, ValueError, ZeroDivisionError):
        per_pixel = None
    if per_pixel is not None and per_pixel < 0.06:   # a clean 1600 x 720 screenshot weighs 300 KB or more
        reasons += "\n- The file is heavily compressed ({} KB). Ask the driver to post the original screenshot from the phone gallery.".format(
            int(att.get("size")) // 1000)
    fields = [
        {"name": "Driver", "value": "<@{}> ({})".format(author.get("id", "?"), author.get("username", "?")), "inline": False},
        {"name": "Reason", "value": reasons[:1000], "inline": False},
        {"name": "Image", "value": "{} x {} px, {} bytes".format(att.get("width"), att.get("height"), att.get("size")), "inline": False},
    ]
    if guild:
        fields.append({"name": "Link", "value": "https://discord.com/channels/{}/{}/{}".format(
            guild, os.environ.get("DISCORD_STATS_CHANNEL_ID", ""), msg["id"]), "inline": False})
    embed = {"title": "Job screenshot not counted: reader failed", "color": 0xC8102E,
             "fields": fields, "image": {"url": att.get("url", "")}}
    try:
        r = requests.post(API + "/channels/" + channel + "/messages",
                          headers={"Authorization": "Bot " + token},
                          json={"embeds": [embed]}, timeout=30)
        if r.status_code not in (200, 201):
            print("Failure report failed", r.status_code, r.text[:200])
    except Exception as e:
        print("Failure report error", repr(e))


def note_failure(failed, job_id, kind, why, att, msg):
    """FIX: remember an image that could not be read, so it stops eating the time budget every run."""
    old = failed.get(job_id, {})
    failed[job_id] = {
        "v": SCHEMA,
        "f": FAIL_VERSION,
        "tries": old.get("tries", 0) + 1 if old.get("f") == FAIL_VERSION else 1,
        "kind": kind,
        "why": why[:140],
        "file": att.get("filename", ""),
        "w": att.get("width"),
        "h": att.get("height"),
        "size": att.get("size"),
        "posted": msg.get("timestamp", ""),
    }
    if failed[job_id]["tries"] == MAX_FAILS:   # the last try, so the report goes out once
        report_failure(msg, att, kind, why, failed[job_id]["tries"])


def skip_failed(failed, job_id):
    entry = failed.get(job_id)
    return bool(entry) and entry.get("v") == SCHEMA and entry.get("f") == FAIL_VERSION and entry.get("tries", 0) >= MAX_FAILS


def finalize_jobs(jobs):
    """Every saved job gets the sanity fixes, including jobs saved by earlier runs."""
    for j in jobs:
        sanitize(j)
    fixes = load_json("job_corrections.json", {})  # figures read from the game screen by a person win over the reader
    for j in jobs:
        for key, val in fixes.get(j.get("id"), {}).items():
            j[key] = val
    fill_fuel(jobs)
    jobs.sort(key=lambda j: j.get("ts", ""))
    use_left_level(jobs)
    fix_levels(jobs)
    fill_levels(jobs)
    mark_duplicates(jobs)


def fix_posted_levels(jobs):
    """FIX: a card posted with a wrong level is edited in place once the screenshot gives the real level."""
    if not os.environ.get("DISCORD_OUTPUT_CHANNEL_ID"):
        return
    try:
        cards = fetch_recent_cards()
    except Exception as error:
        print("Could not check posted cards:", error)
        return
    real = {}
    for j in jobs:
        if j.get("dup") or not has_real_level(j):
            continue
        key = (j["name"], "{:,} km".format(j["km"]), "\u20ac{:,}".format(j["income"]),
               "{}h {}m".format(j["minutes"] // 60, j["minutes"] % 60))
        real[key] = j["level_now"]
    fixed = 0
    for m in cards:
        key = ((m["embeds"][0].get("title") or "")[2:].strip(), card_value(m, "\U0001F6E3\uFE0F Distance"),
               card_value(m, "\U0001F4B6 Income"), card_value(m, "\u23F1\uFE0F Time"))
        level = real.get(key)
        shown = card_value(m, "\U0001F3C6 Level")
        if level and shown is not None and str(level) != str(shown).strip():
            if edit_card_level(m, level):
                fixed += 1
                print("Card level corrected:", key[0], shown, "->", level)
                time.sleep(0.5)
    print("Card levels corrected:", fixed)


def publish_cards(jobs, messages, nojob_ids):
    """FAST: cleans the jobs and posts the new job cards. Safe to call twice, a card is posted once."""
    finalize_jobs(jobs)
    plan = build_reaction_plan(messages, jobs, nojob_ids)
    post_new_jobs(jobs, plan, messages)
    economy.pay_new_jobs(jobs, plan)
    fix_posted_levels(jobs)
    return plan


def main():
    started = time.time()
    token = os.environ["DISCORD_BOT_TOKEN"]
    channel = os.environ["DISCORD_STATS_CHANNEL_ID"]

    # Jobs from an older version stay in the file until they are read again with the new fields
    jobs = load_json("jobs.json", [])
    failed = load_json("failed_images.json", {})
    for j in jobs:  # estimates are made again on every run
        if j.get("fuel_est"):
            j.pop("fuel", None)
            j.pop("fuel_est", None)
    index = {j["id"]: i for i, j in enumerate(jobs)}
    # A job with no fuel value is read again on the next runs, up to 3 tries in total
    # FIX: MAX_READS caps every job, so a job whose level is dropped again and again no longer loops forever
    current = {j["id"] for j in jobs if j.get("v") == SCHEMA and not (j.get("check") and j.get("rv") != READER) and (
        j.get("reads", 0) >= MAX_READS or (
            ("fuel" in j or j.get("fuel_tries", 0) >= 3)
            and (has_real_level(j) or j.get("level_tries", 0) >= LEVEL_RETRIES)
            and (j.get("income", 0) > 0 or j.get("income_tries", 0) >= 3)
            and not j.get("check")))}   # FIX: a job with a bad income or speed is read again, up to MAX_READS

    def msg_done(msg):
        """FAST: true when every image of a message is already saved or given up on."""
        for att in msg.get("attachments", []):
            if not is_image(att):
                continue
            jid = msg["id"] + "-" + str(att.get("id"))
            if jid not in current and not skip_failed(failed, jid):
                return False
        return True

    # FAST: loading stops at the first page with nothing new, so a normal run loads one page
    messages = fetch_messages(token, channel, msg_done)
    print("Messages found:", len(messages))

    nojob_ids = set()
    out_of_time = False
    posted_early = False
    # Newest first so new screenshots get read before the time limit
    for msg in messages:
        if out_of_time:
            break
        if not posted_early and int(msg["id"]) <= MIN_POST_ID:
            # FAST: every new screenshot is read, so the cards go out before the old backlog is read
            posted_early = True
            publish_cards(jobs, messages, nojob_ids)
            index.clear()
            index.update({j["id"]: i for i, j in enumerate(jobs)})   # the jobs were sorted, so the positions changed
        for att in msg.get("attachments", []):
            job_id = msg["id"] + "-" + str(att.get("id"))
            if job_id in current or not is_image(att):
                continue
            if skip_failed(failed, job_id):
                if failed[job_id].get("kind") == "nojob":
                    nojob_ids.add(msg["id"])
                continue
            if time.time() - started > MAX_SECONDS:
                print("Time limit reached, the next run continues from here")
                out_of_time = True
                break
            try:
                img_bytes = requests.get(att["url"], timeout=25).content
                job = parse_job(img_bytes)
            except Exception as e:
                print("Could not read", job_id, repr(e))
                slow = isinstance(e, TimeoutError)   # FIX: a slow image gets a red X and the run goes on
                note_failure(failed, job_id, "nojob" if slow else "error", repr(e), att, msg)
                if slow:
                    nojob_ids.add(msg["id"])
                continue
            if job is None:
                print("No numbers found in", job_id)
                note_failure(failed, job_id, "nojob", "no job numbers found by the reader", att, msg)
                nojob_ids.add(msg["id"])
                continue
            failed.pop(job_id, None)
            before = jobs[index[job_id]] if job_id in index else {}
            job["id"] = job_id
            job["v"] = SCHEMA
            job["rv"] = READER
            job["reads"] = before.get("reads", 0) + 1
            if "fuel" not in job:
                job["fuel_tries"] = before.get("fuel_tries", 0) + 1
            if "level_now" not in job:
                job["level_tries"] = before.get("level_tries", 0) + 1
            if job.get("income", 0) <= 0:
                job["income_tries"] = before.get("income_tries", 0) + 1
            job["author"] = msg["author"]["id"]
            job["name"] = msg["author"].get("global_name") or msg["author"].get("username") or msg["author"]["id"]
            job["ts"] = msg.get("timestamp", "")
            if job_id in index:
                jobs[index[job_id]] = job
            else:
                index[job_id] = len(jobs)
                jobs.append(job)
            current.add(job_id)
            print("Saved job:", job)

    # Cards first, then reactions, so a reaction never delays a card
    plan = publish_cards(jobs, messages, nojob_ids)

    # Reactions: check mark for new job logs, X for repeats and for images with no job log
    reaction_start = time.time()
    done = 0
    dup_job_ids = {j["id"] for j in jobs if j.get("dup")}
    deleted = 0
    deleting = DELETE_REPEATS
    for msg, emoji in plan:
        if time.time() - reaction_start > REACTION_SECONDS:
            print("Reaction time limit reached, the next run continues from here")
            break
        # A repeated screenshot is removed. If Discord refuses, it keeps the red X instead.
        if (emoji == REACTION_NO and deleting and deleted < MAX_DELETES_PER_RUN
                and is_repeat_message(msg, dup_job_ids)):
            if delete_message(msg, token, channel):
                deleted += 1
                continue
            deleting = False
        if emoji == REACTION_OK:
            unreact(msg, REACTION_NO, token, channel)   # FIX: an accepted job loses an old red cross
        if not react(msg, emoji, token, channel):
            break
        done += 1
    print("Reactions handled:", done, "of", len(plan))

    # Repeated screenshots stay in jobs.json but never count in any total
    saved_jobs = jobs
    jobs = merge_accounts([j for j in saved_jobs if not j.get("dup")])

    data = load_json("data.json", {})
    for key in ["networth", "drivers", "hours", "distance", "runs", "income", "latest_job"]:
        data.setdefault(key, "")
    previous_networth = data.get("networth", "")   # kept for the safety check on the new total
    net_worth_aliases = load_json("net_worth_aliases.json", {})
    if not isinstance(net_worth_aliases, dict):
        net_worth_aliases = {}

    total_km = sum(j["km"] for j in jobs)
    total_km += sum(distance_extra(n) for n in {j["author"]: j["name"] for j in jobs}.values())
    total_min = sum(j["minutes"] for j in jobs)
    total_income = sum(j["income"] for j in jobs)
    total_fuel = sum(j.get("fuel", 0) for j in jobs)
    total_damage = sum(j.get("damage", 0) for j in jobs)
    total_time_penalty = sum(j.get("time_penalty", 0) for j in jobs)
    for key in ("income_total", "skipped"):
        data.pop(key, None)

    data["runs"] = str(len(jobs))
    data["drivers"] = str(len({j["author"] for j in jobs}))
    data["distance"] = "{:,} km".format(total_km)
    data["hours"] = "{}h {}m".format(total_min // 60, total_min % 60)
    data["income"] = "\u20ac{:,}".format(total_income)
    data["fuel"] = "{:,} l".format(total_fuel)
    data["damage"] = "\u20ac{:,}".format(total_damage)
    data["time_penalty"] = "\u20ac{:,}".format(total_time_penalty)
    if jobs:
        last = jobs[-1]
        data["latest_job"] = "{} km, {}, \u20ac{:,}".format(last["km"], fmt_time(last["minutes"]), last["income"])
        data["latest_date"] = last.get("ts", "")

    # Net worth starts from the saved base values and grows with every new job income
    job_rows = [{"driver": j["name"], "date": j.get("ts", ""), "income": j["income"]} for j in jobs]
    sync_base_with_rules(jobs)
    net_worth = estimate_net_worth(job_rows)
    manual_net_worth = load_json("net_worth_manual.json", {})
    manual_levels = load_json("levels_manual.json", {})
    data["networth"] = full_money(sum(net_worth.values()))
    atomic_dump("net_worth.json", {k: round(v) for k, v in net_worth.items()})
    # Start values (for example Yusuf) and fixed additions (Ana, Norman) are applied after the save above,
    # so net_worth.json stays clean and an addition never counts twice
    apply_start_net_worth(net_worth, jobs)
    extra_counted = apply_net_worth_additions(net_worth, jobs)
    data["networth"] = full_money(sum(net_worth.values()) - extra_counted)

    members = {}
    for j in jobs:
        m = members.setdefault(
            j["author"],
            {"name": j["name"], "runs": 0, "km": 0, "minutes": 0, "income": 0,
             "fuel": 0, "damage": 0, "time_penalty": 0, "read": 0, "pen_read": 0, "fuel_est": False, "last": None,
             "author": j["author"]},
        )
        m["name"] = j["name"]
        m["runs"] += 1
        m["km"] += j["km"]
        m["minutes"] += j["minutes"]
        m["income"] += j["income"]
        m["fuel"] += j.get("fuel", 0)
        m["damage"] += j.get("damage", 0)
        m["time_penalty"] += j.get("time_penalty", 0)
        m["read"] += 1 if "fuel" in j else 0
        m["pen_read"] += 1 if "damage" in j else 0
        m["fuel_est"] = m["fuel_est"] or bool(j.get("fuel_est"))
        m["last"] = j
        if j["income"] > 0:
            m["last_paid"] = j
    for m in members.values():
        m["km"] += distance_extra(m["name"])
    table = []
    for m in sorted(members.values(), key=lambda x: x["km"], reverse=True):
        last = m.get("last_paid") or m["last"]   # a read of 0 income never replaces the last good job
        table.append(
            {
                "name": m["name"],
                "id": str(m["author"]),   # stable Discord ID, never changes when the name changes
                "runs": str(m["runs"]),
                "distance": "{:,} km".format(m["km"]),
                "hours": fmt_time(m["minutes"]),
                "income": "\u20ac{:,}".format(m["income"]),
                "fuel": ("~" if m["fuel_est"] else "") + "{:,} l".format(m["fuel"]) if m["read"] else "",
                "damage": "\u20ac{:,}".format(m["damage"]) if m["pen_read"] else "",
                "time_penalty": "\u20ac{:,}".format(m["time_penalty"]) if m["pen_read"] else "",
                "networth": full_money(lookup_net_worth(net_worth, m["name"], m["author"], manual_net_worth, net_worth_aliases)),
                "last_km": "{} km".format(last["km"]),
                "last_time": fmt_time(last["minutes"]),
                "last_income": "\u20ac{:,}".format(last["income"]),
                "last_fuel": ("~" if last.get("fuel_est") else "") + "{} l".format(last["fuel"]) if "fuel" in last else "",
                "last_damage": "\u20ac{:,}".format(last["damage"]) if "damage" in last else "",
                "last_time_penalty": "\u20ac{:,}".format(last["time_penalty"]) if "time_penalty" in last else "",
                "level": lookup_level(manual_levels, m["name"], m["author"]) or last.get("level_now", ""),
                "level_estimated": bool(last.get("level_est")) and not lookup_level(manual_levels, m["name"], m["author"]),
                "last_level": last.get("level", ""),
                "last_date": last.get("ts", ""),
            }
        )
    data["members"] = table
    # Total net worth is the sum of the listed members, so it matches the bot /stats card
    total_value = sum(int(re.sub(r"\D", "", t["networth"]) or 0) for t in table)
    # SAFETY: a sudden drop of more than half means rows lost their value, not that the company lost money.
    # The last good total stays on the site and the warning shows in the Actions log and in data.json.
    old_value = int(re.sub(r"\D", "", str(previous_networth)) or 0)
    data.pop("networth_warning", None)
    if old_value > 0 and total_value < old_value * 0.5:
        print("WARNING: net worth fell from", old_value, "to", total_value, "- keeping the old total")
        data["networth"] = previous_networth
        data["networth_value"] = old_value
        data["networth_warning"] = "total fell from {:,} to {:,}, old total kept".format(old_value, total_value)
        blank = [t["name"] for t in table if not re.sub(r"\D", "", t["networth"])]
        atomic_dump("net_worth_diag.json", {
            "old_total": old_value, "new_total": total_value,
            "rows": len(table), "rows_without_value": len(blank), "names_without_value": blank,
            "net_worth_keys": len(net_worth), "base_file_keys": len(load_base()[1]),
        }, indent=1)
        print("Details saved in net_worth_diag.json")
    else:
        data["networth"] = full_money(total_value)
        data["networth_value"] = total_value   # clean number for the website, no text to parse
    # Learn which key belongs to each Discord ID, so a renamed driver never loses the value
    alias_changed = False
    for m in members.values():
        if learn_alias(net_worth, m["name"], m["author"], net_worth_aliases):
            alias_changed = True
    if alias_changed:
        atomic_dump("net_worth_aliases.json", net_worth_aliases, indent=1)
        print("net_worth_aliases.json updated")
    data["rankings"] = build_rankings(jobs, table)
    data["daily"] = build_daily(jobs)
    # Stable Discord IDs. The bot and the website match drivers by ID, so a new name or emoji never loses the data.
    ids = {j["name"]: str(j["author"]) for j in jobs}
    for section in ("level", "clean", "worst"):
        for row in data["rankings"].get(section, []):
            row["id"] = ids.get(row["name"], "")
    for day_rows in data["daily"].values():
        for row in day_rows:
            row["id"] = ids.get(row["name"], "")
    for m in members.values():
        if not lookup_net_worth(net_worth, m["name"], m["author"], manual_net_worth, net_worth_aliases):
            print("No net worth for:", m["name"], "Discord ID:", m["author"],
                  "-> add it to net_worth_manual.json")

    # FIX: a small report so a silent stop can be found without reading the Actions log
    saved_ids = {j["id"] for j in saved_jobs}
    newest = []
    for msg in messages[:40]:
        for att in msg.get("attachments", []):
            if not is_image(att):
                continue
            jid = msg["id"] + "-" + str(att.get("id"))
            if jid in saved_ids:
                status = "saved"
            elif jid in failed:
                status = "failed " + failed[jid].get("kind", "") + " x" + str(failed[jid].get("tries", 0))
            else:
                status = "waiting"
            newest.append({"posted": msg.get("timestamp", ""), "status": status,
                           "file": att.get("filename", ""), "w": att.get("width"), "h": att.get("height")})
    waiting = sum(1 for msg in messages for att in msg.get("attachments", [])
                  if is_image(att) and msg["id"] + "-" + str(att.get("id")) not in current
                  and not skip_failed(failed, msg["id"] + "-" + str(att.get("id"))))
    diag = {
        "messages_loaded": len(messages),
        "newest_message": messages[0].get("timestamp", "") if messages else "",
        "newest_saved_job": max((j.get("ts", "") for j in saved_jobs), default=""),
        "time_limit_hit": out_of_time,
        "images_waiting": waiting,
        "images_failed": len(failed),
        "newest_images": newest[:8],
    }
    with open("diag.json", "w", encoding="utf-8") as f:
        json.dump(diag, f, ensure_ascii=False, indent=1)
    with open("failed_images.json", "w", encoding="utf-8") as f:
        json.dump(failed, f, ensure_ascii=False)

    with open("jobs.json", "w", encoding="utf-8") as f:
        json.dump(saved_jobs, f, ensure_ascii=False)
    atomic_dump("data.json", data)

    print("Saved:", data)


if __name__ == "__main__":
    main()
