"""最小化飞书长连接测试 —— 只做一件事：打印收到的每一个事件。

用法（在 dataengineer 环境、项目目录下）：
    python test_feishu_ws.py

然后把脚本里 APP_ID / APP_SECRET 换成你的（默认已从 conf/agent.yml 读）
"""

import sys
import threading
import time

try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
except ImportError:
    print("❌ 没装 lark_oapi，请先 pip install lark-oapi")
    sys.exit(1)


# ---------- 从 conf/agent.yml 读配置 ----------
def load_credentials():
    import os
    try:
        import yaml
    except ImportError:
        yaml = None

    path = os.path.join("conf", "agent.yml")
    if yaml and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        ch = (cfg.get("channels") or {}).get("feishu_biz") or {}
        extra = ch.get("extra") or {}
        if extra.get("app_id") and extra.get("app_secret"):
            return extra["app_id"], extra["app_secret"]

    return (
        os.environ.get("FEISHU_APP_ID", ""),
        os.environ.get("FEISHU_APP_SECRET", ""),
    )


APP_ID, APP_SECRET = load_credentials()
if not APP_ID or not APP_SECRET:
    print("❌ 没读到 app_id / app_secret，请检查 conf/agent.yml 或设置环境变量")
    sys.exit(1)

print("=" * 60)
print(f"App ID: {APP_ID[:12]}...  (共 {len(APP_ID)} 字符)")
print(f"App Secret: {APP_SECRET[:4]}... (共 {len(APP_SECRET)} 字符)")
print("=" * 60)


# ---------- 事件处理器 ----------
def on_message(data: P2ImMessageReceiveV1) -> None:
    """收到任何消息都会进这里。"""
    print("\n" + "🎉" * 20)
    print(">>> 收到消息事件！<<<")
    try:
        print("  message_id:", data.event.message.message_id)
        print("  chat_id   :", data.event.message.chat_id)
        print("  chat_type :", data.event.message.chat_type)
        print("  content   :", data.event.message.content)
        print("  sender    :", data.event.sender.sender_id.open_id)
    except Exception as e:
        print("  解析字段出错:", e)
    print("🎉" * 20 + "\n")


def on_any(data) -> None:
    """兜底：任何事件都会进这里，确认分发器是否工作。"""
    print(f"\n📥 收到事件(兜底): {type(data).__name__}")


# ---------- 注册 ----------
print("\n[1] 构建 EventDispatcherHandler...")
handler = (
    lark.EventDispatcherHandler.builder("", "")
    .register_p2_im_message_receive_v1(on_message)
    .build()
)
print("    ✅ 已注册 im.message.receive_v1")

# ---------- 启动长连接 ----------
print("[2] 创建 ws.Client 并启动...\n")


def run_client():
    client = lark.ws.Client(
        APP_ID,
        APP_SECRET,
        event_handler=handler,
        log_level=lark.LogLevel.DEBUG,
    )
    client.start()


t = threading.Thread(target=run_client, daemon=False)
t.start()

print("\n" + "=" * 60)
print("🚀 长连接启动中，现在去飞书给机器人发消息")
print("=" * 60)
print("（Ctrl+C 退出）\n")

try:
    while True:
        time.sleep(1)
except KeyboardInterrupt:
    print("\n退出")
