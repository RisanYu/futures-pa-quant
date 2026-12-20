"""模拟盘实时浮盈浮亏监控：启动后访问 http://127.0.0.1:3000

远程访问：python dashboard/server.py --public --tls
  --public 绑定 0.0.0.0:8443，并强制令牌鉴权
  --tls    使用 state/cert.pem 与 state/key.pem
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workflow.risk import daily_principal, floor_equity, notional_value, phase, risk_budget
from workflow.settings import ALPHA_WORK_DIR, CASH_RESERVE_PCT, DATA_DIR, PAPER_ACCOUNT_PATH, PENDING_ORDERS_PATH, STATE_DIR, UNIVERSE  # noqa: E402

HOST, PORT = "127.0.0.1", 3000
PUBLIC_PORT = 8443
INDEX = Path(__file__).with_name("index.html")
REVIEW = Path(__file__).with_name("review.html")
TRAINING = Path(__file__).with_name("training.html")
LAST_RUN = STATE_DIR / "last_run.json"
PID_PATH = STATE_DIR / "dashboard.pid"
TOKEN_PATH = STATE_DIR / "access_token.txt"
CERT_PATH = STATE_DIR / "cert.pem"
KEY_PATH = STATE_DIR / "key.pem"
BY_CODE = {v.code: v for v in UNIVERSE}
BY_SINA = {v.sina: v.code for v in UNIVERSE}

REQUIRE_AUTH = False


def access_token() -> str:
    try:
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    TOKEN_PATH.write_text(token, encoding="utf-8")
    return token


def _authorized(handler: BaseHTTPRequestHandler) -> bool:
    if not REQUIRE_AUTH:
        return True
    expected = access_token()
    query = parse_qs(urlparse(handler.path).query)
    supplied = (query.get("token") or [""])[0]
    if not supplied:
        header = handler.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
    if not supplied:
        cookie = handler.headers.get("Cookie", "")
        match = re.search(r"qt_token=([^;]+)", cookie)
        supplied = match.group(1) if match else ""
    return secrets.compare_digest(supplied, expected)

_lock = threading.Lock()
_cache: dict = {"fetched_at": 0.0, "prices": {}}


def _live_prices(codes: list[str]) -> dict[str, float]:
    """一次请求取回全部持仓品种的最新价；请求失败时沿用上一次的价格。"""
    with _lock:
        cached = {code: price for code, price in _cache["prices"].items() if code in codes}
    if len(cached) == len(codes) and time.time() - _cache["fetched_at"] < 2:
        return cached
    try:
        url = "https://hq.sinajs.cn/list=" + ",".join("nf_" + BY_CODE[code].sina for code in codes)
        response = requests.get(url, headers={"Referer": "https://www.finance.sina.com.cn"}, timeout=6)
        response.encoding = "gbk"
        prices = {}
        for sina, raw in re.findall(r'var hq_str_nf_(\w+)="([^"]*)"', response.text):
            fields = raw.split(",")
            price = float(fields[6]) if len(fields) > 6 else 0.0
            if price > 0 and sina in BY_SINA:
                prices[BY_SINA[sina]] = price
        if prices:
            with _lock:
                _cache["prices"].update(prices)
                _cache["fetched_at"] = time.time()
    except Exception:  # noqa: BLE001
        pass
    with _lock:
        return {code: price for code, price in _cache["prices"].items() if code in codes}


def _closing_prices() -> dict:
    try:
        return json.loads(LAST_RUN.read_text(encoding="utf-8")).get("prices") or {}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def _snapshot() -> dict:
    if not PAPER_ACCOUNT_PATH.exists():
        return {"status": "no_account"}
    try:
        account = json.loads(PAPER_ACCOUNT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # 工作流正在写入账户文件
        return {"status": "loading"}

    positions = list(account["positions"].values())
    # 空仓时也持续取行情，否则页面上的行情时间会停住
    prices = _live_prices([v.code for v in UNIVERSE])
    prices = {**_closing_prices(), **prices}
    unrealized = 0.0
    rows = []
    for pos in positions:
        code = pos["symbol"]
        sign = 1 if pos["direction"] == "long" else -1
        price = prices.get(code)
        pnl = (price - pos["open_price"]) * BY_CODE[code].multiplier * pos["volume"] * sign if price else None
        unrealized += pnl or 0.0
        rows.append(
            {
                "code": pos["symbol"],
                "name": BY_CODE[code].name,
                "direction": "多" if sign > 0 else "空",
                "volume": pos["volume"],
                "open_price": pos["open_price"],
                "price": price,
                "change_pct": round(sign * (price / pos["open_price"] - 1) * 100, 2) if price else None,
                "pnl": pnl,
                "stop_loss": pos.get("stop_loss"),
                "take_profit": pos.get("take_profit"),
            }
        )

    fills = account.get("fills", [])
    realized = sum(fill["pnl"] for fill in fills)
    fees = sum(fill["fee"] for fill in fills)
    slippage_paid = sum(fill.get("slippage_cost", 0.0) for fill in fills)
    closing_cost = sum(
        (BY_CODE[pos["symbol"]].fee_per_lot + BY_CODE[pos["symbol"]].price_tick * BY_CODE[pos["symbol"]].multiplier) * pos["volume"]
        for pos in positions
    )
    margin = sum(pos["margin"] for pos in positions)
    equity = account["cash"] + margin + unrealized
    notional = sum((prices.get(pos["symbol"]) or pos["open_price"]) * BY_CODE[pos["symbol"]].multiplier * pos["volume"] for pos in positions)
    try:
        pending_raw = json.loads(PENDING_ORDERS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pending_raw = []
    pending = [
        {
            "name": BY_CODE[o["code"]].name,
            "direction": "多" if o["direction"] == "long" else "空",
            "order_type": o["order_type"],
            "lots": o["lots"],
            "entry_price": o["entry_price"],
            "price": prices.get(o["code"]),
            "dist_pct": round((o["entry_price"] / prices[o["code"]] - 1) * 100, 2) if prices.get(o["code"]) else None,
            "expires_at": (o.get("expires_at") or "")[11:16],
        }
        for o in pending_raw
        if o.get("code") in BY_CODE
    ]
    from workflow import token_cost

    tc = token_cost.summary()
    return {
        "status": "ok",
        "updated_at": datetime.now().strftime("%H:%M:%S"),
        "quotes_at": datetime.fromtimestamp(_cache["fetched_at"]).strftime("%H:%M:%S") if _cache["fetched_at"] else None,
        "initial_cash": account["initial_cash"],
        "cash": account["cash"],
        "margin": margin,
        "equity": equity,
        "unrealized": unrealized,
        "realized": realized,
        "fees": fees,
        "net_pnl": equity - account["initial_cash"],
        "friction": {"fee": fees, "slippage": slippage_paid, "token": tc["token_total"],
                     "total": fees + slippage_paid + tc["token_total"]},
        "closing_cost": round(closing_cost, 2),
        "principal_floor": floor_equity(),
        "phase": phase(),
        "daily_principal": daily_principal(),
        "risk_budget": risk_budget(equity),
        "cash_reserve_required": CASH_RESERVE_PCT * equity,
        "room_to_floor": equity - floor_equity(),
        "notional": notional,
        "leverage": notional / equity if equity else 0,
        "pending": pending,
        "positions": rows,
    }


def _kline(code: str, limit: int = 150, tf: str = "D1") -> dict:
    import pandas as pd

    if code not in BY_CODE:
        return {"error": "unknown code"}
    if tf not in ("D1", "15", "1"):
        tf = "D1"
    try:
        if tf == "D1":
            df = pd.read_parquet(DATA_DIR / f"{code}_D1.parquet").tail(limit)
        else:
            from workflow import store

            df = store.load_candles(code, tf)
            if df is None or df.empty:
                return {"error": "no data"}
            df = df.tail(limit)
    except OSError:
        return {"error": "no data"}
    bars = [
        {"t": int(r.time) * 1000, "o": float(r.open), "h": float(r.high), "l": float(r.low), "c": float(r.close), "v": float(r.tick_volume)}
        for r in df.itertuples()
    ]
    return {"code": code, "name": BY_CODE[code].name, "bars": bars, "tf": tf}


def _trades() -> dict:
    try:
        account = json.loads(PAPER_ACCOUNT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"fills": [], "pending": []}
    equity = float(account.get("initial_cash") or 5000)
    fills = []
    for f in account.get("fills") or []:
        equity += (f.get("pnl") or 0) - (f.get("fee") or 0)
        stored = f.get("equity_after") or 0
        code = f.get("symbol")
        inst = BY_CODE.get(code)
        notional = (f.get("price") or 0) * (inst.multiplier if inst else 1) * (f.get("volume") or 0)
        base_equity = stored if stored > 0 else equity
        leverage = round(notional / base_equity, 2) if base_equity else None
        fills.append(
            {
                "time": f.get("time", "").replace("T", " ")[5:16],
                "iso": f.get("time", ""),
                "code": code,
                "name": BY_CODE[f["symbol"]].name if f.get("symbol") in BY_CODE else f.get("symbol"),
                "action": {"open_long": "开多", "open_short": "开空", "close_long": "平多", "close_short": "平空"}.get(f.get("action"), f.get("action")),
                "volume": f.get("volume"),
                "price": f.get("price"),
                "pnl": f.get("pnl"),
                "fee": round((f.get("fee") or 0) + (f.get("slippage_cost") or 0), 2),
                "notional": round(notional, 2),
                "leverage": leverage,
                "reason": (f.get("reason") or "")[:40],
            }
        )
    fills = fills[-40:]
    pending = []
    try:
        for o in json.loads(PENDING_ORDERS_PATH.read_text(encoding="utf-8")):
            pending.append(
                {
                    "code": o.get("code"),
                    "name": BY_CODE[o["code"]].name if o.get("code") in BY_CODE else o.get("code"),
                    "order_type": o.get("order_type"),
                    "direction": "多" if o.get("direction") == "long" else "空",
                    "lots": o.get("lots"),
                    "entry_price": o.get("entry_price"),
                    "expires_at": (o.get("expires_at") or "")[11:16],
                }
            )
    except (OSError, json.JSONDecodeError):
        pass
    return {"fills": fills, "pending": pending}


def _training() -> dict:
    """训练/拟合状态：步数/目标/是否在训/得分/策略链/样本外对比/过拟合警示。"""
    import re as _re
    import subprocess

    from workflow import store
    from workflow.calendar import is_trading_day

    now = datetime.now()
    log_path = STATE_DIR / "nightly_mine.log"
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    target = 1000
    for line in reversed(lines):
        m = _re.search(r"目标提升到 (\d+)", line) or _re.search(r"目标 (\d+) 步", line)
        if m:
            target = int(m.group(1))
            break
    running_codes = set()
    try:
        q = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe' or Name='python3.13.exe' or Name='pythonw3.13.exe'\" | "
             "Where-Object { $_.CommandLine -like '*alpha_worker.py*' } | Select-Object -ExpandProperty CommandLine")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", q], capture_output=True, timeout=30,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode("gbk", "replace")
        for mm in _re.finditer(r"--data-file[ =]\S*?(\w+)_D1\.parquet", out):
            running_codes.add(mm.group(1))
    except Exception:  # noqa: BLE001
        pass
    deadline = now.replace(hour=8, minute=0, second=0, microsecond=0)
    from datetime import timedelta as _td

    while deadline <= now or not is_trading_day(deadline.date()):
        deadline += _td(days=1)
    symbols = []
    for v in UNIVERSE:
        ck = sorted((ALPHA_WORK_DIR / "checkpoints").glob(f"ckpt_{v.code}_step_*.pt"))
        steps = int(ck[-1].stem.rsplit("_", 1)[-1]) if ck else 0
        best, metrics = {}, {}
        try:
            best = json.loads((ALPHA_WORK_DIR / "strategies" / f"best_{v.code}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        try:
            metrics = json.loads((ALPHA_WORK_DIR / f"metrics_{v.code}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        oos = metrics.get("oos") or {}
        tr, oo = metrics.get("total_return"), oos.get("total_return")
        if oo is None:
            fit = "无样本外"
        elif oo < 0:
            fit = "样本外亏损"
        elif tr and tr > 0 and oo < 0.3 * tr:
            fit = "疑似过拟合"
        else:
            fit = "样本外确认"
        symbols.append({
            "code": v.code, "name": v.name, "steps": steps, "target": target,
            "running": v.code in running_codes, "score": best.get("best_score"),
            "train_steps": best.get("train_steps"), "formula": best.get("formula_decoded"),
            "metrics": metrics, "fit": fit,
        })
    return {"symbols": symbols, "target": target, "deadline": deadline.strftime("%m-%d %H:%M"),
            "log_tail": lines[-6:], "updated_at": now.strftime("%H:%M:%S")}


def _benchmark() -> dict:
    """红利低波全收益基准（外部研究披露口径），仅供路径形态对照，非业绩承诺。"""
    path = ROOT / "docs" / "benchmark_h20269.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"error": "no benchmark data"}


def _equity_curve() -> dict:
    """按日重建模拟盘权益曲线（含摩擦），取每日最后一笔权益快照。"""
    try:
        account = json.loads(PAPER_ACCOUNT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"points": []}
    initial = float(account.get("initial_cash") or 5000)
    daily: dict = {}
    eq = initial
    for f in account.get("fills") or []:
        eq += (f.get("pnl") or 0) - (f.get("fee") or 0)
        stored = f.get("equity_after") or 0
        day = (f.get("time") or "")[:10]
        if day:
            daily[day] = stored if stored > 0 else eq
    points = [{"d": d, "v": round(v, 2)} for d, v in sorted(daily.items())]
    return {"initial": initial, "points": points}


def _weekend() -> dict:
    """休市/周末运行状态：真实盘最后活动 + 周末回放累计 + 进程心跳，让"在跑"可见。"""
    from workflow import store
    from workflow.calendar import is_trading_day

    journal = STATE_DIR / "weekend_sim.jsonl"
    recs = []
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    pnls_n = sum(r.get("closes", 0) for r in recs)
    net = sum(r.get("net", 0) for r in recs)
    wins = sum(r.get("closes", 0) * r.get("win", 0) / 100 for r in recs)
    last_fill = store.query("SELECT MAX(time) t FROM fills")[0]["t"]
    last_dec = store.query("SELECT MAX(ts) t FROM decisions")[0]["t"]

    def hb(name):
        p = STATE_DIR / name
        return datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds") if p.exists() else None

    return {
        "trading_day": is_trading_day(datetime.now().date()),
        "last_fill": last_fill,
        "last_decision": last_dec,
        "weekend_batches": len(recs),
        "weekend_closes": pnls_n,
        "weekend_mean": round(net / pnls_n, 1) if pnls_n else None,
        "weekend_win": round(wins / pnls_n * 100, 1) if pnls_n else None,
        "weekend_net": round(net, 1),
        "weekend_breaches": sum(r.get("floor_breaches", 0) for r in recs),
        "last_batch": recs[-1]["ts"] if recs else None,
        "heartbeat": {"session": hb("session.log"), "weekend": hb("weekend_sim.log"), "sync": hb("data_sync.log")},
    }


def _strategy(code: str) -> dict:
    from workflow import store

    best, metrics = {}, {}
    try:
        best = json.loads((ALPHA_WORK_DIR / "strategies" / f"best_{code}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    try:
        metrics = json.loads((ALPHA_WORK_DIR / f"metrics_{code}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    decisions = store.query("SELECT ts, pa_order_type, pa_direction, pa_confidence, pa_reason, manager_lots, manager_reason, rollout_json FROM decisions WHERE code=? ORDER BY id DESC LIMIT 12", (code,))
    practice = store.query("SELECT ts, kind, scenario_ts, direction, order_type, exit_kind, pnl FROM practice WHERE code=? ORDER BY id DESC LIMIT 12", (code,))
    fills = [f for f in _trades()["fills"] if f.get("code") == code]
    return {"best": best, "metrics": metrics, "decisions": decisions, "practice": practice, "fills": fills}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        # 证书签发验证文件必须公开可访问，不带令牌
        if route.startswith("/.well-known/acme-challenge/"):
            name = route.rsplit("/", 1)[-1]
            path = STATE_DIR / "acme-challenge" / name
            if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name) and path.exists():
                body = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()
            return
        if not _authorized(self):
            body = "需要访问令牌：在网址后加 ?token=你的令牌（令牌见 state/access_token.txt）".encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        set_cookie = REQUIRE_AUTH and bool(parse_qs(urlparse(self.path).query).get("token"))
        if self.path.startswith("/api/account"):
            body, content_type = json.dumps(_snapshot(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
        elif self.path.startswith("/api/kline"):
            query = parse_qs(urlparse(self.path).query)
            code = (query.get("code") or [""])[0]
            tf = (query.get("tf") or ["D1"])[0]
            limit = 300 if tf in ("15", "1") else 150
            body = json.dumps(_kline(code, limit=limit, tf=tf), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif self.path.startswith("/api/trades"):
            body, content_type = json.dumps(_trades(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
        elif self.path.startswith("/api/benchmark"):
            body, content_type = json.dumps(_benchmark(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
        elif self.path.startswith("/api/equity_curve"):
            body, content_type = json.dumps(_equity_curve(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
        elif self.path.startswith("/api/weekend"):
            body, content_type = json.dumps(_weekend(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
        elif self.path.startswith("/api/symbols"):
            body = json.dumps([{"code": v.code, "name": v.name} for v in UNIVERSE], ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif self.path.startswith("/api/message"):
            from workflow import notify

            kind = "daily" if "type=daily" in self.path else "risk" if "type=risk" in self.path else "analysis"
            if kind == "analysis":
                try:
                    result = json.loads((STATE_DIR / "last_run.json").read_text(encoding="utf-8"))
                    text = notify.format_analysis(result)
                except (OSError, json.JSONDecodeError):
                    text = "还没有运行过工作流"
            elif kind == "daily":
                text = notify.format_pnl()
            else:
                text = "风控消息由守护进程在触发时推送，或读取 state/notify_outbox.jsonl"
            body, content_type = text.encode("utf-8"), "text/plain; charset=utf-8"
        elif self.path.startswith("/api/report"):
            from workflow import notify

            try:
                result = json.loads((STATE_DIR / "last_run.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                result = {}
            payload = {"analysis": result, "pnl": notify._pnl(), "message": notify.format_analysis(result) if result else ""}
            body, content_type = json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
        elif self.path.startswith("/api/review"):
            from workflow import review

            query = parse_qs(urlparse(self.path).query)
            try:
                days = max(1, min(90, int((query.get("days") or ["14"])[0])))
            except ValueError:
                days = 14
            body = json.dumps(review.build_review(days), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif self.path.startswith("/api/scorecard"):
            from workflow import scorecard

            body = json.dumps(scorecard.summary(), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif self.path.startswith("/api/sources"):
            from workflow import sources

            body = json.dumps(sources.status(), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif self.path.startswith("/api/training"):
            body = json.dumps(_training(), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif self.path.startswith("/api/strategy"):
            query = parse_qs(urlparse(self.path).query)
            body = json.dumps(_strategy((query.get("code") or ["fg"])[0]), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif route in ("/terminal.css",):
            body, content_type = (Path(__file__).with_name("terminal.css")).read_bytes(), "text/css; charset=utf-8"
        elif route in ("/quantstats",):
            p = STATE_DIR / "quantstats_report.html"
            if p.exists():
                body, content_type = p.read_bytes(), "text/html; charset=utf-8"
            else:
                body, content_type = "尚未生成评估报告：运行 python weekly_report.py".encode("utf-8"), "text/plain; charset=utf-8"
        elif route in ("/training", "/training.html"):
            body, content_type = TRAINING.read_bytes(), "text/html; charset=utf-8"
        elif self.path.startswith("/api/heatmap"):
            from workflow import review

            body = json.dumps(review.build_heatmap(), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif route in ("/review", "/review.html"):
            body, content_type = REVIEW.read_bytes(), "text/html; charset=utf-8"
        elif route in ("/", "/index.html"):
            body, content_type = INDEX.read_bytes(), "text/html; charset=utf-8"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if set_cookie:
            self.send_header("Set-Cookie", f"qt_token={access_token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


class Server(ThreadingHTTPServer):
    # Windows 下默认允许重复绑定同一端口，会造成多个服务同时响应，这里关闭该行为
    allow_reuse_address = False


def main() -> None:
    global REQUIRE_AUTH
    parser = argparse.ArgumentParser(description="模拟盘监控服务")
    parser.add_argument("--public", action="store_true", help=f"绑定 0.0.0.0:{PUBLIC_PORT} 并强制令牌鉴权")
    parser.add_argument("--tls", action="store_true", help="启用 HTTPS，需要 state/cert.pem 与 state/key.pem")
    parser.add_argument("--port", type=int, help="自定义端口")
    args = parser.parse_args()

    host = "0.0.0.0" if args.public else HOST
    port = args.port or (PUBLIC_PORT if args.public else PORT)
    REQUIRE_AUTH = args.public
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        server = Server((host, port), Handler)
    except OSError:
        print(f"端口 {port} 已被占用，监控服务可能已经在运行")
        return
    scheme = "http"
    if args.tls:
        if not CERT_PATH.exists() or not KEY_PATH.exists():
            print(f"缺少证书：需要 {CERT_PATH} 和 {KEY_PATH}")
            server.server_close()
            return
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(CERT_PATH), str(KEY_PATH))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    if REQUIRE_AUTH:
        access_token()
        print(f"公网模式已启动：{scheme}://<你的域名>:{port}/?token=<令牌>")
        print(f"令牌在 {TOKEN_PATH}，不要外传。所有接口都需要令牌。")
    else:
        print(f"浮盈浮亏监控已启动：{scheme}://{host}:{port}  （关闭此窗口即停止）")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        PID_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    main()
