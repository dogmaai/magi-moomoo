#!/usr/bin/env python3
"""Unit test for POST /cancel_order in bridge/moomoo_bridge.py.

Covers:
  - OpenD accepted (RET_OK) -> 200 success, modify_order(CANCEL) on the
    configured trd_env / acc_id
  - OpenD refusal (ret != RET_OK) -> 400 (definite, caller may not assume
    the order is gone)
  - exception -> 500 (outcome unknown)
  - invalid order_id -> 400 without touching OpenD
  - REAL with MOOMOO_ALLOW_REAL_ORDERS unset -> 403 without touching OpenD
  - REAL with BRIDGE_AUTH_TOKEN unset -> 403 (cancel is an order endpoint)

Run:  python3 test/cancel_order_test.py
Requires the bridge dependencies (flask, moomoo SDK). No OpenD connection:
the trade context is replaced with a fake.
"""

import os
import sys

os.environ["BRIDGE_AUTH_TOKEN"] = "test-secret-token"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bridge"))

import moomoo_bridge as bridge  # noqa: E402
from moomoo import ModifyOrderOp, RET_OK  # noqa: E402

app = bridge.app
app.testing = True
client = app.test_client()
AUTH = {"Authorization": "Bearer test-secret-token"}
failures = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        failures.append(name)


class FakeCtx:
    def __init__(self, result=(RET_OK, "ok"), exc=None):
        self.result, self.exc, self.calls = result, exc, []

    def modify_order(self, op, order_id, qty, price, **kw):
        self.calls.append((op, order_id, qty, price, kw))
        if self.exc:
            raise self.exc
        return self.result


def use(ctx):
    bridge._get_trd_ctx = lambda: ctx
    bridge._reset_trd_ctx = lambda: None
    return ctx


ctx = use(FakeCtx())
r = client.post("/cancel_order", json={"order_id": "373785"}, headers=AUTH)
check("accepted -> 200", r.status_code == 200 and r.get_json() == {"success": True, "order_id": "373785"},
      f"status={r.status_code} body={r.get_json()}")
op, oid, _, _, kw = ctx.calls[0]
check("modify_order CANCEL", op == ModifyOrderOp.CANCEL and oid == "373785")
check("configured trd_env / acc_id", kw == {"trd_env": bridge.TRD_ENV, "acc_id": bridge.MOOMOO_ACC_ID}, str(kw))

use(FakeCtx(result=(-1, "order already filled")))
r = client.post("/cancel_order", json={"order_id": "1"}, headers=AUTH)
check("OpenD refusal -> 400", r.status_code == 400 and r.get_json()["success"] is False, f"status={r.status_code}")

use(FakeCtx(exc=RuntimeError("socket closed")))
r = client.post("/cancel_order", json={"order_id": "1"}, headers=AUTH)
check("exception -> 500", r.status_code == 500, f"status={r.status_code}")

ctx = use(FakeCtx())
for bad in ({}, {"order_id": ""}, {"order_id": "12a"}, {"order_id": "1;2"}):
    r = client.post("/cancel_order", json=bad, headers=AUTH)
    check(f"invalid {bad} -> 400", r.status_code == 400)
check("invalid ids never reach OpenD", ctx.calls == [])

r = client.post("/cancel_order", json={"order_id": "1"})
check("no bearer -> 401", r.status_code == 401)

bridge.IS_REAL, bridge.ALLOW_REAL_ORDERS = True, False
r = client.post("/cancel_order", json={"order_id": "1"}, headers=AUTH)
check("REAL without MOOMOO_ALLOW_REAL_ORDERS -> 403", r.status_code == 403, f"status={r.status_code}")
check("REAL blocked cancel never reaches OpenD", ctx.calls == [])
bridge.BRIDGE_AUTH_TOKEN = ""
r = client.post("/cancel_order", json={"order_id": "1"})
check("REAL + no token -> 403", r.status_code == 403 and "authentication" in r.get_json().get("error", ""),
      f"status={r.status_code}")
bridge.IS_REAL = False

if failures:
    print(f"\n{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("\nAll cancel_order checks passed")
