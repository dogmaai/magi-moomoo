#!/usr/bin/env python3
"""SIMULATE MARKET→LIMIT conversion in bridge/moomoo_bridge.py /place_order.

Covers:
  - SELL: limit = bid × (1 − SIM_SELL_LIMIT_BUFFER_PCT/100), rounded down
  - SELL falls back to last, then the caller's price hint, when no bid
  - BUY: limit = last price (unchanged), hint when no snapshot
  - buffer env parsing clamps to 0–5 % and defaults to 0.5 %
  - REAL MARKET orders are not converted

Run:  python3 test/sim_auto_limit_test.py
Requires the bridge dependencies (flask, moomoo SDK, pandas). No OpenD needed.
"""

import os
import sys

os.environ["BRIDGE_AUTH_TOKEN"] = "t"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bridge"))

import pandas as pd  # noqa: E402
import moomoo_bridge as bridge  # noqa: E402

RET_OK = bridge.RET_OK
AUTH = {"Authorization": "Bearer t"}
failures = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        failures.append(name)


class FakeTrd:
    def __init__(self):
        self.placed = []

    def place_order(self, **kw):
        self.placed.append(kw)
        return RET_OK, pd.DataFrame([{"order_id": "1", "dealt_avg_price": 0.0,
                                      "dealt_qty": 0, "order_status": "SUBMITTED"}])


class FakeQuote:
    def __init__(self, last=None, bid=None, ok=True):
        self.last, self.bid, self.ok = last, bid, ok

    def get_market_snapshot(self, codes):
        if not self.ok:
            return -1, "quote down"
        return RET_OK, pd.DataFrame([{"code": codes[0], "last_price": self.last or 0.0,
                                      "bid_price": self.bid or 0.0}])


def run(side, quote, hint=100.0, real=False, buffer_pct=0.5):
    trd = FakeTrd()
    bridge.IS_REAL = real
    bridge.TRD_ENV_STR = "REAL" if real else "SIMULATE"
    bridge.TRD_ENV = bridge.TrdEnv.REAL if real else bridge.TrdEnv.SIMULATE
    bridge.ALLOW_REAL_ORDERS = True
    bridge.CASH_ONLY = False
    bridge.SIM_SELL_LIMIT_BUFFER_PCT = buffer_pct
    bridge._get_trd_ctx = lambda: trd
    bridge._get_quote_ctx = lambda: quote
    bridge._reset_trd_ctx = lambda: None
    bridge._poll_order_fill = lambda *a, **k: (None, None, "UNKNOWN")
    r = bridge.app.test_client().post("/place_order", headers=AUTH, json={
        "symbol": "AMAT", "side": side, "qty": 84, "price": hint, "order_type": "MARKET",
    })
    return r, trd.placed[0] if trd.placed else None


# SELL at bid − 0.5 %, rounded down: 310.99 × 0.995 = 309.43505 → 309.43
r, o = run("SELL", FakeQuote(last=321.60, bid=310.99))
check("SELL limit = bid − 0.5 % (rounded down)", o and o["price"] == 309.43, f"price={o and o['price']}")
check("SELL converted to LIMIT", o and o["order_type"] == bridge.OrderType.NORMAL)

# Stale last above the bid no longer sets the SELL limit (12/7 AMAT: last 321.6 vs eval 310.99).
check("SELL ignores a last price above the bid", o and o["price"] < 310.99)

r, o = run("SELL", FakeQuote(last=200.0, bid=0.0))
check("SELL without bid falls back to last − 0.5 %", o and o["price"] == 199.0, f"price={o and o['price']}")

r, o = run("SELL", FakeQuote(ok=False), hint=424.32)
check("SELL without snapshot falls back to hint − 0.5 %", o and o["price"] == 422.19, f"price={o and o['price']}")

r, o = run("SELL", FakeQuote(last=100.0, bid=100.0), buffer_pct=0.0)
check("SELL buffer 0 → limit = bid", o and o["price"] == 100.0, f"price={o and o['price']}")

r, o = run("SELL", FakeQuote(ok=False), hint=0.0)
check("SELL with no price at all is refused (400, nothing placed)", r.status_code == 400 and o is None,
      f"status={r.status_code}")

# BUY unchanged: last price, hint when no snapshot.
r, o = run("BUY", FakeQuote(last=321.60, bid=310.99))
check("BUY limit = last (unchanged)", o and o["price"] == 321.6, f"price={o and o['price']}")
r, o = run("BUY", FakeQuote(ok=False), hint=50.123)
check("BUY without snapshot uses hint", o and o["price"] == 50.12, f"price={o and o['price']}")

# REAL MARKET is not converted.
r, o = run("SELL", FakeQuote(last=100.0, bid=99.0), real=True)
check("REAL MARKET SELL stays MARKET", o and o["order_type"] == bridge.OrderType.MARKET)

# Env parsing.
p = bridge._sell_limit_buffer_pct
check("buffer default on garbage", p("x") == 0.5 and p(None) == 0.5 and p("nan") == 0.5)
check("buffer clamps to 0–5", p("-1") == 0.0 and p("9") == 5.0 and p("1.25") == 1.25)

if failures:
    print(f"\n{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("\nALL PASS")
