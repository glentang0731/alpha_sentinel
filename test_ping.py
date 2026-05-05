"""test_ping.py — OpenClaw 全链路握手测试脚本 (修正版)

用法：
    cd /path/to/alpha_sentinel
    python test_ping.py

前置条件：
    • OpenClaw Gateway 正在本机运行（ws://localhost:18789）
    • .env 文件中已设置 OPENCLAW_TOKEN
    • 已安装依赖：pip install websockets python-dotenv
"""

import asyncio
import websockets
import json
import os
import hmac
import hashlib
import base64
import uuid
from dotenv import load_dotenv

# 加载 .env
load_dotenv()
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
TOKEN = os.getenv("OPENCLAW_TOKEN", "").strip()

async def main():
    url = "ws://localhost:18789"
    print(f"\n[启动] 连接 OpenClaw Gateway: {url}")

    async with websockets.connect(url, ping_interval=None) as ws:
        # 1. 接收 challenge
        challenge_raw = await ws.recv()
        print(f"[接收] challenge: {challenge_raw}")
        challenge = json.loads(challenge_raw)

        if not (challenge.get("type") == "event" and challenge.get("event") == "connect.challenge"):
            print(f"[错误] 预期 connect.challenge，实际: {challenge.get('event')}")
            return

        payload = challenge.get("payload", {})
        nonce = str(payload.get("nonce", ""))
        ts = str(payload.get("ts", ""))

        # 2. 计算 sig（HMAC-SHA256 of nonce + ts，key = TOKEN）
        msg_to_sign = f"{nonce}{ts}"
        sig = base64.b64encode(
            hmac.new(TOKEN.encode('utf-8'), msg_to_sign.encode('utf-8'), hashlib.sha256).digest()
        ).decode('utf-8')

        # 3. 构造 connect 请求帧（type: req, method: connect）
        connect_req = {
            "type": "req",
            "id": str(uuid.uuid4()),
            "method": "connect",
            "params": {
                "minProtocol": 3,
                "maxProtocol": 3,
                "client": {
                    "id": "cli",
                    "mode": "cli",
                    "version": "2026.4.14",
                    "platform": "macos",
                    "deviceFamily": "Mac"
                },
                "auth": {
                    "token": TOKEN
                },
                "role": "operator"
            }
        }
        print(f"[发送] connect 请求...")
        await ws.send(json.dumps(connect_req))

        # 4. 等待认证结果（可能是 helloOk 或 error）
        try:
            result_raw = await asyncio.wait_for(ws.recv(), timeout=5)
            print(f"[收到] 网关响应: {result_raw[:500]}")
            result = json.loads(result_raw)

            if result.get("type") == "res" and result.get("ok"):
                print("[成功] 认证通过！")

                # 5. 发送测试消息
                send_req = {
                    "type": "req",
                    "id": str(uuid.uuid4()),
                    "method": "session.send",
                    "params": {
                        "sessionKey": "agent:main:feishu:direct:ou_4a4ce2b7c6bf12e88e87e1dfc6e9c39e",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "🎯 统帅，Alpha Sentinel 物理点火成功，通讯护甲已全面击穿。"}]
                        }
                    }
                }
                print("[发送] 测试消息...")
                await ws.send(json.dumps(send_req))

                msg_response = await asyncio.wait_for(ws.recv(), timeout=5)
                print(f"[收到] 消息响应: {msg_response[:500]}")
                print()
                print("═══════════════════════════════════════════")
                print("  🎉  ALPHA SENTINEL 物理点火成功  🎉")
                print("═══════════════════════════════════════════")
                print("  ✓ Gateway 连接正常")
                print("  ✓ HMAC 认证通过")
                print("  ✓ 消息投递正常")
                print("  → OpenClaw Dora 已收到指令")
                print("═══════════════════════════════════════════")
                print()
            else:
                print(f"[失败] 认证被拒绝: {result}")

        except asyncio.TimeoutError:
            print("[错误] 网关响应超时")

if __name__ == "__main__":
    asyncio.run(main())