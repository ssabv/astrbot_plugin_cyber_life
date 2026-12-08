"""读帖用的纯函数：水帖判定、回复数区间、整页楼层材料。"""
from __future__ import annotations

import re


_WATER_RE = re.compile(
    r"^(?:\+?3|6|哈+|啊+|dd|cy|顶|好|赞|草|乐|典|难绷|插眼|mark|留名|签到|水|test)"
    r"[。！？!?~～\s]*$",
    re.I,
)


def water_title(title: str) -> bool:
    """一眼水帖：标题只有「顶/cy/插眼」这类。"""
    return bool(_WATER_RE.match(str(title or "").strip()))


def reply_range(text: str) -> tuple[int, int]:
    """解析「5-200」这种回复数区间；写错就退回默认值。"""
    match = re.match(r"^\s*(\d+)\s*[-~～到]\s*(\d+)\s*$", str(text or ""))
    if not match:
        return 5, 200
    low, high = sorted((int(match.group(1)), int(match.group(2))))
    return low, high


def floor_material(thread: dict, *, limit: int = 20, budget: int = 2000) -> list[dict]:
    """整页楼层（除 1 楼），带楼层号，按字数预算截断。"""
    rows = [row for row in thread.get("posts") or [] if str(row.get("floor")) != "1"]
    out: list[dict] = []
    used = 0
    for row in rows[:limit]:
        content = str(row.get("content") or "").strip()
        if not content:
            continue
        room = budget - used
        if room <= 0:
            break
        if len(content) > room:
            content = content[:room]
        out.append({"floor": str(row.get("floor") or ""), "author": row.get("author", ""),
                    "content": content})
        used += len(content)
    return out


