# backend/src/routers/portfolio.py
"""
/api/portfolio  —  all portfolio and drill-down endpoints.

Endpoints:
  GET /api/portfolio/                         Portfolio home page (live Supabase)
  GET /api/portfolio/drilldown/{entity_id}    Any entity drill-down
  GET /api/portfolio/trader_context/{entity_id}  3-tab trader breakdown
  GET /api/portfolio/hierarchy/{entity_type}  Hierarchy table tabs (live Supabase)
  GET /api/portfolio/fund_ledger              TWR + bank balance + ledger (live Supabase)
  GET  /api/portfolio/snapshots/preview?as_of=      KPIs as of a data date (computed, not saved)
  POST /api/portfolio/snapshots/run?as_of= | from=&to=  compute + save to portfolio_kpi_snapshots
  GET  /api/portfolio/snapshots?from=&to=&level=    saved snapshot rows
  GET  /api/portfolio/snapshots/export.xlsx?from=&to=   formatted Excel download
"""

from fastapi import APIRouter, Query, HTTPException
from fastapi.responses import StreamingResponse
from typing import Optional
import csv
import io
import os
import datetime

from src.services import supabase_service as sb_svc
from src.services import kpi_snapshot_service as snap_svc
from src.models.schemas import (
    PortfolioPageResponse, DrillDownPageResponse,
    TraderContextResponse,
    KpiData, PodSummary, StrategySummary, EquityPoint, AllocationSlice,
    PnlBar, BreakdownRow, HierarchyTableResponse,
    FundLedgerSummary, SubPeriod, CapitalEvent,
)

router   = APIRouter(prefix="/api/portfolio", tags=["portfolio"])

TIME_RANGE_DAYS = {"1D": 1, "7D": 7, "30D": 30, "YTD": None, "SI": None}


def _days(time_range: str) -> Optional[int]:
    tr = time_range.upper()
    if tr == "YTD":
        today = datetime.date.today()
        return (today - today.replace(month=1, day=1)).days
    return TIME_RANGE_DAYS.get(tr)


# ---------------------------------------------------------------------------
# Portfolio home page — live Supabase
# ---------------------------------------------------------------------------

@router.get("/", response_model=PortfolioPageResponse)
def get_portfolio(time_range: str = Query("SI")):
    """
    Portfolio home page data — all figures from live Supabase tables.

    Sources:
      - user_pfees_estimation  → KPIs (AUM, PnL), pod allocation, pod PnL
      - balance_history        → equity curve, period returns (1D/7D/30D)
      - capital_events         → TWR, initial investment
      - pods + strategies      → pod grouping (empty = Darwin-level grouping)
    """
    days = _days(time_range)

    # ── Shared pre-fetched data — each DB table read exactly once ──────────
    pod_pfees_map = sb_svc._build_pod_pfees_map()   # pods + strategies + pfees snapshot
    balance_hist  = sb_svc.get_balance_history()    # balance_history
    capital_evts  = sb_svc.get_capital_events()     # capital_events

    # KPIs — build from pre-fetched data
    kpis_dict = sb_svc.get_portfolio_kpis_fast(
        pod_pfees_map=pod_pfees_map,
        balance_hist=balance_hist,
        capital_evts=capital_evts,
    )
    kpis = KpiData(**kpis_dict)

    # Pod strips — reuse pod_pfees_map
    pod_data = sb_svc.get_pods_with_kpis_fast(
        pod_pfees_map=pod_pfees_map,
        balance_hist=balance_hist,
    )
    pods = [
        PodSummary(
            entity_id = p["entity_id"],
            name      = p["name"],
            pod_code  = p.get("pod_code", ""),
            pod_color = p.get("pod_color", "#6366f1"),
            status    = p.get("status", "Active"),
            kpis      = KpiData(**p["kpis"]),
        )
        for p in pod_data
    ]

    # Strategy strips — reuse pod_pfees_map
    strategy_data = sb_svc.get_strategies_with_kpis_fast(
        pod_pfees_map = pod_pfees_map,
        balance_hist  = balance_hist,
    )
    strategies = [
        StrategySummary(
            entity_id        = s["entity_id"],
            name             = s["name"],
            strategy_code    = s.get("strategy_code", ""),
            pod_code         = s.get("pod_code", ""),
            pod_color        = s.get("pod_color", "#6366f1"),
            status           = s.get("status", "Active"),
            watermark        = s.get("watermark"),
            profit_share_pct = s.get("profit_share_pct"),
            kpis             = KpiData(**s["kpis"]),
        )
        for s in strategy_data
    ]

    # Equity curve — reuse balance_hist
    equity_curve = [
        EquityPoint(timestamp=pt["timestamp"], equity=pt["equity"])
        for pt in sb_svc.get_equity_curve_data_fast(balance_hist, days)
    ]

    # Allocation donut + PnL bars — reuse pod_pfees_map
    allocation       = [AllocationSlice(**a) for a in sb_svc.get_allocation_data_fast(pod_pfees_map)]
    pnl_contribution = [PnlBar(**p)          for p in sb_svc.get_pnl_contribution_data_fast(pod_pfees_map)]

    last_updated = sb_svc.get_latest_pfees_date() or str(datetime.date.today())

    return PortfolioPageResponse(
        portfolio_name   = "Chase Capital",
        last_updated     = last_updated,
        kpis             = kpis,
        pods             = pods,
        strategies       = strategies,
        equity_curve     = equity_curve,
        allocation       = allocation,
        pnl_contribution = pnl_contribution,
    )


# ---------------------------------------------------------------------------
# Strategies CSV export — all strategies, every status, straight off the
# same get_strategies_with_kpis_fast KPI engine the dashboard itself calls
# above (2026-09-24, Nish). Guarantees this always matches whatever the
# Portfolio/Strategy Overview pages show, including watermark/profit-share
# and every equity source (AXIA/IG, other Data Feeds, fund NAV statements,
# closed Darwinex, closed manual strategies) — no separate SQL to maintain
# or let drift. Hit this endpoint (or click the export button) whenever an
# up-to-date snapshot is needed; it always reads live.
# ---------------------------------------------------------------------------

@router.get("/strategies/export-csv")
def export_strategies_csv():
    """
    CSV: strategy name, status, initial investment, current equity gross
    (before watermark/profit-share), current equity net (Chase's actual
    economic equity, after watermark/profit-share) — every strategy,
    active AND inactive/closed. One row per strategy, live from Supabase.
    """
    pod_pfees_map = sb_svc._build_pod_pfees_map()
    balance_hist  = sb_svc.get_balance_history()
    strategy_data = sb_svc.get_strategies_with_kpis_fast(
        pod_pfees_map=pod_pfees_map,
        balance_hist=balance_hist,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Strategy Name", "Status",
        "Initial Investment (GBP)",
        "Current Equity - Gross (GBP)",
        "Current Equity - Net (GBP)",
    ])
    for s in sorted(strategy_data, key=lambda r: r["name"]):
        k = s["kpis"]
        writer.writerow([
            s["name"],
            s.get("status", "Active"),
            f"{k['initial_investment']:.2f}",
            f"{k['current_equity_gross']:.2f}",
            f"{k['current_equity']:.2f}",
        ])

    filename = f"Chase-Strategies-{datetime.date.today().isoformat()}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Hierarchy tables (Pods / Strategies / Traders tabs) — live Supabase
# ---------------------------------------------------------------------------

@router.get("/hierarchy/{entity_type}", response_model=HierarchyTableResponse)
def get_hierarchy_table(entity_type: str):
    """
    Returns hierarchy tab rows from live Supabase data.

    entity_type: pod | strategy | trader
    - pod / strategy: aggregated from user_pfees_estimation + pods/strategies tables
    - trader: returns empty rows until trader data is available
    """
    rows = [BreakdownRow(**r) for r in sb_svc.get_hierarchy_rows(entity_type)]
    return HierarchyTableResponse(entity_type=entity_type, rows=rows)


# ---------------------------------------------------------------------------
# Fund Ledger — TWR + Bank Balance + Capital Events (live Supabase)
# ---------------------------------------------------------------------------

@router.get("/fund_ledger", response_model=FundLedgerSummary)
def get_fund_ledger():
    """
    GET /api/portfolio/fund_ledger

    Returns complete fund capital ledger from live Supabase:
      - AUM from user_pfees_estimation (latest snapshot)
      - PnL from user_pfees_estimation (latest snapshot)
      - TWR chain-linked from capital_events + balance_history
      - Bank balance from capital_events
      - Sub-period breakdown bounded by capital events
    """
    summary = sb_svc.compute_fund_metrics()

    return FundLedgerSummary(
        twr             = summary["twr"],
        total_pnl       = summary["total_pnl"],
        initial_aum     = summary["initial_aum"],
        current_aum     = summary["current_aum"],
        bank_balance    = summary["bank_balance"],
        total_deposited = summary["total_deposited"],
        total_withdrawn = summary["total_withdrawn"],
        periods         = [SubPeriod(**p)    for p in summary["periods"]],
        events          = [CapitalEvent(**e) for e in summary["events"]],
        num_periods     = summary["num_periods"],
        inception_date  = summary["inception_date"],
        last_updated    = summary["last_updated"],
    )


# ---------------------------------------------------------------------------
# Drill-down page (any entity) — retained for future use
# ---------------------------------------------------------------------------

@router.get("/drilldown/{entity_id}", response_model=DrillDownPageResponse)
def get_drilldown(entity_id: str, time_range: str = Query("SI")):
    """
    Entity drill-down page (pod_<id> | strategy_<id>). Rebuilt 15-12-2026:
    KPIs are the SAME figures as that entity's Pod/Strategy Overview card
    (previously hard-coded zeros), the equity curve is the entity's own daily
    Chase value (previously the stale portfolio-wide Darwinex curve), and a
    pod shows its strategies as allocation / P&L contribution / breakdown.
    """
    from src.services import performance_service as perf

    parts       = entity_id.split("_", 1)
    entity_type = parts[0] if parts else "unknown"
    days        = _days(time_range)
    try:
        num = int(parts[1]) if len(parts) > 1 else -1
    except ValueError:
        num = -1

    pod_pfees_map = sb_svc._build_pod_pfees_map()
    balance_hist  = sb_svc.get_balance_history()
    perf_eng      = perf.engine(pod_pfees_map)
    pods          = sb_svc.get_pods_with_kpis_fast(pod_pfees_map, balance_hist)
    strats        = sb_svc.get_strategies_with_kpis_fast(pod_pfees_map, balance_hist)
    strat_idx     = {s["id"]: s for s in pod_pfees_map["strategies"]}

    card, ent, children = None, None, []
    pod_code = pod_color = strategy_code = ""
    entity_name, status = entity_id, "Active"
    breadcrumb = [{"id": "portfolio_main", "name": "Portfolio"}]

    if entity_type == "pod":
        card = next((p for p in pods if p["entity_id"] == entity_id), None)
        ent  = perf_eng["pods"].get(num)
        children = [r for r in strats if strat_idx.get(int(r["entity_id"].split("_")[1]), {}).get("pod_id") == num]
    elif entity_type == "strategy":
        card = next((r for r in strats if r["entity_id"] == entity_id), None)
        ent  = perf_eng["strategies"].get(num)
        pid  = strat_idx.get(num, {}).get("pod_id")
        pod  = next((p for p in pods if p["entity_id"] == f"pod_{pid}"), None)
        if pod:
            breadcrumb.append({"id": pod["entity_id"], "name": pod["name"]})
        strategy_code = (card or {}).get("strategy_code", "")

    if card:
        entity_name = card.get("name", entity_id)
        pod_code    = card.get("pod_code", "")
        pod_color   = card.get("pod_color", "")
        status      = card.get("status") or "Active"
        kpis        = KpiData(**card["kpis"])
    else:
        kpis = KpiData(initial_investment=0, current_equity=0, performance=0, total_pnl=0,
                       pct_1d=0, pct_7d=0, pct_30d=0)

    equity_curve = [EquityPoint(**pt) for pt in (ent.curve(days) if ent else [])]

    child_aum = sum(c["kpis"]["current_equity"] for c in children) or 1.0
    allocation = [AllocationSlice(name=c["name"], aum=c["kpis"]["current_equity"],
                                  pct=round(c["kpis"]["current_equity"] / child_aum * 100, 2))
                  for c in children if c["kpis"]["current_equity"]]
    pnl_contribution = [PnlBar(name=c["name"], pnl=c["kpis"]["total_pnl"]) for c in children]
    breakdown = []
    for c in children:
        sid = int(c["entity_id"].split("_")[1])
        pm  = perf.metrics(perf_eng["strategies"].get(sid))
        breakdown.append(BreakdownRow(
            entity_id=c["entity_id"], name=c["name"], entity_type="strategy",
            allocation_pct=round(c["kpis"]["current_equity"] / child_aum * 100, 2),
            aum=c["kpis"]["current_equity"], pnl=c["kpis"]["total_pnl"],
            pct_1d=pm["pct_1d"], pct_7d=pm["pct_7d"], pct_30d=pm["pct_30d"],
            drawdown=pm["drawdown"], win_rate=0.0,
            trading_style=strat_idx.get(sid, {}).get("trading_style"),
            status=c.get("status"), pod_code=c.get("pod_code"),
            strategy_code=c.get("strategy_code"), pod_color=c.get("pod_color"),
        ))
    allocation.sort(key=lambda a: a.aum, reverse=True)
    pnl_contribution.sort(key=lambda b: b.pnl, reverse=True)
    breakdown.sort(key=lambda b: b.aum, reverse=True)

    return DrillDownPageResponse(
        entity_id        = entity_id,
        entity_name      = entity_name,
        entity_type      = entity_type,
        breadcrumb       = breadcrumb,
        pod_code         = pod_code,
        pod_color        = pod_color,
        strategy_code    = strategy_code,
        trading_style    = "",
        entity_status    = status,
        kpis             = kpis,
        equity_curve     = equity_curve,
        allocation       = allocation,
        pnl_contribution = pnl_contribution,
        breakdown        = breakdown,
    )


# ---------------------------------------------------------------------------
# Trader context — returns empty until trader data available
# ---------------------------------------------------------------------------

@router.get("/trader_context/{entity_id}", response_model=TraderContextResponse)
def get_trader_context(entity_id: str):
    return TraderContextResponse(
        entity_id   = entity_id,
        entity_name = entity_id,
        pods        = [],
        strategies  = [],
    )


# ---------------------------------------------------------------------------
# KPI snapshots — headline figures per DATA date (14-11-2026, Nish).
# Same engine as get_portfolio above, run as of the close of a data date.
# Nightly 23:30 London save lives in kpi_snapshot_service.start_scheduler.
# ---------------------------------------------------------------------------

_SNAPSHOT_SYNC_MAX = 10          # more dates than this -> run in background


def _iso(d: Optional[str], name: str) -> Optional[str]:
    if d is None:
        return None
    try:
        return datetime.date.fromisoformat(d[:10]).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be YYYY-MM-DD")


@router.get("/snapshots/preview")
def snapshot_preview(as_of: str = Query(..., description="Data date YYYY-MM-DD")):
    """Compute KPIs as of the close of `as_of` without saving. Portfolio row first."""
    d = _iso(as_of, "as_of")
    rows = snap_svc.compute_snapshot(d)
    return {
        "as_of":      d,
        "portfolio":  rows[0],
        "pods":       [r for r in rows if r["level"] == "pod"],
        "strategies": [r for r in rows if r["level"] == "strategy"],
    }


@router.post("/snapshots/run")
def snapshot_run(
    as_of:     Optional[str] = Query(None, description="Single data date"),
    date_from: Optional[str] = Query(None, alias="from"),
    date_to:   Optional[str] = Query(None, alias="to"),
):
    """Compute + upsert snapshots. `as_of` (one date) or `from`+`to` (weekdays, backfill)."""
    if as_of:
        dates, source = [_iso(as_of, "as_of")], "manual"
    elif date_from and date_to:
        dates  = snap_svc.weekdays_between(_iso(date_from, "from"), _iso(date_to, "to"))
        source = "backfill"
    else:
        raise HTTPException(status_code=400, detail="give as_of, or from + to")
    if not dates:
        raise HTTPException(status_code=400, detail="no weekdays in range")
    if len(dates) > 400:
        raise HTTPException(status_code=400, detail="max 400 weekdays per run")
    if len(dates) > _SNAPSHOT_SYNC_MAX:
        import threading
        threading.Thread(target=snap_svc.save_snapshots, args=(dates, source),
                         name="kpi-snapshot-backfill", daemon=True).start()
        return {"status": "started", "dates": len(dates), "first": dates[0],
                "last": dates[-1], "source": source}
    return {"status": "done", **snap_svc.save_snapshots(dates, source)}


@router.get("/snapshots")
def snapshot_list(
    date_from: Optional[str] = Query(None, alias="from"),
    date_to:   Optional[str] = Query(None, alias="to"),
    level:     Optional[str] = Query(None, description="portfolio | pod | strategy"),
):
    if level and level not in snap_svc.LEVELS:
        raise HTTPException(status_code=400, detail="level must be portfolio, pod or strategy")
    return snap_svc.list_snapshots(_iso(date_from, "from"), _iso(date_to, "to"), level)


@router.get("/snapshots/export.xlsx")
def snapshot_export(
    date_from: Optional[str] = Query(None, alias="from"),
    date_to:   Optional[str] = Query(None, alias="to"),
):
    f, t = _iso(date_from, "from"), _iso(date_to, "to")
    data = snap_svc.export_xlsx(f, t)
    name = f"Chase_KPI_Snapshots_{f or 'start'}_to_{t or 'latest'}.xlsx"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
