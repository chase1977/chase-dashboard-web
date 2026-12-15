# backend/tests/reconcile_identities.py
"""
READ-ONLY live check: every headline number on the dashboard must tie to the
penny (15-12-2026 P&L reconciliation). Exit code 1 on any failure, so run it
before every push:

    cd backend ; python tests\\reconcile_identities.py

Checks
  1. Strategy: Total P&L = Current Equity + Total Withdrawn − Capital Invested
  2. Pod card = Σ its strategies (every money field); Portfolio = Σ strategies
  3. Breakdown table (pod + strategy tabs) = cards; no rows without a card
  4. Allocation donut = Current Equity; P&L contribution chart = Total P&L
  5. Performance engine: each strategy's last value = Current Equity and
     Σ daily P&L = Total P&L; portfolio curve ends at Current Equity
  6. Fund Ledger: Current AUM / Total P&L / TWR = portfolio card
  7. Drill-down KPIs = card KPIs (every pod and strategy)
Writes nothing.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.services import supabase_service as sb          # noqa: E402
from src.services import performance_service as perf     # noqa: E402
from src.routers import portfolio as pr                  # noqa: E402

TOL = 0.005
MONEY = ("initial_investment", "current_equity", "banked_profit", "banked_profit_true",
         "capital_allocated", "total_pnl")
fails: list[str] = []


def check(ok: bool, msg: str) -> None:
    print(("  ✓ " if ok else "  ✗ ") + msg)
    if not ok:
        fails.append(msg)


pmap   = sb._build_pod_pfees_map()
bh     = sb.get_balance_history()
ce     = sb.get_capital_events()
strats = sb.get_strategies_with_kpis_fast(pmap, bh)
pods   = sb.get_pods_with_kpis_fast(pmap, bh)
port   = sb.get_portfolio_kpis_fast(pmap, bh, ce)
banked = sb._banked_profit_by_strategy(pmap["strategies"])
dagg   = pmap.get("_darwinex_agg") or {}
eng    = perf.engine(pmap)

print("1. Strategy Total P&L formula")
for r in strats:
    sid = int(r["entity_id"].split("_")[1])
    k = r["kpis"]
    withdrawn = k["banked_profit"] if sid in dagg else banked.get(sid, {}).get("total_withdrawn", 0.0)
    f = k["current_equity"] + withdrawn - k["initial_investment"]
    check(abs(k["total_pnl"] - f) <= TOL, f"{r['name']}: {k['total_pnl']:,.2f} = {f:,.2f}")

print("2. Pods = Σ strategies, Portfolio = Σ strategies")
pod_of = {s["id"]: s.get("pod_id") for s in pmap["strategies"]}
for p in pods:
    pid = int(p["entity_id"].split("_")[1])
    members = [r for r in strats if pod_of.get(int(r["entity_id"].split("_")[1])) == pid]
    for fld in MONEY:
        tot = round(sum(r["kpis"][fld] or 0 for r in members), 2)
        check(abs(p["kpis"][fld] - tot) <= TOL, f"{p['name']} {fld}: {p['kpis'][fld]:,.2f} = Σ {tot:,.2f}")
for fld in MONEY:
    tot = round(sum(r["kpis"][fld] or 0 for r in strats), 2)
    check(abs(port[fld] - tot) <= TOL, f"Portfolio {fld}: {port[fld]:,.2f} = Σ {tot:,.2f}")

print("3. Breakdown table = cards")
for et, cards in (("pod", pods), ("strategy", strats)):
    byid = {c["entity_id"]: c["kpis"] for c in cards}
    for row in sb.get_hierarchy_rows(et):
        k = byid.get(row["entity_id"])
        check(k is not None, f"{et} row {row['name']} has a card")
        if k:
            check(abs(row["pnl"] - k["total_pnl"]) <= TOL and abs(row["aum"] - k["current_equity"]) <= TOL,
                  f"{et} {row['name']}: aum {row['aum']:,.2f} pnl {row['pnl']:,.2f}")

print("4. Charts")
alloc = round(sum(a["aum"] for a in sb.get_allocation_data_fast(pmap)), 2)
contr = round(sum(b["pnl"] for b in sb.get_pnl_contribution_data_fast(pmap)), 2)
check(abs(alloc - port["current_equity"]) <= TOL, f"donut {alloc:,.2f} = equity {port['current_equity']:,.2f}")
check(abs(contr - port["total_pnl"]) <= TOL, f"P&L chart {contr:,.2f} = Total P&L {port['total_pnl']:,.2f}")

print("5. Performance engine")
for r in strats:
    sid = int(r["entity_id"].split("_")[1])
    e = eng["strategies"].get(sid)
    k = r["kpis"]
    if e is None:
        check(abs(k["current_equity"]) <= TOL and abs(k["total_pnl"]) <= TOL, f"{r['name']}: no series, zero card")
        continue
    check(abs(e.values[-1] - k["current_equity"]) <= TOL and abs(e.total_pnl() - k["total_pnl"]) <= TOL,
          f"{r['name']}: value {e.values[-1]:,.2f} / Σ P&L {e.total_pnl():,.2f}")
curve = sb.get_equity_curve_data_fast(bh)
check(bool(curve) and abs(curve[-1]["equity"] - port["current_equity"]) <= TOL,
      f"equity curve ends {curve[-1]['timestamp'] if curve else '-'} at {curve[-1]['equity'] if curve else 0:,.2f}")

print("6. Fund Ledger")
fl = sb.compute_fund_metrics()
check(abs(fl["current_aum"] - port["current_equity"]) <= TOL, f"Current AUM {fl['current_aum']:,.2f}")
check(abs(fl["total_pnl"] - port["total_pnl"]) <= TOL, f"Total P&L {fl['total_pnl']:,.2f}")
check(abs(fl["twr"] - port["performance"]) < 1e-6, f"TWR {fl['twr']:.4%} = Performance {port['performance']:.4%}")

print("7. Drill-down")
for c in pods + strats:
    dk = pr.get_drilldown(c["entity_id"], "SI").kpis
    ok = all(abs(getattr(dk, f) - c["kpis"][f]) <= TOL for f in ("initial_investment", "current_equity", "total_pnl"))
    check(ok, f"{c['entity_id']} {c['name']}")

print(f"\n{'ALL IDENTITIES HOLD ✓' if not fails else f'{len(fails)} FAILED ✗'}")
sys.exit(1 if fails else 0)
