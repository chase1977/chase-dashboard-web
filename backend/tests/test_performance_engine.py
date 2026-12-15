# backend/tests/test_performance_engine.py
"""
Offline unit tests for the performance engine maths (no Supabase).
Run from backend/:  python tests\\test_performance_engine.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "offline")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "offline")

from src.services.performance_service import Entity, _Series  # noqa: E402


def close(a, b, tol=1e-9):
    assert abs(a - b) <= tol, f"{a} != {b}"


# 1. Deposit, +10%, add-on, −5%: flows never count as performance
g = ["2026-01-01", "2026-01-02", "2026-01-05", "2026-01-06"]
e = Entity(g, [100.0, 110.0, 210.0, 199.5], [100.0, 0.0, 100.0, 0.0])
close(e.ret[0], 0.0)
close(e.ret[1], 0.10)
close(e.ret[2], 0.0)
close(e.ret[3], -0.05)
close(e.twr(), 1.10 * 0.95 - 1, 1e-6)
close(e.total_pnl(), 199.5 - 200.0, 1e-9)           # Σ daily P&L = value − net capital

# 2. Withdrawal of profit is not a loss
e = Entity(g[:3], [100.0, 120.0, 100.0], [100.0, 0.0, -20.0])
close(e.ret[2], 0.0)
close(e.total_pnl(), 20.0)

# 3. Closing a strategy: value → 0 with the cash out on the same day
e = Entity(g[:3], [100.0, 105.0, 0.0], [100.0, 0.0, -108.0])
close(e.ret[2], 3.0 / 105.0)
close(e.total_pnl(), 8.0)

# 4. Residual cash after close lands on a zero base: P&L counted, return 0
e = Entity(g, [100.0, 0.0, 0.0, 0.0], [100.0, -99.0, 0.0, -2.0])
close(e.ret[3], 0.0)
close(e.total_pnl(), 1.0)

# 5. Step series: before the first observation V = capital put in (cost)
s = _Series(1, "monthly_statement")
s.add_flow("2026-01-01", 1000.0)
s.obs = [("2026-01-31", 1050.0)]
v = s.values_on(["2026-01-01", "2026-01-15", "2026-01-31", "2026-02-10"])
assert v == [1000.0, 1000.0, 1050.0, 1050.0], v

# 6. Closed series is 0 from its close date
s = _Series(2, "darwinex_closed")
s.add_flow("2026-01-01", 500.0)
s.add_flow("2026-01-06", -510.0)
s.obs = [("2026-01-02", 505.0)]
s.close_date = "2026-01-06"
assert s.values_on(g) == [500.0, 505.0, 505.0, 0.0]

# 7. Period returns on the chain
e = Entity(g, [100.0, 101.0, 102.01, 103.0301], [100.0, 0.0, 0.0, 0.0])
close(e.period_return(1), 0.01, 1e-9)
close(e.twr(), 0.030301, 1e-9)
assert e.max_drawdown() == 0.0
assert e.curve()[0] == {"timestamp": "2026-01-01", "equity": 100.0}

# 8. Sub-periods split at each flow
e = Entity(g, [100.0, 110.0, 210.0, 199.5], [100.0, 0.0, 100.0, 0.0])
p = e.periods()
assert [x["start_date"] for x in p] == ["2026-01-01", "2026-01-05"], p
close(p[0]["period_return"], 0.10, 1e-6)
close(p[1]["start_aum"], 210.0)

print("PERFORMANCE ENGINE ✓")
