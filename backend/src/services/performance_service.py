# backend/src/services/performance_service.py
"""
Performance engine — daily Chase economic value + capital flows per strategy,
rolled up to pod and portfolio, with chain-linked time-weighted returns.

Why (15-12-2026 P&L reconciliation audit, Nish): every performance figure
(TWR "Performance", 1D/7D/30D, equity curve, Fund Ledger TWR / Current AUM /
Total P&L) used to come from the Darwinex-only tables (balance_history,
user_accounts_equity, user_pfees_estimation) — frozen at 28-07-2026, and the
pfees read was silently capped at 1,000 rows. This engine rebuilds them from
each strategy's OWN recorded data, read-only, with no new tables.

Per strategy, one value per day (V) and the capital that moved in/out that
day (F, + = into the strategy):

  Source (same aggregators the KPI cards use)       V on day d                         F
  ------------------------------------------------  ---------------------------------  ----------------------------------
  AXIA / IG / daily Data Feed (daily equity rows)   watermark-adjusted latest equity   flagged Initial/Add-On rows, else
                                                    on or before d                     manual ledger inbound, else the
                                                                                       first entry (== card baseline);
                                                                                       classified Strategy->Wallet legs out
  Monthly statements (12-FLAGS, ASLAN LABS, ...)    watermark-adjusted latest          ledger inbound, else manual
                                                    ending_balance_gbp on or before d  initial_investment at date_created
  Closed Darwinex (internal_transfers)              account equity (user_accounts_     Wallet<->account legs
                                                    equity), 0 after the closing leg
  Closed manual (e.g. NEWS-01)                      cost until the closing leg, then 0  ledger in; card banked out
  Active, no performance data yet                   capital invested (at par)          ledger inbound / date_created

Before a strategy's first observation V = capital put in so far (cost).
Identities guaranteed by construction (and checked by Chase-Audit/audit.py):
  V on the reference date            == the strategy card's Current Equity
  Σ daily P&L (V_d − V_d−1 − F_d)     == the strategy card's Total P&L
  pod / portfolio V and F            == Σ of their strategies

Daily return (Modified Dietz, inflows at start of day, outflows at end):
    r_d = (V_d − V_{d−1} − F_d) / (V_{d−1} + max(F_d, 0))      (0 when the denominator ≤ 0)
TWR = Π(1 + r_d) − 1. 1D / 7D / 30D = the same chain over the last 1 business
day / 7 / 30 calendar days to the reference date (latest data date, or the
as-of date inside sb.as_of_context). Strategy master data (watermark, split,
status) is current, not historical — same known limit as KPI snapshots.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timedelta
from typing import Optional

from src.services import supabase_service as sb


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _d(x) -> str:
    return str(x)[:10]


def _bdays(start: str, end: str) -> list[str]:
    d0 = datetime.fromisoformat(start).date()
    d1 = datetime.fromisoformat(end).date()
    out, d = [], d0
    while d <= d1:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _wm(s: dict, raw: float, baseline: float) -> float:
    return sb._apply_watermark(s, raw, baseline)[0]


class _Series:
    """Step-function value series + dated flows for one strategy."""

    def __init__(self, sid: int, kind: str):
        self.sid = sid
        self.kind = kind
        self.obs: list[tuple[str, float]] = []      # (date, Chase value) observations, sorted
        self.flows: dict[str, float] = {}           # date -> net flow into the strategy
        self.close_date: Optional[str] = None       # V = 0 from this date (closed strategies)

    def add_flow(self, d: str, amt: float) -> None:
        if amt:
            self.flows[_d(d)] = round(self.flows.get(_d(d), 0.0) + float(amt), 2)

    def first_date(self) -> Optional[str]:
        ds = [d for d, _ in self.obs[:1]] + sorted(self.flows)[:1]
        return min(ds) if ds else None

    def values_on(self, grid: list[str]) -> list[float]:
        obs_d = [d for d, _ in self.obs]
        flow_d = sorted(self.flows)
        cum, fi, out = 0.0, 0, []
        for g in grid:
            while fi < len(flow_d) and flow_d[fi] <= g:
                cum += self.flows[flow_d[fi]]
                fi += 1
            if self.close_date and g >= self.close_date:
                out.append(0.0)
                continue
            k = bisect_right(obs_d, g)
            out.append(self.obs[k - 1][1] if k else (cum if cum > 0 else 0.0))
        return out


# ---------------------------------------------------------------------------
# series builders (mirror the KPI aggregators exactly)
# ---------------------------------------------------------------------------

def _equity_source(s: dict) -> Optional[tuple[str, str]]:
    """(clients_table, equity_table) for a daily-equity strategy, else None."""
    if s.get("axia_client_id"):
        return "axia_clients", "axia_daily_equity"
    if s.get("ig_client_id"):
        return "ig_clients", "ig_daily_equity"
    if s.get("data_feed_id"):
        feed = next((f for f in sb._data_feeds_registry() if f["id"] == s["data_feed_id"]), None)
        if feed and feed.get("cadence") == "daily":
            return feed["clients_table"], feed["equity_table"]
    return None


def _client_id(s: dict) -> Optional[str]:
    return s.get("axia_client_id") or s.get("ig_client_id") or s.get("data_feed_client_id")


def _ledger(excluded: set):
    """(inbound, outbound) manual capital_transfers rows keyed by strategy id."""
    inb: dict[int, list] = {}
    outb: dict[int, list] = {}
    for r in sb.list_capital_transfers():
        if r.get("id") in excluded:
            continue
        if r.get("to_type") == "strategy" and r.get("to_id") is not None:
            inb.setdefault(int(r["to_id"]), []).append(r)
        if r.get("from_type") == "strategy" and r.get("from_id") is not None:
            cr, pl = r.get("capital_return_amount"), r.get("profit_loss_amount")
            if cr is None and pl is None:
                continue   # unclassified: not counted as withdrawn anywhere (same rule as the cards)
            outb.setdefault(int(r["from_id"]), []).append(
                {"transfer_date": r["transfer_date"], "amount": float(cr or 0) + float(pl or 0)})
    return inb, outb


def _darwinex_account_map(strategies: list[dict], transfers: list[dict]) -> dict[str, int]:
    """brokerage_account -> user_accounts_equity AccountId, by closest peak equity to capital deployed."""
    series = sb._per_account_equity_series()
    peaks = {aid: max((p["equity"] for p in pts), default=0.0) for aid, pts in series.items()}
    deployed: dict[str, float] = {}
    for t in transfers:
        if t["from_account"] == "Wallet" and t["to_account"] != "Wallet":
            deployed[t["to_account"]] = deployed.get(t["to_account"], 0.0) + float(t["amount"])
    out, used = {}, set()
    for acct in sorted({s["brokerage_account"] for s in strategies if s.get("brokerage_account")},
                       key=lambda a: -deployed.get(a, 0.0)):
        dep = deployed.get(acct, 0.0)
        best = min((aid for aid in peaks if aid not in used and peaks[aid] > 0),
                   key=lambda aid: abs(peaks[aid] / dep - 1) if dep else 1e9, default=None)
        if best is not None and dep and 0.5 <= peaks[best] / dep <= 1.5:
            out[acct] = best
            used.add(best)
    return out


def build_strategy_series(pmap: dict) -> dict[int, _Series]:
    strategies   = pmap["strategies"]
    axia_agg     = pmap.get("_axia_agg") or {}
    fund_agg     = pmap.get("_fund_agg") or {}
    darwinex_agg = pmap.get("_darwinex_agg") or {}
    excluded     = sb._equity_linked_capital_transfer_ids()
    inb, outb    = _ledger(excluded)
    transfers    = sb.list_internal_transfers()
    acct_map     = _darwinex_account_map(strategies, transfers)
    acct_series  = sb._per_account_equity_series()

    out: dict[int, _Series] = {}
    for s in strategies:
        sid    = s["id"]
        status = s.get("status") or "Active"

        # ── closed Darwinex ────────────────────────────────────────────────
        if sid in darwinex_agg and s.get("brokerage_account"):
            acct = s["brokerage_account"]
            ser = _Series(sid, "darwinex_closed")
            out_by_date: dict[str, float] = {}
            for t in transfers:
                if t["to_account"] == acct and t["from_account"] == "Wallet":
                    ser.add_flow(t["transfer_date"], float(t["amount"]))
                elif t["from_account"] == acct and t["to_account"] == "Wallet":
                    ser.add_flow(t["transfer_date"], -float(t["amount"]))
                    k = _d(t["transfer_date"])
                    out_by_date[k] = out_by_date.get(k, 0.0) + float(t["amount"])
            # Closed on the day the bulk of the capital came back. Residual legs
            # after that (e.g. DARWIN-3X's £1,223.26 on 25-08) still count as P&L,
            # but land on a zero base so they can't distort the return chain.
            close = max(out_by_date, key=lambda k: out_by_date[k]) if out_by_date else None
            aid = acct_map.get(acct)
            if aid is not None:
                ser.obs = [(_d(p["date"]), float(p["equity"])) for p in acct_series.get(aid, [])
                           if not close or _d(p["date"]) < close]
            ser.close_date = close
            out[sid] = ser
            continue

        # ── closed manual (ledger-only, e.g. NEWS-01) ──────────────────────
        if sid in darwinex_agg:
            agg = darwinex_agg[sid]
            ser = _Series(sid, "closed_manual")
            legs_in = inb.get(sid, [])
            if legs_in:
                for r in legs_in:
                    ser.add_flow(r["transfer_date"], float(r["amount"]))
            elif agg["baseline"] and s.get("date_created"):
                ser.add_flow(s["date_created"], agg["baseline"])
            legs_out = sorted(outb.get(sid, []), key=lambda r: r["transfer_date"])
            if legs_out:
                close = _d(legs_out[-1]["transfer_date"])
                ser.add_flow(close, -round(agg["baseline"] + agg["pnl"], 2))   # == card banked (gross)
                ser.close_date = close
            out[sid] = ser
            continue

        if status in ("Inactive", "Closed"):
            continue   # capital invested is 0 for these (see _strategy_capital_invested)

        # ── daily equity (AXIA / IG / daily Data Feed) ─────────────────────
        src = _equity_source(s)
        if src and sid in axia_agg:
            agg = axia_agg[sid]
            ser = _Series(sid, "daily_equity")
            cl  = sb._axia_clients_by_id(src[0]).get(_client_id(s))
            raw = agg.get("series") or []
            ser.obs = [(_d(p["date"]), _wm(s, float(p["equity"]), agg["baseline"])) for p in raw]
            flagged = []
            if cl:
                for r in sb._equity_table_rows(src[1]):
                    if (r["client"] == cl["client"] and r["account"] == cl["account"]
                            and r["currency"] == "GBP" and r.get("capital_flow_type") in sb.CAPITAL_FLOW_TYPES):
                        c = r.get("chg_nlv") if r.get("chg_nlv") is not None else r.get("equity")
                        flagged.append((r["trade_date"], float(c or 0)))
            if sum(a for _, a in flagged) > 0:
                for d, a in flagged:
                    ser.add_flow(d, a)
            elif inb.get(sid):
                for r in inb[sid]:
                    ser.add_flow(r["transfer_date"], float(r["amount"]))
            elif raw:
                ser.add_flow(raw[0]["date"], agg["baseline"])
            for r in outb.get(sid, []):
                ser.add_flow(r["transfer_date"], -r["amount"])
            out[sid] = ser
            continue

        # ── monthly statements (12-FLAGS, ASLAN LABS, monthly feeds) ───────
        if sid in fund_agg:
            agg = fund_agg[sid]
            ser = _Series(sid, "monthly_statement")
            ser.obs = [(_d(r["period_end_date"]), _wm(s, float(r["ending_balance_gbp"]), agg["baseline"]))
                       for r in agg.get("series") or [] if r.get("ending_balance_gbp") is not None]
            if inb.get(sid):
                for r in inb[sid]:
                    ser.add_flow(r["transfer_date"], float(r["amount"]))
            else:
                first = min([s.get("date_created") or "9999"] + [d for d, _ in ser.obs[:1]])
                ser.add_flow(first, agg["baseline"])
            for r in outb.get(sid, []):
                ser.add_flow(r["transfer_date"], -r["amount"])
            out[sid] = ser
            continue

        # ── active, no performance data: at par ────────────────────────────
        initial = float(s.get("initial_investment") or 0)
        legs_in = inb.get(sid, [])
        if legs_in or initial:
            ser = _Series(sid, "at_par")
            if legs_in:
                for r in legs_in:
                    ser.add_flow(r["transfer_date"], float(r["amount"]))
            elif s.get("date_created"):
                ser.add_flow(s["date_created"], initial)
            for r in outb.get(sid, []):
                ser.add_flow(r["transfer_date"], -r["amount"])
            out[sid] = ser
    return out


# ---------------------------------------------------------------------------
# entity maths
# ---------------------------------------------------------------------------

class Entity:
    def __init__(self, grid: list[str], values: list[float], flows: list[float]):
        self.grid, self.values, self.flows = grid, values, flows
        self.pnl, self.ret, self.index = [], [], []
        prev, idx = 0.0, 1.0
        for v, f in zip(values, flows):
            p = v - prev - f
            den = prev + max(f, 0.0)
            r = p / den if den > 0 else 0.0
            idx *= (1.0 + r)
            self.pnl.append(p)
            self.ret.append(r)
            self.index.append(idx)
            prev = v

    # -- metrics ----------------------------------------------------------
    def _idx_on_or_before(self, d: str) -> float:
        k = bisect_right(self.grid, d)
        return self.index[k - 1] if k else 1.0

    def twr(self) -> float:
        return round(self.index[-1] - 1.0, 6) if self.index else 0.0

    def period_return(self, days: int) -> float:
        if len(self.grid) < 2:
            return 0.0
        ref = self.grid[-1]
        if days == 1:
            base = self.index[-2]
        else:
            cut = (datetime.fromisoformat(ref) - timedelta(days=days)).date().isoformat()
            base = self._idx_on_or_before(cut)
        return round(self.index[-1] / base - 1.0, 6) if base else 0.0

    def max_drawdown(self) -> float:
        peak, dd = 1.0, 0.0
        for x in self.index:
            peak = max(peak, x)
            dd = min(dd, x / peak - 1.0)
        return round(dd, 6)

    def total_pnl(self) -> float:
        return round(sum(self.pnl), 2)

    def curve(self, days: Optional[int] = None) -> list[dict]:
        pts = list(zip(self.grid, self.values))
        if days is not None and pts:
            cut = (datetime.fromisoformat(self.grid[-1]) - timedelta(days=days)).date().isoformat()
            pts = [p for p in pts if p[0] >= cut]
        # start the curve at the entity's first funded day (no leading zeros)
        first = next((i for i, (_, v) in enumerate(pts) if v), len(pts))
        return [{"timestamp": d, "equity": round(v, 2)} for d, v in pts[first:]]

    def periods(self) -> list[dict]:
        """Sub-periods bounded by external flows (Fund Ledger TWR modal)."""
        out, start = [], None
        for i, (d, f) in enumerate(zip(self.grid, self.flows)):
            if f:
                if start is not None:
                    out.append(self._period(start, i - 1, len(out) + 1))
                start = i
        if start is not None:
            out.append(self._period(start, len(self.grid) - 1, len(out) + 1))
        return out

    def _period(self, i0: int, i1: int, n: int) -> dict:
        prev = self.values[i0 - 1] if i0 > 0 else 0.0
        start_aum = round(prev + self.flows[i0], 2)
        idx0 = self.index[i0 - 1] if i0 > 0 else 1.0
        pr = round(self.index[i1] / idx0 - 1.0, 6) if idx0 else 0.0
        return {
            "period_num":         n,
            "start_date":         self.grid[i0],
            "end_date":           self.grid[i1],
            "start_aum":          start_aum,
            "cash_flow_at_start": round(self.flows[i0], 2),
            "end_aum":            round(self.values[i1], 2),
            "pnl":                round(sum(self.pnl[i0:i1 + 1]), 2),
            "period_return":      pr,
            # annualising a period shorter than 30 days is meaningless (2 days of
            # +32% → 10^14 %); shown as blank instead.
            "annualised_return":  (sb._annualised(pr, self.grid[i0], self.grid[i1])
                                   if (datetime.fromisoformat(self.grid[i1]) - datetime.fromisoformat(self.grid[i0])).days >= 30
                                   else None),
        }


_MEMO: dict = {}


def engine(pmap: dict) -> dict:
    """
    {"ref_date", "grid", "strategies": {sid: Entity}, "pods": {pid: Entity},
     "portfolio": Entity}. Memoised per pmap object (one page load = one build).
    """
    key = (id(pmap), sb.current_as_of())
    hit = _MEMO.get(key)
    if hit and hit[0] is pmap:
        return hit[1]

    series = build_strategy_series(pmap)
    limit = sb.current_as_of() or date.today().isoformat()
    obs_dates = [d for s in series.values() for d, _ in s.obs if d <= limit]
    flow_dates = [d for s in series.values() for d in s.flows if d <= limit]
    if not (obs_dates or flow_dates):
        empty = Entity([], [], [])
        res = {"ref_date": limit, "grid": [], "strategies": {}, "pods": {}, "portfolio": empty}
        _MEMO.clear(); _MEMO[key] = (pmap, res)
        return res
    ref = max(obs_dates + flow_dates)
    first = min(sd for sd in (s.first_date() for s in series.values()) if sd)
    grid = sorted(set(_bdays(first, ref)) | {d for d in flow_dates} | {d for d in obs_dates if d >= first})

    strat_ent: dict[int, Entity] = {}
    vals, flws = {}, {}
    for sid, ser in series.items():
        v = ser.values_on(grid)
        f = [ser.flows.get(g, 0.0) for g in grid]
        vals[sid], flws[sid] = v, f
        strat_ent[sid] = Entity(grid, v, f)

    pod_of = {s["id"]: s.get("pod_id") for s in pmap["strategies"]}
    pod_ent: dict = {}
    for pid in {pod_of[sid] for sid in series}:
        members = [sid for sid in series if pod_of[sid] == pid]
        v = [round(sum(vals[m][i] for m in members), 2) for i in range(len(grid))]
        f = [round(sum(flws[m][i] for m in members), 2) for i in range(len(grid))]
        pod_ent[pid] = Entity(grid, v, f)

    pv = [round(sum(vals[m][i] for m in series), 2) for i in range(len(grid))]
    pf = [round(sum(flws[m][i] for m in series), 2) for i in range(len(grid))]
    res = {"ref_date": ref, "grid": grid, "strategies": strat_ent, "pods": pod_ent,
           "portfolio": Entity(grid, pv, pf)}
    _MEMO.clear()
    _MEMO[key] = (pmap, res)
    return res


def metrics(ent: Optional[Entity]) -> dict:
    if ent is None or not ent.grid:
        return {"pct_1d": 0.0, "pct_7d": 0.0, "pct_30d": 0.0, "twr": 0.0, "drawdown": 0.0}
    return {"pct_1d": ent.period_return(1), "pct_7d": ent.period_return(7),
            "pct_30d": ent.period_return(30), "twr": ent.twr(), "drawdown": ent.max_drawdown()}
