# backend/tests/test_gtx_wallet.py
"""
Live wallet (2026-11-30) — offline. Latest statement balances -> GBP:
GBP = USD / GBP_USD, GBP = EUR x EUR_GBP. Uses Terry's 26-11 figures:
$1,376,722.51 -> £1,050,637.52, €56,316.99 -> £47,168.29, £65,480.12,
total £1,163,285.94. Missing rate -> complete False, total None. M5 parse:
last COMPLETE candle, rate_at = candle close time.
Run from backend/:  python tests\\test_gtx_wallet.py
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "http://offline")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "offline")
from src.services import gtx_service as g
from src.services import oanda_service as o

TEXT = open(os.path.join(os.path.dirname(__file__), "fixtures", "wallet_2026-11-26.txt"), encoding="utf-8").read() \
    if os.path.exists(os.path.join(os.path.dirname(__file__), "fixtures", "wallet_2026-11-26.txt")) else None
TEXT = TEXT or """Login: GTX0011

Account Statement Report GTX
Account name\tBalance\tOpen gross P/L\tProjected balance\tAvailable funds\tInitial margin req\tMargin available\tToday's realized P/L\tAccount currency\tStop out value\tCredit value\tAccount ID\tBlocked for fixed income\tFixed income value\tFixed income orders req
GTX0011-USD\t1,376,722.51\t0.00\t1,376,722.51\t1,376,722.51\t0.00\t1,376,722.51\t0.00\tUSD\t0.00\t0.00\t2776\t0.00\t0.00\t0.00
GTX0011-GBP\t65,480.12\t0.00\t65,480.12\t65,480.12\t0.00\t65,480.12\t66,283.84\tGBP\t0.00\t0.00\t2777\t0.00\t0.00\t0.00
GTX0011-EUR\t56,316.99\t32,185.50\t88,502.49\t-40,137.50\t128,640.00\t-40,137.50\t-5,912.24\tEUR\t128,640.00\t0.00\t2778\t0.00\t0.00\t0.00

Open Position Report GTX
Account\tInstrument\tAmount\tOpen price\tBuy/Sell\tOpen date/time\tCurrent price\tProfit\tCurrency\tMargin
GTX0011-EUR\tBUREAU VERITAS SA (CFD)\t5,000.00\t30.3935\tBuy\t19-11-2026 12:43:09.985\t32.16\t8,832.50\tEUR\t32,160.00

Trades Report GTX
Account\tInstrument\tOperation\tDate\tPrice\tAmount\tProfit
"""
g.list_statements = lambda account=g.DEFAULT_ACCOUNT: [{"stmt_date": "2026-11-25", "raw_text": "x"},
                                                       {"stmt_date": "2026-11-26", "raw_text": TEXT}]
RATES = {"GBP_USD": 1376722.51 / 1050637.52, "EUR_GBP": 47168.29 / 56316.99}
import src.services.oanda_service as osvc
_real_m5 = osvc.get_latest_m5_close
osvc.get_latest_m5_close = lambda pair, attempts=3: {"rate": RATES[pair], "rate_at": "2026-11-26T21:55:00+00:00", "instrument": pair}
g._fx_cache.clear()
w = g.get_wallet()
b = {x["ccy"]: x for x in w["books"]}
assert w["as_of_statement"] == "2026-11-26" and w["complete"]
assert [x["ccy"] for x in w["books"]] == ["USD", "EUR", "GBP"]
assert round(b["USD"]["gbp"], 2) == 1050637.52 and round(b["EUR"]["gbp"], 2) == 47168.29 and b["GBP"]["gbp"] == 65480.12
assert w["total_gbp"] == 1163285.93, w["total_gbp"]   # sum of the 3 lines (Terry wrote .94: 1p slip)
assert w["initial_gbp"] == 1000100.0 and w["pnl_gbp"] == 163185.93 and w["chase_share_gbp"] == 97911.56, (w["pnl_gbp"], w["chase_share_gbp"])
print(f"  wallet: USD £{b['USD']['gbp']:,.2f} · EUR £{b['EUR']['gbp']:,.2f} · GBP £{b['GBP']['gbp']:,.2f} · total £{w['total_gbp']:,.2f}")

# missing EUR rate -> incomplete, total withheld
g._fx_cache.clear()
osvc.get_latest_m5_close = lambda pair, attempts=3: None if pair == "EUR_GBP" else {"rate": RATES[pair], "rate_at": "x", "instrument": pair}
w2 = g.get_wallet()
assert not w2["complete"] and w2["total_gbp"] is None and w2["pnl_gbp"] is None and w2["chase_share_gbp"] is None and w2["books"][1]["gbp"] is None and w2["books"][0]["gbp"]

# M5 parse: newest candle still forming -> previous complete one; rate_at = close time
class R:
    def raise_for_status(self): pass
    def json(self): return {"candles": [
        {"complete": True, "time": "2026-11-27T21:45:00.000000000Z", "mid": {"c": "1.31010"}},
        {"complete": True, "time": "2026-11-27T21:50:00.000000000Z", "mid": {"c": "1.31037"}},
        {"complete": False, "time": "2026-11-27T21:55:00.000000000Z", "mid": {"c": "1.31100"}}]}
o.get_latest_m5_close = _real_m5
o.requests.get = lambda *a, **k: R()
m = o.get_latest_m5_close("GBP_USD")
assert m["rate"] == 1.31037 and m["rate_at"] == "2026-11-27T21:55:00+00:00", m
calls = []
def boom(*a, **k): calls.append(1); raise RuntimeError("down")
o.requests.get = boom
import time as _t; _t.sleep = lambda s: None
assert o.get_latest_m5_close("GBP_USD", attempts=3) is None and len(calls) == 3
print("LIVE WALLET ✓")
