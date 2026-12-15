"""Parse @-floor user specs: 昵称 / 昵称|用户名 / 昵称|uid:123 / 昵称|portrait:tb.1.xxx."""
from __future__ import annotations

import re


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
            spec["portrait"] = part.split(":", 1)[1].split("?")[0]
            if not spec["portrait"]:
                return None
        elif part.isdigit() and len(part) >= 5:
            spec["uid"] = part
        elif part.startswith("tb.1."):
            spec["portrait"] = part.split("?")[0]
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
