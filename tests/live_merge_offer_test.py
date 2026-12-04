"""回复自己的投稿发图片视频时，只有真能加进去才给“➕ 加到这条投稿”：
- 那条投稿是文件（文件 / 音频不能和图片视频混在一起）→ 不给，当成新投稿
- 那条投稿已经有 10 个图片视频（再加就超过上限）→ 不给，当成新投稿
- 那条投稿是 1 张图 → 照常给（对照）

用法（项目根目录下）：python tests/live_merge_offer_test.py
复用 live_test.py 的模拟 Bot API 服务器。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_test as lt  # noqa: E402
from live_media_test import user_photo  # noqa: E402
from live_test import USER, buttons, check, is_send, log, wait_for  # noqa: E402

MERGE = "➕ 加到这条投稿"


async def prompt(n):
    return await wait_for(lambda e: any(is_send(e, "sendMessage", USER, p) for p in lt.PROMPTS), since=n)


async def reply_photo(fid, mid):
    """回复 mid 发一张图，返回机器人给的“请选择投稿方式”提示上的按钮文字。"""
    n = len(log); user_photo(fid, reply_to=mid)
    p = await prompt(n)
    return set(buttons(p)) if p else None


async def scenario():
    await wait_for(lambda e: e["method"] == "setMyCommands", 15, since=0)

    # 1. 文件投稿：回复它发图，不给“加到这条投稿”
    n = len(log)
    doc = lt.pm(None, document={"file_id": "DOC", "file_unique_id": "DOC", "file_name": "a.pdf"})
    await prompt(n)
    kb = await reply_photo("P1", doc)
    check("photo replying to a document submission → no Add button, offered as a new submission",
          kb is not None and MERGE not in kb, kb)

    # 2. 已有 10 张图的相册：回复它发图，不给
    n = len(log)
    first = None
    for i in range(10):
        mid = user_photo(f"AL{i}", group="ten")
        first = first or mid
    await prompt(n)
    kb = await reply_photo("P2", first)
    check("photo replying to a 10-photo album → no Add button (would exceed 10)", kb is not None and MERGE not in kb, kb)

    # 3. 对照：1 张图的投稿，照常给
    n = len(log); one = user_photo("ONE")
    await prompt(n)
    kb = await reply_photo("P3", one)
    check("photo replying to a 1-photo submission → Add button offered", kb is not None and MERGE in kb, kb)


if __name__ == "__main__":
    asyncio.run(lt.main(scenario, {"REMINDER_INTERVAL_MINUTES": "0", "MAX_PENDING_PER_USER": "0"}))
