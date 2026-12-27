#!/usr/bin/env python3
"""
moomoo_bridge.py — Flask REST bridge between magi-moomoo Cloud Run proxy and
MooMoo OpenD.  Runs on TIALA alongside OpenD; exposed via ngrok.

Endpoints
---------
POST /place_order      Place a market/limit order (paper trading)
GET  /positions        List open positions
GET  /account_info     Account balance & buying power
GET  /order/<order_id> Get order status / fill details
GET  /snapshot         Batch market snapshot for multiple symbols
GET  /orderbook        Order book (bid/ask depth) for a symbol
GET  /order_history    Historical order list
GET  /health           Liveness check

Environment
-----------
OPEND_HOST                OpenD TCP host         (default 127.0.0.1)
OPEND_PORT                OpenD TCP port         (default 11111)
SECURITY_FIRM             SecurityFirm enum      (default FUTUINC; FUTUJP for JP REAL account)
TRD_MARKET                Filter market          (default US)
TRD_ENV                   SIMULATE | REAL        (default SIMULATE)
MOOMOO_ACC_ID             Pin account id         (REAL: required; SIMULATE: 0=auto-discover)
MOOMOO_TRADE_PASSWORD     Trade unlock password  (REAL only; or use _MD5 variant)
MOOMOO_TRADE_PASSWORD_MD5 Pre-computed MD5        (REAL only; alternative to plaintext)
MOOMOO_ALLOW_REAL_ORDERS  true to allow REAL order placement (default false = read-only)
BRIDGE_AUTH_TOKEN         Bearer token required on every endpoint except /health.
                          When unset the bridge serves legacy unauthenticated
                          requests, EXCEPT REAL /place_order, which always fails
                          closed without a token.

OpenTelemetry (OpenLIT)
---------------------
OTEL_EXPORTER_OTLP_ENDPOINT  OTLP gateway URL (set by start-bridge.sh)
OTEL_EXPORTER_OTLP_HEADERS  Authorization header for Grafana Cloud (set by start-bridge.sh)
GRAFANA_OTLP_TOKEN         Cloud Access Policy token with metrics:write + traces:write
                           + logs:write
                           (the only sanctioned OTLP credential; truth = GCP Secret Manager)
SIGIL_AUTH_TOKEN           DEPRECATED fallback in start-bridge.sh (sigil:write only,
                           OTLP auth fails); scheduled for removal
PYROSCOPE_SERVER_ADDRESS   Pyroscope server URL (profiling disabled when unset)
PYROSCOPE_BASIC_AUTH_USER  Pyroscope tenant/user ID (optional)
PYROSCOPE_BASIC_AUTH_PASSWORD
                           Pyroscope token supplied through env/secret storage (optional)
"""

import os
import sys
import math
import socket
import time
import threading
import logging
import atexit
import copy
import hmac
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify
import pandas as pd

# OpenTelemetry / Flask instrumentation (lighter than openlit and compatible
# with moomoo-api's protobuf 3.x pin).
_OTEL = False
_OTEL_IMPORT_ERROR = None
try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.sdk.resources import Resource, SERVICE_NAME, DEPLOYMENT_ENVIRONMENT
    from opentelemetry.instrumentation.flask import FlaskInstrumentor
    _OTEL = True
except ImportError as e:
    _OTEL_IMPORT_ERROR = e

try:
    import pyroscope
except ImportError:
    pyroscope = None

from moomoo import (
    OpenSecTradeContext,
    OpenQuoteContext,
    TrdEnv,
    TrdSide,
    TrdMarket,
    OrderType,
    ModifyOrderOp,
    RET_OK,
    SecurityFirm,
    SubType,
    KLType,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
OPEND_HOST = os.environ.get("OPEND_HOST", "127.0.0.1")
OPEND_PORT = int(os.environ.get("OPEND_PORT", "11111"))
OPEND_HEALTH_PROBE_TIMEOUT_SEC = max(
    0.1, float(os.environ.get("OPEND_HEALTH_PROBE_TIMEOUT_SEC", "0.5"))
)
OPEND_CONNECT_TIMEOUT_SEC = max(
    0.1, float(os.environ.get("OPEND_CONNECT_TIMEOUT_SEC", "2.0"))
)
OPEND_LOCK_TIMEOUT_SEC = max(
    0.1, float(os.environ.get("OPEND_LOCK_TIMEOUT_SEC", "5.0"))
)
OPEND_CALL_TIMEOUT_SEC = max(
    0.5, float(os.environ.get("OPEND_CALL_TIMEOUT_SEC", "8.0"))
)
# SecurityFirm enum. FUTUJP (moomoo Japan) holds the JP production (REAL)
# comprehensive account; older SDKs may not define every value, so the map is
# built defensively from whatever the installed SDK exposes.
SECURITY_FIRM_MAP = {
    name: getattr(SecurityFirm, name)
    for name in ("FUTUINC", "FUTUSECURITIES", "FUTUJP", "FUTUSG", "FUTUAU")
    if hasattr(SecurityFirm, name)
}
SECURITY_FIRM = SECURITY_FIRM_MAP.get(
    os.environ.get("SECURITY_FIRM", "FUTUINC").upper(), SecurityFirm.FUTUINC
)
TRD_MARKET_MAP = {
    "US": TrdMarket.US,
    "HK": TrdMarket.HK,
}
TRD_MARKET = TRD_MARKET_MAP.get(os.environ.get("TRD_MARKET", "US"), TrdMarket.US)

# Trading environment. Defaults to SIMULATE (paper trading) for safety; REAL is
# strictly opt-in via TRD_ENV=REAL and order placement is additionally gated.
_TRD_ENV_NAME = os.environ.get("TRD_ENV", "SIMULATE").upper()
IS_REAL = _TRD_ENV_NAME == "REAL"
TRD_ENV = TrdEnv.REAL if IS_REAL else TrdEnv.SIMULATE
TRD_ENV_STR = "REAL" if IS_REAL else "SIMULATE"

# Real-money order placement is blocked unless explicitly enabled. Reading
# account info / positions in REAL is allowed; placing REAL orders requires
# BOTH TRD_ENV=REAL and MOOMOO_ALLOW_REAL_ORDERS=true.
ALLOW_REAL_ORDERS = os.environ.get("MOOMOO_ALLOW_REAL_ORDERS", "false").lower() == "true"

# Cash-only guard (現物のみ). Policy (Jun, 2026-10-28): REAL is cash-only;
# SIMULATE retains margin buying and short selling. Only the REAL bridge
# applies this guard, independently of the caller account configuration.
# Fail-safe: the guard is ON unless MOOMOO_ALLOW_MARGIN is exactly "true" —
# unset, empty or misspelled keeps it on. See _cash_only_violation().
CASH_ONLY = os.environ.get("MOOMOO_ALLOW_MARGIN", "").strip().lower() != "true"


def _sell_limit_buffer_pct(raw):
    """SIMULATE auto-limit SELL discount below the bid, in percent (0–5, default 0.5)."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 0.5
    return min(max(v, 0.0), 5.0) if math.isfinite(v) else 0.5


SIM_SELL_LIMIT_BUFFER_PCT = _sell_limit_buffer_pct(os.environ.get("SIM_SELL_LIMIT_BUFFER_PCT", "0.5"))
# Headroom applied to the reference price of a BUY whose execution price is
# not fixed by the caller (MARKET), so slippage cannot exceed settled cash.
REAL_BUY_PRICE_BUFFER = 0.02

# Trade unlock credentials for REAL trading (unused in SIMULATE). Never hardcode
# — supply via env / Secret Manager. Provide plaintext OR a pre-computed MD5.
TRADE_PASSWORD = os.environ.get("MOOMOO_TRADE_PASSWORD") or None
TRADE_PASSWORD_MD5 = os.environ.get("MOOMOO_TRADE_PASSWORD_MD5") or None

# Pin a specific account by ID.
# SIMULATE: if MOOMOO_ACC_ID is 0 (default), auto-discover the US
# STOCK_AND_OPTION account on first trade context use.
# REAL: MOOMOO_ACC_ID MUST be set explicitly (no auto-discovery in REAL, to
# avoid selecting the wrong sub-account, e.g. CASH/DERIVATIVES).
# A non-numeric value (e.g. a hand-edited launchd plist like "string 1302593")
# used to kill the bridge with a bare ValueError at import — an opaque crash
# loop that took the whole order path down for days. Fail closed instead with
# an explicit message so the real cause shows up in stderr immediately.
_raw_acc_id = os.environ.get("MOOMOO_ACC_ID", "0")
try:
    MOOMOO_ACC_ID = int(_raw_acc_id)
except ValueError:
    print(
        f"[config] FATAL: MOOMOO_ACC_ID must be a numeric account id, got {_raw_acc_id!r}",
        file=sys.stderr,
    )
    # 78 (EX_CONFIG): start-bridge-daemon.sh treats this as a permanent
    # configuration error and stops the restart loop; transient failures use
    # other codes and stay retryable.
    sys.exit(78)

# Optional bearer token for the public tunnel endpoint. When set, every
# endpoint except /health requires Authorization: Bearer <token>. During the
# rollout an unset value preserves the legacy unauthenticated behavior for
# read-only endpoints and SIMULATE orders — but a REAL-capable bridge must
# never accept an unauthenticated order, so REAL /place_order fails closed
# whenever no token is configured.
BRIDGE_AUTH_TOKEN = os.environ.get("BRIDGE_AUTH_TOKEN", "")
PUBLIC_BRIDGE_PATHS = {"/health"}
ORDER_ENDPOINTS = {"/place_order", "/cancel_order"}

# Target sim_acc_type for auto-discovery (per MooMoo support guidance).
# US market → STOCK_AND_OPTION, HK market → STOCK
_TARGET_SIM_TYPE = {
    "US": "STOCK_AND_OPTION",
    "HK": "STOCK",
}
_SIM_ACC_TYPE_TARGET = _TARGET_SIM_TYPE.get(
    os.environ.get("TRD_MARKET", "US"), "STOCK_AND_OPTION"
)

ORDER_TYPE_MAP = {
    "MARKET": OrderType.MARKET,
    "NORMAL": OrderType.NORMAL,
    "LIMIT": OrderType.NORMAL,
}
TRD_SIDE_MAP = {
    "BUY": TrdSide.BUY,
    "SELL": TrdSide.SELL,
}
KTYPE_MAP = {
    "1Day": KLType.K_DAY,
    "1Min": KLType.K_1M,
    "5Min": KLType.K_5M,
    "15Min": KLType.K_15M,
    "60Min": KLType.K_60M,
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("moomoo-bridge")

if _OTEL_IMPORT_ERROR is not None:
    log.warning(
        "[OTEL] OpenTelemetry instrumentation unavailable: %s",
        _OTEL_IMPORT_ERROR,
    )


class _DualTimezoneLoggingHandler(LoggingHandler if _OTEL else logging.Handler):
    """Prepend JST/ET event timestamps to the OTLP copy of each log record."""

    def emit(self, record):
        event_time = datetime.fromtimestamp(record.created, tz=timezone.utc)
        jst = event_time.astimezone(ZoneInfo("Asia/Tokyo"))
        et = event_time.astimezone(ZoneInfo("America/New_York"))
        dual_timestamp = (
            f"{jst.isoformat(timespec='seconds')} (JST) / "
            f"{et.isoformat(timespec='seconds')} (ET)"
        )
        otel_record = copy.copy(record)
        otel_record.msg = f"{dual_timestamp} {record.getMessage()}"
        otel_record.args = ()
        super().emit(otel_record)


def _safe_float(val, default=0.0):
    """Convert a value to float, returning *default* for 'N/A' or invalid."""
    if val is None or val == "N/A" or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default

app = Flask(__name__)


def _bridge_bearer_token():
    auth = request.headers.get("Authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


if IS_REAL and not BRIDGE_AUTH_TOKEN:
    log.warning(
        "[AUTH] REAL env with BRIDGE_AUTH_TOKEN unset — order placement "
        "refused (fail closed); read-only endpoints remain unauthenticated"
    )
elif not BRIDGE_AUTH_TOKEN:
    log.warning(
        "[AUTH] BRIDGE_AUTH_TOKEN unset — requests are unauthenticated "
        "(SIMULATE mode; REAL orders would still be refused)"
    )


@app.before_request
def require_bridge_auth():
    if request.path in PUBLIC_BRIDGE_PATHS:
        return None
    if not BRIDGE_AUTH_TOKEN:
        # Fail closed: an unauthenticated caller must never reach the broker
        # in REAL mode. Read-only endpoints and SIMULATE orders keep the
        # legacy behavior during the auth rollout.
        if IS_REAL and request.path in ORDER_ENDPOINTS:
            log.error(
                "[AUTH] %s rejected: REAL order without BRIDGE_AUTH_TOKEN "
                "(no caller authentication configured)", request.path,
            )
            return jsonify({
                "success": False,
                "error": "REAL orders require bridge authentication "
                         "(BRIDGE_AUTH_TOKEN unset)",
            }), 403
        return None
    token = _bridge_bearer_token()
    if token and hmac.compare_digest(token, BRIDGE_AUTH_TOKEN):
        return None
    response = jsonify({"success": False, "error": "unauthorized"})
    response.status_code = 401
    response.headers["WWW-Authenticate"] = 'Bearer realm="moomoo-bridge"'
    return response


# OpenTelemetry / Flask instrumentation.
# Enabled when the packages in bridge/requirements.txt are installed.
if _OTEL:
    try:
        _resource = Resource.create(
            {
                SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "moomoo-bridge"),
                "service.namespace": "magi",
                DEPLOYMENT_ENVIRONMENT: os.environ.get("OTEL_DEPLOYMENT_ENVIRONMENT", "production"),
                "service.instance.id": os.environ.get(
                    "OTEL_SERVICE_INSTANCE_ID",
                    f"{socket.gethostname()}-{os.getpid()}",
                ),
                "host.name": socket.gethostname(),
                # Grafana Cloud Application Observability / Knowledge Graph expects
                # otel_service / otel_namespace labels on the metrics side.
                "otel_service": os.environ.get("OTEL_SERVICE_NAME", "moomoo-bridge"),
                "otel_namespace": os.environ.get("OTEL_SERVICE_NAMESPACE", "magi"),
            }
        )
        _provider = TracerProvider(resource=_resource)
        _provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter())
        )
        trace.set_tracer_provider(_provider)

        _logger_provider = LoggerProvider(resource=_resource)
        _logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter())
        )
        _otel_log_handler = _DualTimezoneLoggingHandler(
            level=logging.NOTSET,
            logger_provider=_logger_provider,
        )
        log.addHandler(_otel_log_handler)
        atexit.register(_logger_provider.shutdown)

        FlaskInstrumentor().instrument_app(app)
        log.info("[OTEL] OpenTelemetry Flask instrumentation initialized")
    except Exception as e:
        log.warning("[OTEL] OpenTelemetry init failed: %s", e)

# Continuous profiling is opt-in so missing or invalid remote configuration
# never prevents the trading bridge from starting. Credentials must be supplied
# through the environment/secret mechanism used by the host.
if pyroscope is not None and os.environ.get("PYROSCOPE_SERVER_ADDRESS"):
    try:
        _pyroscope_config = {
            "application_name": "moomoo-bridge",
            "server_address": os.environ["PYROSCOPE_SERVER_ADDRESS"],
            "tags": {
                "service.name": "moomoo-bridge",
                "service.namespace": "magi",
                "deployment.environment": os.environ.get(
                    "OTEL_DEPLOYMENT_ENVIRONMENT", "production"
                ),
            },
        }
        if os.environ.get("PYROSCOPE_BASIC_AUTH_USER"):
            _pyroscope_config["basic_auth_username"] = os.environ[
                "PYROSCOPE_BASIC_AUTH_USER"
            ]
        if os.environ.get("PYROSCOPE_BASIC_AUTH_PASSWORD"):
            _pyroscope_config["basic_auth_password"] = os.environ[
                "PYROSCOPE_BASIC_AUTH_PASSWORD"
            ]
        pyroscope.configure(**_pyroscope_config)
        log.info("[PYROSCOPE] Continuous profiling initialized")
    except Exception as e:
        log.warning("[PYROSCOPE] Initialization failed: %s", e)

# ---------------------------------------------------------------------------
# Context helpers  — lazy-init, reconnect on failure, serialized via lock
# ---------------------------------------------------------------------------
_trd_ctx = None
_quote_ctx = None
_trade_unlocked = False

# moomoo OpenSecTradeContext / OpenQuoteContext are not thread-safe. Flask runs
# with threaded=True so /health never blocks behind a stalled OpenD call, while
# all OpenD operations are serialized under _opend_lock.
_opend_lock = threading.Lock()
_opend_state_lock = threading.Lock()
_opend_state = {
    "last_success_at": None,
    "last_error_at": None,
    "last_error": None,
    "last_call_ok": None,
}


class OpenDUnavailableError(RuntimeError):
    """Raised when OpenD is unreachable, busy, or timed out."""


class OpenDBusyError(OpenDUnavailableError):
    """Raised when another OpenD call holds the lock past the wait budget."""


class OpenDTimeoutError(OpenDUnavailableError):
    """Raised when an OpenD call exceeds OPEND_CALL_TIMEOUT_SEC."""


def _utc_now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _record_opend_success():
    with _opend_state_lock:
        _opend_state["last_success_at"] = _utc_now_iso()
        _opend_state["last_call_ok"] = True


def _record_opend_error(err):
    msg = str(err)[:200] if err is not None else "unknown error"
    with _opend_state_lock:
        _opend_state["last_error_at"] = _utc_now_iso()
        _opend_state["last_error"] = msg
        _opend_state["last_call_ok"] = False


def _probe_opend_tcp(timeout=None):
    """Fast non-locking TCP probe to OpenD. Safe to call from /health."""
    t = OPEND_HEALTH_PROBE_TIMEOUT_SEC if timeout is None else timeout
    try:
        with socket.create_connection((OPEND_HOST, OPEND_PORT), timeout=t):
            return True
    except OSError:
        return False


def _ensure_opend_tcp():
    """Fail fast before instantiating an OpenContext when OpenD is not listening."""
    try:
        with socket.create_connection((OPEND_HOST, OPEND_PORT), timeout=OPEND_CONNECT_TIMEOUT_SEC):
            return
    except OSError as e:
        err = f"OpenD {OPEND_HOST}:{OPEND_PORT} unreachable: {e}"
        _record_opend_error(err)
        raise OpenDUnavailableError(err) from e


def _opend_health_snapshot():
    """Build non-blocking OpenD connectivity fields for /health."""
    tcp_reachable = _probe_opend_tcp()
    with _opend_state_lock:
        snap = dict(_opend_state)
    busy = _opend_lock.locked()
    if not tcp_reachable:
        connected = False
        status = "unreachable"
    elif snap["last_call_ok"] is False:
        connected = False
        status = "degraded"
    elif snap["last_call_ok"] is True:
        connected = True
        status = "ok"
    else:
        connected = True
        status = "tcp_reachable"
    return {
        "opend_connected": connected,
        "opend_status": status,
        "opend_tcp_reachable": tcp_reachable,
        "opend_busy": busy,
        "opend_last_success_at": snap["last_success_at"],
        "opend_last_error_at": snap["last_error_at"],
        "opend_last_error": snap["last_error"],
    }


@contextmanager
def _acquire_opend_lock(timeout=None):
    """Serialize access to OpenD contexts with a bounded wait."""
    t = OPEND_LOCK_TIMEOUT_SEC if timeout is None else timeout
    if not _opend_lock.acquire(timeout=t):
        err = f"OpenD busy (could not acquire lock within {t:g}s)"
        _record_opend_error(err)
        raise OpenDBusyError(err)
    try:
        yield
    finally:
        _opend_lock.release()


def _call_opend(fn, timeout=None, reset_on_timeout=None):
    """Run a read-only OpenD call serialized under _opend_lock with a hard timeout.

    If the call exceeds *timeout*, the HTTP caller gets OpenDTimeoutError
    immediately while the worker retains _opend_lock until the underlying SDK
    call unwinds (keeping the non-thread-safe OpenContext serialized) and then
    resets the context before releasing the lock.
    """
    call_timeout = OPEND_CALL_TIMEOUT_SEC if timeout is None else timeout
    if not _opend_lock.acquire(timeout=OPEND_LOCK_TIMEOUT_SEC):
        err = f"OpenD busy (could not acquire lock within {OPEND_LOCK_TIMEOUT_SEC:g}s)"
        _record_opend_error(err)
        raise OpenDBusyError(err)

    done = threading.Event()
    timed_out = threading.Event()
    outcome = {}

    def _worker():
        try:
            outcome["value"] = fn()
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            if timed_out.is_set() and reset_on_timeout is not None:
                try:
                    reset_on_timeout()
                except Exception:
                    pass
            _opend_lock.release()
            done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

    if not done.wait(timeout=call_timeout):
        timed_out.set()
        err = f"OpenD call timed out after {call_timeout:g}s"
        _record_opend_error(err)
        raise OpenDTimeoutError(err)

    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def _unlock_trade_if_real(trd_ctx):
    """Unlock trading for REAL env. No-op for SIMULATE.

    Query APIs (account info / positions) work without unlocking, but order
    placement requires a successful unlock. Failure is logged, not fatal, so
    read-only endpoints keep working.
    """
    global _trade_unlocked
    if not IS_REAL or _trade_unlocked:
        return
    if not TRADE_PASSWORD and not TRADE_PASSWORD_MD5:
        log.warning(
            "[UNLOCK] REAL env but no MOOMOO_TRADE_PASSWORD/_MD5 set; trading "
            "APIs remain locked (read-only queries still work)"
        )
        return
    try:
        ret, data = trd_ctx.unlock_trade(
            password=TRADE_PASSWORD, password_md5=TRADE_PASSWORD_MD5,
        )
        if ret == RET_OK:
            _trade_unlocked = True
            log.info("[UNLOCK] REAL trade unlock succeeded")
        else:
            log.error("[UNLOCK] REAL trade unlock failed: %s", data)
    except Exception:
        log.exception("[UNLOCK] Exception during unlock_trade")


def _discover_simulate_acc_id(trd_ctx):
    """Auto-discover the correct SIMULATE account for the configured market.

    Queries get_acc_list() and selects the SIMULATE account whose
    sim_acc_type matches the target (e.g. STOCK_AND_OPTION for US).
    Returns the acc_id (int) or 0 if discovery fails.
    """
    global MOOMOO_ACC_ID
    try:
        ret, data = trd_ctx.get_acc_list()
        if ret != RET_OK:
            log.warning("[ACC_DISCOVERY] get_acc_list failed: %s", data)
            return 0

        candidates = []
        for _, row in data.iterrows():
            trd_env = str(row.get("trd_env", ""))
            if trd_env != "SIMULATE":
                continue
            sim_type = str(row.get("sim_acc_type", ""))
            acc_id = int(row.get("acc_id", 0))
            candidates.append({"acc_id": acc_id, "sim_acc_type": sim_type})
            log.info("[ACC_DISCOVERY] Found SIMULATE account: acc_id=%d sim_acc_type=%s", acc_id, sim_type)

        # Prefer exact match on target sim_acc_type
        for c in candidates:
            if c["sim_acc_type"] == _SIM_ACC_TYPE_TARGET:
                MOOMOO_ACC_ID = c["acc_id"]
                log.info(
                    "[ACC_DISCOVERY] Auto-selected acc_id=%d (sim_acc_type=%s)",
                    MOOMOO_ACC_ID, _SIM_ACC_TYPE_TARGET,
                )
                return MOOMOO_ACC_ID

        # Fallback: use first SIMULATE account
        if candidates:
            MOOMOO_ACC_ID = candidates[0]["acc_id"]
            log.warning(
                "[ACC_DISCOVERY] No %s account found, falling back to acc_id=%d (sim_acc_type=%s)",
                _SIM_ACC_TYPE_TARGET, MOOMOO_ACC_ID, candidates[0]["sim_acc_type"],
            )
            return MOOMOO_ACC_ID

        log.error("[ACC_DISCOVERY] No SIMULATE accounts found")
        return 0

    except Exception as e:
        log.exception("[ACC_DISCOVERY] Exception during account discovery")
        return 0


def _finite(val):
    """_safe_float that also maps NaN/inf (pandas gaps) to None."""
    f = _safe_float(val, default=None)
    return f if f is not None and math.isfinite(f) else None


def _real_acc_type(trd_ctx):
    """Broker-reported acc_type (e.g. 'CASH', 'MARGIN') of the pinned REAL
    account, or None if it cannot be determined."""
    ret, data = trd_ctx.get_acc_list()
    if ret != RET_OK:
        log.warning("[CASH_ONLY] get_acc_list failed: %s", data)
        return None
    for _, row in data.iterrows():
        try:
            acc_id = int(row.get("acc_id", 0))
        except (ValueError, TypeError):
            continue
        if acc_id == MOOMOO_ACC_ID and str(row.get("trd_env", "")).upper() == "REAL":
            return str(row.get("acc_type", "")).upper() or None
    return None


def _cash_only_violation(trd_ctx, code, side_str, qty, price, order_type):
    """Cash-only guard (現物のみ), REAL only. Returns None when the
    order is allowed, else a human-readable reason. Every unverifiable case
    is a violation (fail-closed). Checks:

    1. REAL only: the pinned MOOMOO_ACC_ID must be a broker-confirmed CASH
       sub-account (the MooMoo JP comprehensive account also has a MARGIN
       sub-account with its own acc_id; a mis-pin would otherwise silently
       trade on margin). Not applied in SIMULATE: the dedicated paper
       account remains margin-capable; this entire guard is skipped.
    2. SELL only closes/reduces a held long: qty <= can_sell_qty (falls back
       to the long qty when can_sell_qty is absent). No new shorts.
    3. BUY only with settled cash: qty x reference price (+buffer for
       MARKET) <= account cash. No margin buying.
    """
    if not IS_REAL:
        return None

    try:
        order_qty = float(qty)
    except (ValueError, TypeError):
        return f"invalid qty {qty!r}"
    if not math.isfinite(order_qty) or order_qty <= 0:
        return f"invalid qty {qty!r}"

    acc_type = _real_acc_type(trd_ctx) if IS_REAL else "CASH"
    if acc_type != "CASH":
        return (f"acc_id {MOOMOO_ACC_ID} is not a broker-confirmed CASH account "
                f"(acc_type={acc_type})")

    if side_str == "SELL":
        ret, data = trd_ctx.position_list_query(
            code=code, trd_env=TRD_ENV, acc_id=MOOMOO_ACC_ID, refresh_cache=True,
        )
        if ret != RET_OK:
            return f"position lookup failed: {data}"
        sellable = 0.0
        for _, row in data.iterrows():
            if str(row.get("code", "")) != code:
                continue
            side = str(row.get("position_side", "")).upper()
            held = _finite(row.get("qty")) or 0.0
            if "SHORT" in side or held <= 0:
                continue
            can_sell = _finite(row.get("can_sell_qty"))
            sellable += max(0.0, can_sell if can_sell is not None else held)
        if order_qty > sellable:
            return (f"SELL {order_qty:g} exceeds sellable long position "
                    f"{sellable:g} (new short entries are not allowed)")
        return None

    if side_str == "BUY":
        ref_price = price if (order_type == OrderType.NORMAL and price > 0) else 0.0
        if ref_price <= 0:
            quote_ctx = _get_quote_ctx()
            qret, qdata = quote_ctx.get_market_snapshot([code])
            if qret != RET_OK or len(qdata) == 0:
                return f"price lookup failed: {qdata}"
            last = _finite(qdata.iloc[0].get("last_price")) or 0.0
            ref_price = max(last, price if price > 0 else 0.0) * (1 + REAL_BUY_PRICE_BUFFER)
        if ref_price <= 0:
            return "no reference price available to check cash coverage"
        ret, data = trd_ctx.accinfo_query(
            trd_env=TRD_ENV, acc_id=MOOMOO_ACC_ID, refresh_cache=True,
        )
        if ret != RET_OK or len(data) == 0:
            return f"account lookup failed: {data}"
        row = data.iloc[0]
        cash = _finite(row.get("us_cash")) or _finite(row.get("cash")) or 0.0
        notional = order_qty * ref_price
        if notional > cash:
            return (f"BUY notional ${notional:,.2f} exceeds cash ${cash:,.2f} "
                    f"(margin buying is not allowed)")
        return None

    return f"unsupported side {side_str!r}"


def _get_trd_ctx():
    """Return (or create) a persistent trade context.

    On first connection, if MOOMOO_ACC_ID is 0 (not manually set),
    auto-discovers the correct SIMULATE account.
    """
    global _trd_ctx
    if _trd_ctx is None:
        _ensure_opend_tcp()
        log.info(
            "Connecting trade context → %s:%s (market=%s, firm=%s, env=%s)",
            OPEND_HOST, OPEND_PORT, TRD_MARKET, SECURITY_FIRM, TRD_ENV_STR,
        )
        _trd_ctx = OpenSecTradeContext(
            filter_trdmarket=TRD_MARKET,
            host=OPEND_HOST,
            port=OPEND_PORT,
            security_firm=SECURITY_FIRM,
        )
        if IS_REAL:
            if MOOMOO_ACC_ID == 0:
                log.error(
                    "[ACC] REAL env requires MOOMOO_ACC_ID to be set "
                    "explicitly; none provided (acc_id=0)"
                )
            _unlock_trade_if_real(_trd_ctx)
        elif MOOMOO_ACC_ID == 0:
            _discover_simulate_acc_id(_trd_ctx)
    return _trd_ctx


def _get_quote_ctx():
    """Return (or create) a persistent quote context."""
    global _quote_ctx
    if _quote_ctx is None:
        _ensure_opend_tcp()
        log.info("Connecting quote context → %s:%s", OPEND_HOST, OPEND_PORT)
        _quote_ctx = OpenQuoteContext(host=OPEND_HOST, port=OPEND_PORT)
    return _quote_ctx


def _reset_trd_ctx():
    """Close and discard the trade context so next call reconnects."""
    global _trd_ctx, _trade_unlocked
    if _trd_ctx is not None:
        try:
            _trd_ctx.close()
        except Exception:
            pass
        _trd_ctx = None
    _trade_unlocked = False


def _reset_quote_ctx():
    """Close and discard the quote context so next call reconnects."""
    global _quote_ctx
    if _quote_ctx is not None:
        try:
            _quote_ctx.close()
        except Exception:
            pass
        _quote_ctx = None


# ---------------------------------------------------------------------------
# Symbol conversion helpers
# ---------------------------------------------------------------------------
def _to_moomoo_code(symbol: str) -> str:
    """Convert MAGI symbol (e.g. 'AAPL') → MooMoo code ('US.AAPL')."""
    if "." in symbol:
        return symbol
    return f"US.{symbol}"


def _to_magi_symbol(code: str) -> str:
    """Convert MooMoo code ('US.AAPL') → MAGI symbol ('AAPL')."""
    if "." in code:
        return code.split(".", 1)[1]
    return code


def _build_snapshot(row) -> dict:
    """Build a normalized snapshot dict from a MooMoo get_market_snapshot row."""
    last = _safe_float(row.get("last_price"))
    prev = _safe_float(row.get("prev_close_price"))
    bid = _safe_float(row.get("bid_price"))
    ask = _safe_float(row.get("ask_price"))
    change = round(last - prev, 4) if last and prev else 0.0
    change_pct = round((change / prev) * 100, 2) if prev else 0.0
    spread = round(ask - bid, 4) if ask and bid else 0.0
    return {
        "symbol": _to_magi_symbol(str(row.get("code", ""))),
        "last_price": last,
        "open": _safe_float(row.get("open_price")),
        "high": _safe_float(row.get("high_price")),
        "low": _safe_float(row.get("low_price")),
        "prev_close": prev,
        "volume": int(_safe_float(row.get("volume"))),
        "turnover": _safe_float(row.get("turnover")),
        "bid": bid,
        "ask": ask,
        "spread": spread,
        "change": change,
        "change_pct": change_pct,
        "timestamp": str(row.get("update_time", "")),
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.route("/health", methods=["GET"])
def health():
    payload = {
        "status": "ok",
        "service": "moomoo-bridge",
        "opend": f"{OPEND_HOST}:{OPEND_PORT}",
        "trd_env": TRD_ENV_STR,
        "security_firm": os.environ.get("SECURITY_FIRM", "FUTUINC").upper(),
        "trd_market": os.environ.get("TRD_MARKET", "US"),
        "acc_id": MOOMOO_ACC_ID,
        "acc_id_source": "env" if os.environ.get("MOOMOO_ACC_ID") else "auto-discovered",
        "target_sim_acc_type": _SIM_ACC_TYPE_TARGET,
        "real_orders_enabled": (IS_REAL and ALLOW_REAL_ORDERS),
        "cash_only": IS_REAL and CASH_ONLY,
        "trade_unlocked": _trade_unlocked,
        "auth_required": bool(BRIDGE_AUTH_TOKEN),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    payload.update(_opend_health_snapshot())
    return jsonify(payload)


@app.route("/place_order", methods=["POST"])
def place_order():
    """
    Place a paper-trading order.

    Request JSON:
        symbol      str   e.g. "AAPL"
        side        str   "BUY" or "SELL"
        qty         int   number of shares
        price       float (required for NORMAL/LIMIT; ignored for MARKET)
        order_type  str   "MARKET" (default) or "NORMAL"/"LIMIT"
        remark      str   optional (max 64 bytes utf-8)

    Response JSON:
        success     bool
        order_id    str
        filled_price float|null
        filled_qty  float|null
        status      str   e.g. "FILLED_ALL", "SUBMITTING"
    """
    body = request.get_json(force=True, silent=True) or {}
    symbol = body.get("symbol")
    side_str = (body.get("side") or "").upper()
    qty = body.get("qty")
    price = float(body.get("price", 0))
    order_type_str = (body.get("order_type") or "MARKET").upper()
    remark = (body.get("remark") or "")[:64]

    if not symbol or not side_str or not qty:
        return jsonify({"success": False, "error": "symbol, side, qty required"}), 400

    # Safety gate: real-money orders are blocked unless explicitly enabled.
    if IS_REAL and not ALLOW_REAL_ORDERS:
        log.warning(
            "[ORDER] Blocked: REAL order placement is disabled "
            "(set MOOMOO_ALLOW_REAL_ORDERS=true to enable)"
        )
        return jsonify({
            "success": False,
            "error": "REAL order placement is disabled on this bridge (read-only mode)",
        }), 403

    trd_side = TRD_SIDE_MAP.get(side_str)
    if trd_side is None:
        return jsonify({"success": False, "error": f"Invalid side: {side_str}"}), 400

    order_type = ORDER_TYPE_MAP.get(order_type_str, OrderType.MARKET)
    code = _to_moomoo_code(symbol)

    try:
        with _acquire_opend_lock():
            # Cash-only guard (REAL only): runs after the REAL enable check
            # and before any order reaches OpenD. Fail-closed — any lookup failure
            # blocks the order.
            if IS_REAL and CASH_ONLY:
                try:
                    violation = _cash_only_violation(
                        _get_trd_ctx(), code, side_str, qty, price, order_type,
                    )
                except Exception as ge:
                    log.exception("[ORDER] cash-only guard error")
                    _reset_trd_ctx()
                    violation = f"cash-only guard could not verify the order: {ge}"
                if violation:
                    log.warning("[ORDER] Blocked by cash-only guard (%s): %s %s x%s — %s", TRD_ENV_STR,
                                side_str, code, qty, violation)
                    return jsonify({
                        "success": False,
                        "error": f"{TRD_ENV_STR} account is cash-only (現物のみ): {violation}",
                        "blocked_by": "cash_only_guard",
                    }), 403

            # Always convert MARKET → LIMIT for paper trading (SIMULATE).
            # MooMoo SDK rejects MARKET orders with "Can only place RTH market
            # orders" — even during apparent RTH on holidays and sometimes on
            # normal trading days.
            # BUY: LIMIT at the last-traded price (unchanged).
            # SELL: a marketable LIMIT — SIM_SELL_LIMIT_BUFFER_PCT below the bid
            # (falling back to last, then the caller's hint), rounded DOWN. A SELL
            # limited at a stale last price sat above the market and never filled
            # (magi-core#753: 2026-12-04/07 stop-losses 3–6 % above market).
            request_price = price  # caller-supplied hint (e.g. currentPrice from AUTO_CLOSE)
            auto_limit = False
            if order_type == OrderType.MARKET and TRD_ENV == TrdEnv.SIMULATE:
                snapshot_price = 0.0
                snapshot_bid = 0.0
                try:
                    quote_ctx = _get_quote_ctx()
                    qret, qdata = quote_ctx.get_market_snapshot([code])
                    if qret == RET_OK and len(qdata) > 0:
                        snapshot_price = _safe_float(qdata.iloc[0].get("last_price"))
                        snapshot_bid = _safe_float(qdata.iloc[0].get("bid_price"))
                except Exception as qe:
                    log.warning("[ORDER] Quote fetch for auto-limit failed: %s", qe)

                if trd_side == TrdSide.SELL:
                    if snapshot_bid > 0:
                        base, source = snapshot_bid, "bid"
                    elif snapshot_price > 0:
                        base, source = snapshot_price, "snapshot"
                    else:
                        base, source = request_price, "request_hint"
                    factor = 1 - SIM_SELL_LIMIT_BUFFER_PCT / 100
                    # Round DOWN to the cent so the discount is never rounded away.
                    limit_price = math.floor(base * factor * 100 + 1e-9) / 100 if base > 0 else 0.0
                    source += f"-{SIM_SELL_LIMIT_BUFFER_PCT:g}%"
                else:
                    limit_price = snapshot_price if snapshot_price > 0 else request_price
                    source = "snapshot" if snapshot_price > 0 else "request_hint"
                if limit_price > 0:
                    # Round to 2 decimals — MooMoo rejects US equity orders whose price
                    # has more precision ("The precision of Price ... does not meet the
                    # specification").
                    price = round(limit_price, 2)
                    order_type = OrderType.NORMAL  # LIMIT
                    auto_limit = True
                    log.info("[ORDER] Auto-converted MARKET→LIMIT@%.2f (%s)", price, source)
                else:
                    log.error("[ORDER] Cannot auto-convert MARKET→LIMIT: no price available (snapshot=%.2f, request=%.2f)", snapshot_price, request_price)
                    return jsonify({"success": False, "error": "No price available for LIMIT conversion; MARKET orders not supported in SIMULATE"}), 400

            log.info(
                "[ORDER] %s %s x%s type=%s price=%.2f remark=%s",
                side_str, code, qty, order_type_str, price, remark,
            )

            trd_ctx = _get_trd_ctx()
            ret, data = trd_ctx.place_order(
                price=price,
                qty=float(qty),
                code=code,
                trd_side=trd_side,
                order_type=order_type,
                trd_env=TRD_ENV,
                acc_id=MOOMOO_ACC_ID,
                fill_outside_rth=True,
                remark=remark or None,
            )

            if ret != RET_OK:
                log.error("[ORDER] place_order failed: %s", data)
                _record_opend_error(data)
                _reset_trd_ctx()
                return jsonify({"success": False, "error": str(data)}), 500

            _record_opend_success()
            # data is a DataFrame with order details
            row = data.iloc[0]
            order_id = str(row.get("order_id", ""))
            dealt_avg_price = _safe_float(row.get("dealt_avg_price")) or None
            dealt_qty = _safe_float(row.get("dealt_qty")) or None
            order_status = str(row.get("order_status", ""))

            log.info(
                "[ORDER] Success: order_id=%s status=%s dealt_price=%s dealt_qty=%s",
                order_id, order_status, dealt_avg_price, dealt_qty,
            )

            # For market orders in paper trading, fill may happen instantly
            # If not filled yet, poll briefly
            if not dealt_avg_price and order_id:
                dealt_avg_price, dealt_qty, order_status = _poll_order_fill(
                    trd_ctx, order_id, max_wait=3
                )

            return jsonify({
                "success": True,
                "order_id": order_id,
                "filled_price": dealt_avg_price,
                "filled_qty": dealt_qty,
                "status": order_status,
                "symbol": symbol,
                "side": side_str,
                "qty": float(qty),
            })

    except OpenDUnavailableError as oe:
        log.error("[ORDER] OpenD unavailable: %s", oe)
        return jsonify({"success": False, "error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[ORDER] Exception during place_order")
        _record_opend_error(e)
        _reset_trd_ctx()
        return jsonify({"success": False, "error": str(e)}), 500


def _poll_order_fill(trd_ctx, order_id: str, max_wait: int = 3):
    """Poll order status for up to max_wait seconds waiting for fill."""
    for _ in range(max_wait):
        time.sleep(1)
        try:
            ret, data = trd_ctx.order_list_query(
                order_id=order_id,
                trd_env=TRD_ENV,
                acc_id=MOOMOO_ACC_ID,
            )
            if ret == RET_OK and len(data) > 0:
                row = data.iloc[0]
                price = _safe_float(row.get("dealt_avg_price")) or None
                qty = _safe_float(row.get("dealt_qty")) or None
                status = str(row.get("order_status", ""))
                if price:
                    return price, qty, status
        except Exception as e:
            log.warning("[POLL] order_list_query error: %s", e)
    return None, None, "UNKNOWN"


@app.route("/positions", methods=["GET"])
def get_positions():
    """
    Return current paper-trading positions.

    Response JSON:
        positions  list of {symbol, qty, avg_cost, current_price,
                            unrealized_pnl, market_value, side}
    """
    def _fetch():
        trd_ctx = _get_trd_ctx()
        return trd_ctx.position_list_query(
            trd_env=TRD_ENV, acc_id=MOOMOO_ACC_ID, refresh_cache=True,
        )

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_trd_ctx)

        if ret != RET_OK:
            log.error("[POSITIONS] position_list_query failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_trd_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        positions = []
        for _, row in data.iterrows():
            qty = _safe_float(row.get("qty"))
            if qty == 0:
                continue  # skip closed positions
            nominal_price = _safe_float(row.get("nominal_price"))
            cost_price = _safe_float(row.get("cost_price"))
            market_val = _safe_float(row.get("market_val"))
            unrealized_pnl = _safe_float(row.get("pl_val"))

            positions.append({
                "symbol": _to_magi_symbol(str(row.get("code", ""))),
                "code": str(row.get("code", "")),
                "qty": qty,
                "avg_cost": cost_price,
                "current_price": nominal_price,
                "unrealized_pnl": round(unrealized_pnl, 2),
                "market_value": market_val,
                "side": str(row.get("position_side", "")),
                "can_sell_qty": _safe_float(row.get("can_sell_qty")),
            })

        log.info("[POSITIONS] Returned %d positions", len(positions))
        return jsonify({"positions": positions})

    except OpenDUnavailableError as oe:
        log.error("[POSITIONS] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[POSITIONS] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_trd_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/account_info", methods=["GET"])
def get_account_info():
    """
    Return paper-trading account info (balance, buying power, etc.).

    Response JSON:
        acc_id          int     the account the bridge queried/trades on
                                (broker-reported when present, else the
                                resolved MOOMOO_ACC_ID pin/discovery value)
        total_assets    float
        cash            float   (USD cash)
        market_value    float   (securities market value)
        buying_power    float
        unrealized_pl   float
        risk_status     str
        currency        str
        trd_env         str     SIMULATE|REAL the bridge is bound to
    """
    def _fetch():
        trd_ctx = _get_trd_ctx()
        # The account id may still be unresolved (0) if first-connect
        # discovery failed — e.g. OpenD was briefly unreachable. Retry
        # discovery here so the endpoint self-heals instead of reporting
        # acc_id=0 forever; callers verify acc_id against an allowlist
        # (magi-core#581 §6) and 0 can never be legitimate.
        if MOOMOO_ACC_ID <= 0 and not IS_REAL:
            _discover_simulate_acc_id(trd_ctx)
        if MOOMOO_ACC_ID <= 0:
            return None, None
        return trd_ctx.accinfo_query(
            trd_env=TRD_ENV, acc_id=MOOMOO_ACC_ID, refresh_cache=True,
        )

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_trd_ctx)
        if ret is None and MOOMOO_ACC_ID <= 0:
            log.error("[ACCOUNT] acc_id unresolved (0) — refusing to report account info")
            return jsonify({"error": "acc_id unresolved: SIMULATE account discovery failed; retry after connectivity recovers"}), 503

        if ret != RET_OK:
            log.error("[ACCOUNT] accinfo_query failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_trd_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        row = data.iloc[0]
        total_assets = _safe_float(row.get("total_assets"))
        cash = _safe_float(row.get("us_cash")) or _safe_float(row.get("cash"))
        market_val = _safe_float(row.get("market_val"))
        buying_power = _safe_float(row.get("power"))
        unrealized_pl = _safe_float(row.get("unrealized_pl"))
        risk_status = str(row.get("risk_status", ""))

        # The account id the bridge actually queried — broker-reported
        # when the frame carries it, else the resolved pin/discovery
        # value. Callers verify this against an allowlist before any
        # order path (magi-core#581 §6); never omit it silently.
        acc_id_val = _safe_float(row.get("acc_id"), default=None)
        if acc_id_val is None or not math.isfinite(acc_id_val) or acc_id_val <= 0:
            acc_id_val = MOOMOO_ACC_ID
        result = {
            "acc_id": int(acc_id_val),
            "total_assets": total_assets,
            "cash": cash,
            "market_value": market_val,
            "buying_power": buying_power,
            "unrealized_pl": unrealized_pl,
            "risk_status": risk_status,
            "currency": "USD",
            "trd_env": TRD_ENV_STR,
        }
        log.info("[ACCOUNT] total=%.2f cash=%.2f mv=%.2f", total_assets, cash, market_val)
        return jsonify(result)

    except OpenDUnavailableError as oe:
        log.error("[ACCOUNT] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[ACCOUNT] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_trd_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/order/<order_id>", methods=["GET"])
def get_order_status(order_id):
    """
    Get status of a specific order by ID.

    Response JSON:
        order_id        str
        status          str
        filled_price    float|null
        filled_qty      float|null
        symbol          str
        side            str
        qty             float
        create_time     str
    """
    def _fetch():
        trd_ctx = _get_trd_ctx()
        return trd_ctx.order_list_query(
            order_id=order_id,
            trd_env=TRD_ENV,
            acc_id=MOOMOO_ACC_ID,
        )

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_trd_ctx)

        if ret != RET_OK:
            log.error("[ORDER_STATUS] order_list_query failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_trd_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        if len(data) == 0:
            return jsonify({"error": f"Order {order_id} not found"}), 404

        row = data.iloc[0]
        return jsonify({
            "order_id": str(row.get("order_id", "")),
            "status": str(row.get("order_status", "")),
            "filled_price": _safe_float(row.get("dealt_avg_price")) or None,
            "filled_qty": _safe_float(row.get("dealt_qty")) or None,
            "symbol": _to_magi_symbol(str(row.get("code", ""))),
            "side": str(row.get("trd_side", "")),
            "qty": _safe_float(row.get("qty")),
            "create_time": str(row.get("create_time", "")),
        })

    except OpenDUnavailableError as oe:
        log.error("[ORDER_STATUS] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[ORDER_STATUS] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_trd_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/cancel_order", methods=["POST"])
def cancel_order():
    """
    Request cancellation of a working order (modify_order ModifyOrderOp.CANCEL).

    Request JSON:
        order_id    str   broker order id (digits)

    Response JSON:
        success     bool  True = OpenD accepted the cancel request. That is not
                          proof the order is gone: callers must read
                          GET /order/<order_id> for the terminal status.
        order_id    str
        error       str   on failure

    HTTP 400 = invalid request or a definite OpenD refusal (ret != RET_OK,
    e.g. the order already filled); HTTP 500 = exception, outcome unknown.
    """
    body = request.get_json(force=True, silent=True) or {}
    order_id = str(body.get("order_id") or "").strip()
    if not order_id.isdigit():
        return jsonify({"success": False, "error": "order_id (digits) required"}), 400

    # Same safety gate as /place_order: no REAL broker mutation unless enabled.
    if IS_REAL and not ALLOW_REAL_ORDERS:
        log.warning("[CANCEL] Blocked: REAL order operations are disabled")
        return jsonify({
            "success": False,
            "error": "REAL order operations are disabled on this bridge (read-only mode)",
        }), 403

    try:
        with _acquire_opend_lock():
            trd_ctx = _get_trd_ctx()
            ret, data = trd_ctx.modify_order(
                ModifyOrderOp.CANCEL, order_id, 0, 0,
                trd_env=TRD_ENV, acc_id=MOOMOO_ACC_ID,
            )
            if ret != RET_OK:
                _record_opend_success()
                log.warning("[CANCEL] order %s refused by OpenD: %s", order_id, data)
                return jsonify({"success": False, "order_id": order_id, "error": str(data)}), 400
            _record_opend_success()
            log.info("[CANCEL] order %s cancel accepted (trd_env=%s)", order_id, TRD_ENV_STR)
            return jsonify({"success": True, "order_id": order_id})
    except OpenDUnavailableError as oe:
        log.error("[CANCEL] OpenD unavailable: %s", oe)
        return jsonify({"success": False, "order_id": order_id, "error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[CANCEL] Exception during cancel_order")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_trd_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"success": False, "order_id": order_id, "error": str(e)}), 500


@app.route("/quote", methods=["GET"])
def get_quote():
    """
    Get latest quote for a symbol via OpenD.

    Query params:
        symbol  str  e.g. "AAPL"

    Response JSON:
        symbol      str
        last_price  float
        bid         float
        ask         float
        volume      int
        timestamp   str
    """
    symbol = request.args.get("symbol")
    if not symbol:
        return jsonify({"error": "symbol query param required"}), 400

    code = _to_moomoo_code(symbol)

    def _fetch():
        quote_ctx = _get_quote_ctx()
        return quote_ctx.get_market_snapshot([code])

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_quote_ctx)

        if ret != RET_OK:
            log.error("[QUOTE] get_market_snapshot failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_quote_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        if len(data) == 0:
            return jsonify({"error": f"No quote data for {symbol}"}), 404

        row = data.iloc[0]
        return jsonify({
            "symbol": symbol,
            "last_price": _safe_float(row.get("last_price")),
            "bid": _safe_float(row.get("bid_price")),
            "ask": _safe_float(row.get("ask_price")),
            "volume": int(_safe_float(row.get("volume"))),
            "open": _safe_float(row.get("open_price")),
            "high": _safe_float(row.get("high_price")),
            "low": _safe_float(row.get("low_price")),
            "prev_close": _safe_float(row.get("prev_close_price")),
            "timestamp": str(row.get("update_time", "")),
        })

    except OpenDUnavailableError as oe:
        log.error("[QUOTE] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[QUOTE] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_quote_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


# Approximate bar length in trading minutes (390 = one regular US session).
_BAR_MINUTES = {
    KLType.K_DAY: 390,
    KLType.K_1M: 1,
    KLType.K_5M: 5,
    KLType.K_15M: 15,
    KLType.K_60M: 60,
}
_BARS_PAGE_SIZE = 1000
_BARS_MAX_PAGES = 50


def _bars_window_days(limit, ktype):
    """Calendar-day lookback that comfortably covers `limit` bars of `ktype`.

    Daily bars keep the historical 60-day minimum; the window grows with
    `limit` (weekends/holidays ≈ 7/5 calendar days per trading day, plus a
    margin of 10 days for daily bars and 3 days for intraday bars).
    """
    bar_min = _BAR_MINUTES.get(ktype, 390)
    trading_days = math.ceil(limit * bar_min / 390)
    is_daily = ktype == KLType.K_DAY
    floor = 60 if is_daily else 5
    margin = 10 if is_daily else 3
    return max(floor, math.ceil(trading_days * 7 / 5) + margin)


def _fetch_latest_klines(quote_ctx, code, start, end, ktype, limit):
    """Return (ret, DataFrame) with the NEWEST `limit` K-lines in [start, end].

    request_history_kline pages oldest-first; walk every page (bounded by
    _BARS_MAX_PAGES) and keep the tail, so the last row is the latest bar.
    """
    if limit <= 0:
        return RET_OK, pd.DataFrame()
    frames = []
    page_req_key = None
    for _ in range(_BARS_MAX_PAGES):
        ret, data, page_req_key = quote_ctx.request_history_kline(
            code,
            start=start,
            end=end,
            ktype=ktype,
            max_count=_BARS_PAGE_SIZE,
            page_req_key=page_req_key,
        )
        if ret != RET_OK:
            return ret, data
        frames.append(data)
        if page_req_key is None:
            break
    else:
        log.warning("[BARS] %s: stopped after %d pages; returning newest of fetched rows", code, _BARS_MAX_PAGES)

    frames = [f for f in frames if f is not None and len(f) > 0]
    if not frames:
        return RET_OK, pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    if "time_key" in df.columns:
        df = df.sort_values("time_key", kind="stable")
    return RET_OK, df.tail(limit).reset_index(drop=True)


_BARS_WINDOW_ATTEMPTS = 3


def _fetch_latest_bars(quote_ctx, code, now, ktype, limit):
    """Fetch the newest `limit` bars ending at `now`, widening the window if short.

    _bars_window_days() is an estimate; holidays and early closes can leave
    fewer than `limit` bars in it. Pagination cannot recover rows excluded by
    `start`, so when the window comes back short the lookback is doubled and
    re-fetched (at most _BARS_WINDOW_ATTEMPTS windows). A symbol with genuinely
    less history simply returns what exists after the last attempt.
    """
    end_date = now.strftime("%Y-%m-%d")
    days = _bars_window_days(limit, ktype)
    ret, data = RET_OK, pd.DataFrame()
    for attempt in range(_BARS_WINDOW_ATTEMPTS):
        start_date = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        ret, data = _fetch_latest_klines(quote_ctx, code, start_date, end_date, ktype, limit)
        if ret != RET_OK or len(data) >= limit:
            break
        if attempt + 1 < _BARS_WINDOW_ATTEMPTS:
            log.info("[BARS] %s: %d/%d bars in %d-day window; widening", code, len(data), limit, days)
            days *= 2
    return ret, data


@app.route("/bars", methods=["GET"])
def get_bars():
    """
    Get historical K-line (candlestick) data for a symbol via OpenD.

    Query params:
        symbol      str   e.g. "AAPL"
        limit       int   number of bars (default 21, max 1000)
        timeframe   str   "1Day" (default), "1Min", "5Min", "15Min", "60Min"

    Response JSON:
        symbol  str
        bars    list of {t, o, h, l, c, v}
    """
    symbol = request.args.get("symbol")
    if not symbol:
        return jsonify({"error": "symbol query param required"}), 400

    limit = min(int(request.args.get("limit", 21)), 1000)
    timeframe = request.args.get("timeframe", "1Day")
    ktype = KTYPE_MAP.get(timeframe, KLType.K_DAY)
    code = _to_moomoo_code(symbol)

    # OpenD returns history K-lines oldest-first from `start`, max_count per
    # page. Asking for `limit` bars from a fixed 60-day start therefore returned
    # the OLDEST bars of the window (~1 month stale for limit=20), not the most
    # recent ones. Fetch the whole window (paged) and keep the newest `limit`.
    # One clock read so start/end cannot straddle midnight.
    now = datetime.now()

    def _fetch():
        quote_ctx = _get_quote_ctx()
        return _fetch_latest_bars(quote_ctx, code, now, ktype, limit)

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_quote_ctx)

        if ret != RET_OK:
            log.error("[BARS] request_history_kline failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_quote_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        bars = []
        for _, row in data.iterrows():
            bars.append({
                "t": str(row.get("time_key", "")),
                "o": _safe_float(row.get("open")),
                "h": _safe_float(row.get("high")),
                "l": _safe_float(row.get("low")),
                "c": _safe_float(row.get("close")),
                "v": int(_safe_float(row.get("volume"))),
            })

        log.info("[BARS] %s: returned %d bars", symbol, len(bars))
        return jsonify({"symbol": symbol, "bars": bars})

    except OpenDUnavailableError as oe:
        log.error("[BARS] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[BARS] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_quote_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/accounts", methods=["GET"])
def list_accounts():
    """
    List all available trading accounts (both SIMULATE and REAL).
    Shows which account is currently active and how it was selected.

    NOTE: previously this filtered to SIMULATE-only, which hid REAL accounts
    (e.g. the FUTUJP production account) from diagnostics. It now returns every
    account so REAL accounts are discoverable. This endpoint is read-only.
    """
    def _fetch():
        trd_ctx = _get_trd_ctx()
        return trd_ctx.get_acc_list()

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_trd_ctx)

        if ret != RET_OK:
            log.error("[ACCOUNTS] get_acc_list failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_trd_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        accounts = []
        for _, row in data.iterrows():
            acc_id = int(row.get("acc_id", 0))
            accounts.append({
                "acc_id": acc_id,
                "trd_env": str(row.get("trd_env", "")),
                "acc_type": str(row.get("acc_type", "")),
                "sim_acc_type": str(row.get("sim_acc_type", "")),
                "security_firm": str(row.get("security_firm", "")),
                "acc_status": str(row.get("acc_status", "")),
                "trdmarket_auth": str(row.get("trdmarket_auth", "")),
                "active": acc_id == MOOMOO_ACC_ID,
            })

        log.info("[ACCOUNTS] Found %d accounts", len(accounts))
        return jsonify({
            "accounts": accounts,
            "current_acc_id": MOOMOO_ACC_ID,
            "current_trd_env": TRD_ENV_STR,
            "acc_id_source": "env" if os.environ.get("MOOMOO_ACC_ID") else "auto-discovered",
            "target_sim_acc_type": _SIM_ACC_TYPE_TARGET,
        })

    except OpenDUnavailableError as oe:
        log.error("[ACCOUNTS] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[ACCOUNTS] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_trd_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/snapshot", methods=["GET"])
def get_snapshot():
    """
    Batch market snapshot for multiple symbols.

    Query params:
        symbols  str  comma-separated, e.g. "AAPL,TSLA,MSFT" (max 400)

    Response JSON:
        snapshots  list of {symbol, last_price, open, high, low, prev_close,
                            volume, turnover, bid, ask, spread, change, change_pct,
                            timestamp}
        errors     list of {symbol, error} for symbols that could not be fetched
        count      int  number of successful snapshots
    """
    symbols_str = request.args.get("symbols")
    if not symbols_str:
        return jsonify({"error": "symbols query param required (comma-separated)"}), 400

    raw_symbols = [s.strip() for s in symbols_str.split(",") if s.strip()]
    if len(raw_symbols) > 400:
        return jsonify({"error": "max 400 symbols per request"}), 400

    codes = [_to_moomoo_code(s) for s in raw_symbols]

    def _per_symbol_snapshots(quote_ctx, codes_to_try, snapshots, errors):
        """Fetch snapshots one symbol at a time for any codes the batch could not resolve."""
        for code in codes_to_try:
            symbol = _to_magi_symbol(code)
            try:
                sret, sdata = quote_ctx.get_market_snapshot([code])
                if sret == RET_OK and getattr(sdata, "iterrows", None) and len(sdata) > 0:
                    snapshots.append(_build_snapshot(sdata.iloc[0]))
                else:
                    err = str(sdata) if sret != RET_OK else "no data returned"
                    log.warning("[SNAPSHOT] per-symbol snapshot failed for %s: %s", symbol, err)
                    errors.append({"symbol": symbol, "error": err})
            except Exception as se:
                log.warning("[SNAPSHOT] per-symbol snapshot exception for %s: %s", symbol, se)
                errors.append({"symbol": symbol, "error": str(se)})

    def _fetch():
        quote_ctx = _get_quote_ctx()
        snapshots = []
        errors = []

        # Fast path: batch call for the whole universe. If the batch fails and
        # the error names one or more symbols, remove those symbols and retry
        # the batch. This is much cheaper than a per-symbol fallback and avoids
        # 400 extra OpenD calls when the context itself is healthy.
        remaining = codes[:]
        batch_attempts = 0
        while remaining and batch_attempts < 10:
            batch_attempts += 1
            ret, data = quote_ctx.get_market_snapshot(remaining)
            if ret == RET_OK and getattr(data, "iterrows", None) and len(data) > 0:
                for _, row in data.iterrows():
                    snapshots.append(_build_snapshot(row))
                break

            if ret != RET_OK:
                err = str(data)
                # If the error mentions specific symbols from the current list,
                # those are unsupported/bad symbols. Strip them and retry.
                bad_symbols = {c for c in remaining if _to_magi_symbol(c) in err}
                if bad_symbols:
                    for c in bad_symbols:
                        symbol = _to_magi_symbol(c)
                        log.warning("[SNAPSHOT] batch rejected %s: %s", symbol, err)
                        errors.append({"symbol": symbol, "error": err})
                    remaining = [c for c in remaining if c not in bad_symbols]
                    continue

                # No symbol in the error -> likely connection/session/OpenD
                # failure. Do not amplify by falling back to per-symbol calls.
                log.error("[SNAPSHOT] batch get_market_snapshot failed: %s", err)
                _record_opend_error(err)
                _reset_quote_ctx()
                return ("batch_error", err, errors)

            # ret == RET_OK but empty result; don't keep looping on the same set.
            log.warning("[SNAPSHOT] batch get_market_snapshot returned empty for %d symbols", len(remaining))
            break

        # If the batch path left some symbols unresolved (e.g. empty batch result
        # or all symbols were individually flagged), try them one-by-one as a
        # last resort. This keeps the request partially successful when only a
        # few symbols are problematic.
        if remaining and len(snapshots) == 0:
            _per_symbol_snapshots(quote_ctx, remaining, snapshots, errors)

        if snapshots:
            _record_opend_success()
            return ("ok", snapshots, errors)

        log.error("[SNAPSHOT] All %d symbols failed", len(codes))
        _record_opend_error("all symbols failed")
        _reset_quote_ctx()
        return ("all_failed", "all symbols failed", errors)

    try:
        kind, payload_val, errors = _call_opend(_fetch, reset_on_timeout=_reset_quote_ctx)
        if kind == "ok":
            log.info(
                "[SNAPSHOT] Returned %d snapshots for %d symbols (%d errors)",
                len(payload_val), len(raw_symbols), len(errors),
            )
            return jsonify({
                "snapshots": payload_val,
                "count": len(payload_val),
                "errors": errors,
            })
        return jsonify({"error": payload_val, "errors": errors}), 500

    except OpenDUnavailableError as oe:
        log.error("[SNAPSHOT] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[SNAPSHOT] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_quote_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/orderbook", methods=["GET"])
def get_orderbook():
    """
    Get order book (bid/ask depth) for a symbol.

    Query params:
        symbol  str  e.g. "AAPL"

    Response JSON:
        symbol      str
        bids        list of {price, volume, order_count}
        asks        list of {price, volume, order_count}
        timestamp   str
    """
    symbol = request.args.get("symbol")
    if not symbol:
        return jsonify({"error": "symbol query param required"}), 400

    code = _to_moomoo_code(symbol)

    def _fetch():
        quote_ctx = _get_quote_ctx()

        ret_sub, err_sub = quote_ctx.subscribe([code], [SubType.ORDER_BOOK])
        if ret_sub != RET_OK:
            log.warning("[ORDERBOOK] subscribe failed (may already be subscribed): %s", err_sub)

        return quote_ctx.get_order_book(code)

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_quote_ctx)

        if ret != RET_OK:
            log.error("[ORDERBOOK] get_order_book failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_quote_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        bids = []
        asks = []

        for _, row in data.iterrows():
            entry = {
                "price": _safe_float(row.get("price")),
                "volume": int(_safe_float(row.get("volume"))),
                "order_count": int(_safe_float(row.get("order_num"))),
            }
            side = str(row.get("order_book_bid_ask", ""))
            if side == "Bid":
                bids.append(entry)
            elif side == "Ask":
                asks.append(entry)

        log.info("[ORDERBOOK] %s: %d bids, %d asks", symbol, len(bids), len(asks))
        return jsonify({
            "symbol": symbol,
            "bids": bids,
            "asks": asks,
            "bid_count": len(bids),
            "ask_count": len(asks),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })

    except OpenDUnavailableError as oe:
        log.error("[ORDERBOOK] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[ORDERBOOK] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_quote_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


@app.route("/order_history", methods=["GET"])
def get_order_history():
    """
    Get historical order list.

    Query params:
        code    str  optional, filter by symbol (e.g. "AAPL")
        days    int  lookback days (default 7, max 90)

    Response JSON:
        orders  list of {order_id, symbol, side, qty, price, filled_price,
                         filled_qty, status, create_time, updated_time, remark}
    """
    code_filter = request.args.get("code", "")
    days = min(int(request.args.get("days", 7)), 90)

    if code_filter:
        code_filter = _to_moomoo_code(code_filter)

    start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    end = datetime.now().strftime("%Y-%m-%d")

    def _fetch():
        trd_ctx = _get_trd_ctx()
        return trd_ctx.history_order_list_query(
            trd_env=TRD_ENV,
            acc_id=MOOMOO_ACC_ID,
            code=code_filter,
            start=start,
            end=end,
        )

    try:
        ret, data = _call_opend(_fetch, reset_on_timeout=_reset_trd_ctx)

        if ret != RET_OK:
            log.error("[ORDER_HISTORY] history_order_list_query failed: %s", data)
            _record_opend_error(data)
            with _acquire_opend_lock():
                _reset_trd_ctx()
            return jsonify({"error": str(data)}), 500

        _record_opend_success()
        orders = []
        for _, row in data.iterrows():
            orders.append({
                "order_id": str(row.get("order_id", "")),
                "symbol": _to_magi_symbol(str(row.get("code", ""))),
                "side": str(row.get("trd_side", "")),
                "qty": _safe_float(row.get("qty")),
                "price": _safe_float(row.get("price")),
                "filled_price": _safe_float(row.get("dealt_avg_price")) or None,
                "filled_qty": _safe_float(row.get("dealt_qty")) or None,
                "status": str(row.get("order_status", "")),
                "create_time": str(row.get("create_time", "")),
                "updated_time": str(row.get("updated_time", "")),
                "remark": str(row.get("remark", "")),
            })

        log.info("[ORDER_HISTORY] Returned %d orders (last %d days)", len(orders), days)
        return jsonify({"orders": orders, "count": len(orders), "days": days})

    except OpenDUnavailableError as oe:
        log.error("[ORDER_HISTORY] OpenD unavailable: %s", oe)
        return jsonify({"error": str(oe), "opend_unavailable": True}), 503
    except Exception as e:
        log.exception("[ORDER_HISTORY] Exception")
        _record_opend_error(e)
        try:
            with _acquire_opend_lock():
                _reset_trd_ctx()
        except OpenDUnavailableError:
            pass
        return jsonify({"error": str(e)}), 500


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("BRIDGE_PORT", "11436"))
    log.info("Starting moomoo-bridge on port %d", port)
    if MOOMOO_ACC_ID:
        log.info("OpenD: %s:%s  Market: %s  Env: %s  acc_id: %d (from env)", OPEND_HOST, OPEND_PORT, TRD_MARKET, TRD_ENV_STR, MOOMOO_ACC_ID)
    else:
        log.info("OpenD: %s:%s  Market: %s  Env: %s  acc_id: auto-discover (target: %s)", OPEND_HOST, OPEND_PORT, TRD_MARKET, TRD_ENV_STR, _SIM_ACC_TYPE_TARGET)
    if IS_REAL:
        log.warning("REAL trading environment active. real_orders_enabled=%s", IS_REAL and ALLOW_REAL_ORDERS)
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)

