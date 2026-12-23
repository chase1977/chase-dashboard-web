# backend/src/services/gtx_engine.py
"""
GlobalGTX reconciliation engine — stateless replay of daily statements.

Input : ordered list of parsed statements (see gtx_parser.parse_statement)
        + settings dict.
Output: summary KPIs, open lots, closed lots, per-night swap ledger,
        daily reconciliation log.

Broker rules (verified 29-09-2026 against CSV + 7 statements, exact to 1e-8):
  fee   = qty * fee_per_unit            (charged on open AND on close)
          or, fee_mode "pct_notional" (EUR/GBP books, 2026-10-14):
          qty * fill price * fee_pct% (25bps each way)
  swap  = qty * price * rate% / day_count, x3 on Friday
          charged if lot open at swap cutoff (17:00) that day
  gross = (close - open) * qty * side
  price_scale (2026-11-27): instruments quoted in a sub-unit (UK equities in
          GBX pence, broker "Cross_price: 0.01") — every money amount from a
          price (gross, open P/L, % fee, swap) is × price_scale. GBP book 0.01.
  late-booked opens (2026-12-22): a lot that first appears in the Open
          Position Report after the previous statement, opened after it but
          with NO Trades Report row (ENERGY VAULT 37,900 opened 17-12 18:33,
          shown first on 18-12, in no Trades Report): the broker takes its
          opening fee from the BALANCE on the day it first appears, not
          through "Today's realized P/L" (18-12: balance −1,987.50, realised
          −92.49, fee 1,895.00). Booked balance-only, noted in the recon log;
          the lot keeps the fee for its booked net.
  min_fee_per_order (2026-11-27): broker "Fee: [Min Fee adj equity]" — an
          ORDER whose fees total less than the minimum is topped up to it
          (USD $50: AMBARELLA 500 buy 17-11 = 25 + 25 adj). An order = all
          Trades Report rows of one instrument / side / timestamp; an opening
          order's fee is the fee on its FULL quantity, incl. any part closed
          the same day (10-11 CLOROX buy 2,000, 1,500 sold same day = $100).
Broker keeps full precision; statement DISPLAYS truncated 2dp.

Broker trade corrections (2026-10-14): the broker can re-book a closed trade
after the statement showed it (CHIPOTLE 08-10: closed at 32.521965 = +8,842.47
on the statement, re-booked at 31.52197 = +3,842.50; the −4,999.975 came off
the 09-10 balance but NOT through "Today's realized P/L"). Settings
"trade_corrections" [{instrument, open_dt, close_px, booked, note}] re-price
that lot on the booked date: its gross becomes the corrected one and the
delta is booked as a correction (balance only) — never as a withdrawal.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING

DEFAULT_SETTINGS = {
    "fee_per_unit": 0.05,
    # Fee model (2026-10-14): "per_unit" = qty × fee_per_unit (USD book,
    # broker "Order per lot"); "pct_notional" = qty × fill price × fee_pct%
    # (EUR/GBP books, broker "Order volume %", 0.25% each way).
    "fee_mode": "per_unit",
    "fee_pct": 0.25,
    "swap_rate_long_pct": 8.45145,
    "swap_rate_short_pct": 8.45145,      # UNVERIFIED — no short data yet
    "short_rate_verified": False,
    "day_count": 360,
    "swap_cutoff_hour": 17,              # fallback only when swap_cutoff_tz is None
    # Swap run (Ben, 06-11-2026): 18:00 AST = 22:00 London "at this time of
    # year". Statement / CSV times are a fixed UTC−4 clock, so the run shows
    # as 17:00 while the UK is on BST and 18:00 on GMT (CSV swap rows: 17:00
    # to 23-10, 18:00 from 26-10-2026). Lots open at the run are charged.
    "swap_cutoff_tz": "Europe/London",
    "swap_cutoff_local": "22:00",
    "statement_utc_offset_h": -4,
    "friday_multiplier": 3,
    "margin_pct": 50.0,
    "tolerance": 0.01,
    # Effective-dated swap rate changes (2026-09-30): broker moved the rate
    # from 8.45145% to 7.9% (4.0 + base 3.9) on 29-09-2026. Each entry
    # {"from": "YYYY-MM-DD", "long_pct": x, "short_pct": y} applies from that
    # date on; dates before the first entry use swap_rate_long/short_pct.
    # Changing the flat rate instead would re-price all history.
    "swap_rate_schedule": [],
    # Per-currency book overrides (2026-10-13, see gtx_books.py): the values
    # above are the USD book; {"EUR": {...}, "GBP": {...}} override them for
    # other sub-accounts (fee_per_unit, swap rates, schedule, verified).
    "books": {},
    # Broker re-bookings of closed trades — see module docstring. None = use
    # the book's known corrections (gtx_books.BOOK_CORRECTIONS).
    "trade_corrections": None,
    # Per-instrument terms that differ from the book (2026-10-16), e.g.
    # {"ABIVAX (CFD)": {"fee_per_unit": 0.06, "swap_long_pct": 0.0}}. Keys:
    # fee_mode / fee_per_unit / fee_pct / swap_long_pct / swap_short_pct.
    # A fixed swap rate is outside the book's dated schedule and inference.
    # None = the book's known terms (gtx_books.BOOK_INSTRUMENT_TERMS).
    "instrument_terms": None,
    # Sub-unit quoting (GBX = 0.01 GBP) and minimum fee per order — see module
    # docstring. Book defaults in gtx_books.BOOK_DEFAULTS; instrument_terms
    # may override price_scale per instrument.
    "price_scale": 1.0,
    "min_fee_per_order": 50.0,
}


# ── helpers ──────────────────────────────────────────────────────────
def trunc2(x: float) -> float:
    """Broker display convention: truncate toward zero at 2dp."""
    # round(…, 6) first: strips binary-float noise so e.g. -18,874.5999999
    # truncates to -18,874.60, not -18,874.59 (found on the 29-09 preview).
    d = Decimal(repr(round(abs(x), 6))).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return float(d) if x >= 0 else -float(d)


def swap_rates(s: dict, d: date) -> tuple[float, float]:
    """(long_pct, short_pct) in force on date d — see swap_rate_schedule."""
    long_, short_ = s["swap_rate_long_pct"], s["swap_rate_short_pct"]
    for e in sorted(s.get("swap_rate_schedule") or [], key=lambda e: e["from"]):
        if e["from"] <= d.isoformat():
            long_  = float(e.get("long_pct", long_))
            short_ = float(e.get("short_pct", short_))
    return long_, short_


def inst_terms(s: dict, instrument: str) -> dict:
    """Instrument-specific overrides (instrument_terms), {} if none."""
    return (s.get("instrument_terms") or {}).get(instrument) or {}


def price_scale(s: dict, instrument: str | None = None) -> float:
    """Money per price unit: 1.0, or 0.01 for a GBX (pence) quoted instrument."""
    t = {**s, **inst_terms(s, instrument)} if instrument else s
    return float(t.get("price_scale") or 1.0)


def fee_for(qty: float, price: float, s: dict, instrument: str | None = None) -> float:
    """Broker brokerage fee for one fill (open or close), full precision."""
    t = {**s, **inst_terms(s, instrument)} if instrument else s
    if t.get("fee_mode") == "pct_notional":
        return qty * price * float(t.get("price_scale") or 1.0) * float(t["fee_pct"]) / 100
    return qty * t["fee_per_unit"]


def _fixed_rate(s: dict, lot) -> float | None:
    """Instrument's own swap rate (% p.a.) for this lot's side, else None."""
    t = inst_terms(s, lot.instrument)
    k = "swap_long_pct" if lot.side == 1 else "swap_short_pct"
    return float(t[k]) if k in t else None


def _d(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _cutoff_for(d: date, s: dict) -> datetime:
    """Swap-run instant on statement day d, on the statement's own clock."""
    tz = s.get("swap_cutoff_tz")
    if not tz:
        return _cutoff(d, s["swap_cutoff_hour"])
    hh, mm = (int(x) for x in str(s.get("swap_cutoff_local", "22:00")).split(":"))
    local = datetime(d.year, d.month, d.day, hh, mm, tzinfo=ZoneInfo(tz))
    clock = local.astimezone(timezone(timedelta(hours=float(s.get("statement_utc_offset_h", -4)))))
    return clock.replace(tzinfo=None)


def _cutoff(d: date, hour: int) -> datetime:
    return datetime(d.year, d.month, d.day, hour)


# ── model ────────────────────────────────────────────────────────────
@dataclass
class Lot:
    lot_id: str
    instrument: str
    side: int
    qty: float
    open_px: float
    open_dt: str
    current_px: float | None = None
    close_px: float | None = None
    close_dt: str | None = None
    gross: float = 0.0            # realised gross (closed) — broker profit
    open_fee: float = 0.0
    close_fee: float = 0.0
    swaps: float = 0.0
    swap_ledger: list = field(default_factory=list)
    status: str = "open"
    parent_id: str | None = None  # set on a partial close split off another lot
    correction: dict | None = None    # broker re-booking applied (2026-10-14)
    margin_rate: float | None = None  # from the statement's own per-position Margin (2026-10-06)
    scale: float = 1.0                # price_scale: 0.01 for GBX-quoted (2026-11-27)

    def margin(self, default_pct: float) -> float:
        if self.status != "open" or not self.current_px:
            return 0.0
        if self.margin_rate is not None:          # statement Margin ÷ (qty × px): scale already inside
            return self.qty * self.current_px * self.margin_rate
        return self.qty * self.current_px * self.scale * default_pct / 100

    def unrealised(self) -> float:
        if self.status != "open" or self.current_px is None:
            return 0.0
        return (self.current_px - self.open_px) * self.qty * self.side * self.scale


def _close_fill(lots: dict, lid: str, t: dict, s: dict, splits: list) -> tuple[float, float]:
    """
    Book closing trade t against lot lid — whole or PARTIAL (2026-10-06).

    Whole: the lot itself becomes closed. Partial: the closed quantity is
    split off into its own closed lot ("<lid>#n") carrying its pro-rata share
    of the open fee and of the swaps paid so far (fee per unit and swap per
    unit are identical for every unit of a lot, so the split is exact); the
    parent keeps the remaining quantity open. Returns (gross, close_fee).
    """
    lot = lots[lid]
    q = t["qty"]
    fee = fee_for(q, t["price"], s, lot.instrument)
    gross = (t["price"] - lot.open_px) * q * lot.side * lot.scale
    if abs(q - lot.qty) < 1e-9:
        lot.status, lot.close_px, lot.close_dt = "closed", t["price"], t["dt"]
        lot.gross, lot.close_fee, lot.current_px = gross, fee, None
        return gross, fee
    f = q / lot.qty
    k = 1 + sum(1 for x in list(lots) + [c.lot_id for c in splits] if x.startswith(lid + "#"))
    child = Lot(f"{lid}#{k}", lot.instrument, lot.side, q, lot.open_px, lot.open_dt,
                close_px=t["price"], close_dt=t["dt"], gross=gross,
                open_fee=lot.open_fee * f, close_fee=fee, swaps=lot.swaps * f,
                swap_ledger=[{**e, "amount": e["amount"] * f} for e in lot.swap_ledger],
                status="closed", parent_id=lid, correction=lot.correction, scale=lot.scale)
    lot.qty -= q
    lot.open_fee -= child.open_fee
    lot.swaps -= child.swaps
    lot.swap_ledger = [{**e, "amount": e["amount"] * (1 - f)} for e in lot.swap_ledger]
    splits.append(child)
    return gross, fee


def _allocate_close(t: dict, pool: list, need: dict, lots: dict) -> list | None:
    """
    Split ONE closing trade across the open lots it closed — every case
    (2026-11-12, after EV sell 100,000 on 11-11 closed 7 lots at once):
      · one lot, whole or partly              · several lots, all whole
      · several lots whole + one lot partly   · lots with equal / different prices
    Candidates: any subset of the lots that left the Open Position Report today
    (each at the qty that left: need), optionally plus ONE lot taken partly for
    the remainder. Ranked by how exactly the pieces reproduce the broker's
    profit for the trade, then fewest pieces, then oldest lots first (FIFO).
    Returns [(lot_id, qty), ...] or None. More than 16 candidate lots: FIFO.
    """
    q, px, prof = t["qty"], t["price"], t["profit"]
    pool = sorted(pool, key=lambda k: (lots[k].open_dt, k))
    if not pool or sum(need[k] for k in pool) < q - 1e-6:
        return None
    piece = lambda k, x: (px - lots[k].open_px) * x * lots[k].side * lots[k].scale
    if len(pool) > 16:                                   # FIFO fallback
        out, left = [], q
        for k in pool:
            x = min(need[k], left)
            if x > 1e-9:
                out.append((k, x)); left -= x
            if left <= 1e-6:
                return out
        return None
    best = None
    n = len(pool)
    for mask in range(1 << n):
        full = [pool[b] for b in range(n) if mask >> b & 1]
        rest = q - sum(need[k] for k in full)
        if rest < -1e-6:
            continue
        options = []
        if abs(rest) <= 1e-6:
            if full:
                options.append([(k, need[k]) for k in full])
        else:                                            # one more lot, taken partly
            options += [[*((k, need[k]) for k in full), (m, rest)]
                        for m in pool if m not in full and need[m] > rest + 1e-6]
        for opt in options:
            err = abs(sum(piece(k, x) for k, x in opt) - prof)
            rank = (round(err, 4), len(opt), sum(pool.index(k) for k, _ in opt))
            if best is None or rank < best[0]:
                best = (rank, opt)
    return best[1] if best else None


def _lot_id(instrument: str, open_dt: str, open_px: float) -> str:
    """
    Lot identity = instrument + open time + open price (2026-11-09). One order
    can fill as several lots at the SAME timestamp and different prices
    (06-11: ABIVAX 1,000 @ 86.50 + 1,000 @ 85.753, both 17:02:54.400) —
    keyed on time alone they collapsed into one lot (one fee, wrong open P/L
    and margin, and a false "rate change" to 10.15%).
    """
    return f"{instrument}|{open_dt}|{float(open_px):.10g}"


def _same_open(a: str, b: str) -> bool:
    """Open timestamps equal to the minute ("2026-10-05 13:43" ≡ "2026-10-05T13:43:59.145")."""
    return (a or "").replace(" ", "T")[:16] == (b or "").replace(" ", "T")[:16]


# ── engine ───────────────────────────────────────────────────────────
def replay(statements: list[dict], settings: dict | None = None) -> dict:
    """
    statements: [{"date": "YYYY-MM-DD", "account": {...},
                  "open_positions": [...], "trades": [...]}, ...]
    """
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    stmts = sorted(statements, key=lambda x: x["date"])
    lots: dict[str, Lot] = {}
    log: list[dict] = []
    cash_events: list[dict] = []
    engine_bal = None
    prev_stmt_bal = None
    prev_date = None
    cur_long, cur_short = float(s["swap_rate_long_pct"]), float(s["swap_rate_short_pct"])
    sched = sorted(s.get("swap_rate_schedule") or [], key=lambda e: e["from"])
    corrections = list(s.get("trade_corrections") or [])
    reprices = [c for c in corrections if c.get("kind", "reprice") == "reprice"]
    missing = [c for c in corrections if c.get("kind") == "missing_close"]
    # fee_override (2026-11-18): one lot's OPEN fill charged at a different
    # per-unit fee than its instrument's terms, e.g. AMBARELLA 500 @ 52.696
    # (17-11) at $0.10 while every other AMBARELLA fill is $0.05.
    # {kind, instrument, open_dt, open_px, fee_per_unit, stmt_date, note}
    fee_ovr = [c for c in corrections if c.get("kind") == "fee_override"]
    # skip_swap (2026-12-23): broker charged NO swap on one lot for one night
    # (CHOICE HOTELS 2,950 @ 114.94783, opened 21-12 17:07 — no swap that night,
    # swap charged normally from 22-12). {kind, instrument, open_dt, open_px, date, note}
    skip_sw = [c for c in corrections if c.get("kind") == "skip_swap"]

    def _open_fee(qty: float, px: float, inst: str, odt: str) -> tuple[float, dict | None]:
        c = next((c for c in fee_ovr if c.get("instrument") == inst and _same_open(c.get("open_dt"), odt)
                  and abs(float(c.get("open_px") or 0) - float(px)) < 1e-9), None)
        if c is None:
            return fee_for(qty, px, s, inst), None
        return qty * float(c["fee_per_unit"]), c

    def _mark_fee(lot: "Lot", c: dict | None, notes: list) -> None:
        if c is None:
            return
        lot.correction = {"kind": "fee_override", "fee_per_unit": float(c["fee_per_unit"]),
                          "standard_fee": fee_for(lot.qty, lot.open_px, s, lot.instrument),
                          "note": c.get("note") or ""}
        notes.append(f"Fee override: {lot.instrument} {lot.qty:,.0f} @ {lot.open_px:g} opened at "
                     f"${float(c['fee_per_unit']):g}/unit (fee {lot.open_fee:,.2f})")
    pending: list[dict] = []                 # missing-close deltas waiting for their balance day

    for st in stmts:
        d = date.fromisoformat(st["date"])
        acct = st["account"]
        warnings: list[str] = []
        fee_notes: list[str] = []
        late_fees = 0.0                       # late-booked opens: balance only (see docstring)
        fees_today = swaps_today = gross_today = 0.0
        swap_base = 0.0                       # Σ qty*price*mult for implied rate

        # gap check (weekday missing between statements)
        if prev_date is not None:
            gap = [x for x in range(1, (d - prev_date).days)
                   if date.fromordinal(prev_date.toordinal() + x).weekday() < 5]
            if gap:
                warnings.append(f"{len(gap)} weekday statement(s) missing before this date")

        # 1. opens — lots in Open Position Report not yet known
        today_ids = set()
        for p in st["open_positions"]:
            lid = _lot_id(p["instrument"], p["open_dt"], p["open_px"])
            today_ids.add(lid)
            if lid not in lots:
                # opened today and partly closed today: open at the traded qty, the
                # partial close is matched in step 2
                opened = next((t["qty"] for t in st["trades"]
                               if _lot_id(t["instrument"], t["dt"], t["price"]) == lid and abs(t["profit"]) < 1e-9), None)
                qty0 = opened if opened and opened > p["qty"] else p["qty"]
                fee, fo = _open_fee(qty0, p["open_px"], p["instrument"], p["open_dt"])
                lots[lid] = Lot(lid, p["instrument"], p["side"], qty0,
                                p["open_px"], p["open_dt"], open_fee=fee,
                                scale=price_scale(s, p["instrument"]))
                _mark_fee(lots[lid], fo, fee_notes)
                od = _d(p["open_dt"]).date()
                has_row = any(_lot_id(t["instrument"], t["dt"], t["price"]) == lid for t in st["trades"])
                if od == d:
                    fees_today -= fee
                elif prev_date is not None and od >= prev_date and not has_row:
                    late_fees += fee
                    fee_notes.append(f"Late-booked open: {p['instrument']} {qty0:,.0f} @ {p['open_px']:g} opened "
                                     f"{p['open_dt'][:16].replace('T', ' ')}, in no Trades Report — opening fee "
                                     f"{fee:,.2f} taken from the balance, not realised")
                else:
                    warnings.append(f"Lot {p['instrument']} opened {p['open_dt'][:10]} first seen today")
            lots[lid].current_px = p["current_px"]
            # margin rate differs per instrument (e.g. 50% Energy Vault, 30%
            # Chipotle) — take it from the statement's own Margin column
            if p.get("margin") and p["qty"] and p["current_px"]:
                lots[lid].margin_rate = p["margin"] / (p["qty"] * p["current_px"])

        # 2. closes — whole or partial (2026-10-06), incl. intraday round trips.
        # Every open lot needs closing by (its qty − its qty still in today's
        # Open Position Report). Each closing trade is matched to the lot of the
        # same instrument / opposite side with enough qty left to close whose
        # open price best reproduces the broker's own profit for that trade.
        trades = list(st["trades"])
        used = set()
        today_qty: dict[str, float] = {}
        for p in st["open_positions"]:
            lid = _lot_id(p["instrument"], p["open_dt"], p["open_px"])
            today_qty[lid] = today_qty.get(lid, 0.0) + p["qty"]
        for i, t in enumerate(trades):                 # today's opens (profit 0)
            if abs(t["profit"]) >= 1e-9:
                continue
            lid = _lot_id(t["instrument"], t["dt"], t["price"])
            if lid in today_ids:
                used.add(i)                            # still (partly) held — step 1 has it
            elif lid not in lots:                      # opened and fully closed today
                fee, fo = _open_fee(t["qty"], t["price"], t["instrument"], t["dt"])
                lots[lid] = Lot(lid, t["instrument"], t["side"], t["qty"], t["price"], t["dt"], open_fee=fee,
                                scale=price_scale(s, t["instrument"]))
                _mark_fee(lots[lid], fo, fee_notes)
                fees_today -= fee
                used.add(i)
        need = {lid: lot.qty - today_qty.get(lid, 0.0) for lid, lot in lots.items()
                if lot.status == "open" and lot.qty - today_qty.get(lid, 0.0) > 1e-9}
        splits: list = []
        close_pieces: dict[int, list] = {}
        for i, t in sorted(((i, t) for i, t in enumerate(trades) if i not in used), key=lambda x: x[1]["dt"]):
            pool = [lid for lid, nq in need.items() if nq > 1e-9
                    and lots[lid].instrument == t["instrument"] and lots[lid].side == -t["side"]]
            alloc = _allocate_close(t, pool, need, lots)
            if alloc is None:
                warnings.append(f"Unmatched trade {t['instrument']} {t['qty']:,.0f} {t['dt']}")
                continue
            used.add(i)
            close_pieces[i] = []
            for k, q in alloc:                  # every lot stays its own closed record
                need[k] -= q
                n0 = len(splits)
                g, f = _close_fill(lots, k, {**t, "qty": q}, s, splits)
                close_pieces[i].append(splits[-1] if len(splits) > n0 else lots[k])
                gross_today += g
                fees_today -= f
        # 2b. broker MISSING closes (2026-11-10, ABIVAX 09-11): a lot leaves the
        # Open Position Report with no trade and nothing in realised; the broker
        # books the close afterwards (operations CSV). The lot closes TODAY at
        # the corrected price (so open P/L / margin reconcile and the booked
        # day is right); its gross − close fee moves the balance only, on the
        # entry's "booked" date or, if none, the next statement.
        missing_notes: list[str] = []
        for c in missing:
            if c.get("stmt_date") != d.isoformat():
                continue
            lid = next((k for k, nq in need.items() if nq > 1e-9 and lots[k].instrument == c["instrument"]
                        and _same_open(lots[k].open_dt, c["open_dt"])
                        and abs(lots[k].open_px - float(c["open_px"])) < 1e-9), None)
            if lid is None:
                warnings.append(f"Missing-close entry {c['instrument']} @ {c['open_px']} — no unmatched lot today")
                continue
            q, lot0 = need[lid], lots[lid]
            need[lid] = 0.0
            px = float(c["close_px"])
            n_before = len(splits)
            g, f = _close_fill(lots, lid, {"instrument": lot0.instrument, "side": -lot0.side, "qty": q, "price": px,
                                           "dt": c.get("close_dt") or lot0.open_dt, "profit": (px - lot0.open_px) * q * lot0.side * lot0.scale},
                               s, splits)
            closed_lot = splits[-1] if len(splits) > n_before else lots[lid]
            closed_lot.correction = {"kind": "missing_close", "booked": c.get("booked"), "original_close_px": None,
                                     "original_gross": 0.0, "delta": g - f, "gross_delta": g, "note": c.get("note", "")}
            pending.append({"after": d.isoformat(), "booked": c.get("booked"), "delta": g - f,
                            "label": f"{lot0.instrument} {q:,.0f} @ {lot0.open_px:g} → {px:g}"})
            missing_notes.append(f"Broker missing close: {lot0.instrument} {q:,.0f} @ {lot0.open_px:g} closed at {px:g} "
                                 f"(gross {g:+,.2f}, fee {f:,.2f}) — balance moves "
                                 f"{'on ' + c['booked'] if c.get('booked') else 'on the next statement'}")
        for c in splits:
            lots[c.lot_id] = c

        # 2c. minimum fee per order (broker "Min Fee adj equity", 2026-11-27).
        # Order = Trades Report rows of one instrument / side / timestamp.
        # Opening order: fee on its full qty = open fee of each lot it opened
        # PLUS the open fee already moved to pieces of it closed today (10-11
        # CLOROX buy 2,000: 1,500 sold the same afternoon -> $100, no top-up).
        # Closing order: the close fees of every piece it closed.
        min_fee = float(s.get("min_fee_per_order") or 0.0)
        if min_fee > 0:
            orders: dict[tuple, dict] = {}
            for i, t in enumerate(trades):
                if i in close_pieces:
                    o = orders.setdefault(("C", t["instrument"], t["side"], t["dt"]),
                                          {"pieces": [], "attr": "close_fee", "qty": 0.0})
                    o["pieces"] += close_pieces[i]
                elif abs(t["profit"]) < 1e-9:
                    lid = _lot_id(t["instrument"], t["dt"], t["price"])
                    if lid not in lots or _d(lots[lid].open_dt).date() != d:
                        continue
                    o = orders.setdefault(("O", t["instrument"], t["side"], t["dt"]),
                                          {"pieces": [], "attr": "open_fee", "qty": 0.0})
                    o["pieces"] += [l for l in lots.values() if l.lot_id == lid or l.parent_id == lid]
                else:
                    continue
                o["qty"] += t["qty"]
            for (_, inst, _, _), o in orders.items():
                paid = sum(getattr(x, o["attr"]) for x in o["pieces"])
                if 1e-9 < paid < min_fee - 1e-9:
                    adj = min_fee - paid
                    tgt = o["pieces"][0]
                    setattr(tgt, o["attr"], getattr(tgt, o["attr"]) + adj)
                    fees_today -= adj
                    fee_notes.append(f"Minimum fee: {inst} {o['qty']:,.0f} order fee {paid:,.2f} "
                                     f"topped up to {min_fee:,.2f} (+{adj:,.2f})")
        for lid, nq in need.items():
            if nq > 1e-9:
                warnings.append(f"Lot {lots[lid].instrument} {nq:,.0f} closed but no matching close in Trades Report")

        # 3. broker trade corrections booked today (balance only, not realised)
        corr_today = -late_fees               # late-booked opening fees: balance only
        corr_notes: list[str] = list(missing_notes) + fee_notes
        for p in [p for p in pending if (p["booked"] == d.isoformat()) or (not p["booked"] and p["after"] < d.isoformat())]:
            corr_today += p["delta"]
            corr_notes.append(f"Broker missing close booked: {p['label']} ({p['delta']:+,.2f})")
            pending.remove(p)
        for c in reprices:
            if c.get("booked") != d.isoformat():
                continue
            lot = next((l for l in lots.values() if l.status == "closed" and l.correction is None
                        and l.instrument == c["instrument"] and _same_open(l.open_dt, c["open_dt"])), None)
            if lot is None:
                warnings.append(f"Correction for {c['instrument']} opened {c['open_dt']} — no closed lot found")
                continue
            new_px = float(c["close_px"])
            delta = (new_px - lot.close_px) * lot.qty * lot.side * lot.scale
            lot.correction = {"booked": c["booked"], "original_close_px": lot.close_px,
                              "original_gross": lot.gross, "delta": delta, "note": c.get("note", "")}
            lot.close_px, lot.gross = new_px, lot.gross + delta
            corr_today += delta
            corr_notes.append(f"Broker correction: {lot.instrument} close {lot.correction['original_close_px']:g} → "
                              f"{new_px:g} ({delta:+,.2f})")

        # 4. swaps — lots open at cutoff today
        # Rate in force: carried forward day to day. A dated schedule entry
        # (Settings) sets it explicitly; otherwise, if today's statement
        # doesn't reconcile at the carried rate, the new rate is INFERRED
        # from the statement itself (fees + closed gross are exact, so the
        # swap is the only unknown) — no operations CSV needed. 2026-09-30.
        for e in sched:
            if (prev_date is None or e["from"] > prev_date.isoformat()) and e["from"] <= d.isoformat():
                cur_long  = float(e.get("long_pct", cur_long))
                cur_short = float(e.get("short_pct", cur_short))
        cut = _cutoff_for(d, s)
        mult = s["friday_multiplier"] if d.weekday() == 4 else 1
        charged = []                                   # (lot, price, estimated)
        for lot in lots.values():
            if any(c.get("date") == d.isoformat() and c.get("instrument") == lot.instrument
                   and _same_open(c.get("open_dt"), lot.open_dt)
                   and abs(float(c.get("open_px") or 0) - lot.open_px) < 1e-9 for c in skip_sw):
                corr_notes.append(f"No swap: {lot.instrument} {lot.qty:,.0f} @ {lot.open_px:g} "
                                  f"not charged by the broker on {d.isoformat()}")
                continue
            if _d(lot.open_dt) > cut:
                continue
            if lot.close_dt and _d(lot.close_dt) <= cut:
                continue
            if lot.close_dt and _d(lot.close_dt).date() < d:
                continue
            px = lot.current_px if lot.status == "open" else lot.close_px
            est = lot.status != "open"
            if est:
                warnings.append(f"{lot.instrument} closed after cutoff — swap price estimated from close")
            charged.append((lot, px, est))
            if _fixed_rate(s, lot) is None:            # implied / inferred rate: book-rate lots only
                swap_base += lot.qty * px * lot.scale * mult

        def lot_rate(lot, r_long: float, r_short: float) -> float:
            fx = _fixed_rate(s, lot)
            return fx if fx is not None else (r_long if lot.side == 1 else r_short)

        def swaps_at(r_long: float, r_short: float) -> list[float]:
            return [-lot.qty * px * lot.scale * lot_rate(lot, r_long, r_short) / 100 / s["day_count"] * mult
                    for lot, px, _ in charged]

        stmt_bal, stmt_real = acct["balance"], acct["today_realised"]

        def reconciles(r_long: float, r_short: float) -> bool:
            real = fees_today + gross_today + sum(swaps_at(r_long, r_short))
            if trunc2(real) != stmt_real:
                return False
            return prev_stmt_bal is None or trunc2(engine_bal + real + corr_today) == stmt_bal

        rate_inferred = False
        # Infer only when the swap is the ONLY unknown: lots charged, not the
        # first statement, no warnings (missing weekday / unmatched trade /
        # estimated price would all be absorbed into a wrong rate), one side.
        if charged and prev_stmt_bal is not None and not warnings \
                and not reconciles(cur_long, cur_short):
            sides = {lot.side for lot, _, _ in charged if _fixed_rate(s, lot) is None}
            if len(sides) == 1:
                side  = sides.pop()
                carry = cur_long if side == 1 else cur_short
                # swap magnitude from the balance move (statement truncates, so mid-point −0.005)
                s_est = engine_bal + fees_today + gross_today + corr_today - stmt_bal - 0.005
                r_est = s_est * s["day_count"] * 100 / swap_base if swap_base else 0.0
                found = None
                if 0 < r_est < max(3 * carry, 1.0):
                    # simplest rate (fewest decimals) that reconciles exactly
                    for k in range(0, 6):
                        step = 10 ** -k
                        mid = round(r_est / step) * step
                        for c in (mid, mid - step, mid + step):
                            c = round(c, k)
                            if c <= 0:
                                continue
                            rl, rs = (c, cur_short) if side == 1 else (cur_long, c)
                            if reconciles(rl, rs):
                                found = c
                                break
                        if found is not None:
                            break
                if found is not None:
                    warnings.append(f"Swap rate changed {carry:g}% → {found:g}% "
                                    f"({'long' if side == 1 else 'short'}) — inferred from this statement")
                    mirror = not s.get("short_rate_verified")
                    if side == 1:
                        cur_long = found
                        cur_short = found if mirror else cur_short
                    else:
                        cur_short = found
                    rate_inferred = True

        for (lot, px, est), amt in zip(charged, swaps_at(cur_long, cur_short)):
            rate = lot_rate(lot, cur_long, cur_short)
            lot.swaps += amt
            lot.swap_ledger.append({"date": d.isoformat(), "price": px, "mult": mult,
                                    "rate_pct": rate, "amount": amt, "estimated": est})
            swaps_today += amt

        # 5. reconciliation
        eng_realised = fees_today + swaps_today + gross_today
        cash = 0.0
        if prev_stmt_bal is None:
            cash = stmt_bal - stmt_real                    # opening capital
            engine_bal = 0.0
        else:
            cash = stmt_bal - prev_stmt_bal - stmt_real - corr_today
            # <= (not <): a ±0.01 gap is the two displayed-2dp figures
            # (balances vs today's realised) each being truncated.
            if abs(cash) <= s["tolerance"] + 1e-9:
                cash = 0.0
            else:
                # Cash moves are exact 2dp amounts, but the figure above comes
                # from two TRUNCATED displays and can be a cent out (EUR 13-10:
                # +22,347.36 shown vs +22,347.37 transferred). Use the smallest
                # 2dp amount that lands the full-precision engine balance on
                # the statement balance. 2026-10-14.
                base = stmt_bal - engine_bal - eng_realised - corr_today
                exact = float(Decimal(repr(round(base, 6))).quantize(Decimal("0.01"), rounding=ROUND_CEILING))
                if abs(exact - cash) <= 0.02 and trunc2(engine_bal + eng_realised + exact) == stmt_bal:
                    cash = exact
        if cash:
            cash_events.append({"date": d.isoformat(), "amount": cash,
                                "type": "deposit" if cash > 0 else "withdrawal",
                                "opening": prev_stmt_bal is None})
        engine_bal += cash + eng_realised + corr_today
        open_pl = sum(l.unrealised() for l in lots.values())
        margin = sum(l.margin(s["margin_pct"])
                     for l in lots.values() if l.status == "open" and l.current_px)
        # swap left after fees, gross and fixed-rate instruments → book rate
        fixed_sw = sum(a for (lot, _, _), a in zip(charged, swaps_at(cur_long, cur_short))
                       if _fixed_rate(s, lot) is not None)
        implied_swap = stmt_real - gross_today - fees_today - fixed_sw
        implied_rate = (-implied_swap * s["day_count"] * 100 / swap_base) if swap_base else None

        checks = {
            "balance": trunc2(engine_bal) == stmt_bal,
            "realised": trunc2(eng_realised) == stmt_real,
            "open_pl": trunc2(open_pl) == acct["open_pl"],
            "margin": round(margin, 2) == acct["margin_req"],
        }
        log.append({
            "date": d.isoformat(),
            "stmt_balance": stmt_bal, "engine_balance": engine_bal,
            "balance_diff": trunc2(engine_bal) - stmt_bal,
            "stmt_realised": stmt_real, "engine_realised": eng_realised,
            "fees": fees_today, "swaps": swaps_today, "gross_closed": gross_today,
            "cash_flow": cash, "correction": corr_today, "corrections": corr_notes,
            "stmt_open_pl": acct["open_pl"], "engine_open_pl": open_pl,
            "stmt_margin": acct["margin_req"], "engine_margin": margin,
            "implied_swap": implied_swap, "implied_rate_pct": implied_rate,
            "model_rate_pct": cur_long, "model_short_rate_pct": cur_short,
            "rate_inferred": rate_inferred,
            "checks": checks, "ok": all(checks.values()), "warnings": warnings,
        })
        prev_stmt_bal, prev_date = stmt_bal, d

    return _build_output(lots, log, cash_events, s)


def _build_output(lots, log, cash_events, s) -> dict:
    open_l = [l for l in lots.values() if l.status == "open"]
    closed = [l for l in lots.values() if l.status == "closed"]
    last = log[-1] if log else None

    starting = sum(c["amount"] for c in cash_events)
    balance = last["stmt_balance"] if last else 0.0
    open_pl = sum(l.unrealised() for l in open_l)
    fees_open = sum(l.open_fee for l in lots.values())
    fees_close = sum(l.close_fee for l in closed)
    sw_closed = sum(l.swaps for l in closed)
    sw_open = sum(l.swaps for l in open_l)
    wins = [l.gross for l in closed if l.gross > 0]
    losses = [l.gross for l in closed if l.gross <= 0]
    gross_real = sum(wins) + sum(losses)
    total_fees = fees_open + fees_close
    total_swaps = sw_closed + sw_open                       # negative
    net_realised_closed = gross_real - sum(l.open_fee + l.close_fee for l in closed) + sw_closed

    # A lot is "partial" when it was split by a partial close: the closed piece
    # (parent_id set) and the lot it came from (open remainder or last piece).
    parents = {l.parent_id for l in lots.values() if l.parent_id}
    is_partial = lambda l: bool(l.parent_id) or l.lot_id in parents

    def lot_row(l: Lot) -> dict:
        r = asdict(l)
        r["partial"] = is_partial(l)
        r["days_held"] = len(l.swap_ledger)
        r["unrealised"] = l.unrealised()
        if l.status == "open":
            r["est_close_fee"] = fee_for(l.qty, l.current_px or l.open_px, s, l.instrument)
            r["net_if_closed"] = r["unrealised"] - l.open_fee - r["est_close_fee"] + l.swaps
            r["margin"] = l.margin(s["margin_pct"])
        else:
            r["net"] = l.gross - l.open_fee - l.close_fee + l.swaps
        return r

    summary = {
        "starting_balance": starting,
        "current_balance": balance,
        "open_pl": open_pl,
        "current_equity": balance + open_pl,
        "total_profit": sum(wins),
        "total_loss": sum(losses),
        "gross_realised": gross_real,
        "win_rate": (len(wins) / len(closed) * 100) if closed else None,
        "n_closed": len(closed), "n_open": len(open_l),
        "fees_total": total_fees, "fees_open": fees_open, "fees_close": fees_close,
        "swaps_total": -total_swaps, "swaps_closed": -sw_closed, "swaps_open": -sw_open,
        "total_costs": total_fees - total_swaps,
        "net_realised_closed": net_realised_closed,
        "corrections_total": sum((l.correction or {}).get("gross_delta", (l.correction or {}).get("delta", 0.0))
                                 for l in closed),
        "running_realised": balance - starting,        # all realised incl. costs on open lots
        "net_pl_total": balance + open_pl - starting,
        "recon_ok": all(x["ok"] for x in log) if log else None,
        "last_statement": last["date"] if last else None,
        "current_swap_rate_long_pct": last["model_rate_pct"] if last else s["swap_rate_long_pct"],
        "rate_changes": [{"date": x["date"], "rate_pct": x["model_rate_pct"]}
                         for x in log if x.get("rate_inferred")],
        "last_implied_rate_pct": next((x["implied_rate_pct"] for x in reversed(log)
                                       if x["implied_rate_pct"] is not None), None),
    }
    # Booked P/L per close day (2026-10-26) — every lot (or partial piece)
    # closed that statement day, fully costed: gross − open fee − close fee
    # + swaps (− = paid). "net" is full precision; "net_display" is the
    # broker-convention 2dp (truncated) figure to record in the daily feed
    # (INVESTGTX). A broker re-booking (trade_corrections) is reflected in
    # the day the trade CLOSED, so the booked figure is the corrected one.
    by_day: dict[str, dict] = {}
    for l in sorted(closed, key=lambda l: l.close_dt):
        d = l.close_dt[:10]
        b = by_day.setdefault(d, {"date": d, "n": 0, "gross": 0.0, "fees": 0.0, "swaps": 0.0, "net": 0.0, "trades": []})
        net = l.gross - l.open_fee - l.close_fee + l.swaps
        b["n"] += 1
        b["gross"] += l.gross
        b["fees"] += l.open_fee + l.close_fee
        b["swaps"] += l.swaps
        b["net"] += net
        b["trades"].append({"lot_id": l.lot_id, "instrument": l.instrument, "side": l.side, "qty": l.qty,
                            "open_dt": l.open_dt, "open_px": l.open_px, "close_dt": l.close_dt,
                            "close_px": l.close_px, "gross": l.gross, "fees": l.open_fee + l.close_fee,
                            "swaps": l.swaps, "net": net, "corrected": l.correction is not None,
                            "partial": is_partial(l)})
    booked = []
    for d in sorted(by_day):
        b = by_day[d]
        b["net_display"] = trunc2(b["net"])
        booked.append(b)
    for r in log:
        b = by_day.get(r["date"])
        r["booked_net"] = b["net"] if b else 0.0
        r["booked_n"] = b["n"] if b else 0
    summary["booked_days"] = len(booked)
    summary["booked_net_total"] = sum(b["net"] for b in booked)

    return {
        "summary": summary,
        "booked": booked,
        "open_positions": sorted((lot_row(l) for l in open_l), key=lambda r: r["open_dt"]),
        "closed_positions": sorted((lot_row(l) for l in closed), key=lambda r: r["close_dt"], reverse=True),
        "recon_log": log,
        "cash_events": cash_events,
        "settings": s,
    }
