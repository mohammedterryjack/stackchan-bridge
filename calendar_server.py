"""Islamic (Hijri) calendar for Stack-chan: today's date, conversions, and the special days al-Ghunya names.

Method: the Umm al-Qura calendar, calculated offline with hijridate (pinned in the Dockerfile; same package the zakat and
Habib Omar tools use). It is a calculation, so local moon sighting can put a month start a day later. The Islamic day begins at
Maghrib: islamic_date() takes today's Maghrib for London from Aladhan (the same call and method as prayer_times) and says
whether the Islamic day has already turned. Aladhan also returns its own Hijri date for the day; if it ever differs from this
tool's, the output says so out loud rather than hiding it. No fallbacks: if Aladhan or the table fails, the call fails with
the reason.

Special days: mohammedtj/islamic-calendar-ghunya (special_days.json, pinned revision), a small table of the dates and periods
named in al-Ghunya of Abd al-Qadir al-Jilani, each with a citation read by the existing jilani_read tool. Read once at start-up
and kept in memory (38 short entries); nothing is written to disk.
"""
from __future__ import annotations

import calendar as _cal
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from hijridate import Gregorian, Hijri

import prayer_times_server as pt
from app import mcp
from mcp_tool_log import get_logger, logged

log = get_logger("ISLAMIC_CALENDAR")
REPO = "mohammedtj/islamic-calendar-ghunya"
REV = "0eb6b9446961422253ab751ea5620e8cf54df309"
URL = f"https://huggingface.co/datasets/{REPO}/resolve/{REV}/special_days.json"
LONDON = ZoneInfo("Europe/London")
MONTHS_EN = ["Muharram", "Safar", "Rabi' al-Awwal", "Rabi' al-Thani", "Jumada al-Ula", "Jumada al-Akhira", "Rajab", "Sha'ban",
             "Ramadan", "Shawwal", "Dhul Qa'da", "Dhul Hijja"]
MONTHS_AR = ["محرم", "صفر", "ربيع الأول", "ربيع الآخر", "جمادى الأولى", "جمادى الآخرة", "رجب", "شعبان", "رمضان", "شوال", "ذو القعدة", "ذو الحجة"]
WEEKDAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
METHOD = ("Method: Umm al-Qura calendar, calculated offline (hijridate). It is a calculation, so local moon sighting may differ by a day. "
          "The Islamic day starts at Maghrib.")
NOTE = "Special days are the ones al-Ghunya (Abd al-Qadir al-Jilani) names; open the passage with jilani_read(chapter, part) and explain it in the user's language."
HIJRI_RANGE = (1343, 1500)


# ---------- the special-days table (read once, kept in memory) ----------

_lock = threading.Lock()
_table: list[dict] | None = None


def _load() -> list[dict]:
    global _table
    with _lock:
        if _table is None:
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(URL, timeout=6) as r:
                    data = json.load(r)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                raise RuntimeError(f"I couldn't read the Islamic special-days table from Hugging Face ({REPO}@{REV[:7]}): {e}") from None
            need = {"id", "month", "kind", "parts", "name_en", "name_ar", "summary", "cites"}
            if not isinstance(data, list) or len(data) < 30 or any(not need <= set(e) for e in data):
                raise RuntimeError(f"The special-days table in {REPO}@{REV[:7]} is not the expected shape ({len(data) if isinstance(data, list) else '?'} entries).")
            _table = data
            log.info(f"{REPO}@{REV[:12]} entries={len(data)} ms={int((time.monotonic() - t0) * 1000)}")
        return _table


if os.environ.get("STACKCHAN_WARM", "all") == "all":
    def _warm() -> None:
        try:
            _load()
        except Exception as e:  # logged; the next tool call retries and fails loudly if it is still down
            log.error(f"special-days table not loaded at start-up: {e}")
    threading.Thread(target=_warm, name="islamic-calendar-warm", daemon=True).start()


# ---------- dates ----------

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    s = re.sub(r"[\u064B-\u0652\u0670\u0640]", "", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه").replace("ى", "ي")
    return re.sub(r"[^a-z0-9\u0621-\u064A]", "", s)


_ALIASES = {
    1: ["muharram", "محرم"], 2: ["safar", "صفر"],
    3: ["rabialawwal", "rabiawwal", "rabii", "rabi1", "ربيعالاول", "ربيعالأول"],
    4: ["rabialthani", "rabiathani", "rabialakhir", "rabiakhir", "rabialakhirah", "rabiii", "rabi2", "ربيعالاخر", "ربيعالثاني"],
    5: ["jumadaalula", "jumadaula", "jumadaalawwal", "jumadaawwal", "jumadai", "jumada1", "جماديالاولي", "جماديالاولى"],
    6: ["jumadaalakhira", "jumadaalakhirah", "jumadaakhira", "jumadaathani", "jumadaalthani", "jumadaii", "jumada2", "جماديالاخره", "جماديالثانيه"],
    7: ["rajab", "رجب"], 8: ["shaban", "شعبان"], 9: ["ramadan", "ramadhan", "ramazan", "رمضان"], 10: ["shawwal", "شوال"],
    11: ["dhulqada", "dhulqadah", "dhulqida", "dhulqidah", "dhualqada", "dhualqadah", "dhualqidah", "zulqada", "zulqadah", "ذوالقعده", "ذيالقعده"],
    12: ["dhulhijja", "dhulhijjah", "dhulhijah", "dhualhijjah", "dhualhijja", "zulhijja", "zulhijjah", "ذوالحجه", "ذيالحجه"],
}
MONTH_BY_NAME = {_norm(a): m for m, names in _ALIASES.items() for a in names}
GREG_BY_NAME = {n.lower(): i for i, n in enumerate(_cal.month_name) if n} | {n.lower(): i for i, n in enumerate(_cal.month_abbr) if n}


def _month_num(s: str) -> int:
    t = (s or "").strip()
    if re.fullmatch(r"\d{1,2}", t) and 1 <= int(t) <= 12:
        return int(t)
    m = MONTH_BY_NAME.get(_norm(t))
    if m is None:
        raise ValueError(f"I don't know the Islamic month {s!r}. Use a name (Muharram, Safar, Rabi' al-Awwal, Rabi' al-Thani, Jumada al-Ula, "
                         "Jumada al-Akhira, Rajab, Sha'ban, Ramadan, Shawwal, Dhul Qa'da, Dhul Hijja) or a number 1 to 12.")
    return m


def _today() -> date:
    return datetime.now(LONDON).date()


def g2h(d: date) -> Hijri:
    try:
        return Gregorian(d.year, d.month, d.day).to_hijri()
    except OverflowError as e:
        raise ValueError(f"The Umm al-Qura tables only cover 1343-1500 AH (1924-2077 AD): {e}") from None


def h2g(y: int, m: int, d: int) -> date:
    try:
        return Hijri(y, m, d).to_gregorian().isoformat() and date.fromisoformat(Hijri(y, m, d).to_gregorian().isoformat())
    except OverflowError as e:
        raise ValueError(f"The Umm al-Qura tables only cover 1343-1500 AH (1924-2077 AD): {e}") from None
    except ValueError as e:
        raise ValueError(f"{d} {MONTHS_EN[m - 1] if 1 <= m <= 12 else m} {y} AH is not a valid date: {e}") from None


def mlen(y: int, m: int) -> int:
    return Hijri(y, m, 1).month_length()


def hs(h: Hijri) -> str:
    return f"{h.day} {MONTHS_EN[h.month - 1]} {h.year} AH ({h.day} {MONTHS_AR[h.month - 1]} {h.year})"


def gs(d: date) -> str:
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B %Y')}"


def _parse(s: str, calendar: str) -> tuple[str, object]:
    raw = (s or "").strip()
    t = raw.lower()
    cal = (calendar or "auto").strip().lower()
    if cal not in ("auto", "gregorian", "hijri"):
        raise ValueError("calendar must be auto, gregorian or hijri.")
    if t in ("today", "now", ""):
        return "g", _today()
    if t == "tomorrow":
        return "g", _today() + timedelta(days=1)
    if t == "yesterday":
        return "g", _today() - timedelta(days=1)
    explicit = cal
    if re.search(r"\b(ah|hijri|hijra|h)\b", t) or re.search(r"هـ|هجري", raw):
        explicit = "hijri"
    elif re.search(r"\b(ad|ce|gregorian)\b", t):
        explicit = "gregorian"
    t = re.sub(r"\b(ah|hijri|hijra|ad|ce|gregorian|h)\b|هـ|هجري", " ", t).replace(",", " ")
    nums: list[int] = []
    month: int | None = None
    kind_month = None
    m = re.fullmatch(r"\s*(\d{1,4})[-/.](\d{1,2})[-/.](\d{1,4})\s*", t)
    if m:
        a, b, c = (int(x) for x in m.groups())
        if len(m.group(1)) == 4 or a > 31:
            y, mo, d = a, b, c
        else:
            d, mo, y = a, b, c
        nums, month = [d, y], mo
    else:
        words = re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)?|\d+", t, flags=re.UNICODE)
        # month name: try Gregorian names first, then Islamic names (joining adjacent words, e.g. "rabi al awwal")
        text_words = [w for w in words if not w.isdigit()]
        nums = [int(w) for w in words if w.isdigit()]
        joined = _norm("".join(text_words))
        if text_words and len(text_words) == 1 and text_words[0] in GREG_BY_NAME:
            month, kind_month = GREG_BY_NAME[text_words[0]], "g"
        elif joined in MONTH_BY_NAME:
            month, kind_month = MONTH_BY_NAME[joined], "h"
        elif text_words:
            raise ValueError(f"I couldn't read {raw!r} as a date. Use for example 2026-12-09, 9 December 2026, 1448-06-29 or 1 Ramadan 1447.")
        if month is None or len(nums) != 2:
            raise ValueError(f"I couldn't read {raw!r} as a date. Use for example 2026-12-09, 9 December 2026, 1448-06-29 or 1 Ramadan 1447.")
        nums.sort(key=lambda n: n > 31)  # day first, year second
        if nums[0] > 31 and nums[1] > 31:
            raise ValueError(f"I couldn't read {raw!r}: I need a day (1-31) and a year.")
        if kind_month == "g" and explicit == "hijri":
            raise ValueError(f"{raw!r} names a Gregorian month but says Hijri.")
        if kind_month == "h" and explicit == "gregorian":
            raise ValueError(f"{raw!r} names an Islamic month but says Gregorian.")
        explicit = {"g": "gregorian", "h": "hijri"}[kind_month]
    d, y = nums
    if explicit == "auto":
        explicit = "hijri" if HIJRI_RANGE[0] <= y <= HIJRI_RANGE[1] else "gregorian" if 1900 <= y <= 2100 else "auto"
        if explicit == "auto":
            raise ValueError(f"I can't tell if year {y} is Hijri or Gregorian: add 'AH' or 'AD', or set calendar.")
    try:
        if explicit == "hijri":
            return "h", (y, month, d)
        return "g", date(y, month, d)
    except ValueError as e:
        raise ValueError(f"{raw!r} is not a valid date: {e}") from None


# ---------- special days ----------

def _first_weekday(y: int, m: int, wd: int, last: bool) -> date:
    n = mlen(y, m)
    days = [h2g(y, m, d) for d in range(1, n + 1)]
    cands = [d for d in days if d.weekday() == wd]
    return cands[-1] if last else cands[0]


def _entry_days(e: dict, y: int, m: int) -> list[int]:
    """Hijri days of month m (in year y) on which this entry's day or night falls; [] if the entry is not in this month."""
    k = e["kind"]
    if k == "monthly":
        return list(range(e["d1"], e["d2"] + 1))
    if k == "weekly":
        return []
    if e["month"] != m:
        return []
    if k == "day":
        return [e["d1"]]
    if k == "days":
        return list(e["days"])
    if k == "period":
        return list(range(e["d1"] or 1, (e["d2"] or mlen(y, m)) + 1))
    if k in ("first_weekday", "last_weekday"):
        return [g2h(_first_weekday(y, m, e["weekday"], k == "last_weekday")).day]
    raise RuntimeError(f"unknown entry kind {k!r} in {e['id']}")


def _on(c: date) -> dict:
    """What al-Ghunya names for the Islamic day labelled by civil date c (daytime of c; its night is the evening before):
    {'day': [...], 'night': [...], 'start': [periods beginning with the night of this day], 'inside': [periods running through it]}."""
    h = g2h(c)
    out = {"day": [], "night": [], "start": [], "inside": []}
    for e in _load():
        if e["kind"] == "weekly":
            wds = e["weekday"] if isinstance(e["weekday"], list) else [e["weekday"]]
            if c.weekday() in wds:
                for p in e["parts"]:
                    out[p].append(e)
            continue
        days = _entry_days(e, h.year, h.month)
        if h.day not in days:
            continue
        if e["kind"] == "period":
            first = days[0]
            (out["start"] if h.day == first else out["inside"]).append(e)
        else:
            for p in e["parts"]:
                out[p].append(e)
    return out


def _cite(e: dict) -> str:
    c = e["cites"][0]
    others = sorted({x['chapter'] for x in e['cites'] if x['chapter'] != c['chapter']})
    more = f" (also chapter{'s' if len(others) > 1 else ''} {', '.join(map(str, others))})" if others else ""
    return f"jilani_read(chapter={c['chapter']}, part={c['part']}){more}"


def _line(e: dict, lead: str = "") -> str:
    note = f" [{e['note']}]" if e.get("note") else ""
    return f"- {lead}{e['name_en']} ({e['name_ar']}): {e['summary']}{note} Read: {_cite(e)}"


def _short(e: dict, tag: str = "") -> str:
    return f"- {e['name_en']} ({e['name_ar']}){tag}. Read: {_cite(e)}"


def _occurrences(y_from: int, y_to: int) -> list[dict]:
    """Every one-off entry occurrence (not weekly/monthly) in Hijri years y_from..y_to, with civil start dates."""
    occ = []
    for y in range(y_from, y_to + 1):
        for e in _load():
            if e["kind"] in ("weekly", "monthly"):
                continue
            days = _entry_days(e, y, e["month"])
            if not days:
                continue
            for p in e["parts"]:
                if e["kind"] == "period":
                    first, last = days[0], days[-1]
                    c1, c2 = h2g(y, e["month"], first), h2g(y, e["month"], last)
                    occ.append(dict(e=e, y=y, part="period", c1=c1, c2=c2, key=(c1 - timedelta(days=1), 1), d1=first, d2=last))
                    break
                for d in days:
                    c = h2g(y, e["month"], d)
                    key = (c - timedelta(days=1), 1) if p == "night" else (c, 0)
                    occ.append(dict(e=e, y=y, part=p, c1=c, c2=c, key=key, d1=d, d2=d))
    occ.sort(key=lambda o: (o["key"], o["e"]["id"]))
    return occ


def _when(o: dict) -> str:
    e, c = o["e"], o["c1"]
    hd = f"{o['d1']} {MONTHS_EN[e['month'] - 1]} {o['y']}" if o["d1"] == o["d2"] else f"{o['d1']}-{o['d2']} {MONTHS_EN[e['month'] - 1]} {o['y']}"
    if o["part"] == "night":
        return f"night of {hd} AH, begins after Maghrib on {gs(c - timedelta(days=1))}"
    if o["part"] == "period":
        return f"{hd} AH, begins after Maghrib on {gs(c - timedelta(days=1))} and runs to {gs(o['c2'])}"
    return f"{hd} AH, {gs(c)}"


def _fmt_occ(o: dict, today: date) -> str:
    e = o["e"]
    start = o["key"][0] if o["key"][1] == 1 else o["key"][0]
    days = (start - today).days
    away = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days" if days > 0 else "now"
    return f"- {e['name_en']} ({e['name_ar']}), {_when(o)} ({away}): {e['summary']} Read: {_cite(e)}"


# ---------- tools ----------

def _maghrib(now: datetime) -> tuple[datetime, str]:
    """Today's Maghrib in London from Aladhan (same call and method as prayer_times), plus Aladhan's Hijri date string for today."""
    info = pt._fetch_timings(now.strftime("%d-%m-%Y"), "London", "United Kingdom", pt.DEFAULT_METHOD)
    hh, mm = pt._parse_hhmm(info["timings"]["Maghrib"])
    return datetime(now.year, now.month, now.day, hh, mm, tzinfo=LONDON), info["hijri"]


def _status(now: datetime, maghrib: datetime, aladhan_hijri: str) -> str:
    today = now.date()
    after = now >= maghrib
    civil = g2h(today)
    eff_day = today + timedelta(days=1) if after else today
    eff = g2h(eff_day)
    head = f"It is {now.strftime('%A')} {now.day} {now.strftime('%B %Y, %H:%M')} in London (Europe/London). "
    if after:
        head += (f"Maghrib was at {maghrib.strftime('%H:%M')}, so the Islamic day has already turned: it is now the night of {hs(eff)} "
                 f"({WEEKDAYS_AR[eff_day.weekday()]}); the calendar date still says {today.day} {today.strftime('%B')} until midnight. "
                 f"By the civil date today ({gs(today)}) was {hs(civil)}.")
    else:
        nxt = g2h(today + timedelta(days=1))
        head += (f"Islamic date today: {hs(eff)}, {WEEKDAYS_AR[today.weekday()]}. This Islamic day ends at Maghrib today ({maghrib.strftime('%H:%M')}); "
                 f"after that it is the night of {hs(nxt)}.")
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", aladhan_hijri or "")
    if not m:
        raise RuntimeError(f"Aladhan returned an unreadable Hijri date {aladhan_hijri!r} for today.")
    ad = (int(m.group(3)), int(m.group(2)), int(m.group(1)))
    if ad == (civil.year, civil.month, civil.day):
        head += f" Aladhan (the source prayer_times uses) gives the same date for today ({aladhan_hijri})."
    else:
        head += (f" NOTE: Aladhan gives {aladhan_hijri} for today but the Umm al-Qura calculation here gives {civil.day:02d}-{civil.month:02d}-{civil.year}; "
                 "the two sources differ, so mention both.")
    # what is special
    lines: list[str] = []
    if after:
        on = _on(eff_day)
        tonight, tomorrow = on, on
        lines.append(f"Tonight (the night of {eff.day} {MONTHS_EN[eff.month - 1]}):")
        lines += [_line(e) for e in on["night"]] + [_short(e, " begins tonight") for e in on["start"]] or ["- nothing named by al-Ghunya."]
        lines.append(f"Tomorrow (the day of {eff.day} {MONTHS_EN[eff.month - 1]}):")
        lines += [_line(e) for e in on["day"]] or ["- nothing named by al-Ghunya."]
        inside = on["inside"]
        shown = {("night", e["id"]) for e in on["night"]} | {("day", e["id"]) for e in on["day"]}
        horizon = (eff_day, 0)
    else:
        on_today, on_tom = _on(today), _on(today + timedelta(days=1))
        lines.append(f"Today (the day of {eff.day} {MONTHS_EN[eff.month - 1]}):")
        lines += [_line(e) for e in on_today["day"]] or ["- nothing named by al-Ghunya."]
        nxt = g2h(today + timedelta(days=1))
        lines.append(f"Tonight after Maghrib (the night of {nxt.day} {MONTHS_EN[nxt.month - 1]}):")
        lines += [_line(e) for e in on_tom["night"]] + [_short(e, " begins tonight") for e in on_tom["start"]] or ["- nothing named by al-Ghunya."]
        inside = on_today["inside"] + on_today["start"]
        shown = {("day", e["id"]) for e in on_today["day"]} | {("night", e["id"]) for e in on_tom["night"]}
        horizon = (today + timedelta(days=1), 1)
    if inside:
        lines.append("Running now: " + "; ".join(f"{e['name_en']} (Read: {_cite(e)})" for e in inside))
    occ = [o for o in _occurrences(eff.year, eff.year + 1) if o["key"] > horizon and not (o["part"] in ("day", "night") and (o["part"], o["e"]["id"]) in shown and o["key"] <= (horizon[0] + timedelta(days=1), 1))]
    nxt2, seen, keys = [], set(), set()
    for o in occ:
        if o["e"]["id"] in seen or (o["part"] == "period" and (o["c1"] <= today or o["key"] in keys)):
            continue
        seen.add(o["e"]["id"])
        keys.add(o["key"])
        nxt2.append(o)
        if len(nxt2) == 2:
            break
    if not nxt2:
        raise RuntimeError("No upcoming special day found in the table (this should not happen).")
    lines.append("Coming up:")
    lines += [_fmt_occ(o, today) for o in nxt2]
    return f"{head}\n{METHOD}\n{NOTE}\n" + "\n".join(lines)


@mcp.tool(name="islamic_date", description=(
    "Today's Islamic (Hijri) date: day, month name in Arabic and English and year, in London time, with whether the Islamic day has already turned at Maghrib. "
    "Also says whether today or tonight is a special day named in al-Ghunya (Abd al-Qadir al-Jilani) and the next two coming up. "
    "Use for 'what is the Islamic date', 'what Islamic month is it', 'is today a special day' or 'what's coming up'. Umm al-Qura calculation: local moon sighting may differ by a day."))
@logged(log)
def islamic_date() -> str:
    now = datetime.now(LONDON)
    maghrib, ah = _maghrib(now)
    return _status(now, maghrib, ah)


def _both(c: date) -> str:
    on = _on(c)
    bits = []
    for lab, items in (("day", on["day"]), ("night before", on["night"]), ("period begins", on["start"]), ("within", on["inside"])):
        if items:
            bits.append(f"{lab}: " + "; ".join(f"{e['name_en']} ({_cite(e)})" for e in items))
    return "Special per al-Ghunya: " + (" | ".join(bits) if bits else "nothing named for this date.")


@mcp.tool(name="islamic_convert", description=(
    "Convert a date between the Gregorian and Islamic (Hijri) calendars, either way: '2026-12-09', '9 December 2026', '1448-06-29', '1 Ramadan 1447', "
    "'10 Muharram 1448', 'today' or 'tomorrow'. calendar can be auto, gregorian or hijri (auto reads years 1343-1500 as Hijri and 1900-2100 as Gregorian). "
    "Also says if al-Ghunya names that date. Umm al-Qura calculation: local moon sighting may differ by a day; the Islamic day starts at Maghrib the evening before."))
@logged(log)
def islamic_convert(date: str, calendar: str = "auto") -> str:
    kind, v = _parse(date, calendar)
    if kind == "g":
        h = g2h(v)
        out = f"{gs(v)} (Gregorian) = {WEEKDAYS_AR[v.weekday()]} {hs(h)} (Hijri). The Islamic day began at Maghrib on {gs(v - timedelta(days=1))}."
        c = v
    else:
        y, m, d = v
        c = h2g(y, m, d)
        out = (f"{d} {MONTHS_EN[m - 1]} {y} AH ({d} {MONTHS_AR[m - 1]} {y}) = {gs(c)} (Gregorian), {WEEKDAYS_AR[c.weekday()]}. "
               f"The Islamic day begins at Maghrib on {gs(c - timedelta(days=1))}.")
    return f"{out}\n{METHOD}\n{_both(c)}"


@mcp.tool(name="islamic_special_days", description=(
    "Special Islamic days and periods named in al-Ghunya (Abd al-Qadir al-Jilani): Muharram and Ashura, Rajab, Sha'ban and the 15th of Sha'ban, Ramadan and Laylat al-Qadr, "
    "the two Eids, the ten days of Dhul Hijja, Tarwiya, Arafa, tashriq, the white days, Fridays and more. Give month (a name such as Rajab, or 1-12) for that month's days, "
    "or upcoming N (default 5) for the next N special days from today, each with its Gregorian date, what al-Ghunya recommends and where to read it (jilani_read)."))
@logged(log)
def islamic_special_days(month: str | None = None, upcoming: int | None = None) -> str:
    if month not in (None, "") and upcoming is not None:
        raise ValueError("Give either month or upcoming, not both.")
    today = _today()
    cur = g2h(today)
    if month not in (None, ""):
        m = _month_num(str(month))
        y = cur.year if m >= cur.month else cur.year + 1
        rows = []
        for o in _occurrences(y, y):
            if o["e"]["month"] == m:
                rows.append(o)
        rows.sort(key=lambda o: (o["d1"], 0 if o["part"] == "period" else 1 if o["part"] == "night" else 2, o["e"]["id"]))
        rec = [e for e in _load() if e["kind"] in ("weekly", "monthly")]
        head = f"Special days in {MONTHS_EN[m - 1]} ({MONTHS_AR[m - 1]}) {y} AH (starts about {gs(h2g(y, m, 1))}), as named in al-Ghunya:"
        body = [_fmt_occ(o, today) for o in rows] or [f"- al-Ghunya names no date in {MONTHS_EN[m - 1]}."]
        tail = "Every month or week: " + "; ".join(f"{e['name_en']} ({_cite(e)})" for e in rec) + "."
        return f"{head}\n{METHOD}\n{NOTE}\n" + "\n".join(body) + "\n" + tail
    n = 5 if upcoming is None else int(upcoming)
    if not 1 <= n <= 15:
        raise ValueError(f"upcoming {n} is out of range: use 1 to 15.")
    now = datetime.now(LONDON)
    horizon = (today, 0)
    out, seen, keys = [], set(), set()
    for o in _occurrences(cur.year, cur.year + 2):
        if o["key"] < horizon or (o["part"] == "period" and (o["c1"] <= today or o["key"] in keys)):
            continue
        k = (o["e"]["id"], o["part"], o["c1"])
        if k in seen:
            continue
        seen.add(k)
        keys.add(o["key"])
        out.append(o)
        if len(out) == n:
            break
    return (f"The next {len(out)} special days named in al-Ghunya after {gs(today)} ({cur.day} {MONTHS_EN[cur.month - 1]} {cur.year} AH):\n{METHOD}\n{NOTE}\n"
            + "\n".join(_fmt_occ(o, today) for o in out) + "\nEvery month or week: the White Days (13-15), Fridays, Mondays and Thursdays are also named.")
