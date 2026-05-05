import websocket
import json
import hmac
import hashlib
import base64
import time
import threading
import os
from dotenv import load_dotenv

# 加载密钥与强制内网
load_dotenv()
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
TOKEN = os.getenv("OPENCLAW_TOKEN", "").strip()
WS_URL = "ws://localhost:18789"

def on_message(ws, msg):
    data = json.loads(msg)
    print(f"[收到网关数据] {json.dumps(data, ensure_ascii=False)}")

    # 触发鉴权反击
    if data.get("type") == "event" and data.get("event") == "connect.challenge":
        payload = data.get("payload", {})
        nonce = str(payload.get("nonce", ""))
        ts = str(payload.get("ts", ""))
        
        # 官方指定签名算法
        sig = base64.b64encode(
            hmac.new(TOKEN.encode(), f"{nonce}{ts}".encode(), hashlib.sha256).digest()
        ).decode()
        
        auth_resp = {
            "type": "auth",
            "auth": {"mode": "token", "token": TOKEN, "sig": sig}
        }
        print(f"\n[发送官方鉴权包] {auth_resp}")
        ws.send(json.dumps(auth_resp))

    # 检查发送回执
    if data.get("type") == "response" and data.get("id") == "1":
         print(f"\n✅ [弹着点确认] 预警已成功送达飞书！")

def on_error(ws, err):
    print(f"\n❌ [底层报错] {err}")

def on_close(ws, code, reason):
    print(f"\n[物理断开] 代码: {code}, 原因: {reason}")

def on_open(ws):
    print("[大门敞开] 正在等待挑战书...")

if __name__ == "__main__":
    print(f"--- 启动 OpenClaw 官方对照组测试 ---")
    print(f"密钥长度验证: {len(TOKEN)} 字符")
    
    # 建立底层长连接
    ws = websocket.WebSocketApp(
        WS_URL,
        on_open=on_open,
        on_message=on_message,
        on_error=on_error,
        on_close=on_close
    )

    # 将监听挂载到子线程
    t = threading.Thread(target=ws.run_forever)
    t.daemon = True
    t.start()
    
    # 强制等待鉴权握手完成
    time.sleep(2)
    
    # 组装最终导弹
    send_msg = {
        "method": "session.send",
        "params": {
            "sessionKey": "agent:main:feishu:direct:ou_4a4ce2b7c6bf12e88e87e1dfc6e9c39e",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "🎯 统帅，对照组探针点火成功。底层物理规则已彻底探明。"}]
            }
        },
        "id": "1"
    }
    
    print("\n[发射指令] 正在投递预警消息...")
    try:
        ws.send(json.dumps(send_msg))
    except Exception as e:
        print(f"投递失败，连接可能已死亡: {e}")
        
    time.sleep(3)
    ws.close()
    print("--- 测试结束 ---")