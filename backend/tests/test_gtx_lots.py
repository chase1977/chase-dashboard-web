# backend/tests/test_gtx_lots.py
"""
Lot identity (2026-11-09): one order filled as two lots at the SAME timestamp
and different prices — real 06-11-2026 statement: ABIVAX 1,000 @ 86.50 and
1,000 @ 85.753, both 06-11 17:02:54.400. Keyed on time alone they merged
into one lot (one $60 fee, wrong open P/L + margin, false 10.15% rate).
Each must be its own lot: 2 × $60 fee, open P/L −770 and −23, margin 2 × 34,292.
Run from backend/:  python tests\\test_gtx_lots.py
Also: the 09-11 broker missing close of the 86.50 lot (see below).
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "services"))
from gtx_engine import replay, DEFAULT_SETTINGS
from gtx_books import book_settings

AB = "ABIVAX (CFD)"
def st(d, bal, real, opl, mg, pos, trades=()):
    return {"date": d, "account": {"account": "GTX0011-USD", "balance": bal, "open_pl": opl, "margin_req": mg,
                                   "today_realised": real}, "open_positions": pos, "trades": list(trades)}
def lot(px, profit):
    return {"instrument": AB, "side": 1, "qty": 1000.0, "open_px": px, "open_dt": "2026-11-06T17:02:54.400",
            "current_px": 85.73, "profit": profit, "margin": 34292.0, "account": "GTX0011-USD"}
def buy(px):
    return {"instrument": AB, "side": 1, "qty": 1000.0, "price": px, "dt": "2026-11-06T17:02:54.400", "profit": 0.0}

S = book_settings({**DEFAULT_SETTINGS, "swap_rate_long_pct": 7.9, "short_rate_verified": True}, "USD")  # ABIVAX $0.06, no swap
r = replay([st("2026-11-05", 10000.0, 0.0, 0.0, 0.0, []),
            st("2026-11-06", 10000.0 - 120.0, -120.0, -793.0, 68584.0, [lot(86.50, -770.0), lot(85.753, -23.0)],
               [buy(85.753), buy(86.50)])], S)
day = r["recon_log"][-1]
ok = (day["ok"] and len(r["open_positions"]) == 2 and abs(day["fees"] + 120.0) < 1e-9
      and not day["rate_inferred"] and sorted(p["open_px"] for p in r["open_positions"]) == [85.753, 86.5])
print(f"  checks {day['checks']} lots {[(p['qty'], p['open_px'], p['open_fee']) for p in r['open_positions']]} fees {day['fees']}")

# Broker MISSING close (real 09-11-2026): both lots sold at 87.38138 but the
# statement showed only the 85.753 one; the 86.50 lot just vanished. Default
# BOOK_CORRECTIONS entry closes it on 09-11 (open P/L / margin reconcile) and
# moves the balance by +881.38 − 60 = +821.38 on the next statement, never as
# a deposit. Booked day 09-11 = 1,508.38 + 761.38 = 2,269.76.
def sell(px, profit):
    return {"instrument": AB, "side": -1, "qty": 1000.0, "price": px, "dt": "2026-11-09T15:32:45.000", "profit": profit}
b0 = 10000.0 - 120.0
b9 = round(b0 + 1628.38 - 60.0, 2)
r = replay([st("2026-11-05", 10000.0, 0.0, 0.0, 0.0, []),
            st("2026-11-06", b0, -120.0, -793.0, 68584.0, [lot(86.50, -770.0), lot(85.753, -23.0)], [buy(85.753), buy(86.50)]),
            st("2026-11-09", b9, 1568.38, 0.0, 0.0, [], [sell(87.38138, 1628.38)]),
            st("2026-11-10", round(b9 + 821.38, 2), 0.0, 0.0, 0.0, [])], S)
l9, l10 = r["recon_log"][-2], r["recon_log"][-1]
booked = {d["date"]: d["net_display"] for d in r["booked"]}
ok2 = (l9["ok"] and l10["ok"] and not r["cash_events"][1:] and abs(l10["correction"] - 821.38) < 1e-6
       and booked.get("2026-11-09") == 2269.76 and not r["open_positions"])
print(f"  09-11 {l9['checks']} notes {l9['corrections']}")
print(f"  10-11 {l10['checks']} correction {l10['correction']:+.2f} cash events {r['cash_events'][1:]} booked {booked}")
ok &= ok2

# NVIDIA $0.10/unit (real 16-11-2026, after flat 11-11 + no statements 12/13-11):
# fees 50 (AMBARELLA 1,000 × 0.05) + 200 (NVIDIA 2,000 × 0.10), swaps 12.10 + 68.75
# at 7.9% -> realised −330.85, balance 1,377,990.74 -> 1,377,659.88 to the cent.
def opn(inst, qty, px, dt, cur, profit, mg):
    return {"instrument": inst, "side": 1, "qty": qty, "open_px": px, "open_dt": dt, "current_px": cur,
            "profit": profit, "margin": mg, "account": "GTX0011-USD"}
def tb(inst, qty, px, dt):
    return {"instrument": inst, "side": 1, "qty": qty, "price": px, "dt": dt, "profit": 0.0}
NV, AM = "NVIDIA CORP (CFD)", "AMBARELLA INC (CFD)"
r = replay([st("2026-11-11", 1377990.74, 0.0, 0.0, 0.0, []),
            st("2026-11-16", 1377659.88, -330.85, -2774.65, 90230.0,
               [opn(NV, 2000.0, 157.5624825, "2026-11-16T15:48:20.811", 156.65, -1824.96, 62660.0),
                opn(AM, 1000.0, 56.089685, "2026-11-16T16:55:29.628", 55.14, -949.68, 27570.0)],
               [tb(AM, 1000.0, 56.089685, "2026-11-16T16:55:29.628"), tb(NV, 2000.0, 157.5624825, "2026-11-16T15:48:20.811")])], S)
d16 = r["recon_log"][-1]
ok3 = d16["ok"] and abs(d16["balance_diff"]) < 0.01 and abs(d16["fees"] + 250.0) < 1e-6 and abs(d16["swaps"] + 80.85) < 0.01
print(f"  16-11 NVIDIA $0.10: fees {d16['fees']} swaps {d16['swaps']:.4f} diff {d16['balance_diff']:+.4f} ok {d16['ok']}")
ok &= ok3
print("\nSAME-TIMESTAMP LOTS KEPT SEPARATE + MISSING CLOSE + NVIDIA FEE ✓" if ok else "\nFAILURES ABOVE")
assert ok

# fee_override (real 17-11-2026): NVIDIA 2,000 closed as 2 × 1,000 (+2,437.51 / +1,437.51),
# AMBARELLA 500 @ 52.696 opened at $0.10/unit ($50, not $25). Statement: realised
# +3,607.41, balance 1,381,267.29. AMBARELLA 1,000 @ 56.089685 (16-11) stays $0.05.
def sl(inst, qty, px, dt, profit):
    return {"instrument": inst, "side": -1, "qty": qty, "price": px, "dt": dt, "profit": profit}
r = replay([st("2026-11-11", 1377990.74, 0.0, 0.0, 0.0, []),
            st("2026-11-16", 1377659.88, -330.85, -2774.65, 90230.0,
               [opn(NV, 2000.0, 157.5624825, "2026-11-16T15:48:20.811", 156.65, -1824.96, 62660.0),
                opn(AM, 1000.0, 56.089685, "2026-11-16T16:55:29.628", 55.14, -949.68, 27570.0)],
               [tb(AM, 1000.0, 56.089685, "2026-11-16T16:55:29.628"), tb(NV, 2000.0, 157.5624825, "2026-11-16T15:48:20.811")]),
            st("2026-11-17", 1381267.29, 3607.41, -2127.68, 40155.0,
               [opn(AM, 1000.0, 56.089685, "2026-11-16T16:55:29.628", 53.54, -2549.68, 26770.0),
                opn(AM, 500.0, 52.696, "2026-11-17T17:04:20.090", 53.54, 422.0, 13385.0)],
               [sl(NV, 1000.0, 160.0, "2026-11-17T17:43:08.571", 2437.51), sl(NV, 1000.0, 159.0, "2026-11-17T17:43:08.571", 1437.51),
                tb(AM, 500.0, 52.696, "2026-11-17T17:04:20.090")])], S)
d17 = r["recon_log"][-1]
am = {p["open_px"]: p for p in r["open_positions"]}
ok4 = (d17["ok"] and abs(d17["balance_diff"]) < 0.01 and abs(d17["fees"] + 250.0) < 1e-6
       and abs(am[52.696]["open_fee"] - 50.0) < 1e-9 and am[52.696]["correction"] is None   # 25 + 25 min-fee adj
       and abs(am[56.089685]["open_fee"] - 50.0) < 1e-9 and am[56.089685]["correction"] is None
       and r["recon_log"][-2]["ok"])
print(f"  17-11 min fee $50: fees {d17['fees']} swaps {d17['swaps']:.4f} diff {d17['balance_diff']:+.4f} ok {d17['ok']} notes {d17['corrections']}")
assert ok4
print("AMBARELLA 17-11 MINIMUM FEE ✓")

# GBP book (real 25-11 + 26-11-2026): IMPERIAL BRANDS quoted in GBX pence
# (Cross_price 0.01). 25-11: buy 10,000 @ 2,938p — fee 734.50, swap 69.22 at
# 8.2246%, realised −803.72. 26-11: buy 5,000 @ 2,939.5p, sell 15,000 @
# 3,391.3202p (+67,923.03) — fees 367.44 + 1,271.75, realised +66,283.84.
G = book_settings({**DEFAULT_SETTINGS, "swap_rate_long_pct": 7.9, "short_rate_verified": True}, "GBP")
IB = "IMPERIAL BRANDS PLC (CFD)"
def gst(d, bal, real, opl, mg, pos, trades=()):
    return {"date": d, "account": {"account": "GTX0011-GBP", "balance": bal, "open_pl": opl, "margin_req": mg,
                                   "today_realised": real}, "open_positions": pos, "trades": list(trades)}
r = replay([gst("2026-11-24", 0.0, 0.0, 0.0, 0.0, []),
            gst("2026-11-25", -803.72, -803.72, 9200.0, 75750.0,
                [{"instrument": IB, "side": 1, "qty": 10000.0, "open_px": 2938.0, "open_dt": "2026-11-25T07:25:42.758",
                  "current_px": 3030.0, "profit": 9200.0, "margin": 75750.0, "account": "GTX0011-GBP"}],
                [{"instrument": IB, "side": 1, "qty": 10000.0, "price": 2938.0, "dt": "2026-11-25T07:25:42.758", "profit": 0.0}]),
            gst("2026-11-26", 65480.12, 66283.84, 0.0, 0.0, [],
                [{"instrument": IB, "side": -1, "qty": 15000.0, "price": 3391.3202, "dt": "2026-11-26T09:04:39.638", "profit": 67923.03},
                 {"instrument": IB, "side": 1, "qty": 5000.0, "price": 2939.5, "dt": "2026-11-26T04:19:38.733", "profit": 0.0}])], G)
g25, g26 = r["recon_log"][-2], r["recon_log"][-1]
print(f"  25-11 GBP: fees {g25['fees']:.2f} swaps {g25['swaps']:.4f} open P/L {g25['engine_open_pl']:.2f} ok {g25['ok']}")
print(f"  26-11 GBP: fees {g26['fees']:.2f} gross {g26['gross_closed']:.2f} diff {g26['balance_diff']:+.4f} ok {g26['ok']}")
assert g25["ok"] and abs(g25["fees"] + 734.5) < 1e-9 and abs(g25["swaps"] + 69.2237) < 1e-3 and abs(g25["engine_open_pl"] - 9200.0) < 1e-6
assert g26["ok"] and len(r["closed_positions"]) == 2 and not r["open_positions"]
print("GBP GBX PRICE SCALE ✓")

# Late-booked open + CHOICE HOTELS terms (real 17-12 -> 21-12-2026).
# 18-12: ENERGY VAULT 37,900 @ 3.1012 "opened 17-12 18:33:00.000" appears with
# NO Trades Report row on any day; balance −1,987.50 vs realised −92.49 (Fri ×3
# swaps) -> fee 1,895.00 taken from the balance only. 21-12: CHOICE HOTELS 2,950
# @ 114.94783, $0.10/unit, no swap -> realised −327.27.
VX, EV, CH = "VERAXA BIOTECH AG (CFD)", "ENERGY VAULT HOLDINGS (CFD)", "CHOICE HOTELS INC (CFD)"
r = replay([st("2026-12-17", 1422635.92, -4.85, 2511.17, 11053.80,
               [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 2.87, 2511.17, 11053.80)]),
            st("2026-12-18", 1420648.42, -92.49, 3371.60, 70251.76,
               [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 2.84, 2280.08, 10938.26),
                opn(EV, 37900.0, 3.1012, "2026-12-17T18:33:00.000", 3.13, 1091.52, 59313.50)]),
            st("2026-12-21", 1420321.14, -327.27, 9729.99, 242979.00,
               [opn(VX, 7703.0, 2.544, "2026-12-16T17:00:48.875", 2.17, -2880.92, 8357.75),
                opn(EV, 37900.0, 3.1012, "2026-12-17T18:33:00.000", 3.44, 12840.52, 65188.00),
                opn(CH, 2950.0, 114.94783, "2026-12-21T17:07:45.790", 114.87, -229.59, 169433.25)],
               [tb(CH, 2950.0, 114.94783, "2026-12-21T17:07:45.790")])], S)
d18, d21 = r["recon_log"][-2], r["recon_log"][-1]
ev = next(p for p in r["open_positions"] if p["instrument"] == EV)
print(f"  18-12 late-booked: diff {d18['balance_diff']:+.4f} swaps {d18['swaps']:.2f} correction {d18['correction']:+.2f} ok {d18['ok']}")
print(f"  21-12 CHOICE: fees {d21['fees']:.2f} swaps {d21['swaps']:.4f} diff {d21['balance_diff']:+.4f} ok {d21['ok']}")
assert d18["ok"] and abs(d18["correction"] + 1895.0) < 1e-9 and abs(ev["open_fee"] - 1895.0) < 1e-9
assert any("Late-booked open" in n for n in d18["corrections"])
assert d21["ok"] and abs(d21["fees"] + 295.0) < 1e-9 and abs(d21["swaps"] + 32.2784) < 1e-3
print("LATE-BOOKED OPEN + CHOICE HOTELS ✓")
