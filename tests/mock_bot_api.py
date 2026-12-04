"""只启动模拟 Bot API 服务器（live_test.py 里的那个），不运行机器人和测试场景。

CI 的 Docker 冒烟测试用它（见 docker-compose.smoke.yml）：机器人连这里而不是 api.telegram.org，
用假 token 也能真正启动、轮询、处理退出信号。不是测试文件，tests/run_all.py 不会运行它。

用法：python tests/mock_bot_api.py [端口]（默认 8081，监听所有地址）
机器人设置 TELEGRAM_API_URL=http://<地址>:<端口>、BOT_TOKEN=1:<任意>、REVIEW_CHAT_ID=-1001、CHANNEL_ID=-1002。
"""
import asyncio
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_test as lt  # noqa: E402  （live_test 把第一个参数当项目目录，只在启动机器人时用到，这里不启动）

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8081


async def serve():
    await lt.start_server("0.0.0.0", PORT)
    print(f"mock Bot API listening on :{PORT}", flush=True)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):  # 容器里是 1 号进程，不处理的话 docker stop 要等 10 秒强杀
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await stop.wait()


if __name__ == "__main__":
    asyncio.run(serve())
