"""Parse @-floor user specs: 昵称 / 昵称|用户名 / 昵称|uid:123 / 昵称|portrait:tb.1.xxx.

贴吧 portrait 完整形如 tb.1.69612544.后缀（home/get/panel 返回），
编辑器下拉里只能看到第一段 tb.1.69612544（头像 URL 里）。两种都可填，
匹配时按段前缀比对。主页地址 id=tb.1.5859951042 和 APP 主页显示的
数字 ID 都不是接口 uid（实测：动漫头邪恶大肥鱼 APP ID 5859951042，
接口 uid 是 7087882723，portrait 段 69612544；拿 APP ID 查 profile
只得到空壳账号）。纯数字长串仍按 uid 解析，换算时校验空壳并警告。
"""
from __future__ import annotations

import re


def portrait_match(spec_portrait: str, candidate_portrait: str) -> bool:
    """短段 tb.1.69612544 与完整 tb.1.69612544.后缀 互为段前缀即命中。"""
    a = str(spec_portrait or "").split("?")[0].strip()
    b = str(candidate_portrait or "").split("?")[0].strip()
    if not a or not b:
        return False
    return a == b or b.startswith(a + ".") or a.startswith(b + ".")


def parse_at_user(value) -> dict | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    parts = [p.strip() for p in raw.split("|")]
    display = parts[0]
    if not display or re.search(r"[\s@]", display) or len(parts) > 3:
        return None
    spec = {"display": display, "username": "", "uid": "", "portrait": ""}
    for part in parts[1:]:
        if not part or re.search(r"[\s@]", part):
            return None
        low = part.lower()
        if low.startswith("uid:") or low.startswith("id:"):
            uid = part.split(":", 1)[1]
            if not uid.isdigit():
                return None
            spec["uid"] = uid
        elif low.startswith("portrait:"):
            portrait = part.split(":", 1)[1].split("?")[0]
            if not portrait:
                return None
            _assign_portrait(spec, portrait)
        elif part.isdigit() and len(part) >= 5:
            spec["uid"] = part
        elif part.startswith("tb.1."):
            _assign_portrait(spec, part.split("?")[0])
        else:
            spec["username"] = part
    # Normalized raw form kept in config round-trips.
    tail = []
    if spec["username"]:
        tail.append(spec["username"])
    if spec["uid"]:
        tail.append(f"uid:{spec['uid']}")
    if spec["portrait"]:
        tail.append(f"portrait:{spec['portrait']}")
    spec["raw"] = "|".join([display] + tail)
    spec["key"] = spec["uid"] or spec["portrait"] or spec["username"] or display
    return spec


def _assign_portrait(spec: dict, portrait: str) -> None:
    # 容忍直接粘头像 URL：抽出 tb.1.段[.后缀]，剥掉 ?参数和 .jpg 等扩展名。
    m = re.search(r"tb\.1\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?", portrait)
    if m:
        portrait = re.sub(r"\.(?:jpg|jpeg|png|webp)$", "", m.group(0), flags=re.I)
    # tb.1.<9位以上纯数字> 是主页数字 id，不是 portrait 段（段是 7-8 位十六进制）。
    m = re.fullmatch(r"tb\.1\.(\d{9,})", portrait)
    if m:
        spec["uid"] = m.group(1)
    else:
        spec["portrait"] = portrait
