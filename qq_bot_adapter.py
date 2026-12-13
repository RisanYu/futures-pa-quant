"""官方 QQ 机器人适配器：把工作流消息发到 QQ。

用法：
    python qq_bot_adapter.py --dry-run   只打印将要发送的消息，不发送
    python qq_bot_adapter.py --once      发送发件箱中尚未发送的消息
    python qq_bot_adapter.py --loop      常驻，每隔 poll_seconds 秒检查一次
    python qq_bot_adapter.py --test      发送一条测试消息
    python qq_bot_adapter.py --listen    监听 @ 和私聊消息，被动回复分析与盈亏，并记录 openid

凭据填在 state/qq_bot_config.json。官方接口用 AppID + AppSecret 换 access_token，
不需要扫码；扫码只发生在你登录开放平台管理端那一步。
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "state" / "qq_bot_config.json"
OUTBOX_PATH = ROOT / "state" / "notify_outbox.jsonl"
STATE_PATH = ROOT / "state" / "qq_bot_state.json"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


class QQBot:
    def __init__(self, config: dict):
        self.config = config
        self.base = "https://sandbox.api.sgroup.qq.com" if config.get("sandbox") else "https://api.sgroup.qq.com"
        self._token = ""
        self._token_expires = 0.0

    def access_token(self, force: bool = False) -> str:
        if not force and self._token and time.time() < self._token_expires - 60:
            return self._token
        response = requests.post(
            TOKEN_URL,
            json={"appId": self.config["app_id"], "clientSecret": self.config["app_secret"]},
            timeout=10,
        )
        data = response.json()
        if data.get("code"):
            raise RuntimeError(f"获取 access_token 失败：code={data.get('code')} message={data.get('message')}")
        self._token = data["access_token"]
        self._token_expires = time.time() + float(data.get("expires_in", 7200))
        return self._token

    def send(self, content: str, state: dict) -> tuple[bool, str]:
        target = self.config["target"]
        segment = "groups" if target["type"] == "group" else "users"
        return self._post(segment, target["openid"], content, state, msg_id=None)

    def reply(self, segment: str, openid: str, content: str, msg_id: str, state: dict) -> tuple[bool, str]:
        """被动回复：带 msg_id，不需要主动消息权限。"""
        return self._post(segment, openid, content, state, msg_id=msg_id)

    def _post(self, segment: str, openid: str, content: str, state: dict, msg_id: str | None) -> tuple[bool, str]:
        url = f"{self.base}/v2/{segment}/{openid}/messages"
        seq = int(state.get("msg_seq", 0)) + 1
        body = {"content": content, "msg_type": 0, "msg_seq": seq}
        if msg_id:
            body["msg_id"] = msg_id
        for attempt in (1, 2):
            headers = {"Authorization": f"QQBot {self.access_token(force=attempt == 2)}", "Content-Type": "application/json"}
            response = requests.post(url, json=body, headers=headers, timeout=10)
            try:
                data = response.json()
            except ValueError:
                data = {}
            err = data.get("err_code", data.get("code", 0)) or 0
            if not err and response.status_code == 200:
                state["msg_seq"] = seq
                return True, data.get("id", "")
            detail = f"err_code={err} message={data.get('message')} trace_id={data.get('trace_id')}"
            # 令牌失效时重试一次；其余错误直接返回，交由上层决定是否停发
            if attempt == 1 and (response.status_code in (401, 403) or err in (100015, 11244, 11245)):
                continue
            return False, detail
        return False, "重试后仍失败"


def outbox_lines() -> list[str]:
    try:
        return OUTBOX_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def process(config: dict, dry_run: bool = False, limit: int | None = None) -> int:
    state = load_state()
    lines = outbox_lines()
    offset = int(state.get("offset", 0))
    pending = lines[offset:]
    if limit:
        pending = pending[:limit]
    if not pending:
        return 0
    bot = None if dry_run else QQBot(config)
    sent = 0
    for line in pending:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            offset += 1
            continue
        message = record.get("message", "")
        if dry_run:
            print(f"--- 将发送 [{record.get('type')}] ---\n{message}\n")
            sent += 1
            continue
        ok, detail = bot.send(message, state)
        if not ok:
            print(f"发送失败，停止本轮：{detail}")
            print("常见原因：群主未开启机器人主动发言；私聊对方 24 小时内未互动；机器人未上线或无该接口权限。")
            break
        offset += 1
        sent += 1
        state["last_sent_at"] = record.get("ts")
        save_state(state)
        time.sleep(1)
    if not dry_run:
        state["offset"] = offset
        save_state(state)
    return sent


def latest_analysis() -> str:
    from workflow import notify

    try:
        result = json.loads((ROOT / "state" / "last_run.json").read_text(encoding="utf-8"))
        return notify.format_analysis(result)
    except (OSError, json.JSONDecodeError):
        return notify.format_pnl()


def remember_target(config: dict, segment: str, openid: str) -> None:
    target = config.setdefault("target", {})
    if not target.get("openid"):
        target["type"] = "group" if segment == "groups" else "user"
        target["openid"] = openid
        CONFIG_PATH.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已记录发送目标：{target['type']} {openid}（写入 qq_bot_config.json）")


def handle_event(bot: QQBot, config: dict, state: dict, event_type: str, data: dict) -> None:
    from workflow import notify

    msg_id = data.get("id")
    if not msg_id or state.get("last_replied_msg_id") == msg_id:
        return
    if event_type == "C2C_MESSAGE_CREATE":
        segment, openid = "users", (data.get("author") or {}).get("user_openid")
    else:
        segment, openid = "groups", data.get("group_openid")
    if not openid:
        return
    remember_target(config, segment, openid)
    text = (data.get("content") or "").strip()
    reply = notify.format_pnl() if any(k in text for k in ("盈亏", "收益", "赚", "亏")) else latest_analysis()
    ok, detail = bot.reply(segment, openid, reply, msg_id, state)
    state["last_replied_msg_id"] = msg_id
    save_state(state)
    print("收到消息，回复成功" if ok else f"收到消息，回复失败：{detail}")


def listen(config: dict) -> None:
    """连官方网关，收到 @ 或私聊消息时被动回复分析与盈亏，并记录 openid。"""
    from websockets.sync.client import connect

    bot = QQBot(config)
    state = load_state()
    uri = "wss://sandbox.api.sgroup.qq.com/websocket" if config.get("sandbox") else "wss://api.sgroup.qq.com/websocket"
    intents = (1 << 25) | (1 << 26)
    while True:
        try:
            token = bot.access_token(force=True)
            with connect(uri, open_timeout=20, close_timeout=5) as ws:
                hello = json.loads(ws.recv())
                interval = float(hello.get("d", {}).get("heartbeat_interval", 30000)) / 1000
                ws.send(json.dumps({"op": 2, "d": {"token": f"QQBot {token}", "intents": intents, "shard": [0, 1]}}))
                last_beat = time.time()
                print("已连接 QQ 官方网关，等待消息（在群里 @ 机器人或私聊它）")
                while True:
                    try:
                        raw = ws.recv(timeout=max(1.0, interval - (time.time() - last_beat)))
                    except TimeoutError:
                        raw = None
                    if raw is None:
                        ws.send(json.dumps({"op": 1, "d": None}))
                        last_beat = time.time()
                        continue
                    message = json.loads(raw)
                    op = message.get("op")
                    if op == 11:
                        last_beat = time.time()
                    elif op == 0:
                        event_type = message.get("t")
                        if event_type == "READY":
                            print("机器人身份确认：", (message.get("d") or {}).get("user", {}).get("username"))
                        elif event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE", "C2C_MESSAGE_CREATE"):
                            handle_event(bot, config, state, event_type, message.get("d") or {})
                    elif op in (7, 9):
                        print(f"网关要求重连（op={op}）")
                        break
                    if time.time() - last_beat >= interval:
                        ws.send(json.dumps({"op": 1, "d": None}))
                        last_beat = time.time()
        except Exception as exc:  # noqa: BLE001
            print(f"连接中断：{exc}，5 秒后重连")
            time.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description="官方 QQ 机器人通知适配器")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不发送")
    parser.add_argument("--once", action="store_true", help="发送一次待发消息")
    parser.add_argument("--loop", action="store_true", help="常驻轮询发件箱")
    parser.add_argument("--test", action="store_true", help="发送一条测试消息")
    parser.add_argument("--listen", action="store_true", help="监听消息并被动回复，同时记录 openid")
    args = parser.parse_args()

    config = load_config()
    if args.listen:
        if not config.get("app_id") or not config.get("app_secret"):
            print("请先在 state/qq_bot_config.json 填写 app_id 和 app_secret")
            return
        listen(config)
        return

    if args.test:
        from workflow import notify

        bot = QQBot(config)
        state = load_state()
        ok, detail = bot.send("【测试】期货智能体通知接口已接通\n" + notify.format_pnl(), state)
        save_state(state)
        print("测试消息发送成功" if ok else f"测试消息发送失败：{detail}")
        return

    if not config.get("enabled") and not args.dry_run:
        print("请先在 state/qq_bot_config.json 里填写凭据并把 enabled 改为 true")
        return

    if args.loop:
        print(f"QQ 通知适配器已启动，每 {config.get('poll_seconds', 30)} 秒检查发件箱")
        while True:
            try:
                sent = process(config, limit=int(config.get("max_per_run", 5)))
                if sent:
                    print(f"已发送 {sent} 条")
            except Exception as exc:  # noqa: BLE001
                print(f"本轮发送异常：{exc}")
            time.sleep(float(config.get("poll_seconds", 30)))
    else:
        sent = process(config, dry_run=args.dry_run, limit=int(config.get("max_per_run", 5)))
        print(f"{'预览' if args.dry_run else '发送'} {sent} 条")


if __name__ == "__main__":
    main()
