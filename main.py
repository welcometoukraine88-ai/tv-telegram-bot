import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request

OKX_BASE_URL = "https://www.okx.com"
KYIV_TZ = ZoneInfo("Europe/Kyiv")

OKX_API_KEY = os.getenv("OKX_API_KEY", "").strip()
OKX_SECRET_KEY = os.getenv("OKX_SECRET_KEY", "").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

T1_SPLIT_RATIO = float(os.getenv("T1_SPLIT_RATIO", "0.5"))

daily_report_lock = asyncio.Lock()
last_daily_report_kyiv_date: Optional[str] = None
recent_bot_entries_ms: list[int] = []
okx_request_semaphore = asyncio.Semaphore(4)


def get_margin_usdt() -> float:
    val = float(os.getenv("MARGIN_USDT", "2"))
    if val <= 0:
        raise ValueError("MARGIN_USDT must be > 0")
    return val


def okx_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def sign_request(timestamp: str, method: str, request_path: str, body: str) -> str:
    message = f"{timestamp}{method.upper()}{request_path}{body}"
    mac = hmac.new(
        OKX_SECRET_KEY.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    )
    return base64.b64encode(mac.digest()).decode("utf-8")


def okx_headers(method: str, request_path: str, body: str = "") -> dict[str, str]:
    ts = okx_timestamp()
    return {
        "OK-ACCESS-KEY": OKX_API_KEY,
        "OK-ACCESS-SIGN": sign_request(ts, method, request_path, body),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": OKX_PASSPHRASE,
        "Content-Type": "application/json",
    }


def _safe_float(val: object, default: float = 0.0) -> float:
    if val in (None, ""):
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


async def okx_request_json(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    body_str: str = "",
    private: bool = True,
    max_retries: int = 3,
) -> dict:
    method_u = method.upper()
    last_exc: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        headers = okx_headers(method_u, path, body_str) if private else {"Content-Type": "application/json"}
        try:
            async with okx_request_semaphore:
                if method_u == "GET":
                    r = await client.get(f"{OKX_BASE_URL}{path}", headers=headers, timeout=12.0)
                else:
                    r = await client.post(
                        f"{OKX_BASE_URL}{path}",
                        content=body_str,
                        headers=headers,
                        timeout=12.0,
                    )

            if r.status_code == 429 and attempt < max_retries:
                retry_after = _safe_float(r.headers.get("Retry-After"), 0.0)
                delay = max(retry_after, 0.35 * (2 ** attempt))
                print(f"[OKX 429 RETRY] {method_u} {path} attempt={attempt + 1} sleep={delay:.2f}s")
                await asyncio.sleep(delay)
                continue

            r.raise_for_status()
            return r.json()
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            if exc.response.status_code == 429 and attempt < max_retries:
                await asyncio.sleep(0.35 * (2 ** attempt))
                continue
            raise
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt < max_retries:
                await asyncio.sleep(0.3 * (attempt + 1))
                continue
            raise

    if last_exc:
        raise last_exc
    raise RuntimeError(f"OKX request failed: {method_u} {path}")


def normalize_inst_id(raw_coin: str) -> str:
    c = raw_coin.strip().upper()
    if c.endswith("-SWAP"):
        return c
    if c.endswith(".P"):
        c = c[:-2]
    if "-" in c:
        parts = c.split("-")
        return f"{parts[0]}-{parts[1]}-SWAP"
    if c.endswith("USDT"):
        return f"{c[:-4]}-USDT-SWAP"
    if c.endswith("USDC"):
        return f"{c[:-4]}-USDC-SWAP"
    return f"{c}-USDT-SWAP"


def _parse_optional_price(raw_val: object) -> Optional[float]:
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if not s or s.upper() in ("NA", "NONE", "NULL", "-"):
        return None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", s)
    if not m:
        return None
    return float(m.group(1))


def _extract_field_value(text: str, field_name: str) -> Optional[float]:
    m = re.search(rf"(?im)(?:^|\s|[^\w]){re.escape(field_name)}\s*:\s*([0-9]+(?:\.[0-9]+)?)", text)
    if m:
        return float(m.group(1))
    return None


def _try_extract_coin_tf(text: str) -> tuple[Optional[str], str]:
    coin_match = re.search(r"(?:^|[\"'\s])([A-Za-z0-9._-]{2,30})\s*,\s*([A-Za-z0-9]+)\s*:", text)
    if not coin_match:
        return None, ""
    return coin_match.group(1).strip(), coin_match.group(2).strip()


def parse_signal_payload(raw_text: str) -> dict:
    cleaned = raw_text.strip().strip('"').strip("'").strip()

    # 1. Формат "T1 Reached for <Pattern> ... Long/Short" + "Entry: <price>"
    if re.search(r"(?i)\bT1\s+Reached\b", cleaned):
        coin, tf = _try_extract_coin_tf(cleaned)
        if not coin:
            raise ValueError(f"Missing COIN in T1 Reached alert: {raw_text!r}")
        after_t1 = re.split(r"(?i)\bT1\s+Reached\b", cleaned, maxsplit=1)[1]
        side_match = re.search(r"(?i)\b(LONG|SHORT)\b", after_t1)
        if not side_match:
            raise ValueError(f"Missing LONG/SHORT direction after T1 Reached: {raw_text!r}")
        side = side_match.group(1).upper()
        entry_val = _extract_field_value(cleaned, "Entry")

        return {
            "event": "T1_REACHED",
            "coin": coin,
            "side": side,
            "entry": entry_val,
            "reason": "T1_REACHED",
            "tf": tf,
        }

    # 2. Формат индикатора вида: "AVNTUSDT.P, 15: ... Trade Active: Gartley ... Short\nT1: ...\nEntry: ...\nT2: ...\nSL: ..."
    if re.search(r"(?i)\bTrade\s+Active\s*:", cleaned):
        coin, tf = _try_extract_coin_tf(cleaned)
        if not coin:
            raise ValueError(f"Missing COIN in Trade Active alert: {raw_text!r}")
        after_trade_active = re.split(r"(?i)\bTrade\s+Active\s*:", cleaned, maxsplit=1)[1]
        side_match = re.search(r"(?i)\b(LONG|SHORT)\b", after_trade_active)
        if not side_match:
            raise ValueError(f"Missing LONG/SHORT direction after Trade Active: {raw_text!r}")
        side = side_match.group(1).upper()

        t1_val = _extract_field_value(cleaned, "T1")
        t2_val = _extract_field_value(cleaned, "T2")
        sl_val = _extract_field_value(cleaned, "SL")
        entry_val = _extract_field_value(cleaned, "Entry")

        if t1_val is None or t2_val is None or sl_val is None:
            raise ValueError(f"Missing T1, T2 or SL in Trade Active alert: {raw_text!r}")

        return {
            "event": "ENTRY",
            "coin": coin,
            "side": side,
            "t1": t1_val,
            "t2": t2_val,
            "sl": sl_val,
            "entry_ref": entry_val,
            "reason": "TRADE_ACTIVE",
            "tf": tf,
        }

    # 3. Запасной разбор для pipe/KV/JSON payloads
    cleaned_flat = re.sub(r"[\r\n]+", " ", cleaned).strip()
    parts = [p.strip() for p in cleaned_flat.split("|") if p.strip()]
    kv: dict[str, str] = {}
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            kv[k.strip().upper()] = v.strip().strip('"').strip("'")
        elif ":" in part:
            k, v = part.split(":", 1)
            kv[k.strip().upper()] = v.strip().strip('"').strip("'")

    event_raw = (kv.get("EVENT") or kv.get("ACTION") or "").strip().upper()
    coin = kv.get("COIN") or kv.get("SYMBOL") or kv.get("TICKER")
    side_raw = (kv.get("SIDE") or kv.get("DIRECTION") or "").strip().upper()
    reason = (kv.get("REASON") or "").strip().upper()
    tf = (kv.get("TF") or "").strip()
    t1_raw: object = kv.get("T1") or kv.get("TP1") or kv.get("TP")
    t2_raw: object = kv.get("T2") or kv.get("TP2") or kv.get("T1") or kv.get("TP1") or kv.get("TP")
    sl_raw: object = kv.get("SL")
    entry_raw: object = kv.get("ENTRY")

    if not coin and cleaned.startswith("{"):
        try:
            data = json.loads(cleaned)
            if not event_raw:
                event_raw = str(data.get("event") or data.get("action") or "").strip().upper()
            coin = str(data.get("coin") or data.get("symbol") or data.get("ticker") or "").strip()
            if not side_raw:
                side_raw = str(data.get("side") or data.get("direction") or "").strip().upper()
            if not reason:
                reason = str(data.get("reason") or "").strip().upper()
            if not tf:
                tf = str(data.get("tf") or "").strip()
            t1_raw = data.get("t1", data.get("tp1", data.get("tp", t1_raw)))
            t2_raw = data.get("t2", data.get("tp2", data.get("t1", data.get("tp", t2_raw))))
            sl_raw = data.get("sl", sl_raw)
            entry_raw = data.get("entry", entry_raw)
        except Exception:
            pass

    if not coin:
        extracted_coin, extracted_tf = _try_extract_coin_tf(cleaned)
        if extracted_coin:
            return {
                "event": "IGNORE",
                "coin": extracted_coin,
                "side": None,
                "reason": "NON_ACTION_ALERT",
                "tf": extracted_tf,
            }
        raise ValueError(f"Missing COIN in payload: {raw_text!r}")

    if event_raw in ("T1_REACHED", "T1", "BE", "BREAKEVEN"):
        event = "T1_REACHED"
    elif event_raw in ("EXIT", "CLOSE", "TIME_EXIT", "MAX_HOLD"):
        event = "EXIT"
    elif event_raw in ("ENTRY", "OPEN"):
        event = "ENTRY"
    elif event_raw == "":
        return {
            "event": "IGNORE",
            "coin": coin,
            "side": None,
            "reason": "NON_ACTION_ALERT",
            "tf": tf,
        }
    else:
        raise ValueError(f"Unsupported EVENT {event_raw!r} in payload: {raw_text!r}")

    if side_raw in ("LONG", "BUY"):
        side: Optional[str] = "LONG"
    elif side_raw in ("SHORT", "SELL"):
        side = "SHORT"
    elif event == "EXIT" and side_raw in ("", "UNKNOWN", "ANY", "ALL", "NONE"):
        side = None
    else:
        raise ValueError(f"Invalid or missing SIDE in payload: {raw_text!r}")

    if event == "T1_REACHED":
        return {
            "event": "T1_REACHED",
            "coin": coin,
            "side": side,
            "entry": _parse_optional_price(entry_raw),
            "reason": reason or "T1_REACHED",
            "tf": tf,
        }

    if event == "EXIT":
        return {
            "event": "EXIT",
            "coin": coin,
            "side": side,
            "reason": reason or "EXIT",
            "tf": tf,
        }

    t1_val = _parse_optional_price(t1_raw)
    t2_val = _parse_optional_price(t2_raw)
    sl_val = _parse_optional_price(sl_raw)
    if t1_val is None or sl_val is None:
        raise ValueError(f"Invalid T1/SL in payload: {raw_text!r}")
    if t2_val is None:
        t2_val = t1_val

    return {
        "event": "ENTRY",
        "coin": coin,
        "side": side,
        "t1": t1_val,
        "t2": t2_val,
        "sl": sl_val,
        "entry_ref": _parse_optional_price(entry_raw),
        "reason": reason or "ENTRY",
        "tf": tf,
    }


def decimals_from_step(step_str: str) -> int:
    s = str(step_str).strip()
    if "." not in s:
        return 0
    return max(0, len(s.split(".")[1].rstrip("0")))


def round_step_down(value: float, step: float, decimals: int) -> float:
    if step <= 0:
        return value
    steps = math.floor((value + 1e-12) / step)
    return round(steps * step, decimals)


def format_sz(contracts: float, lot_sz: float, lot_decimals: int) -> str:
    val = round_step_down(contracts, lot_sz, lot_decimals)
    return f"{val:.{lot_decimals}f}" if lot_decimals > 0 else str(int(round(val)))


def format_by_tick(price: float, tick_str: str) -> str:
    tick = float(tick_str)
    if tick <= 0:
        return str(price)
    decimals = decimals_from_step(tick_str)
    val = round(price / tick) * tick
    return f"{val:.{decimals}f}"


async def send_tg_message(client: httpx.AsyncClient, text: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = await client.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=10.0)
        if r.status_code >= 400:
            print(f"[TG ERROR] {r.status_code} {r.text}")
    except Exception as exc:
        print(f"[TG EXCEPTION] {exc}")


async def get_instrument_info(client: httpx.AsyncClient, inst_id: str) -> dict:
    path = f"/api/v5/public/instruments?instType=SWAP&instId={inst_id}"
    data = await okx_request_json(client, "GET", path, private=False)
    if data.get("code") != "0" or not data.get("data"):
        raise HTTPException(status_code=400, detail=f"Instrument not found: {inst_id} ({data})")
    return data["data"][0]


async def get_last_price(client: httpx.AsyncClient, inst_id: str) -> float:
    path = f"/api/v5/market/ticker?instId={inst_id}"
    data = await okx_request_json(client, "GET", path, private=False)
    if data.get("code") != "0" or not data.get("data"):
        raise HTTPException(status_code=400, detail=f"Ticker error: {inst_id} ({data})")
    return float(data["data"][0]["last"])


async def set_max_cross_leverage(client: httpx.AsyncClient, inst_id: str, max_inst_lever: int) -> int:
    for lev in range(max_inst_lever, 0, -1):
        req_path = "/api/v5/account/set-leverage"
        body_str = json.dumps(
            {"instId": inst_id, "lever": str(lev), "mgnMode": "cross"},
            separators=(",", ":"),
        )
        res = await okx_request_json(client, "POST", req_path, body_str=body_str, private=True)
        if res.get("code") == "0":
            return lev
        msg = str(res.get("msg", "")).lower()
        if "leverage" not in msg and "exceed" not in msg and "max" not in msg:
            raise HTTPException(status_code=400, detail=f"set-leverage failed: {res}")
    raise HTTPException(status_code=400, detail=f"Could not set cross leverage for {inst_id}")


async def get_open_positions_map(
    client: httpx.AsyncClient,
    inst_id: str,
) -> dict[str, dict]:
    req_path = f"/api/v5/account/positions?instType=SWAP&instId={inst_id}"
    res = await okx_request_json(client, "GET", req_path, private=True)
    if res.get("code") != "0":
        raise HTTPException(status_code=400, detail=f"positions lookup failed: {res}")

    found: dict[str, dict] = {}
    for pos in res.get("data", []):
        p_side = str(pos.get("posSide") or "").upper()
        p_sz = abs(_safe_float(pos.get("pos"), 0.0))
        if p_side in ("LONG", "SHORT") and p_sz > 0:
            found[p_side] = pos
    return found


async def cancel_pending_orders_for_side(
    client: httpx.AsyncClient,
    inst_id: str,
    pos_side: Optional[str],
) -> None:
    req_path = f"/api/v5/trade/orders-pending?instType=SWAP&instId={inst_id}"
    try:
        res = await okx_request_json(client, "GET", req_path, private=True)
    except Exception as exc:
        print(f"[ORDERS PENDING WARN] {inst_id}: {type(exc).__name__}: {exc}")
        return

    if res.get("code") != "0":
        return

    target_side = pos_side.lower() if pos_side else None
    to_cancel = []
    for row in res.get("data", []):
        ord_pos_side = str(row.get("posSide") or "").lower()
        ord_id = row.get("ordId")
        if ord_id and (target_side is None or not ord_pos_side or ord_pos_side == target_side):
            to_cancel.append({"instId": inst_id, "ordId": str(ord_id)})

    if not to_cancel:
        return

    cancel_path = "/api/v5/trade/cancel-batch-orders"
    for chunk_start in range(0, len(to_cancel), 20):
        chunk = to_cancel[chunk_start : chunk_start + 20]
        body_str = json.dumps(chunk, separators=(",", ":"))
        try:
            await okx_request_json(client, "POST", cancel_path, body_str=body_str, private=True)
        except Exception as exc:
            print(f"[CANCEL ORDER EXC] {inst_id}: {type(exc).__name__}: {exc}")


async def cancel_pending_algos_for_side(
    client: httpx.AsyncClient,
    inst_id: str,
    pos_side: Optional[str],
) -> None:
    to_cancel = []
    target_side = pos_side.lower() if pos_side else None

    for ord_type in ("conditional", "trigger", "oco"):
        req_path = f"/api/v5/trade/orders-algo-pending?instType=SWAP&ordType={ord_type}&instId={inst_id}"
        try:
            res = await okx_request_json(client, "GET", req_path, private=True)
        except Exception as exc:
            print(f"[ALGO PENDING WARN] {inst_id} ({ord_type}): {type(exc).__name__}: {exc}")
            continue

        if res.get("code") != "0":
            print(f"[ALGO PENDING CODE WARN] {inst_id} ({ord_type}): {res}")
            continue

        for algo in res.get("data", []):
            algo_pos_side = str(algo.get("posSide") or "").lower()
            algo_id = algo.get("algoId")
            if algo_id and (target_side is None or not algo_pos_side or algo_pos_side == target_side):
                to_cancel.append({"algoId": str(algo_id), "instId": inst_id})

    if not to_cancel:
        return

    cancel_path = "/api/v5/trade/cancel-algos"
    for chunk_start in range(0, len(to_cancel), 10):
        chunk = to_cancel[chunk_start : chunk_start + 10]
        body_str = json.dumps(chunk, separators=(",", ":"))
        try:
            cres = await okx_request_json(client, "POST", cancel_path, body_str=body_str, private=True)
            if cres.get("code") != "0":
                print(f"[CANCEL ALGO WARN] {cres}")
        except Exception as exc:
            print(f"[CANCEL ALGO EXC] {inst_id}: {type(exc).__name__}: {exc}")


async def close_position_for_side(
    client: httpx.AsyncClient,
    inst_id: str,
    side: str,
    pos_row: dict,
) -> dict:
    contracts = abs(_safe_float(pos_row.get("pos"), 0.0))
    if contracts <= 0:
        return {}

    req_path = "/api/v5/trade/close-position"
    body_obj = {
        "instId": inst_id,
        "mgnMode": "cross",
        "posSide": "long" if side == "LONG" else "short",
    }
    body_str = json.dumps(body_obj, separators=(",", ":"))
    res = await okx_request_json(client, "POST", req_path, body_str=body_str, private=True)
    if res.get("code") != "0":
        raise HTTPException(status_code=400, detail=f"Close position failed: {res}")
    return res


def split_tp_quantities(
    total_contracts: float,
    lot_sz: float,
    lot_decimals: int,
    min_sz: float,
    t1_ratio: float = 0.5,
) -> tuple[float, float]:
    clamped_ratio = min(max(t1_ratio, 0.05), 0.95)
    raw_t1 = total_contracts * clamped_ratio
    t1_qty = round_step_down(raw_t1, lot_sz, lot_decimals)
    t2_qty = round(total_contracts - t1_qty, lot_decimals)

    if t1_qty < min_sz or t2_qty < min_sz:
        return round(total_contracts, lot_decimals), 0.0
    return t1_qty, t2_qty


async def place_cross_market_entry(
    client: httpx.AsyncClient,
    inst_id: str,
    side: str,
    sz_str: str,
) -> dict:
    req_path = "/api/v5/trade/order"
    body_obj = {
        "instId": inst_id,
        "tdMode": "cross",
        "side": "buy" if side == "LONG" else "sell",
        "posSide": "long" if side == "LONG" else "short",
        "ordType": "market",
        "sz": sz_str,
    }
    body_str = json.dumps(body_obj, separators=(",", ":"))
    res = await okx_request_json(client, "POST", req_path, body_str=body_str, private=True)
    if res.get("code") != "0":
        raise HTTPException(status_code=400, detail=f"Entry order failed: {res}")
    return res


async def place_reduce_only_limit_tp(
    client: httpx.AsyncClient,
    inst_id: str,
    side: str,
    sz_str: str,
    px_str: str,
) -> dict:
    req_path = "/api/v5/trade/order"
    body_obj = {
        "instId": inst_id,
        "tdMode": "cross",
        "side": "sell" if side == "LONG" else "buy",
        "posSide": "long" if side == "LONG" else "short",
        "ordType": "limit",
        "px": px_str,
        "sz": sz_str,
        "reduceOnly": True,
    }
    body_str = json.dumps(body_obj, separators=(",", ":"))
    res = await okx_request_json(client, "POST", req_path, body_str=body_str, private=True)
    if res.get("code") != "0":
        raise HTTPException(status_code=400, detail=f"Limit TP failed ({px_str}): {res}")
    return res


async def place_full_position_sl(
    client: httpx.AsyncClient,
    inst_id: str,
    side: str,
    sz_str: str,
    sl_str: str,
) -> dict:
    req_path = "/api/v5/trade/order-algo"
    body_obj = {
        "instId": inst_id,
        "tdMode": "cross",
        "side": "sell" if side == "LONG" else "buy",
        "posSide": "long" if side == "LONG" else "short",
        "ordType": "conditional",
        "sz": sz_str,
        "slTriggerPx": sl_str,
        "slOrdPx": "-1",
        "slTriggerPxType": "last",
        "reduceOnly": True,
    }
    body_str = json.dumps(body_obj, separators=(",", ":"))
    res = await okx_request_json(client, "POST", req_path, body_str=body_str, private=True)
    if res.get("code") != "0":
        raise HTTPException(status_code=400, detail=f"SL algo failed ({sl_str}): {res}")
    return res


def _classify_closed_position_outcome(item: dict) -> str:
    realized = _safe_float(item.get("realizedPnl"), _safe_float(item.get("pnl"), 0.0))
    open_avg = _safe_float(item.get("openAvgPx"), 0.0)
    close_avg = _safe_float(item.get("closeAvgPx"), _safe_float(item.get("avgPx"), 0.0))
    pos_side = str(item.get("posSide") or item.get("direction") or "").lower()

    if open_avg > 0 and close_avg > 0:
        if pos_side == "long":
            return "TP" if close_avg >= open_avg else "SL"
        if pos_side == "short":
            return "TP" if close_avg <= open_avg else "SL"

    if realized > 0:
        return "TP"
    if realized < 0:
        return "SL"
    return "OTHER"


async def _fetch_positions_history_24h(client: httpx.AsyncClient, cutoff_ms: int) -> list[dict]:
    req_path = "/api/v5/account/positions-history?instType=SWAP&limit=100"
    res = await okx_request_json(client, "GET", req_path, private=True)
    if res.get("code") != "0":
        raise RuntimeError(f"positions-history error: {res}")
    return [row for row in res.get("data", []) if int(_safe_float(row.get("uTime"), 0)) >= cutoff_ms]


async def _fetch_open_positions_24h(client: httpx.AsyncClient, cutoff_ms: int) -> list[dict]:
    req_path = "/api/v5/account/positions?instType=SWAP"
    res = await okx_request_json(client, "GET", req_path, private=True)
    if res.get("code") != "0":
        raise RuntimeError(f"positions error: {res}")
    opened = []
    for row in res.get("data", []):
        pos_sz = abs(_safe_float(row.get("pos"), 0.0))
        c_time = int(_safe_float(row.get("cTime"), 0))
        if pos_sz > 0 and c_time >= cutoff_ms:
            opened.append(row)
    return opened


async def _fetch_bills_pnl_24h(client: httpx.AsyncClient, cutoff_ms: int) -> Optional[float]:
    total = 0.0
    matched = False
    after_id: Optional[str] = None
    seen_ids: set[str] = set()

    for _ in range(20):
        req_path = "/api/v5/account/bills?instType=SWAP&limit=100"
        if after_id:
            req_path += f"&after={after_id}"

        res = await okx_request_json(client, "GET", req_path, private=True)
        if res.get("code") != "0":
            return total if matched else None

        rows = res.get("data", [])
        if not rows:
            break

        oldest_in_page = cutoff_ms + 1
        reached_older_than_cutoff = False

        for row in rows:
            bill_id = str(row.get("billId") or "")
            ts_ms = int(_safe_float(row.get("ts"), 0))
            if ts_ms > 0 and ts_ms < oldest_in_page:
                oldest_in_page = ts_ms

            if ts_ms < cutoff_ms:
                reached_older_than_cutoff = True
                continue

            dedup_key = bill_id or json.dumps(row, sort_keys=True, separators=(",", ":"))
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)

            pnl_val = _safe_float(row.get("pnl"), 0.0)
            fee_val = _safe_float(row.get("fee"), 0.0)
            funding_val = _safe_float(row.get("fundingFee"), _safe_float(row.get("funding"), 0.0))
            total += pnl_val + fee_val + funding_val
            matched = True

        if reached_older_than_cutoff or len(rows) < 100:
            break

        next_after = str(rows[-1].get("billId") or "").strip()
        if not next_after or next_after == after_id:
            break
        after_id = next_after

    return total if matched else 0.0


async def maybe_send_daily_report_kyiv(client: httpx.AsyncClient) -> None:
    global last_daily_report_kyiv_date, recent_bot_entries_ms

    now_kyiv = datetime.now(KYIV_TZ)
    if now_kyiv.hour != 22:
        return

    today_str = now_kyiv.strftime("%Y-%m-%d")

    async with daily_report_lock:
        if last_daily_report_kyiv_date == today_str:
            return

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        cutoff_ms = now_ms - 24 * 60 * 60 * 1000
        recent_bot_entries_ms = [ts for ts in recent_bot_entries_ms if ts >= cutoff_ms]

        closed_rows = await _fetch_positions_history_24h(client, cutoff_ms)
        open_now_24h = await _fetch_open_positions_24h(client, cutoff_ms)

        opened_from_closed_24h = sum(
            1 for row in closed_rows if int(_safe_float(row.get("cTime"), 0)) >= cutoff_ms
        )
        opened_count = max(
            len(recent_bot_entries_ms),
            len(open_now_24h) + opened_from_closed_24h,
        )

        tp_count = 0
        sl_count = 0
        other_count = 0
        closed_realized_sum = 0.0

        for row in closed_rows:
            outcome = _classify_closed_position_outcome(row)
            if outcome == "TP":
                tp_count += 1
            elif outcome == "SL":
                sl_count += 1
            else:
                other_count += 1
            closed_realized_sum += _safe_float(row.get("realizedPnl"), _safe_float(row.get("pnl"), 0.0))

        bills_pnl = await _fetch_bills_pnl_24h(client, cutoff_ms)
        total_pnl = bills_pnl if bills_pnl is not None else closed_realized_sum

        sign_pnl = "+" if total_pnl >= 0 else ""
        lines = [
            f"📊 Отчёт за 24ч ({today_str}, Киев)",
            f"Открыто позиций: {opened_count}",
            f"Закрыто позиций: {len(closed_rows)}",
            f"TP: {tp_count} | SL: {sl_count}",
        ]
        if other_count > 0:
            lines.append(f"Прочие закрытия: {other_count}")
        lines.append(f"Итоговый PnL (с комиссиями и фандингом): {sign_pnl}{total_pnl:.4f} USDT")

        await send_tg_message(client, "\n".join(lines))
        last_daily_report_kyiv_date = today_str


app = FastAPI(title="OKX Cross Webhook")


@app.post("/webhook")
async def webhook(request: Request):
    if not (OKX_API_KEY and OKX_SECRET_KEY and OKX_PASSPHRASE):
        raise HTTPException(status_code=500, detail="OKX credentials are not configured")

    raw_bytes = await request.body()
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    print(f"[WEBHOOK RAW] {raw_text!r}")

    try:
        sig = parse_signal_payload(raw_text)
        inst_id = normalize_inst_id(sig["coin"])

        async with httpx.AsyncClient() as client:
            if sig["event"] == "IGNORE":
                print(f"[WEBHOOK IGNORE] {inst_id} reason={sig.get('reason')}")
                try:
                    await maybe_send_daily_report_kyiv(client)
                except Exception as rep_exc:
                    print(f"[DAILY REPORT ERROR] {type(rep_exc).__name__}: {rep_exc}")
                return {
                    "status": "ignored",
                    "instId": inst_id,
                    "reason": sig.get("reason"),
                }

            if sig["event"] == "T1_REACHED":
                target_side = sig["side"]
                positions_map = await get_open_positions_map(client, inst_id)
                open_pos = positions_map.get(target_side) if target_side else None

                if open_pos is None:
                    print(f"[T1_REACHED NOOP] No open position for {inst_id} side={target_side}")
                    return {
                        "status": "ok",
                        "event": "T1_REACHED",
                        "action": "noop_no_position",
                        "instId": inst_id,
                        "side": target_side,
                    }

                inst = await get_instrument_info(client, inst_id)
                tick_sz = inst.get("tickSz", "0.01")
                lot_sz = float(inst.get("lotSz", "1"))
                lot_decimals = decimals_from_step(str(lot_sz))

                raw_pos_sz = abs(_safe_float(open_pos.get("pos"), 0.0))
                pos_sz_str = format_sz(raw_pos_sz, lot_sz, lot_decimals)

                be_price = sig.get("entry")
                if be_price is None or be_price <= 0:
                    be_price = _safe_float(open_pos.get("avgPx"), 0.0)
                if be_price <= 0:
                    raise HTTPException(status_code=400, detail=f"Missing Entry price for T1_REACHED on {inst_id}")

                be_sl_str = format_by_tick(be_price, tick_sz)

                await cancel_pending_algos_for_side(client, inst_id, target_side)
                sl_res = await place_full_position_sl(
                    client=client,
                    inst_id=inst_id,
                    side=target_side,
                    sz_str=pos_sz_str,
                    sl_str=be_sl_str,
                )

                be_msg = (
                    f"🛡 T1 Reached -> Стоп в безубыток ({target_side})\n"
                    f"Монета: {inst_id}\n"
                    f"Новый SL (Entry): {be_sl_str} | Объём: {pos_sz_str}"
                )
                await send_tg_message(client, be_msg)

                try:
                    await maybe_send_daily_report_kyiv(client)
                except Exception as rep_exc:
                    print(f"[DAILY REPORT ERROR] {type(rep_exc).__name__}: {rep_exc}")

                return {
                    "status": "ok",
                    "event": "T1_REACHED",
                    "action": "sl_moved_to_entry",
                    "instId": inst_id,
                    "side": target_side,
                    "contracts": pos_sz_str,
                    "new_sl": be_sl_str,
                    "okx": {"sl": sl_res},
                }

            if sig["event"] == "EXIT":
                target_side = sig["side"]
                positions_map = await get_open_positions_map(client, inst_id)

                open_pos: Optional[dict] = None
                resolved_side: Optional[str] = target_side

                if target_side is not None:
                    open_pos = positions_map.get(target_side)
                elif positions_map:
                    resolved_side, open_pos = next(iter(positions_map.items()))

                await cancel_pending_orders_for_side(client, inst_id, resolved_side)
                await cancel_pending_algos_for_side(client, inst_id, resolved_side)

                close_res: Optional[dict] = None
                closed_now = False
                if open_pos is not None and resolved_side is not None:
                    close_res = await close_position_for_side(client, inst_id, resolved_side, open_pos)
                    closed_now = True
                    reason_label = sig.get("reason") or "EXIT"
                    exit_msg = (
                        f"⏱ Выход ({reason_label}): {resolved_side}\n"
                        f"Монета: {inst_id}\n"
                        f"Контрактов закрыто: {abs(_safe_float(open_pos.get('pos'), 0.0))}"
                    )
                    await send_tg_message(client, exit_msg)
                else:
                    print(f"[EXIT NOOP] No open position for {inst_id} side={target_side}")

                try:
                    await maybe_send_daily_report_kyiv(client)
                except Exception as rep_exc:
                    print(f"[DAILY REPORT ERROR] {type(rep_exc).__name__}: {rep_exc}")

                return {
                    "status": "ok",
                    "event": "EXIT",
                    "action": "closed" if closed_now else "noop_no_position",
                    "instId": inst_id,
                    "side": resolved_side,
                    "reason": sig.get("reason"),
                    "okx": close_res,
                }

            margin = get_margin_usdt()
            target_side = sig["side"]
            opposite_side = "SHORT" if target_side == "LONG" else "LONG"

            inst = await get_instrument_info(client, inst_id)
            price = await get_last_price(client, inst_id)
            tick_sz = inst.get("tickSz", "0.01")
            entry_str = format_by_tick(price, tick_sz)

            max_lev = int(float(inst.get("lever", "20")))
            applied_lev = await set_max_cross_leverage(client, inst_id, max_lev)

            ct_val = float(inst.get("ctVal", "1"))
            lot_sz = float(inst.get("lotSz", "1"))
            min_sz = float(inst.get("minSz", str(lot_sz)))

            lot_decimals = decimals_from_step(str(lot_sz))
            notional_usdt = margin * applied_lev
            raw_contracts = notional_usdt / (price * ct_val)
            total_contracts = round_step_down(raw_contracts, lot_sz, lot_decimals)

            if total_contracts < min_sz:
                raise HTTPException(
                    status_code=400,
                    detail=f"Size {total_contracts} < minSz {min_sz} for {inst_id}",
                )

            t1_qty, t2_qty = split_tp_quantities(
                total_contracts=total_contracts,
                lot_sz=lot_sz,
                lot_decimals=lot_decimals,
                min_sz=min_sz,
                t1_ratio=T1_SPLIT_RATIO,
            )

            sz_total_str = format_sz(total_contracts, lot_sz, lot_decimals)
            sz_t1_str = format_sz(t1_qty, lot_sz, lot_decimals)
            sz_t2_str = format_sz(t2_qty, lot_sz, lot_decimals)

            t1_str = format_by_tick(sig["t1"], tick_sz)
            t2_str = format_by_tick(sig["t2"], tick_sz)
            sl_str = format_by_tick(sig["sl"], tick_sz)

            positions_map = await get_open_positions_map(client, inst_id)
            existing_same = positions_map.get(target_side)
            existing_opposite = positions_map.get(opposite_side)

            is_reversal = existing_opposite is not None

            if is_reversal and existing_opposite is not None:
                await cancel_pending_orders_for_side(client, inst_id, opposite_side)
                await cancel_pending_algos_for_side(client, inst_id, opposite_side)
                await close_position_for_side(client, inst_id, opposite_side, existing_opposite)
            elif existing_same is not None:
                await cancel_pending_orders_for_side(client, inst_id, target_side)
                await cancel_pending_algos_for_side(client, inst_id, target_side)

            entry_res = await place_cross_market_entry(
                client=client,
                inst_id=inst_id,
                side=target_side,
                sz_str=sz_total_str,
            )

            tp1_res = await place_reduce_only_limit_tp(
                client=client,
                inst_id=inst_id,
                side=target_side,
                sz_str=sz_t1_str,
                px_str=t1_str,
            )

            tp2_res: Optional[dict] = None
            if t2_qty > 0:
                tp2_res = await place_reduce_only_limit_tp(
                    client=client,
                    inst_id=inst_id,
                    side=target_side,
                    sz_str=sz_t2_str,
                    px_str=t2_str,
                )

            sl_res = await place_full_position_sl(
                client=client,
                inst_id=inst_id,
                side=target_side,
                sz_str=sz_total_str,
                sl_str=sl_str,
            )

            recent_bot_entries_ms.append(int(datetime.now(timezone.utc).timestamp() * 1000))

            dot = "🟢" if target_side == "LONG" else "🔴"
            header = f"{dot} Вход: {target_side} | 🔄 ПЕРЕВОРОТ" if is_reversal else f"{dot} Вход: {target_side}"
            tp_line = (
                f"T1 ({sz_t1_str}): {t1_str} | T2 ({sz_t2_str}): {t2_str}"
                if t2_qty > 0
                else f"T1/Full ({sz_t1_str}): {t1_str}"
            )
            open_msg = (
                f"{header}\n"
                f"Монета: {inst_id}\n"
                f"Маржа: {margin:.2f} USDT | Плечо: {applied_lev}x | Всего: {sz_total_str}\n"
                f"Вход: {entry_str} | SL ({sz_total_str}): {sl_str}\n"
                f"{tp_line}"
            )
            await send_tg_message(client, open_msg)

            try:
                await maybe_send_daily_report_kyiv(client)
            except Exception as rep_exc:
                print(f"[DAILY REPORT ERROR] {type(rep_exc).__name__}: {rep_exc}")

        return {
            "status": "ok",
            "event": "ENTRY",
            "instId": inst_id,
            "side": target_side,
            "reversal": is_reversal,
            "entry": entry_str,
            "margin_usdt": margin,
            "leverage": applied_lev,
            "contracts_total": sz_total_str,
            "contracts_t1": sz_t1_str,
            "contracts_t2": sz_t2_str if t2_qty > 0 else "0",
            "t1": t1_str,
            "t2": t2_str if t2_qty > 0 else t1_str,
            "sl": sl_str,
            "okx": {
                "entry": entry_res,
                "tp1": tp1_res,
                "tp2": tp2_res,
                "sl": sl_res,
            },
        }
    except HTTPException as exc:
        print(f"[WEBHOOK ERROR] {exc.status_code} {exc.detail}")
        raise
    except Exception as exc:
        print(f"[WEBHOOK ERROR] {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=400, detail=str(exc))
