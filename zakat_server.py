"""Maliki-school zakat calculator for cash, gold, silver and trade goods.

Every input is required (use 0 or [] where Mo has none). Stack-chan must ask for
each missing figure and must never assume. A missing or invalid field is a spoken
error listing what is still needed; nothing is calculated until the set is complete.

Primary texts (see also the README):
- Ibn Abi Zayd, al-Risala, ch. 25 (IIUM English): 25.6 nisab and combining gold
  and silver; 25.7 merchandise (muhtakir / mudir); 25.8 debts and ja'l al-dayn
  fi al-'urud; 25.9 receivables; 25.11 jewellery and personal property.
- Khalil, Mukhtasar, zakat of 'ayn: «وفي مائتي درهم شرعي أو عشرين دينارا فأكثر
  أو مجمع منهما بالجزء: ربع العشر»; «وضم الربح لأصله»; «واستقبل بفائدة تجددت
  لا عن مال: كعطية أو غير مزكى: كثمن مقتنى»; «لا مغصوبة ومدفونة وضائعة».
- al-Kharashi on Khalil (ayn: combine by parts not value; mudir receivables:
  hoped-for trade debts are valued, a qard is not, 2/197).
- al-Dardir, al-Sharh al-Kabir, with al-Dusuqi 1/461 (hawl of 'ayn is cut if
  nisab lapses mid-year; trade goods are assessed at year-end).
- Malik, al-Muwatta' 17.9.20 (stored trade goods: zakat once, when sold).

Live gold and silver prices come from xaus.com through stackchan_http (6-hour
disk cache). If the feed is down, Mo can pass gold_price_per_gram and
silver_price_per_gram; otherwise the tool fails out loud. No silent fallbacks.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from app import mcp
from hijridate import Gregorian, Hijri
from mcp_tool_log import get_logger, logged

import stackchan_http as sh

log = get_logger("ZAKAT")

# Contemporary gram equivalents of 20 mithqal / dinars and 200 legal dirhams.
# Some South Asian fatwas use 87.48 g / 612.36 g; this tool uses 85 g / 595 g
# and says so in the reply.
GOLD_NISAB_G = 85.0
SILVER_NISAB_G = 595.0
RATE = 0.025  # rub' al-'ushr, Risala 25.6 / Khalil
TROY_OZ_G = 31.1034768
PRICE_TTL_S = 6 * 3600
PRICE_URL = "https://xaus.com/api/v1/spot"
_SYM = {"GBP": "£", "USD": "$", "EUR": "€"}
_KINDS = {"cash", "gold", "silver", "trade", "jewellery", "shares", "pension"}
_SOURCES = {"capital", "profit", "gift", "inheritance", "salary", "personal_sale", "recovered"}
_FAIDA = {"gift", "inheritance", "salary", "personal_sale", "recovered"}
_REQUIRED = (
    "currency", "nisab", "as_of", "holdings", "debts", "debt_offset_assets",
    "receivables", "trader_type", "dipped_below_nisab", "personal_jewellery_value",
)


class ZakatNeed(ValueError):
    """Spoken: some required figures are still missing or invalid."""


def _money(n: float, currency: str) -> str:
    sign = "-" if n < 0 else ""
    body = f"{abs(n):,.2f}"
    sym = _SYM.get(currency)
    return f"{sign}{sym}{body}" if sym else f"{sign}{body} {currency}"


def _yesno(val: Any, name: str) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("yes", "y", "true", "1"):
        return True
    if s in ("no", "n", "false", "0"):
        return False
    raise ZakatNeed(f"{name} must be yes or no.")


def _num(val: Any, name: str, *, allow_zero: bool = True) -> float:
    if val is None or (isinstance(val, str) and not str(val).strip()):
        raise ZakatNeed(f"{name} is missing.")
    try:
        n = float(val)
    except (TypeError, ValueError) as e:
        raise ZakatNeed(f"{name} must be a number.") from e
    if n < 0:
        raise ZakatNeed(f"{name} can't be negative.")
    if not allow_zero and n == 0:
        raise ZakatNeed(f"{name} must be greater than zero.")
    if n != n or n == float("inf"):
        raise ZakatNeed(f"{name} is not a usable number.")
    return n


def _date(val: Any, name: str) -> date:
    if val is None or (isinstance(val, str) and not str(val).strip()):
        raise ZakatNeed(f"{name} is missing (use a date like 2025-01-15).")
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    s = str(val).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise ZakatNeed(f"{name} must be a date like 2025-01-15 (got {val!r}).") from e


def _plus_lunar_year(d: date) -> date:
    """The same Hijri month and day one lunar year later (Umm al-Qura, hijridate)."""
    h = Gregorian(d.year, d.month, d.day).to_hijri()
    ml = Hijri(h.year + 1, h.month, 1).month_length()
    g = Hijri(h.year + 1, h.month, min(h.day, ml)).to_gregorian()
    return date(g.year, g.month, g.day)


def _hawl_done(start: date, as_of: date) -> bool:
    return as_of >= _plus_lunar_year(start)


def _pure_gold(grams: float, purity: Any) -> float:
    p = _num(purity, "gold purity")
    if p <= 0:
        raise ZakatNeed("gold purity must be greater than zero.")
    if p <= 1:
        return grams * p
    if p <= 24:
        return grams * (p / 24.0)
    raise ZakatNeed("gold purity is karats from 1 to 24, or a fraction such as 0.916.")


def _parse_list(val: Any, name: str) -> list:
    if val is None or (isinstance(val, str) and not str(val).strip()):
        raise ZakatNeed(f"{name} is missing. Use [] or 0 if there are none.")
    if isinstance(val, list):
        return val
    s = str(val).strip()
    if s in ("0", "none", "None", "[]"):
        return []
    try:
        out = json.loads(s)
    except json.JSONDecodeError as e:
        raise ZakatNeed(f"{name} must be a JSON list, or [] if there are none.") from e
    if not isinstance(out, list):
        raise ZakatNeed(f"{name} must be a JSON list, or [] if there are none.")
    return out


def _need(missing: list[str]) -> None:
    if not missing:
        return
    raise ZakatNeed(
        "I still need these figures before I can work out the zakat (please don't assume any of them): "
        + "; ".join(missing) + "."
    )


@dataclass
class Holding:
    kind: str
    source: str
    acquired: date
    amount: float = 0.0
    grams: float = 0.0
    purity: float = 24.0
    joins_acquired: date | None = None
    sold_on: date | None = None
    treat_as: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class Receivable:
    amount: float
    typ: str  # qard | trade
    hoped: bool
    collected: bool
    collected_on: date | None = None


@dataclass
class Bucket:
    start: date
    cash: float = 0.0
    gold_g: float = 0.0
    silver_g: float = 0.0
    note: str = ""


@dataclass
class Assessment:
    currency: str
    nisab_metal: str
    as_of: date
    gold_price: float
    silver_price: float
    price_notes: list[str]
    nisab_value: float
    zakatable: float
    parts: float
    nisab_met: bool
    hawl_ok: bool
    zakat: float
    jewellery: float
    pending: list[str]
    notes: list[str]
    caveats: list[str]


def _holding(raw: Any, i: int) -> Holding:
    if not isinstance(raw, dict):
        raise ZakatNeed(f"holdings item {i} must be an object with kind, source and acquired.")
    miss = []
    kind = str(raw.get("kind") or "").strip().lower()
    source = str(raw.get("source") or "").strip().lower()
    if kind not in _KINDS:
        miss.append(f"holdings[{i}].kind (cash, gold, silver, trade, jewellery, shares or pension)")
    if source not in _SOURCES:
        miss.append(f"holdings[{i}].source (capital, profit, gift, inheritance, salary, personal_sale or recovered)")
    if not raw.get("acquired"):
        miss.append(f"holdings[{i}].acquired (the date you received it, YYYY-MM-DD)")
    if miss:
        _need(miss)
    h = Holding(kind=kind, source=source, acquired=_date(raw.get("acquired"), f"holdings[{i}].acquired"), raw=raw)
    if kind in ("gold", "silver"):
        if raw.get("grams") is None:
            raise ZakatNeed(f"holdings[{i}].grams is missing (the weight in grams).")
        h.grams = _num(raw.get("grams"), f"holdings[{i}].grams")
        if kind == "gold":
            if raw.get("purity") is None:
                raise ZakatNeed(f"holdings[{i}].purity is missing (karats, or a fraction such as 0.916).")
            h.purity = _num(raw.get("purity"), f"holdings[{i}].purity")
    else:
        if raw.get("amount") is None:
            raise ZakatNeed(f"holdings[{i}].amount is missing (the value in the same currency).")
        h.amount = _num(raw.get("amount"), f"holdings[{i}].amount")
    if source == "profit":
        if not raw.get("joins_acquired"):
            raise ZakatNeed(
                f"holdings[{i}].joins_acquired is missing: profit follows the capital it grew from "
                "(Mukhtasar Khalil: وضم الربح لأصله), so I need the date of that capital."
            )
        h.joins_acquired = _date(raw.get("joins_acquired"), f"holdings[{i}].joins_acquired")
    if raw.get("sold_on"):
        h.sold_on = _date(raw.get("sold_on"), f"holdings[{i}].sold_on")
    if kind in ("shares", "pension"):
        treat = str(raw.get("treat_as") or "").strip().lower()
        if treat not in ("cash", "trade", "skip"):
            raise ZakatNeed(
                f"holdings[{i}].treat_as is missing: there is no classical Maliki text on {kind}, "
                "so I need you to say treat_as=cash, treat_as=trade, or treat_as=skip after asking a scholar."
            )
        h.treat_as = treat
    return h


def _receivable(raw: Any, i: int) -> Receivable:
    if not isinstance(raw, dict):
        raise ZakatNeed(f"receivables item {i} must be an object with amount, type, hoped and collected.")
    miss = []
    for k, label in (("amount", "amount"), ("type", "type (qard or trade)"),
                     ("hoped", "hoped (yes if you expect to be paid)"), ("collected", "collected (yes or no)")):
        if raw.get(k) is None or (isinstance(raw.get(k), str) and not str(raw.get(k)).strip()):
            miss.append(f"receivables[{i}].{label}")
    if miss:
        _need(miss)
    typ = str(raw.get("type") or "").strip().lower()
    if typ not in ("qard", "trade", "loan"):
        raise ZakatNeed(f"receivables[{i}].type must be qard (a loan) or trade (from a sale).")
    if typ == "loan":
        typ = "qard"
    collected = _yesno(raw.get("collected"), f"receivables[{i}].collected")
    collected_on = None
    if collected:
        if not raw.get("collected_on"):
            raise ZakatNeed(f"receivables[{i}].collected_on is missing (the date you received the money).")
        collected_on = _date(raw.get("collected_on"), f"receivables[{i}].collected_on")
    return Receivable(
        amount=_num(raw.get("amount"), f"receivables[{i}].amount"),
        typ=typ,
        hoped=_yesno(raw.get("hoped"), f"receivables[{i}].hoped"),
        collected=collected,
        collected_on=collected_on,
    )


def _check_required(**kw) -> tuple:
    missing = []
    labels = {
        "currency": "currency (for example GBP)",
        "nisab": "nisab (gold or silver: there is no classical Maliki text for paper money, so you must choose)",
        "as_of": "as_of (the date to calculate on, YYYY-MM-DD)",
        "holdings": "holdings (a JSON list of each asset with kind, source, acquired date and amount or grams; [] if none)",
        "debts": "debts (what you owe; 0 if none)",
        "debt_offset_assets": "debt_offset_assets (sellable personal property held for a lunar year that could pay the debt; 0 if none)",
        "receivables": "receivables (a JSON list of money owed to you, or [] if none)",
        "trader_type": "trader_type (none, mudir if you buy and sell continually, or muhtakir if you hold goods for a better price)",
        "dipped_below_nisab": "dipped_below_nisab (yes or no: did this wealth fall below nisab during the year?)",
        "personal_jewellery_value": "personal_jewellery_value (jewellery in regular use, which is not zakated; 0 if none)",
    }
    for k in _REQUIRED:
        v = kw.get(k)
        if v is None or (isinstance(v, str) and not str(v).strip()):
            missing.append(labels[k])
    trader = str(kw.get("trader_type") or "").strip().lower()
    if trader == "mudir" and (kw.get("sold_this_year") is None or str(kw.get("sold_this_year")).strip() == ""):
        missing.append("sold_this_year (yes or no: the mudir only values stock in a year when something was sold, even a little)")
    dip = kw.get("dipped_below_nisab")
    if dip is not None and str(dip).strip() != "":
        try:
            if _yesno(dip, "dipped_below_nisab") and not kw.get("nisab_restored_on"):
                missing.append("nisab_restored_on (the date the wealth reached nisab again after the dip)")
        except ZakatNeed as e:
            missing.append(str(e).rstrip("."))
    _need(missing)
    currency = str(kw["currency"]).strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ZakatNeed("currency must be a three-letter code such as GBP.")
    nisab = str(kw["nisab"]).strip().lower()
    if nisab not in ("gold", "silver"):
        raise ZakatNeed("nisab must be gold or silver.")
    as_of = _date(kw["as_of"], "as_of")
    holdings = [_holding(x, i) for i, x in enumerate(_parse_list(kw["holdings"], "holdings"), 1)]
    debts = _num(kw["debts"], "debts")
    offset = _num(kw["debt_offset_assets"], "debt_offset_assets")
    recs = [_receivable(x, i) for i, x in enumerate(_parse_list(kw["receivables"], "receivables"), 1)]
    trader = str(kw["trader_type"]).strip().lower()
    if trader not in ("none", "mudir", "muhtakir"):
        raise ZakatNeed("trader_type must be none, mudir or muhtakir.")
    dipped = _yesno(kw["dipped_below_nisab"], "dipped_below_nisab")
    restored = _date(kw["nisab_restored_on"], "nisab_restored_on") if dipped else None
    jewellery = _num(kw["personal_jewellery_value"], "personal_jewellery_value")
    sold = None
    if trader == "mudir":
        sold = _yesno(kw["sold_this_year"], "sold_this_year")
    return currency, nisab, as_of, holdings, debts, offset, recs, trader, dipped, restored, jewellery, sold


def fetch_prices(currency: str, gold: float | None, silver: float | None) -> tuple[float, float, list[str]]:
    """Live prices from xaus.com, or Mo's own figures. Never invents a price."""
    notes: list[str] = []
    if gold is not None and silver is not None:
        return _num(gold, "gold_price_per_gram", allow_zero=False), _num(silver, "silver_price_per_gram", allow_zero=False), notes
    try:
        with sh.stale_notes() as stale:
            r = sh.get(
                PRICE_URL, params={"currency": currency, "unit": "gram"},
                profile="metals", ttl=PRICE_TTL_S, allow_stale=True,
                deadline=time.monotonic() + 5.0,
            )
        notes.extend(stale)
        d = r.json()
        xau = d.get("xau") or {}
        if str(xau.get("currency") or "").upper() != currency or "gram" not in str(xau.get("unit") or "").lower():
            raise ValueError("unexpected currency or unit")
        g = float(xau["price"]) if gold is None else _num(gold, "gold_price_per_gram", allow_zero=False)
        if silver is None:
            s = float(d["silver_usd_oz"]) / TROY_OZ_G * float(d["fx_rate"])
        else:
            s = _num(silver, "silver_price_per_gram", allow_zero=False)
        if g <= 0 or s <= 0:
            raise ValueError("non-positive price")
        as_of = str(d.get("price_as_of") or d.get("updated_at") or "").strip()
        bit = f"prices from xaus.com"
        if as_of:
            try:
                dt = datetime.fromisoformat(as_of.replace("Z", "+00:00")).astimezone(timezone.utc)
                bit += f" as of {dt:%H:%M} UTC, {dt:%-d %b %Y}"
            except ValueError:
                bit += f" as of {as_of}"
        if d.get("stale") or (d.get("data_state") or {}).get("status") not in (None, "fresh"):
            bit += " (the feed marked them as not fresh)"
        notes.append(bit)
        return g, s, notes
    except ZakatNeed:
        raise
    except Exception as e:  # noqa: BLE001
        if gold is None or silver is None:
            raise ZakatNeed(
                "I couldn't get live gold and silver prices "
                f"({type(e).__name__}). There is no fallback figure; pass gold_price_per_gram and "
                "silver_price_per_gram, or try again in a moment."
            ) from None
        return _num(gold, "gold_price_per_gram", allow_zero=False), _num(silver, "silver_price_per_gram", allow_zero=False), notes


def _parts(gold_g: float, silver_g: float, money: float, nisab_value: float) -> float:
    # Khalil / Kharashi: gold and silver are joined by parts, not by market value.
    return gold_g / GOLD_NISAB_G + silver_g / SILVER_NISAB_G + (money / nisab_value if nisab_value else 0.0)


def _apply_debt(cash: float, trade: float, gold_val: float, silver_val: float,
                gold_g: float, silver_g: float, debt: float) -> tuple[float, float, float, float, float, float]:
    d = debt

    def take(amount: float) -> float:
        nonlocal d
        used = min(amount, d)
        d -= used
        return amount - used

    cash = take(cash)
    trade = take(trade)
    gv, sv = gold_val, silver_val
    gold_val = take(gold_val)
    gold_g = gold_g * (gold_val / gv) if gv else 0.0
    silver_val = take(silver_val)
    silver_g = silver_g * (silver_val / sv) if sv else 0.0
    return cash, trade, gold_val, silver_val, gold_g, silver_g


def _value_metals(h: Holding, gp: float, sp: float) -> tuple[float, float, float]:
    """Return (cash_or_other, gold_g, silver_g) in value terms for gold_g/silver_g only as weights."""
    if h.kind == "gold":
        g = _pure_gold(h.grams, h.purity)
        return 0.0, g, 0.0
    if h.kind == "silver":
        return 0.0, 0.0, h.grams
    return h.amount, 0.0, 0.0


def assess(
    *,
    currency: str,
    nisab: str,
    as_of: date,
    holdings: list[Holding],
    debts: float,
    offset: float,
    recs: list[Receivable],
    trader: str,
    dipped: bool,
    restored: date | None,
    jewellery: float,
    sold: bool | None,
    gold_price: float,
    silver_price: float,
    price_notes: list[str],
) -> Assessment:
    notes: list[str] = list(price_notes)
    pending: list[str] = []
    caveats: list[str] = []
    nisab_g = GOLD_NISAB_G if nisab == "gold" else SILVER_NISAB_G
    nisab_value = nisab_g * (gold_price if nisab == "gold" else silver_price)

    # Classify holdings; shares/pensions follow treat_as with a caveat.
    items: list[Holding] = []
    jewellery_extra = 0.0
    for h in holdings:
        if h.kind == "jewellery":
            jewellery_extra += h.amount
            continue
        if h.kind in ("shares", "pension"):
            caveats.append(
                f"{h.kind} are not discussed in the classical Maliki texts, so this figure was treated as "
                f"{h.treat_as} at your instruction; please confirm with a scholar."
            )
            if h.treat_as == "skip":
                notes.append(f"{h.kind} of {_money(h.amount, currency)} was left out, as you asked.")
                continue
            h.kind = "cash" if h.treat_as == "cash" else "trade"
        items.append(h)
    jewellery += jewellery_extra
    if jewellery:
        notes.append(
            f"Jewellery in regular use worth {_money(jewellery, currency)} was not included "
            "(Risala 25.11a: no zakat on jewellery in regular use)."
        )

    # Receivables: qard, unhoped, or uncollected muhtakir/non-mudir trade → one year after collection.
    # Mudir hoped-for trade debts are valued with this year's stock (Kharashi 2/197, Dardir).
    mudir_rec = 0.0
    for r in recs:
        if r.collected and r.collected_on:
            items.append(Holding(kind="cash", source="recovered", acquired=r.collected_on, amount=r.amount))
            notes.append(
                f"A collected {r.typ} of {_money(r.amount, currency)} starts its lunar year from {r.collected_on} "
                "(Risala 25.9a / Kharashi: zakat for one year after receipt)."
            )
            continue
        if trader == "mudir" and r.typ == "trade" and r.hoped:
            mudir_rec += r.amount
            notes.append(
                f"A hoped-for trade debt of {_money(r.amount, currency)} is included in the mudir's yearly valuation "
                "(al-Dardir and al-Kharashi 2/197)."
            )
            continue
        why = "a loan (qard) is not trade wealth" if r.typ == "qard" else (
            "it is not hoped for" if not r.hoped else "for a muhtakir or a non-trader, trade debts are zakated when collected"
        )
        pending.append(
            f"{_money(r.amount, currency)} still owed to you ({r.typ}; {why}) is not in this year's figure. "
            "When you receive it, pay 2.5% of what you get, for one year, once a lunar year from the collection date has passed."
        )

    # Trade goods
    trade_value = 0.0
    for h in items:
        if h.kind != "trade":
            continue
        if trader == "none":
            raise ZakatNeed(
                "You listed trade goods, so trader_type can't be none: say mudir (you buy and sell continually) "
                "or muhtakir (you hold them for a better price). Risala 25.7."
            )
        if trader == "mudir":
            if not sold:
                pending.append(
                    f"Trade goods of {_money(h.amount, currency)} were not valued this year, because a mudir only "
                    "values stock in a year when something has been sold, even a dirham (al-Dardir / al-Kharashi)."
                )
                continue
            start = h.acquired
            if not _hawl_done(start, as_of):
                pending.append(
                    f"Trade goods of {_money(h.amount, currency)} have not yet completed a lunar year from {start} "
                    f"(due from {_plus_lunar_year(start)})."
                )
                continue
            trade_value += h.amount
        else:  # muhtakir
            if not h.sold_on:
                pending.append(
                    f"Trade goods of {_money(h.amount, currency)} are held as a muhtakir, so they are not zakated "
                    "until you sell them, and then only for one year (Risala 25.7c, Muwatta' 17.9.20)."
                )
                continue
            start = h.acquired
            if as_of < max(_plus_lunar_year(start), h.sold_on):
                due = max(_plus_lunar_year(start), h.sold_on)
                pending.append(
                    f"Muhtakir goods sold on {h.sold_on} for {_money(h.amount, currency)} are not yet due "
                    f"(one year from the purchase date {start}, and after the sale; due from {due})."
                )
                continue
            trade_value += h.amount
            notes.append(
                f"Sold muhtakir goods of {_money(h.amount, currency)} are included for one year only, "
                "even if they were held for longer (Risala 25.7c)."
            )
    if mudir_rec and trader == "mudir" and sold:
        trade_value += mudir_rec

    # 'Ayn buckets (cash, gold, silver): profit joins capital; fa'ida has its own hawl once nisab already exists.
    ayn = [h for h in items if h.kind in ("cash", "gold", "silver")]
    profits = [h for h in ayn if h.source == "profit"]
    base = [h for h in ayn if h.source != "profit"]
    merged: list[tuple[date, float, float, float, str]] = []  # start, cash, gold_g, silver_g, label

    def weights(h: Holding) -> tuple[float, float, float]:
        cash, g, s = _value_metals(h, gold_price, silver_price)
        return cash, g, s

    used_profit = set()
    for h in base:
        cash, g, s = weights(h)
        label = h.source
        for i, p in enumerate(profits):
            if i in used_profit:
                continue
            if p.joins_acquired == h.acquired and p.kind == h.kind:
                c2, g2, s2 = weights(p)
                cash += c2
                g += g2
                s += s2
                used_profit.add(i)
                label = "capital plus profit"
        merged.append((h.acquired, cash, g, s, label))
    for i, p in enumerate(profits):
        if i not in used_profit:
            raise ZakatNeed(
                f"A profit acquired {p.acquired} names joins_acquired={p.joins_acquired}, "
                "but there is no matching capital of the same kind on that date."
            )
    merged.sort(key=lambda t: t[0])

    # If wealth dipped below nisab, the hawl of 'ayn restarts from the restoration date (Dusuqi 1/461; Mawsu'ah, Hawl).
    if dipped and restored:
        notes.append(
            f"Because this cash, gold or silver fell below nisab during the year, its lunar year starts again "
            f"from {restored} (mashhur Maliki position for 'ayn, Hashiyat al-Dusuqi 1/461). "
            "A mid-year dip does not by itself interrupt the mudir's year-end valuation of trade goods."
        )
        tot_c = tot_g = tot_s = 0.0
        for _, c, g, s, _l in merged:
            tot_c += c
            tot_g += g
            tot_s += s
        buckets = [Bucket(start=restored, cash=tot_c, gold_g=tot_g, silver_g=tot_s, note="restarted after a dip below nisab")]
    else:
        buckets = []
        for start, cash, g, s, label in merged:
            # Does a pool that has already reached nisab already exist? Then this fa'ida is istiqbal.
            existing_parts = sum(
                _parts(b.gold_g, b.silver_g, b.cash, nisab_value) for b in buckets
            )
            is_faida = label in _FAIDA or label in ("gift", "inheritance", "salary", "personal_sale", "recovered")
            if buckets and existing_parts >= 1 - 1e-12 and is_faida:
                buckets.append(Bucket(start=start, cash=cash, gold_g=g, silver_g=s, note=f"{label}, own hawl from {start}"))
                continue
            if not buckets:
                buckets.append(Bucket(start=start, cash=cash, gold_g=g, silver_g=s, note=label))
                # If this first item is still below nisab, hawl start becomes the date nisab is later completed.
                continue
            last = buckets[-1]
            last.cash += cash
            last.gold_g += g
            last.silver_g += s
            # Incomplete sums are joined; the hawl of the combined pool is from when nisab was completed
            # (Khalil: وتضم ناقصة وإن بعد تمام لثانية أو لثالثة).
            if _parts(last.gold_g, last.silver_g, last.cash, nisab_value) >= 1 - 1e-12 and _parts(
                last.gold_g - g, last.silver_g - s, last.cash - cash, nisab_value
            ) < 1 - 1e-12:
                last.start = start
                last.note = f"joined until nisab was reached on {start}"

    due_c = due_g = due_s = 0.0
    for b in buckets:
        val = b.cash + b.gold_g * gold_price + b.silver_g * silver_price
        if not _hawl_done(b.start, as_of):
            pending.append(
                f"{_money(val, currency)} ({b.note or 'wealth'} from {b.start}) has not yet completed a lunar year; "
                f"it becomes due from {_plus_lunar_year(b.start)}."
            )
            continue
        due_c += b.cash
        due_g += b.gold_g
        due_s += b.silver_g

    gold_val = due_g * gold_price
    silver_val = due_s * silver_price
    # Risala 25.8b–c: set the debt against sellable non-zakatable assets held for a year first.
    effective_debt = max(0.0, debts - offset)
    if debts and offset:
        notes.append(
            f"Debts of {_money(debts, currency)} were first set against {_money(offset, currency)} of sellable "
            "personal property held for a year, so only the remainder reduces zakatable wealth "
            "(Risala 25.8b–c, ja'l al-dayn fi al-'urud)."
        )
    elif debts:
        notes.append(f"Debts of {_money(debts, currency)} reduce zakatable cash, gold, silver and trade goods (Risala 25.8a).")

    due_c, trade_value, gold_val, silver_val, due_g, due_s = _apply_debt(
        due_c, trade_value, gold_val, silver_val, due_g, due_s, effective_debt
    )
    zakatable = due_c + trade_value + gold_val + silver_val
    parts = _parts(due_g, due_s, due_c + trade_value, nisab_value)
    nisab_met = parts >= 1 - 1e-9
    # Hawl of due buckets is already applied; if nothing is due yet, hawl_ok is False.
    hawl_ok = zakatable > 0 or not pending
    zakat = round(zakatable * RATE, 2) if nisab_met and zakatable > 0 else 0.0
    if nisab == "gold":
        caveats.append(
            "Paper money has no nisab in the classical texts; this result uses the gold threshold of 85 g, "
            "which contemporary writers such as al-Zuhayli and al-Qaradawi prefer as closer to the historical threshold. "
            "Pass nisab=silver for 595 g of silver, which is lower today and more generous to the poor."
        )
    else:
        caveats.append(
            "Paper money has no nisab in the classical texts; this result uses the silver threshold of 595 g. "
            "Pass nisab=gold if you follow the 85 g gold threshold."
        )
    caveats.append("This is a guide according to the Maliki school; check with a scholar for complex cases.")
    return Assessment(
        currency=currency, nisab_metal=nisab, as_of=as_of, gold_price=gold_price, silver_price=silver_price,
        price_notes=price_notes, nisab_value=nisab_value, zakatable=zakatable, parts=parts, nisab_met=nisab_met,
        hawl_ok=hawl_ok, zakat=zakat, jewellery=jewellery, pending=pending, notes=notes, caveats=caveats,
    )


def _render(a: Assessment) -> str:
    c = a.currency
    lines = [
        f"Maliki zakat on {a.as_of}, nisab measured by {a.nisab_metal} "
        f"({GOLD_NISAB_G:g} g of gold, {_money(GOLD_NISAB_G * a.gold_price, c)}"
        f" or {SILVER_NISAB_G:g} g of silver, {_money(SILVER_NISAB_G * a.silver_price, c)}; "
        f"this calculation uses {_money(a.nisab_value, c)}). "
        f"Gold {_money(a.gold_price, c)}/g, silver {_money(a.silver_price, c)}/g.",
    ]
    if a.price_notes:
        lines.extend(a.price_notes)
    lines.append(f"Zakatable wealth: {_money(a.zakatable, c)}.")
    if a.nisab_met and a.zakat > 0:
        lines.append(
            f"Nisab is met ({a.parts:.2f} of the threshold, gold and silver joined by parts, not by market value). "
            f"Zakat due: {_money(a.zakat, c)} (2.5%)."
        )
    elif a.zakatable == 0 and a.pending:
        lines.append("No zakat is due yet on these figures; a lunar year has not been completed on the wealth that would count.")
    elif not a.nisab_met:
        lines.append(
            f"Nisab is not met ({a.parts:.2f} of the threshold, gold and silver joined by parts), so no zakat is due."
        )
    else:
        lines.append("No zakat is due yet on the figures that have completed a lunar year.")
    lines.extend(a.notes)
    lines.extend(a.pending)
    lines.extend(a.caveats)
    return "\n".join(x for x in lines if x)


@mcp.tool(name="zakat_calculate", description=(
    "Maliki-school zakat calculator for cash, gold, silver and trade goods. Every field is required; ask Mo for each "
    "one and never assume (use 0 or [] where he has none). Required: currency; nisab=gold or silver (no classical text "
    "for paper money, so he must choose); as_of date; holdings as a JSON list of each asset with kind, source "
    "(capital, profit, gift, inheritance, salary, personal_sale, recovered), acquired date, and amount or grams "
    "(gold also needs purity; profit needs joins_acquired, the capital's date); debts; debt_offset_assets (sellable "
    "personal property held a lunar year that could pay the debt); receivables as a JSON list with amount, type "
    "(qard or trade), hoped, collected (and collected_on if collected); trader_type none, mudir or muhtakir; "
    "dipped_below_nisab yes or no (if yes, nisab_restored_on); personal_jewellery_value. If mudir, also sold_this_year. "
    "Live prices are fetched, or pass gold_price_per_gram and silver_price_per_gram. If anything is missing the tool "
    "lists exactly what is still needed and does not calculate."
))
@logged(log)
def zakat_calculate(
    currency: str | None = None,
    nisab: str | None = None,
    as_of: str | None = None,
    holdings: str | None = None,
    debts: float | None = None,
    debt_offset_assets: float | None = None,
    receivables: str | None = None,
    trader_type: str | None = None,
    dipped_below_nisab: str | None = None,
    personal_jewellery_value: float | None = None,
    sold_this_year: str | None = None,
    nisab_restored_on: str | None = None,
    gold_price_per_gram: float | None = None,
    silver_price_per_gram: float | None = None,
) -> str:
    try:
        currency, nisab, as_of_d, holdings_l, debts, offset, recs, trader, dipped, restored, jewellery, sold = _check_required(
            currency=currency, nisab=nisab, as_of=as_of, holdings=holdings, debts=debts,
            debt_offset_assets=debt_offset_assets, receivables=receivables, trader_type=trader_type,
            dipped_below_nisab=dipped_below_nisab, personal_jewellery_value=personal_jewellery_value,
            sold_this_year=sold_this_year, nisab_restored_on=nisab_restored_on,
        )
        gp, sp, pnotes = fetch_prices(currency, gold_price_per_gram, silver_price_per_gram)
        return _render(assess(
            currency=currency, nisab=nisab, as_of=as_of_d, holdings=holdings_l, debts=debts, offset=offset,
            recs=recs, trader=trader, dipped=dipped, restored=restored, jewellery=jewellery, sold=sold,
            gold_price=gp, silver_price=sp, price_notes=pnotes,
        ))
    except ZakatNeed as e:
        raise ValueError(str(e)) from None
