# backend/tests/test_gtx_transfers.py
"""
Inter-book transfers + CHOICE HOTELS swap (2026-12-23) — offline.
Real 21-12 -> 22-12: EUR €95,268.78 -> 0 and USD +$101,891.83 beyond realised
(−592.08 = fees 405.00 + swaps 187.09 incl. CHOICE 126.51) -> one transfer
EUR -> USD at 1.06952 EUR/USD. Also the 13-10 USD -> EUR move pairs. Lone
moves stay deposits / withdrawals. Rate check: diff vs a market close.
Run from backend/:  python tests\\test_gtx_transfers.py
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "http://offline")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "offline")
from src.services.gtx_engine import replay, DEFAULT_SETTINGS
from src.services.gtx_books import book_settings, pair_transfers
from src.services import gtx_service as g

S = {**DEFAULT_SETTINGS, "swap_rate_long_pct": 7.9, "swap_rate_short_pct": 0.0, "short_rate_verified": True}
U, E = book_settings(S, "USD"), book_settings(S, "EUR")
def st(acct, d, bal, real, opl, mg, pos, trades=()):
    return {"date": d, "account": {"account": acct, "balance": bal, "open_pl": opl, "margin_req": mg,
                                   "today_realised": real}, "open_positions": pos, "trades": list(trades)}
def opn(inst, qty, px, dt, cur, mg):
    return {"instrument": inst, "side": 1, "qty": qty, "open_px": px, "open_dt": dt, "current_px": cur,
            "profit": round((cur - px) * qty, 2), "margin": mg, "account": "GTX0011-USD"}
def buy(inst, qty, px, dt):
    return {"instrument": inst, "side": 1, "qty": qty, "price": px, "dt": dt, "profit": 0.0}
VX, EV, CH, VC = "VERAXA BIOTECH AG (CFD)", "ENERGY VAULT HOLDINGS (CFD)", "CHOICE HOTELS INC (CFD)", "VERACYTE INC (CFD)"
p21 = [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 2.17, 8357.75),
       opn(EV, 37900.0, 3.1012, "2026-12-17T18:33:00.000", 3.44, 65188.00),
       opn(CH, 2950.0, 114.94783, "2026-12-21T17:07:45.790", 114.87, 169433.25)]
p22 = [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 1.90, 7317.85),
       opn(EV, 37900.0, 3.1012, "2026-12-17T18:33:00.000", 3.14, 59503.00),
       opn(CH, 2950.0, 114.94783, "2026-12-21T17:07:45.790", 115.30, 170067.50),
       opn(VC, 4000.0, 37.048658, "2026-12-22T15:04:33.654", 35.60, 71200.00),
       opn(CH, 2050.0, 115.1944098, "2026-12-22T15:42:07.413", 115.30, 118182.50)]
p18 = [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 2.84, 10938.26),
       opn(EV, 37900.0, 3.1012, "2026-12-17T18:33:00.000", 3.13, 59313.50)]
usd = replay([st("GTX0011-USD", "2026-12-17", 1422635.92, -4.85, 2511.17, 11053.80,
                 [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 2.87, 11053.80)]),
              st("GTX0011-USD", "2026-12-18", 1420648.42, -92.49, 3371.60, 70251.76, p18),
              st("GTX0011-USD", "2026-12-21", 1420321.14, -327.27, 9729.99, 242979.00, p21,
                 [buy(CH, 2950.0, 114.94783, "2026-12-21T17:07:45.790")]),
              st("GTX0011-USD", "2026-12-22", 1521620.88, -592.08, -8029.48, 426270.85, p22,
                 [buy(CH, 2050.0, 115.1944098, "2026-12-22T15:42:07.413"), buy(VC, 4000.0, 37.048658, "2026-12-22T15:04:33.654")])], U)
# opening P/L of the first statement is set from it; checks from 21-12 on
eur = replay([st("GTX0011-EUR", d, b, 0.0, 0.0, 0.0, []) for d, b in
              (("2026-12-17", 95268.78), ("2026-12-18", 95268.78), ("2026-12-21", 95268.78), ("2026-12-22", 0.0))], E)
d18, d21, d22 = usd["recon_log"][1], usd["recon_log"][2], usd["recon_log"][3]
assert d18["ok"], d18["checks"]
assert d21["ok"] and abs(d21["fees"] + 295.0) < 1e-9 and any("No swap: CHOICE" in n for n in d21["corrections"]), d21
assert d22["ok"] and abs(d22["fees"] + 405.0) < 1e-9 and abs(d22["swaps"] + 187.0855) < 1e-3, (d22["checks"], d22["swaps"])
assert all(x["ok"] for x in eur["recon_log"][1:])
books = [{"ccy": "USD", **usd}, {"ccy": "EUR", **eur}]
xs = pair_transfers(books)
assert len(xs) == 1, xs
t = xs[0]
assert (t["from_ccy"], t["to_ccy"], t["pair"]) == ("EUR", "USD", "EUR/USD")
assert t["out_amount"] == -95268.78 and abs(t["in_amount"] - 101891.83) < 0.011 and abs(t["rate"] - 1.06952) < 1e-5
assert usd["recon_log"][3]["transfer"] is t and eur["recon_log"][3]["transfer"] is t
print(f"  22-12 transfer: €{-t['out_amount']:,.2f} -> ${t['in_amount']:,.2f} at {t['rate']:.5f} EUR/USD")

# lone move stays a deposit; 13-10 style USD -> EUR pairs with GBP/USD-free pair map
lone = pair_transfers([{"ccy": "USD", "cash_events": [{"date": "2026-12-01", "amount": 500.0}], "recon_log": []}])
assert lone == []
x2 = pair_transfers([{"ccy": "USD", "cash_events": [{"date": "2026-10-13", "amount": -25000.0}], "recon_log": []},
                     {"ccy": "EUR", "cash_events": [{"date": "2026-10-13", "amount": 22347.37}], "recon_log": []}])
assert x2[0]["pair"] == "EUR/USD" and abs(x2[0]["rate"] - 25000 / 22347.37) < 1e-9

# rate check (OANDA mocked)
import src.services.oanda_service as o
o.get_daily_close = lambda d, inst: {"rate": 1.0710, "candle_date": str(d), "instrument": inst, "stale": False}
g._xfer_fx_cache.clear()
c = g.check_transfer_rates([dict(t)])[0]
assert c["rate_status"] == "ok" and abs(c["diff_pct"] - (1.06952 / 1.0710 - 1) * 100) < 1e-3
o.get_daily_close = lambda d, inst: {"rate": 1.1700, "candle_date": str(d), "instrument": inst, "stale": False}
g._xfer_fx_cache.clear()
assert g.check_transfer_rates([dict(t)])[0]["rate_status"] == "check"
print("TRANSFERS + CHOICE SWAP ✓")
