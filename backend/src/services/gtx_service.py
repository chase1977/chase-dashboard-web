# backend/src/services/gtx_service.py
"""
GlobalGTX service — Supabase I/O for gtx_statements / gtx_settings, plus
glue to the parser and the stateless replay engine.

Tables: see sql/2026-09-29_gtx_statements.sql
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from src.services.supabase_service import get_client
from src.services.gtx_parser import parse_statement
from src.services.gtx_engine import replay, DEFAULT_SETTINGS
from src.services.gtx_books import replay_books, book_settings
from src.services.gtx_parser import parse_statement_books

T_STMT = "gtx_statements"
T_SETTINGS = "gtx_settings"
DEFAULT_ACCOUNT = "GTX0011-USD"
# Daily-equity feed where closed-trade P/L is recorded in GBP (Data & Reports
# → INVESTGTX, §15.7). Read-only here: GlobalGTX shows, per close day, whether
# the booked net was recorded and at what amount. 2026-10-26.
FEED_TABLE = "investgtx_daily_equity"


# ── settings ─────────────────────────────────────────────────────────
def get_settings() -> dict:
    res = get_client().table(T_SETTINGS).select("settings").eq("id", 1).execute()
    overrides = (res.data[0]["settings"] if res.data else {}) or {}
    return {**DEFAULT_SETTINGS, **overrides}


def save_settings(patch: dict) -> dict:
    allowed = {k: v for k, v in patch.items() if k in DEFAULT_SETTINGS}
    cur = get_client().table(T_SETTINGS).select("settings").eq("id", 1).execute()
    merged = {**((cur.data[0]["settings"] if cur.data else {}) or {}), **allowed}
    get_client().table(T_SETTINGS).upsert({
        "id": 1, "settings": merged,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }).execute()
    return {**DEFAULT_SETTINGS, **merged}


# ── statements ───────────────────────────────────────────────────────
def list_statements(account: str = DEFAULT_ACCOUNT) -> list[dict]:
    res = (get_client().table(T_STMT)
           .select("id, account, stmt_date, parsed, raw_text, notes, created_at, updated_at")
           .eq("account", account).order("stmt_date").execute())
    return res.data or []


def get_statement_raw(stmt_id: int) -> Optional[dict]:
    res = get_client().table(T_STMT).select("*").eq("id", stmt_id).execute()
    return res.data[0] if res.data else None


def _to_engine(rows: list[dict]) -> list[dict]:
    return [{"date": r["stmt_date"], **r["parsed"]} for r in rows]


def parse_text(text: str) -> dict:
    """Parse and return account name + parsed payload. Raises ValueError."""
    parsed = parse_statement(text)
    return {"account": parsed["account"]["account"] or DEFAULT_ACCOUNT, "parsed": parsed}


def _book_inputs(rows: list[dict]) -> list[dict]:
    return [{"date": r["stmt_date"], "text": r["raw_text"]} for r in rows]


def preview(stmt_date: str, text: str) -> dict:
    """
    Replay existing statements + this candidate, per currency book
    (2026-10-13); return the candidate's recon row for every book.
    "recon" stays the USD row for backward compatibility.
    """
    p = parse_text(text)
    all_rows = list_statements(p["account"])
    rows = [r for r in all_rows if r["stmt_date"] != stmt_date]
    exists = len(rows) != len(all_rows)
    out = replay_books(_book_inputs(rows) + [{"date": stmt_date, "text": text}], get_settings())
    parsed_books = parse_statement_books(text)
    books = []
    for b in out["books"]:
        row = next((x for x in b["recon_log"] if x["date"] == stmt_date), None)
        if row is not None:
            pb = parsed_books.get(b["ccy"]) or {}
            books.append({"ccy": b["ccy"], "symbol": b["symbol"], "verified": b["verified"], "recon": row,
                          "account": (pb.get("account") or {}).get("account") or "",
                          "n_open": len(pb.get("open_positions") or []), "n_trades": len(pb.get("trades") or [])})
    later = [r["stmt_date"] for r in rows if r["stmt_date"] > stmt_date]
    return {
        "account": p["account"], "parsed": p["parsed"],
        "recon": next(b["recon"] for b in books if b["ccy"] == "USD"),
        "books": books, "ok": all(b["recon"]["ok"] for b in books),
        "exists": exists, "later_statements": later,
    }


def save_statement(stmt_date: str, text: str, notes: Optional[str], overwrite: bool) -> dict:
    p = parse_text(text)
    existing = (get_client().table(T_STMT).select("id")
                .eq("account", p["account"]).eq("stmt_date", stmt_date).execute()).data
    payload = {
        "account": p["account"], "stmt_date": stmt_date, "raw_text": text,
        "parsed": p["parsed"], "notes": notes,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if existing:
        if not overwrite:
            raise FileExistsError(stmt_date)
        res = get_client().table(T_STMT).update(payload).eq("id", existing[0]["id"]).execute()
    else:
        res = get_client().table(T_STMT).insert(payload).execute()
    return res.data[0] if res.data else payload


def delete_statement(stmt_id: int) -> None:
    get_client().table(T_STMT).delete().eq("id", stmt_id).execute()


# ── booked P/L vs the daily feed ─────────────────────────────────────
def _feed_rows() -> list[dict]:
    """Rows recorded via Broker P/L → GBP (source_currency set). Never raises."""
    try:
        res = (get_client().table(FEED_TABLE)
               .select("trade_date, source_currency, source_amount, chg_nlv, fx_rate, notes")
               .not_.is_("source_currency", "null").order("trade_date").execute())
        return res.data or []
    except Exception:                                  # feed missing / RLS — GTX page must still load
        return []


_FEED_SYM = {"$": "USD", "€": "EUR", "£": "GBP"}
_FEED_SEG = re.compile(r"^\s*([+-])([$€£])([\d,]+\.\d{2})")


def _feed_amounts(row: dict) -> dict[str, float]:
    """
    {ccy: amount} recorded in one feed row. Single-currency rows use
    source_amount. A MIXED row (2026-10-28: USD + EUR closes merged into the
    one GBP day row) keeps no per-currency amount, so it is read back from the
    notes the entry endpoint writes — one " · "-separated segment per entry,
    each starting "+$701.85 @ …" / "+€695.52 @ …" (data_feeds._fx_note).
    Only a segment's LEADING amount counts (later text like "(was +$8,240.94)"
    is ignored).
    """
    ccy = row.get("source_currency")
    if ccy and ccy != "MIXED":
        return {ccy: float(row.get("source_amount") or 0)}
    out: dict[str, float] = {}
    for seg in (row.get("notes") or "").split(" · "):
        m = _FEED_SEG.match(seg)
        if m:
            amt = float(m.group(3).replace(",", "")) * (-1 if m.group(1) == "-" else 1)
            out[_FEED_SYM[m.group(2)]] = round(out.get(_FEED_SYM[m.group(2)], 0.0) + amt, 2)
    return out


def _attach_feed(books: list[dict]) -> None:
    """
    Per book, mark each booked day with the amount recorded in the feed for
    that book's currency and status match / diff / missing; feed amounts on a
    day with nothing booked are listed as "unmatched". MIXED rows (two
    currencies merged on one day) are split per currency from their notes
    (_feed_amounts) and flagged feed_mixed. Tolerance 0.005 (2dp figures).
    """
    feed = _feed_rows()
    for b in books:
        ccy = b["ccy"]
        mine = {}                                         # date -> (amount, row)
        for r in feed:
            a = _feed_amounts(r)
            if ccy in a:
                mine[r["trade_date"]] = (a[ccy], r)
        booked_days = set()
        for d in b.get("booked", []):
            booked_days.add(d["date"])
            hit = mine.get(d["date"])
            if hit is None:
                d.update(feed_amount=None, feed_status="missing")
                continue
            amt, r = hit
            d.update(feed_amount=amt, feed_mixed=r["source_currency"] == "MIXED",
                     feed_gbp=float(r["chg_nlv"]), feed_rate=r.get("fx_rate"),
                     feed_status="match" if abs(amt - d["net_display"]) < 0.005 else "diff")
        b["feed_unmatched"] = [{"date": k, "amount": amt, "notes": r.get("notes")}
                               for k, (amt, r) in sorted(mine.items()) if k not in booked_days]


# ── full state ───────────────────────────────────────────────────────
def get_state(account: str = DEFAULT_ACCOUNT) -> dict:
    """
    Per-currency books (2026-10-13). Top-level keys stay the USD book so
    existing callers keep working; "books" holds every active book (USD
    first, then EUR, GBP) and "recon_ok" covers all of them.
    """
    rows = list_statements(account)
    settings = get_settings()
    res = replay_books(_book_inputs(rows), settings)
    usd = next(b for b in res["books"] if b["ccy"] == "USD")
    out = {k: v for k, v in usd.items() if k not in ("ccy", "symbol", "verified")}
    _attach_feed(res["books"])
    out["books"] = res["books"]
    out["recon_ok"] = res["recon_ok"]
    out["transfers"] = check_transfer_rates(res.get("transfers") or [])
    # Effective settings for every book (incl. hidden GBP) — Settings modal form values.
    out["book_settings"] = {c: book_settings(settings, c) for c in ("USD", "EUR", "GBP")}
    out["account"] = account
    out["statements"] = [{"id": r["id"], "date": r["stmt_date"], "notes": r.get("notes")} for r in rows]
    return out


# ---------------------------------------------------------------------------
# Live wallet (2026-11-30, Nish) — every book's closed balance (statement
# "Balance": realised cash, no open P/L) from the LATEST saved statement,
# converted to GBP at OANDA's last complete 5-minute close. Same basis as
# converting the balances straight to GBP (Terry, 27-11): GBP = USD / GBP_USD,
# GBP = EUR × EUR_GBP. Rates cached 60 s; a missing rate -> complete=False
# and the UI keeps re-requesting until every rate is in.
# ---------------------------------------------------------------------------

WALLET_BOOKS = ("USD", "EUR", "GBP")
WALLET_INITIAL_GBP = 1_000_100.00     # capital in: £100 (27-08) + £500,000 (11-09) + £500,000 (14-09)
CHASE_SHARE_PCT = 60.0                # Chase Capital's share of profit (Terry, 27-11)
WALLET_PAIRS = {"USD": ("GBP_USD", "divide"), "EUR": ("EUR_GBP", "multiply")}
_fx_cache: dict = {}


def _wallet_rate(pair: str) -> Optional[dict]:
    import time
    from src.services.oanda_service import get_latest_m5_close
    hit = _fx_cache.get(pair)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    r = get_latest_m5_close(pair)
    if r:
        _fx_cache[pair] = (time.monotonic(), r)
    return r


def get_wallet(account: str = DEFAULT_ACCOUNT) -> dict:
    rows = list_statements(account)
    last = rows[-1] if rows else None
    parsed = parse_statement_books(last["raw_text"]) if last else {}
    books, total, complete = [], 0.0, True
    for ccy in WALLET_BOOKS:
        bal = float(((parsed.get(ccy) or {}).get("account") or {}).get("balance") or 0.0)
        row = {"ccy": ccy, "balance": bal, "pair": None, "rate": None, "rate_at": None, "gbp": None}
        if ccy == "GBP":
            row.update(rate=1.0, gbp=bal)
        else:
            pair, op = WALLET_PAIRS[ccy]
            fx = _wallet_rate(pair)
            row["pair"] = pair.replace("_", "/")
            if fx:
                # each book rounded to the penny; total = sum of the shown pennies
                row.update(rate=fx["rate"], rate_at=fx["rate_at"],
                           gbp=round(bal / fx["rate"] if op == "divide" else bal * fx["rate"], 2))
            else:
                complete = False
        if row["gbp"] is not None:
            total += row["gbp"]
        books.append(row)
    rate_times = [b["rate_at"] for b in books if b["rate_at"]]
    return {
        "as_of_statement": last["stmt_date"] if last else None,
        "books": books,
        "total_gbp": round(total, 2) if complete else None,
        # P/L vs capital and Chase's share (nothing on a loss)
        "initial_gbp": WALLET_INITIAL_GBP,
        "pnl_gbp": round(round(total, 2) - WALLET_INITIAL_GBP, 2) if complete else None,
        "chase_share_pct": CHASE_SHARE_PCT,
        "chase_share_gbp": (round(max(0.0, round(total, 2) - WALLET_INITIAL_GBP) * CHASE_SHARE_PCT / 100, 2)
                            if complete else None),
        "complete": complete,
        "fx_at": max(rate_times) if rate_times else None,
        "source": "OANDA mid, last complete 5-minute candle",
    }


# ---------------------------------------------------------------------------
# Inter-book transfer rate check (2026-12-23): the broker's implied conversion
# rate vs OANDA's daily close for that date. |diff| <= 1% -> "ok", else "check".
# ---------------------------------------------------------------------------

TRANSFER_RATE_TOLERANCE_PCT = 1.0
_xfer_fx_cache: dict = {}


def check_transfer_rates(transfers: list[dict]) -> list[dict]:
    from datetime import date as _date
    from src.services.oanda_service import get_daily_close
    for t in transfers:
        t.update(market_rate=None, diff_pct=None, rate_status="unknown")
        if not t.get("instrument") or not t.get("rate"):
            continue
        key = (t["instrument"], t["date"])
        if key not in _xfer_fx_cache:
            _xfer_fx_cache[key] = get_daily_close(_date.fromisoformat(t["date"]), t["instrument"])
        m = _xfer_fx_cache[key]
        if not m:
            _xfer_fx_cache.pop(key, None)        # retry next time
            continue
        diff = (t["rate"] / m["rate"] - 1) * 100
        t.update(market_rate=m["rate"], diff_pct=diff,
                 rate_status="ok" if abs(diff) <= TRANSFER_RATE_TOLERANCE_PCT else "check")
    return transfers
