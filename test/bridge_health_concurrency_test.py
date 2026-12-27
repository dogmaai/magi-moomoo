#!/usr/bin/env python3
"""Tests for non-blocking /health, OpenD status reporting, bounded timeouts,
and serialized OpenD access under threaded=True in bridge/moomoo_bridge.py.

Run:  python3 test/bridge_health_concurrency_test.py
"""

import ast
import os
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

import pandas as pd

os.environ["BRIDGE_AUTH_TOKEN"] = ""
os.environ["TRD_ENV"] = "SIMULATE"
os.environ["MOOMOO_ACC_ID"] = "1302593"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bridge"))

import moomoo_bridge as bridge  # noqa: E402


def _unused_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _ListeningStub:
    """Minimal loopback TCP listener to simulate OpenD listening on a port."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        self.sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


class BridgeHealthConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self._orig_host = bridge.OPEND_HOST
        self._orig_port = bridge.OPEND_PORT
        self._orig_call_timeout = bridge.OPEND_CALL_TIMEOUT_SEC
        self._orig_lock_timeout = bridge.OPEND_LOCK_TIMEOUT_SEC
        self._orig_connect_timeout = bridge.OPEND_CONNECT_TIMEOUT_SEC
        self._orig_probe_timeout = bridge.OPEND_HEALTH_PROBE_TIMEOUT_SEC
        self._orig_get_trd = bridge._get_trd_ctx
        self._orig_get_quote = bridge._get_quote_ctx
        self._orig_reset_trd = bridge._reset_trd_ctx
        self._orig_reset_quote = bridge._reset_quote_ctx
        self._orig_is_real = bridge.IS_REAL
        self._orig_allow_real = bridge.ALLOW_REAL_ORDERS
        self._orig_cash_only = bridge.CASH_ONLY
        self._orig_trd_env = bridge.TRD_ENV
        self._orig_trd_env_str = bridge.TRD_ENV_STR
        self._orig_auth = bridge.BRIDGE_AUTH_TOKEN

        bridge._trd_ctx = None
        bridge._quote_ctx = None
        with bridge._opend_state_lock:
            bridge._opend_state.update({
                "last_success_at": None,
                "last_error_at": None,
                "last_error": None,
                "last_call_ok": None,
            })

        bridge.app.testing = True
        self.client = bridge.app.test_client()

    def tearDown(self):
        bridge.OPEND_HOST = self._orig_host
        bridge.OPEND_PORT = self._orig_port
        bridge.OPEND_CALL_TIMEOUT_SEC = self._orig_call_timeout
        bridge.OPEND_LOCK_TIMEOUT_SEC = self._orig_lock_timeout
        bridge.OPEND_CONNECT_TIMEOUT_SEC = self._orig_connect_timeout
        bridge.OPEND_HEALTH_PROBE_TIMEOUT_SEC = self._orig_probe_timeout
        bridge._get_trd_ctx = self._orig_get_trd
        bridge._get_quote_ctx = self._orig_get_quote
        bridge._reset_trd_ctx = self._orig_reset_trd
        bridge._reset_quote_ctx = self._orig_reset_quote
        bridge.IS_REAL = self._orig_is_real
        bridge.ALLOW_REAL_ORDERS = self._orig_allow_real
        bridge.CASH_ONLY = self._orig_cash_only
        bridge.TRD_ENV = self._orig_trd_env
        bridge.TRD_ENV_STR = self._orig_trd_env_str
        bridge.BRIDGE_AUTH_TOKEN = self._orig_auth
        bridge._trd_ctx = None
        bridge._quote_ctx = None

    def test_app_run_uses_threaded_true(self):
        source = (Path(__file__).resolve().parents[1] / "bridge" / "moomoo_bridge.py").read_text()
        tree = ast.parse(source)
        found = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
            ):
                for kw in node.keywords:
                    if kw.arg == "threaded":
                        self.assertIsInstance(kw.value, ast.Constant)
                        self.assertIs(kw.value.value, True)
                        found = True
        self.assertTrue(found, "app.run(..., threaded=True) not found")

    def test_health_fast_and_reports_unreachable_when_opend_down(self):
        bridge.OPEND_HOST = "127.0.0.1"
        bridge.OPEND_PORT = _unused_port()
        t0 = time.monotonic()
        r = self.client.get("/health")
        elapsed = time.monotonic() - t0
        self.assertEqual(r.status_code, 200)
        self.assertLess(elapsed, 1.0)
        body = r.get_json()
        self.assertEqual(body["status"], "ok")
        self.assertIs(body["opend_tcp_reachable"], False)
        self.assertIs(body["opend_connected"], False)
        self.assertEqual(body["opend_status"], "unreachable")
        self.assertIsNone(body["opend_last_success_at"])

    def test_positions_fails_fast_with_503_when_opend_not_listening(self):
        bridge.OPEND_HOST = "127.0.0.1"
        bridge.OPEND_PORT = _unused_port()
        bridge.OPEND_CONNECT_TIMEOUT_SEC = 0.5
        t0 = time.monotonic()
        r = self.client.get("/positions")
        elapsed = time.monotonic() - t0
        self.assertEqual(r.status_code, 503)
        self.assertLess(elapsed, 1.0)
        body = r.get_json()
        self.assertIs(body.get("opend_unavailable"), True)

        h = self.client.get("/health").get_json()
        self.assertIs(h["opend_connected"], False)
        self.assertEqual(h["opend_status"], "unreachable")
        self.assertIsNotNone(h["opend_last_error_at"])
        self.assertIn("unreachable", h["opend_last_error"])

    def test_health_responds_immediately_while_positions_hung_and_positions_times_out(self):
        stub = _ListeningStub()
        self.addCleanup(stub.close)
        bridge.OPEND_HOST = "127.0.0.1"
        bridge.OPEND_PORT = stub.port
        bridge.OPEND_CALL_TIMEOUT_SEC = 0.3
        bridge.OPEND_LOCK_TIMEOUT_SEC = 0.2

        entered = threading.Event()
        release = threading.Event()
        reset_called = threading.Event()

        class HangingCtx:
            def position_list_query(self, **kwargs):
                entered.set()
                release.wait(timeout=5.0)
                return bridge.RET_OK, pd.DataFrame()

        bridge._get_trd_ctx = lambda: HangingCtx()
        bridge._reset_trd_ctx = lambda: reset_called.set()

        pos_result = {}

        def _call_positions():
            c = bridge.app.test_client()
            t0 = time.monotonic()
            resp = c.get("/positions")
            pos_result["status"] = resp.status_code
            pos_result["body"] = resp.get_json()
            pos_result["elapsed"] = time.monotonic() - t0

        t = threading.Thread(target=_call_positions)
        t.start()
        self.assertTrue(entered.wait(timeout=2.0), "positions did not enter OpenD call")

        # While /positions is blocked in OpenD, /health must still return 200 immediately.
        t0 = time.monotonic()
        hr = self.client.get("/health")
        health_elapsed = time.monotonic() - t0
        self.assertEqual(hr.status_code, 200)
        self.assertLess(health_elapsed, 0.5)
        hbody = hr.get_json()
        self.assertIs(hbody["opend_busy"], True)
        self.assertIs(hbody["opend_tcp_reachable"], True)

        # Wait for /positions to time out cleanly with 503.
        t.join(timeout=2.0)
        self.assertEqual(pos_result["status"], 503)
        self.assertLess(pos_result["elapsed"], 1.0)
        self.assertIs(pos_result["body"].get("opend_unavailable"), True)

        # After timeout, /health reflects degraded state even though TCP port is open.
        h2 = self.client.get("/health").get_json()
        self.assertIs(h2["opend_connected"], False)
        self.assertEqual(h2["opend_status"], "degraded")
        self.assertIn("timed out", h2["opend_last_error"])

        # Release the hung worker and verify reset + lock cleanup.
        release.set()
        self.assertTrue(reset_called.wait(timeout=2.0), "timed-out worker did not reset context")
        # Wait briefly for lock release
        deadline = time.monotonic() + 2.0
        while bridge._opend_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(bridge._opend_lock.locked())

    def test_health_reports_ok_and_last_success_at_after_successful_call(self):
        stub = _ListeningStub()
        self.addCleanup(stub.close)
        bridge.OPEND_HOST = "127.0.0.1"
        bridge.OPEND_PORT = stub.port

        class OkCtx:
            def position_list_query(self, **kwargs):
                return bridge.RET_OK, pd.DataFrame()

        bridge._get_trd_ctx = lambda: OkCtx()
        r = self.client.get("/positions")
        self.assertEqual(r.status_code, 200)

        h = self.client.get("/health").get_json()
        self.assertIs(h["opend_connected"], True)
        self.assertEqual(h["opend_status"], "ok")
        self.assertIs(h["opend_tcp_reachable"], True)
        self.assertIsNotNone(h["opend_last_success_at"])

    def test_concurrent_orders_are_serialized_and_never_duplicated(self):
        active = 0
        max_active = 0
        placed_orders = []
        guard_lock = threading.Lock()

        class SerialCheckCtx:
            def place_order(self, **kwargs):
                nonlocal active, max_active
                with guard_lock:
                    active += 1
                    if active > max_active:
                        max_active = active
                time.sleep(0.05)
                with guard_lock:
                    order_num = len(placed_orders) + 1
                    placed_orders.append((order_num, kwargs["code"], kwargs["qty"]))
                    active -= 1
                df = pd.DataFrame([{
                    "order_id": str(1000 + order_num),
                    "dealt_avg_price": 100.0,
                    "dealt_qty": kwargs["qty"],
                    "order_status": "FILLED_ALL",
                }])
                return bridge.RET_OK, df

        bridge._get_trd_ctx = lambda: SerialCheckCtx()

        results = []

        def _submit(sym):
            c = bridge.app.test_client()
            resp = c.post("/place_order", json={
                "symbol": sym,
                "side": "BUY",
                "qty": 1,
                "price": 100.0,
                "order_type": "LIMIT",
            })
            results.append((sym, resp.status_code, resp.get_json()))

        threads = [threading.Thread(target=_submit, args=(s,)) for s in ("AAPL", "MSFT", "NVDA")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(max_active, 1, f"OpenD context accessed concurrently (max_active={max_active})")
        self.assertEqual(len(placed_orders), 3)
        self.assertEqual(len(results), 3)
        order_ids = {r[2]["order_id"] for r in results}
        self.assertEqual(len(order_ids), 3)
        for _, status, body in results:
            self.assertEqual(status, 200)
            self.assertIs(body["success"], True)

    def test_real_guard_order_preserved_even_when_opend_lock_held(self):
        bridge.IS_REAL = True
        bridge.TRD_ENV = bridge.TrdEnv.REAL
        bridge.TRD_ENV_STR = "REAL"
        bridge.ALLOW_REAL_ORDERS = False
        bridge.CASH_ONLY = True
        bridge.OPEND_LOCK_TIMEOUT_SEC = 0.1

        # Hold the OpenD lock to prove auth + ALLOW_REAL_ORDERS run BEFORE lock acquisition.
        self.assertTrue(bridge._opend_lock.acquire(blocking=False))
        try:
            # 1) REAL without BRIDGE_AUTH_TOKEN -> 403 from before_request auth guard
            bridge.BRIDGE_AUTH_TOKEN = ""
            r0 = self.client.post("/place_order", json={
                "symbol": "AAPL", "side": "BUY", "qty": 1, "price": 100.0, "order_type": "LIMIT",
            })
            self.assertEqual(r0.status_code, 403)
            self.assertIn("BRIDGE_AUTH_TOKEN", r0.get_json()["error"])

            # 2) REAL with valid token + ALLOW_REAL_ORDERS=False -> 403 disabled before lock
            bridge.BRIDGE_AUTH_TOKEN = "test-real-token"
            hdrs = {"Authorization": "Bearer test-real-token"}
            r = self.client.post("/place_order", headers=hdrs, json={
                "symbol": "AAPL", "side": "BUY", "qty": 1, "price": 100.0, "order_type": "LIMIT",
            })
            self.assertEqual(r.status_code, 403)
            self.assertIn("disabled", r.get_json()["error"])

            # 3) When ALLOW_REAL_ORDERS=True and lock is held, place_order fails closed with 503
            # without touching OpenD.
            bridge.ALLOW_REAL_ORDERS = True
            called = []
            bridge._get_trd_ctx = lambda: called.append(1)
            r2 = self.client.post("/place_order", headers=hdrs, json={
                "symbol": "AAPL", "side": "BUY", "qty": 1, "price": 100.0, "order_type": "LIMIT",
            })
            self.assertEqual(r2.status_code, 503)
            self.assertIs(r2.get_json().get("opend_unavailable"), True)
            self.assertEqual(called, [])
        finally:
            bridge._opend_lock.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)
