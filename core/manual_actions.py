"""Single manual Tieba comment/reply jobs, separate from automatic quotas."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from pathlib import Path

from astrbot.api import logger

from .activity import UNSAFE_COMMENT_WORDS
from .at_spec import parse_at_user
from .tieba_actions import TiebaActionError, TiebaSession, positive
from .tieba_scope import forum_allowed, normalize_forums
from .util import atomic_write_json, now_tz, read_json, shorten
from .writer import render_material


from .tieba_read import floor_material, reply_range, water_title  # noqa: F401  (测试从这里取)
from .tieba_tools import READ_SYSTEM, ReadAgent, read_prompt, tools_available


def _thread_author(thread: dict, uid: str, item: dict | None = None) -> str:
    """优先使用一楼资料，只有有效 UID 能确认自己或对方是楼主。"""
    item = item or {}
    first = next((row for row in thread.get("posts", []) if str(row.get("floor")) == "1"), {})
    owner = next((str(value) for value in (first.get("author_id"), thread.get("author_id"),
                                         item.get("thread_author_id")) if positive(value)), "")
    name = str(first.get("author") or "").strip()
    if owner and owner == str(uid):
        return f"{name}（你自己）" if name else "你自己"
    if owner and owner == str(item.get("author_id")):
        name = name or str(item.get("author") or "").strip()
        return f"{name}（本次评论者）" if name else "本次评论者"
    return name or "未知"


class ManualActionBusy(RuntimeError):
    pass


class ManualActions:
    def __init__(self, engine, data_dir: Path):
        self.engine = engine
        self.path = data_dir / "manual-actions.json"
        saved = read_json(self.path, {})
        self.jobs = saved.get("jobs", {}) if isinstance(saved, dict) else {}
        self.targets = saved.get("targets", {}) if isinstance(saved, dict) else {}
        old_waits = saved.get("verification", {}) if isinstance(saved, dict) else {}
        self.verification = {}
        # Old automatic waits must not block activity after upgrading. Preserve
        # reservations for anything that may already have been submitted.
        for waiting in (old_waits.values() if isinstance(old_waits, dict) else []):
            job_id = waiting.get("job_id")
            job = self.jobs.get(job_id, {})
            if not job or job.get("ok"):
                continue
            uncertain = bool(waiting.get("uncertain") or job.get("state") == "uncertain")
            target = job.get("target_key")
            if target and uncertain:
                self.targets.setdefault(target, job_id)
            elif target and self.targets.get(target) == job_id:
                self.targets.pop(target)
            job.update(state="uncertain" if uncertain else "error", ok=False, stage="结束",
                       message="旧等待已解除，后续活动继续" + ("；该目标不会自动重发" if uncertain else ""))
        if old_waits:
            self.engine.last_error = "旧等待已解除，后续活动继续；结果未知的目标不自动重发"
        self.current_id = ""
        for job in self.jobs.values():
            if job.get("state") in {"running", "submitting"}:
                job.update(state="uncertain" if job.get("target_key") else "error", ok=False,
                           message="上次任务被中断；如曾提交，请核对记录，不会自动重发")
            if job.get("source") == "automatic" and job.get("ok"):
                self.engine.account_auto_action(job)
        self.save()

    def save(self):
        atomic_write_json(self.path, {"jobs": self.jobs, "targets": self.targets, "verification": self.verification})

    def public(self):
        today = now_tz(self.engine.settings.str("timezone")).strftime("%Y-%m-%d")
        records = [job for job in self.jobs.values() if job.get("source") != "automatic"]
        success = [job for job in records if job.get("ok") and job.get("at", "").startswith(today)]
        current = self.jobs.get(self.current_id, {})
        if current.get("source") == "automatic":
            current = {}
        return {"current": dict(current or (records[-1] if records else {})),
                "manual_comments": sum(job["kind"] == "comment" for job in success),
                "manual_replies": sum(job["kind"] == "reply" for job in success),
                "verification": [{**{key: value.get(key, "") for key in ("job_id", "message", "url", "type", "at", "uncertain")},
                                  "platform": "tieba", "account_name": name} for name, value in self.verification.items()]}

    def start(self, kind: str, request_id: str, *, automatic: bool = False):
        if kind not in {"comment", "reply"} or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", request_id):
            raise ValueError("操作类型或请求编号无效")
        if request_id in self.jobs:
            if self.jobs[request_id]["kind"] != kind or (self.jobs[request_id].get("source") == "automatic") != automatic:
                raise ValueError("同一个请求编号不能用于不同操作")
            return self.jobs[request_id], False
        if (self.engine._busy and not automatic) or any(job.get("state") in {"running", "submitting"} for job in self.jobs.values()):
            raise ManualActionBusy("已有活动正在执行，请结束后再试")
        account = self.engine.accounts.active_account("tieba")
        if not account or account.status != "logged_in":
            raise ValueError("请先在账号页登录贴吧")
        if self.is_waiting(account.name) or f"tieba:{account.name}" in getattr(self.engine, "browser_verification", {}):
            raise ValueError("该账号正在等待验证处理，请先在概览恢复")
        if self.engine.browser.takeovers.has_account("tieba", account.name):
            raise ValueError("该账号的浏览器等待人工接管，请先结束接管")
        if "tieba" not in self.engine.settings.list("platforms"):
            raise ValueError("请先在设置中启用贴吧平台")
        if not self.engine.settings.bool("enabled"):
            raise ValueError("插件总开关已关闭")
        if not self.engine.settings.bool("writer_enabled"):
            raise ValueError("请先开启独立写稿；手动发送不会使用固定模板代替")
        if automatic:
            now = now_tz(self.engine.settings.str("timezone"))
            stats = self.engine.stats(now)
            due = self.engine._comment_due(stats, now) if kind == "comment" else (
                self.engine._reply_due(stats, now) and self.engine._reply_quota(stats))
            if not self.engine.running or not due:
                raise ValueError("自动操作当前未到时间、已关闭或额度已用完")
        self.engine._busy = True
        job = {"id": request_id, "kind": kind, "state": "running", "stage": "读取内容",
               "at": now_tz(self.engine.settings.str("timezone")).isoformat(timespec="seconds"),
               "ok": False, "message": "正在读取实际内容", "account_name": account.name,
               "source": "automatic" if automatic else "manual"}
        self.jobs[request_id] = job
        self.current_id = request_id
        try:
            self.save()
        except BaseException:
            self.engine._busy = False
            self.jobs.pop(request_id)
            raise
        return job, True

    def is_waiting(self, account_name):
        return account_name in self.verification

    async def recheck(self, request_id: str, pid: str) -> dict:
        """Confirm an existing reply, then repair only its matching wait record."""
        job = self.jobs.get(request_id)
        if not job or job.get("state") not in {"uncertain", "waiting_verification"} or not positive(pid):
            raise ValueError("请提供待核对任务及有效回复编号")
        waiting = self.verification.get(job["account_name"], {})
        if (waiting and waiting.get("job_id") != request_id) or self.engine._busy:
            raise ManualActionBusy("等待记录已变化或已有任务执行，请刷新后重试")
        account = self.engine.accounts.active_account("tieba")
        if not account or account.name != job["account_name"] or account.status != "logged_in":
            raise ValueError("请保持原账号登录后核对")
        self.engine._busy = True
        try:
            confirmed = False
            # 先走接口：楼中楼在页面上默认折叠，浏览器确认经常找不到。
            try:
                async with TiebaSession(self.engine.browser, account.name) as session:
                    uid = await session.identity()
                    found = await session.verify_reply(job["thread"], job["body"], uid,
                                                       target=job.get("target"), pid_hint=pid)
                if found:
                    pid = found
                    confirmed = True
                    logger.info("[cyber-life] 接口回查确认回复存在 pid=%s", found)
            except Exception as exc:  # noqa: BLE001
                logger.info("[cyber-life] 接口回查异常 error_type=%s", type(exc).__name__)
            if not confirmed:
                confirmed = await self.engine.browser.confirm_tieba_sent(
                    account.name, job["thread"]["url"], job["body"], pid, job["uid"], job.get("target"))
            if not confirmed:
                return {"confirmed": False, "message": "未找到账号、正文和编号匹配的回复，保留原记录"}
            job.update(state="done", ok=True, verified=True, sent_pid=pid, stage="结束",
                       sent_at=job.get("sent_at") or job["at"],
                       message="已回查确认发送成功，没有再次发送")
            self.verification.pop(account.name, None)
            self.save()
            if job.get("source") == "automatic":
                self.engine.account_auto_action(job)
                setattr(self.engine, "auto_" + job["kind"], {
                    "at": job["at"], "platform": "tieba", "state": "done", "reason": "rechecked",
                    "message": job["message"], "pid": pid})
            if not any(row.get("rpid") == pid for row in self.engine.history):
                self.engine.history.append({"at": job["at"], "kind": job["kind"], "platform": "tieba",
                    "manual": job.get("source") != "automatic", "title": job["thread"]["title"],
                    "text": job["body"], "url": job["thread"]["url"], "rpid": pid,
                    "incoming": job.get("incoming", {}).get("content", "")})
            self.engine.last_error = ""
            self.engine.save()
            retained = self.engine.browser.takeovers.for_account("tieba", account.name)
            if retained and retained.job_id == request_id:
                await self.engine.browser.takeovers.close(retained.id)
            logger.info("[cyber-life] 已回查确认发送 job_id=%s pid=%s，没有再次发送", request_id, pid)
            return {"confirmed": True, "pid": pid, "message": job["message"]}
        finally:
            self.engine._busy = False

    def clear_verification(self, account_name, job_id):
        waiting = self.verification.get(account_name)
        if not waiting or waiting.get("job_id") != job_id:
            raise ValueError("验证记录已变化，请刷新后重试")
        if self.engine._busy or any(job.get("state") in {"running", "submitting"} for job in self.jobs.values()):
            raise ManualActionBusy("已有任务正在执行，请稍后恢复")
        account = self.engine.accounts.active_account("tieba")
        if not account or account.name != account_name or account.status != "logged_in":
            raise ValueError("请先登录并选中该贴吧账号")
        job = self.jobs.get(job_id, {})
        if not waiting.get("uncertain") and self.targets.get(job.get("target_key")) == job_id:
            self.targets.pop(job["target_key"])
        job.update(state="verification_released", stage="结束", message="已手动解除验证暂停；按原计划重新检查，未立即发送")
        self.verification.pop(account_name)
        self.save()
        self.engine.last_error = ""
        self.engine.save()

    def scope(self):
        allowed = normalize_forums(self.engine.settings.list("tieba_forums"))
        if not allowed:
            raise TiebaActionError("请先填写允许的贴吧，再执行手动评论或回复")
        return allowed

    def at_floor_users(self) -> list[str]:
        """名单项：昵称 / 昵称|用户名 / 昵称|uid:123 / 昵称|portrait:tb.1.xxx。"""
        raw = self.engine.settings.get("at_floor_users", [])
        if isinstance(raw, str):
            raw = re.split(r"[,，\s]+", raw)
        users: list[str] = []
        seen: set[str] = set()
        for value in raw or []:
            spec = parse_at_user(value)
            if spec is None:
                if str(value or "").strip():
                    logger.warning("[cyber-life] @楼名单项格式不对，已忽略：%s"
                                   "（应填 昵称 或 昵称|用户名 或 昵称|uid:数字 或 昵称|portrait:tb.1.xxx）",
                                   str(value)[:40])
                continue
            if spec["key"] in seen:
                continue
            seen.add(spec["key"])
            users.append(spec["raw"])
            if len(users) >= 10:
                break
        return users

    @staticmethod
    def at_floor_body(users: list[str], text: str) -> str:
        parts = [f"@{(parse_at_user(name) or {}).get('display', name)}" for name in users]
        text = str(text or "").strip()
        body = " ".join(parts + ([text] if text else []))
        while len(body) > 400 and text:
            text = text[:-1].rstrip()
            body = " ".join(parts + ([text] if text else []))
        while len(body) > 400 and len(parts) > 1:
            parts.pop()
            body = " ".join(parts + ([text] if text else []))
        return body[:400].rstrip()

    async def _maybe_at_floor(self, account_name: str, uid: str, thread: dict, request_id: str):
        """成功后额外发一楼 @ 指定用户；失败只记日志，不影响原任务。"""
        tid = str((thread or {}).get("tid") or "")
        try:
            if not self.engine.settings.bool("at_floor_enabled"):
                return
            users = self.at_floor_users()
            if not users or not positive(tid):
                return
            marker = f"tieba:atfloor:{tid}"
            stats = self.engine.stats()
            if marker in stats.seen_posts:
                return
            body = self.at_floor_body(users, self.engine.settings.str("at_floor_text"))
            if not body:
                return
            stats.seen_posts.append(marker)
            self.engine.save()
            outcome = await self.engine.browser.submit_tieba(
                account_name, thread["url"], body, target=None,
                allowed_forums=self.scope(), author_id=uid, job_id=request_id,
                at_users=users)
            if outcome.get("ok"):
                logger.info("[cyber-life] 额外@楼层已发送 tid=%s pid=%s", tid, outcome.get("id", ""))
            else:
                logger.warning("[cyber-life] 额外@楼层未确认 tid=%s message=%s", tid, outcome.get("message", ""))
        except asyncio.CancelledError:
            # 主回复已确认成功，额外楼被取消不改任务状态。
            logger.warning("[cyber-life] 额外@楼层发送被取消 tid=%s", tid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cyber-life] 额外@楼层发送失败 tid=%s error_type=%s", tid, type(exc).__name__)

    def key(self, uid, kind, tid, pid=""):
        return f"tieba:{uid}:{kind}:{tid}:{pid}"

    def floor_reply_count(self, uid, tid, parent_pid, author_id) -> int:
        """同一楼里已经回过这个人几次（只看成功的回复，不同楼分开算）。"""
        count = 0
        for job in self.jobs.values():
            if job.get("kind") != "reply" or not job.get("ok"):
                continue
            if str(job.get("uid") or "") != str(uid):
                continue
            if str((job.get("thread") or {}).get("tid") or "") != str(tid):
                continue
            target = job.get("target") or {}
            if str(target.get("parent_pid") or "") != str(parent_pid):
                continue
            if str(target.get("author_id") or "") != str(author_id):
                continue
            count += 1
        return count

    def floor_reply_allowed(self, uid, tid, target: dict) -> tuple[bool, str]:
        limit = max(1, self.engine.settings.int("reply_per_floor_limit") or 2)
        parent = str((target or {}).get("parent_pid") or "")
        author_id = str((target or {}).get("author_id") or "")
        if not positive(parent) or not positive(author_id):
            return True, ""
        used = self.floor_reply_count(uid, tid, parent, author_id)
        if used >= limit:
            name = str((target or {}).get("author") or author_id)
            return False, f"这一楼里已经回过 {name} {used} 次，到上限（{limit} 次）"
        return True, ""

    def own_records(self, uid, tid):
        return [job for job in self.jobs.values() if job.get("ok") and job.get("uid") == uid
                and job.get("thread", {}).get("tid") == tid]

    def _reply_context_images(self, thread: dict, item: dict, parent: str, known: dict) -> list[str]:
        """Collect images from the quoted floor or its original parent floor."""
        images: list[str] = []
        rows = {str(row.get("pid", "")): row for row in thread.get("posts", []) if positive(row.get("pid"))}
        for pid in (item.get("quote_pid"), parent, (known.get("target") or {}).get("parent_pid")):
            row = rows.get(str(pid or ""))
            for url in (row or {}).get("images") or []:
                if url and url not in images:
                    images.append(url)
        return images[:3]

    def _reply_floor_context(self, thread: dict, item: dict, incoming_pid: str, uid: str,
                             quote_pid: str, parent: str, known: dict) -> list[dict]:
        """Give the writer nearby floors instead of the raw post list."""
        rows = [row for row in thread.get("posts", [])
                if positive(row.get("pid")) and str(row.get("floor", "")) != "1"]
        if not rows:
            return []
        try:
            rows.sort(key=lambda row: int(row.get("floor") or 0))
        except (TypeError, ValueError):
            pass
        relevant = {str(incoming_pid or ""), str(quote_pid or ""), str(parent or ""),
                    str((known.get("target") or {}).get("parent_pid") or "")}
        indexes = [index for index, row in enumerate(rows) if str(row.get("pid")) in relevant]
        selected: set[int] = set()
        for index in indexes:
            selected.update(range(max(0, index - 1), min(len(rows), index + 2)))
        if not selected:
            selected.update(range(max(0, len(rows) - 6), len(rows)))
        ordered = sorted(selected)
        # Eight entries are enough to see the exchange without flooding the prompt.
        context: list[dict] = []
        for index in ordered[:8]:
            row = rows[index]
            current_pid = str(row.get("pid"))
            role = ("incoming" if current_pid == str(incoming_pid)
                    else "own" if current_pid == str(quote_pid) and row.get("author_id") == str(uid)
                    else "quoted" if current_pid == str(quote_pid)
                    else "parent" if current_pid == str(parent) else "floor")
            context.append({"pid": current_pid, "floor": row.get("floor", ""),
                            "author": row.get("author", ""), "role": role,
                            "content": row.get("content", ""), "images": len(row.get("images") or [])})
        return context

    def _same_floor_comments(self, thread: dict, parent: str, exclude: set[str], limit: int = 5) -> list[dict]:
        """Summarize other replies inside the target floor without raw media URLs."""
        comments = thread.get("floor_comments") or []
        if not comments:
            rows = {str(row.get("pid", "")): row for row in thread.get("posts", []) if positive(row.get("pid"))}
            comments = (rows.get(str(parent or "")) or {}).get("comments") or []
        result = []
        for row in comments:
            pid = str(row.get("pid", ""))
            content = str(row.get("content", "")).strip()
            if not content or pid in exclude:
                continue
            result.append({"author": row.get("author", ""), "content": content})
            if len(result) >= limit:
                break
        return result

    async def _tool_read(self, session, uid, allowed):
        """工具化读帖：模型自己调 tieba_list / tieba_thread / tieba_pick。"""
        if not tools_available():
            logger.info("[cyber-life] 当前 AstrBot 版本没有工具调用接口，跳过工具化读帖")
            return None
        provider = self._read_provider()
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            logger.warning("[cyber-life] 工具化读帖跳过：读帖模型不可用 "
                           "analysis_provider_id=%r（没配或 id 对不上）",
                           self.engine.settings.str("analysis_provider_id"))
            return None
        logger.info("[cyber-life] 工具化读帖使用模型 provider=%s 支持工具=%s",
                    self._provider_label(provider), self._provider_tools(provider))
        commented = {event.get("url", "").partition("/p/")[2].split("?")[0].rstrip("/")
                     for event in self.engine.history
                     if event.get("kind") == "comment" and event.get("platform") == "tieba"}
        max_threads = max(1, min(self.engine.settings.int("tieba_read_per_round") or 5, 10))
        agent = ReadAgent(session, allowed=allowed, max_threads=max_threads,
                          reply_range_text=self.engine.settings.str("tieba_reply_range"))
        steps = max(1, min(self.engine.settings.int("tieba_tool_steps") or 6, 12))
        prompt = read_prompt(max_threads, sorted(tid for tid in commented if tid))
        try:
            picked, _ = await asyncio.wait_for(
                agent.run(provider, prompt, READ_SYSTEM, steps=steps),
                timeout=max(30, self.engine.settings.int("writer_timeout") or 180))
        except Exception as exc:  # noqa: BLE001
            logger.info("[cyber-life] 工具化读帖失败 error_type=%s", type(exc).__name__)
            return None
        if not picked:
            return None
        tid = str(picked.get("tid") or "")
        thread = agent.threads.get(tid)
        if not thread:
            return None
        if tid in commented or not positive(tid):
            logger.info("[cyber-life] 工具化读帖选中的帖子不合法 tid=%s", tid)
            return None
        if not forum_allowed(thread.get("forum", ""), allowed) or thread.get("author_id") == uid:
            return None
        if not thread.get("title") or water_title(thread.get("title", "")):
            return None
        if any(word in thread["title"] + thread.get("body", "") for word in UNSAFE_COMMENT_WORDS):
            return None
        comments = floor_material(thread)
        image_summary = await self._image_summary(
            title=thread["title"], body=thread.get("body", ""), images=thread.get("images") or [])
        seen_key = "tieba:" + hashlib.sha1(str(thread.get("url", "")).encode("utf-8")).hexdigest()[:16]
        logger.info("[cyber-life] 工具化读帖选中 tid=%s 读过 %s 个楼 reason=%s",
                    tid, len(agent.threads), picked.get("reason", ""))
        return {"key": self.key(uid, "comment", tid), "thread": thread, "target": None,
                "seen_key": seen_key, "selection_order": "tool_read",
                "created_at": int(thread.get("created_at") or 0),
                "read_focus": picked.get("focus", ""),
                "material": {"platform": "tieba", "title": thread["title"],
                             "post_author": _thread_author(thread, uid),
                             "content": thread.get("body", ""), "image_summary": image_summary,
                             "comments": comments}}

    @staticmethod
    def _provider_label(provider) -> str:
        try:
            meta = provider.meta()
            return str(getattr(meta, "id", "") or getattr(meta, "model", "") or "unknown")
        except Exception:  # noqa: BLE001
            return type(provider).__name__

    @staticmethod
    def _provider_tools(provider) -> str:
        try:
            caps = getattr(provider, "provider_config", {}) or {}
            caps = caps.get("modalities") or caps.get("capability_type") or []
            if isinstance(caps, str):
                caps = [caps]
            return "是" if "tool_use" in list(caps) else f"未知/否({caps})"
        except Exception:  # noqa: BLE001
            return "未知"

    def _read_provider(self):
        llm = getattr(self.engine, "llm", None)
        if llm is None:
            return None
        try:
            return llm.provider()
        except Exception:  # noqa: BLE001
            return None

    async def _judge_comment(self, thread: dict, comments: list[dict]) -> dict:
        """读完再判断：这个帖子值不值得回一条。模型不可用时按值得处理。"""
        llm = getattr(self.engine, "llm", None)
        if llm is None or not getattr(llm, "available", False):
            return {"worth": True}
        material = {"platform": "tieba", "title": thread.get("title", ""),
                    "content": thread.get("body", ""), "comments": comments}
        prompt = (
            "读这个帖子，判断值不值得回一条评论。只输出三行，不要解释：\n"
            "值得：是 或 否\n"
            "话题：一句话\n"
            "理由：一句话\n\n"
            "值得回的标准：有具体话题可以接一句；已经有人答清楚的不算；"
            "只有「顶/插眼」这类水楼的帖子不算。\n\n"
            "材料：\n" + render_material(material, "comment")
        )
        try:
            text = await asyncio.wait_for(
                llm.complete(prompt, system="你只判断值不值得回，不写回复。", timeout=45), timeout=50)
        except Exception as exc:  # noqa: BLE001
            logger.info("[cyber-life] 读帖判断跳过 error_type=%s", type(exc).__name__)
            return {"worth": True}
        if not text:
            return {"worth": True}
        reason = ""
        match = re.search(r"理由\s*[:：]\s*(.+)", text)
        if match:
            reason = match.group(1).strip().splitlines()[0][:80]
        return {"worth": not re.search(r"值得\s*[:：]\s*否", text), "reason": reason}

    async def _image_summary(self, *, title: str, body: str, images) -> str:
        analyzer = getattr(self.engine, "analyzer", None)
        if not images or not analyzer or not hasattr(analyzer, "analyze_images"):
            return ""
        try:
            insight = await analyzer.analyze_images(title=title, body=body, images=list(images))
            return insight.summary
        except Exception as exc:  # noqa: BLE001
            logger.info("[cyber-life] 贴吧图片识别跳过 error_type=%s", type(exc).__name__)
            return ""

    async def _reply_thread_with_context(self, session, item: dict, records: list[dict], uid: str) -> tuple[dict, dict, dict, str]:
        """Read the incoming floor and only the quoted/current floors it needs."""
        tid, pid = item["tid"], item["pid"]
        thread = await session.thread(tid, anchor=pid)
        rows = {str(row.get("pid", "")): row for row in thread.get("posts", []) if positive(row.get("pid"))}
        quote_pid = str(item.get("quote_pid") or "")
        own = rows.get(quote_pid) if rows.get(quote_pid, {}).get("author_id") == uid else {}
        known = next((job for job in records if job.get("sent_pid") == quote_pid), {})
        parent = pid
        if item.get("is_floor"):
            parent = ((known.get("target") or {}).get("parent_pid")
                      or (quote_pid if (own or known or item.get("quote_user_id")) else ""))
        try:
            full = await session.thread(tid)
            for field in ("title", "body", "images"):
                if not thread.get(field) and full.get(field):
                    thread[field] = full[field]
            if not positive(thread.get("author_id")) and positive(full.get("author_id")):
                thread["author_id"] = full["author_id"]
            for row in full.get("posts", []):
                row_pid = str(row.get("pid", ""))
                if positive(row_pid) and row_pid not in rows:
                    thread.setdefault("posts", []).append(row)
                    rows[row_pid] = row
        except Exception as exc:  # noqa: BLE001
            logger.info("[cyber-life] 主帖楼层读取失败 tid=%s error_type=%s", tid, type(exc).__name__)
        if positive(pid) and pid not in rows:
            try:
                reply_num = int(thread.get("reply_num") or 0)
            except (TypeError, ValueError):
                reply_num = 0
            page_count = max(1, min(10, (reply_num + 29) // 30))
            for page in range(2, page_count + 1):
                try:
                    paged = await session.thread(tid, page=page)
                except Exception as exc:  # noqa: BLE001
                    logger.info("[cyber-life] 主帖分页读取失败 tid=%s page=%s error_type=%s", tid, page, type(exc).__name__)
                    continue
                for row in paged.get("posts", []):
                    row_pid = str(row.get("pid", ""))
                    if positive(row_pid) and row_pid not in rows:
                        thread.setdefault("posts", []).append(row)
                        rows[row_pid] = row
                if pid in rows:
                    break
        anchors = {quote_pid, parent, str((known.get("target") or {}).get("parent_pid") or "")}
        context_parent = ""
        for anchor in sorted(anchors):
            if not positive(anchor) or anchor in rows:
                continue
            try:
                extra = await session.thread(tid, anchor=anchor)
            except Exception as exc:  # noqa: BLE001
                logger.info("[cyber-life] 补充楼层读取失败 anchor=%s error_type=%s", anchor, type(exc).__name__)
                continue
            for row in extra.get("posts", []):
                extra_pid = str(row.get("pid", ""))
                if positive(extra_pid) and extra_pid not in rows:
                    thread.setdefault("posts", []).append(row)
                    rows[extra_pid] = row
            # A lzl anchor may point at the bot's previous sub-comment; Tieba
            # returns its containing floor in that response.
            if (anchor == quote_pid and item.get("is_floor") and parent == quote_pid
                    and quote_pid not in rows):
                candidates = [row for row in extra.get("posts", [])
                              if positive(row.get("pid")) and str(row.get("pid")) != quote_pid
                              and str(row.get("floor", "")) != "1"]
                if len(candidates) == 1:
                    context_parent = str(candidates[0]["pid"])
        if positive(context_parent):
            thread["context_parent_pid"] = context_parent
        own = next((row for row in thread.get("posts", [])
                    if row["pid"] == quote_pid and row.get("author_id") == uid), {})
        reader = getattr(session, "floor_comments", None)
        context_parent = str(thread.get("context_parent_pid") or parent)
        if item.get("is_floor") and positive(context_parent) and callable(reader):
            try:
                comments = await reader(tid, context_parent, limit=8)
                if rows.get(context_parent) is not None:
                    rows[context_parent]["comments"] = comments
                thread["floor_comments"] = comments
                if not own:
                    own = next((row for row in comments
                                if row.get("pid") == quote_pid and row.get("author_id") == uid), {})
            except Exception as exc:  # noqa: BLE001
                logger.info("[cyber-life] 同楼层评论读取失败 parent=%s error_type=%s", parent, type(exc).__name__)
        return thread, own, known, parent

    async def prepare(self, session, kind, uid):
        allowed = self.scope()
        skipped = []
        if kind == "comment":
            if self.engine.settings.bool("tieba_tool_read"):
                picked = await self._tool_read(session, uid, allowed)
                if picked:
                    return picked
                logger.info("[cyber-life] 工具化读帖没选出帖子，回落代码读帖")
            posts = await session.latest_threads(allowed)
            low, high = reply_range(self.engine.settings.str("tieba_reply_range"))
            per_round = max(1, min(self.engine.settings.int("tieba_read_per_round") or 5, 10))
            # 先按规则排：水帖剔除；回复数落在区间内的优先，其次按发帖时间新到旧。
            ordered = [post for post in posts if not water_title(post.get("title", ""))]
            ordered.sort(key=lambda post: (
                not (low <= int(post.get("reply_num") or 0) <= high),
                -int(post.get("created_at") or 0),
            ))
            read = 0
            for post in ordered:
                if read >= per_round:
                    skipped.append(f"本轮已读 {read} 个楼，到上限")
                    break
                tid = post["tid"]
                key = self.key(uid, kind, tid)
                already_commented = any(event.get("kind") == "comment" and event.get("platform") == "tieba"
                                        and event.get("url", "").partition("/p/")[2].split("?")[0].rstrip("/") == tid
                                        for event in self.engine.history)
                if not positive(tid) or key in self.targets or already_commented:
                    continue
                thread = await session.thread(tid)
                read += 1
                if not forum_allowed(thread["forum"], allowed) or thread["author_id"] == uid:
                    continue
                content = thread["title"] + thread["body"]
                if not thread["title"] or any(word in content for word in UNSAFE_COMMENT_WORDS):
                    continue
                comments = floor_material(thread)
                if self.engine.settings.bool("tieba_judge_first"):
                    verdict = await self._judge_comment(thread, comments)
                    if not verdict.get("worth"):
                        skipped.append(f"读完判断不值得回：{verdict.get('reason') or '没内容可接'}")
                        continue
                image_summary = await self._image_summary(
                    title=thread["title"], body=thread["body"], images=thread.get("images") or [])
                seen_key = "tieba:" + hashlib.sha1(thread["url"].encode("utf-8")).hexdigest()[:16]
                return {"key": key, "thread": thread, "target": None, "seen_key": seen_key,
                        "selection_order": "reply_range_then_created_desc", "created_at": post["created_at"],
                        "material": {"platform": "tieba", "title": thread["title"], "content": thread["body"],
                                     "post_author": _thread_author(thread, uid),
                                     "image_summary": image_summary,
                                     "comments": comments},
                        "skipped_reasons": skipped}
            return {"skip": "没有找到允许范围内尚未评论的合适帖子", "skipped_reasons": skipped}
        inbox = await session.inbox()
        mentions: list[dict] = []
        if self.engine.settings.bool("reply_mentions"):
            reader = getattr(session, "mentions", None)
            if callable(reader):
                try:
                    mentions = await reader()
                except Exception as exc:  # noqa: BLE001
                    logger.info("[cyber-life] @提及读取失败 error_type=%s", type(exc).__name__)
                for row in mentions:
                    row["from_mention"] = True
                if mentions:
                    logger.info("[cyber-life] @提及 %s 条，和回复一起排", len(mentions))
        for item in sorted(inbox + mentions, key=lambda row: row["created_at"], reverse=True):
            tid, pid = item["tid"], item["pid"]
            key = self.key(uid, kind, tid, pid)
            if key in self.targets or item["author_id"] == uid or not forum_allowed(item["forum"], allowed):
                continue
            if not str(item.get("content") or "").strip():
                continue
            if not 0 <= time.time() - item["created_at"] <= 7 * 86400:
                continue
            if not self.floor_reply_allowed(uid, tid, {"parent_pid": item.get("quote_pid") or item.get("pid"),
                                                       "author_id": item.get("author_id"),
                                                       "author": item.get("author")})[0]:
                skipped.append(f"这一楼里已经回过 {item.get('author')} 到上限")
                continue
            records = self.own_records(uid, tid)
            thread, own, known, parent = await self._reply_thread_with_context(session, item, records, uid)
            if not forum_allowed(thread["forum"], allowed) or not thread["title"]:
                continue
            if (not item.get("from_mention")
                    and item["quote_user_id"] != uid and item["thread_author_id"] != uid
                    and not own and not known):
                skipped.append("无法核对消息是否回复本账号")
                continue
            if item["is_floor"] and not positive(parent):
                skipped.append("楼中楼的父楼无法定位")
                continue
            target = {"parent_pid": parent, "sub_pid": pid if item["is_floor"] else "",
                      "author_id": item["author_id"], "author": item["author"], "portrait": item["portrait"],
                      "content": item["content"], "quote_content": item.get("quote_content") or ""}
            if target["sub_pid"] and (not target["author"] or not target["portrait"]):
                skipped.append("楼中楼缺少作者信息")
                continue
            actual_incoming = next((row for row in thread["posts"] if row["pid"] == pid and row["author_id"] == item["author_id"]), {})
            if not actual_incoming:
                actual_incoming = next((row for row in thread.get("floor_comments") or []
                                        if row.get("pid") == pid and row.get("author_id") == item["author_id"]), {})
            incoming_text = actual_incoming.get("content") or item["content"]
            context_parent = str(thread.get("context_parent_pid") or parent)
            if item.get("is_floor"):
                floor = next((row.get("floor") for row in thread["posts"]
                              if str(row.get("pid")) == context_parent), None)
                location = f"{floor} 楼的楼中楼" if positive(floor) else "楼中楼"
            else:
                floor = actual_incoming.get("floor")
                location = f"{floor} 楼" if positive(floor) else ""
            # 同一帖子里可能有多人插话，只有同一 UID 的历史才是与对方的往轮对话。
            exchanges = [job for job in records if (job.get("incoming") or {}).get("author_id") == item["author_id"]]
            body_image_summary = await self._image_summary(
                title=thread["title"], body=thread["body"], images=thread.get("images") or [])
            context_image_summary = await self._image_summary(
                title=thread["title"],
                body="\n".join(filter(None, (own.get("content"), incoming_text))),
                images=self._reply_context_images(thread, item, context_parent, known))
            incoming_image_summary = await self._image_summary(
                title=thread["title"], body=incoming_text,
                images=actual_incoming.get("images") or [])
            quote_pid = str(item.get("quote_pid") or "")
            floor_context = self._reply_floor_context(thread, item, pid, uid, quote_pid, context_parent, known)
            same_floor_comments = self._same_floor_comments(
                thread, context_parent, {str(pid), quote_pid})
            logger.info("[cyber-life] 贴吧识图材料 tid=%s incoming_pid=%s main_images=%s context_images=%s target_images=%s floor_context=%s same_floor_comments=%s",
                        tid, pid, len(thread.get("images") or []),
                        len(self._reply_context_images(thread, item, context_parent, known)),
                        len(actual_incoming.get("images") or []),
                        len(floor_context), len(same_floor_comments))
            return {"key": key, "thread": thread, "target": target, "incoming": item,
                    "material": {"platform": "tieba", "title": thread["title"], "content": thread["body"],
                                 "image_summary": body_image_summary,
                                 "post_author": _thread_author(thread, uid, item),
                                 "incoming_author": actual_incoming.get("author") or item["author"] or "未知",
                                 "incoming_location": location, "incoming": incoming_text,
                                 "context_image_summary": context_image_summary,
                                 "incoming_image_summary": incoming_image_summary,
                                 "floor_context": floor_context,
                                 "same_floor_comments": same_floor_comments,
                                 "incoming_is_notification_preview": not bool(actual_incoming.get("content")),
                                 "own_comment": "" if str(own.get("floor")) == "1" else (
                                      own.get("content") or known.get("body", "")),
                                 "notification_quote_unverified": item["quote_content"],
                                 "previous_exchanges": [{"incoming": job.get("incoming", {}).get("content", ""),
                                                         "body": job.get("body", "")} for job in exchanges[-5:]]}}
        return {"skip": f"没有需要回复的新消息（读取{len(inbox)}条）", "skipped_reasons": sorted(set(skipped))}

    async def preview(self, kind):
        account = self.engine.accounts.active_account("tieba")
        if not account or account.status != "logged_in":
            raise TiebaActionError("请先登录贴吧")
        async with TiebaSession(self.engine.browser, account.name) as session:
            uid = await session.identity()
            result = await self.prepare(session, kind, uid)
        return {**result, "uid": uid, "preview_only": True}

    async def run(self, request_id):
        job = self.jobs[request_id]
        automatic = job.get("source") == "automatic"
        counter = "comments" if job["kind"] == "comment" else "replies"
        def enabled():
            if not self.engine.settings.bool("enabled") or "tieba" not in self.engine.settings.list("platforms"):
                raise TiebaActionError("插件或贴吧已停用，本次未发送")
            if automatic and (not self.engine.running or not self.engine.settings.bool(f"{job['kind']}_enabled")
                              or not self.engine.settings.bool("writer_enabled")
                              or not self.engine.settings.can_call(now_tz(self.engine.settings.str("timezone")))
                              or getattr(self.engine.stats(), counter) >= self.engine.settings.int(f"max_{counter}_per_day")):
                raise TiebaActionError("自动操作已停用或额度用完，本次未发送")
        submitted = False
        try:
            enabled()
            account = self.engine.accounts.active_account("tieba")
            path = self.engine.browser.storage_path("tieba", account.name)
            fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
            async with TiebaSession(self.engine.browser, account.name) as session:
                uid = await session.identity()
                job["uid"] = uid
                selection = await self.prepare(session, job["kind"], uid)
                if selection.get("skip"):
                    job.update(state="skipped", message=selection["skip"], skipped_reasons=selection.get("skipped_reasons", []))
                    return
                thread_info = {key: selection["thread"][key] for key in ("tid", "fid", "forum", "title", "body", "url")}
                job.update(thread=thread_info, target=selection.get("target"), incoming=selection.get("incoming", {}),
                           seen_key=selection.get("seen_key", ""),
                           from_mention=bool((selection.get("incoming") or {}).get("from_mention")),
                           stage="Gemini 写稿", message="已选定一条，正在写稿")
                self.save()
                limit = min(400, max(8, self.engine.settings.int("comment_max_chars" if job["kind"] == "comment" else "reply_max_chars")))
                result = await self.engine.writer.draft(kind=job["kind"], material=selection["material"], max_chars=limit)
                if not result.ok:
                    job.update(state="error", message=f"写稿失败（{result.error}），本次未发送")
                    return
                current = self.engine.accounts.active_account("tieba")
                if (not current or current.status != "logged_in" or current.name != account.name
                        or hashlib.sha256(path.read_bytes()).hexdigest() != fingerprint):
                    raise TiebaActionError("登录账号或登录状态已变化，本次未发送")
                if not forum_allowed(selection["thread"]["forum"], self.scope()):
                    raise TiebaActionError("允许的贴吧已变化，本次未发送")
                job.update(body=result.body, writer_provider=result.provider_id, target_key=selection["key"],
                           state="submitting", stage="提交一次", message="正在提交一次并核对回复编号")
                self.targets[selection["key"]] = request_id
                self.save()
                submitted = True
                def pre_send():
                    enabled()
                    current = self.engine.accounts.active_account("tieba")
                    if (not current or current.status != "logged_in" or current.name != account.name
                            or hashlib.sha256(path.read_bytes()).hexdigest() != fingerprint
                            or not forum_allowed(selection["thread"]["forum"], self.scope())):
                        raise TiebaActionError("账号或允许的贴吧已变化，本次未发送")
                pre_send()
                if job["kind"] == "reply" and selection.get("target"):
                    allowed, why = self.floor_reply_allowed(uid, selection["thread"]["tid"], selection["target"])
                    if not allowed:
                        job.update(state="skipped", message=why + "，本次未发送")
                        return
                # Write through the real Tieba page.  The mobile protobuf write
                # path returns a type=6 challenge that must be replayed as a
                # token; this browser path solves the same captcha in place and
                # verifies the new reply on the page instead.
                outcome = await self.engine.browser.submit_tieba(
                    account.name,
                    selection["thread"]["url"],
                    result.body,
                    target=selection.get("target"),
                    allowed_forums=self.scope(),
                    author_id=uid,
                    job_id=request_id,
                )
                if not outcome.get("ok"):
                    if outcome.get("takeover_id"):
                        job["takeover_id"] = outcome["takeover_id"]
                    if outcome.get("network"):
                        job["network"] = outcome["network"]
                        self.save()
                    # 页面确认失败时先用接口回查：楼中楼在页面上折叠，接口能直接读到。
                    verified_pid = ""
                    try:
                        verified_pid = await session.verify_reply(
                            selection["thread"], result.body, uid, target=selection.get("target"))
                    except Exception as exc:  # noqa: BLE001
                        logger.info("[cyber-life] 接口回查失败 error_type=%s", type(exc).__name__)
                    if verified_pid:
                        logger.info("[cyber-life] 接口回查确认已经发出 pid=%s，按成功处理", verified_pid)
                        outcome = {"ok": True, "id": verified_pid,
                                   "ack": outcome.get("ack") or {}, "confirmed_by": "api"}
                    else:
                        message = str(outcome.get("message") or "浏览器发送未完成")
                        if outcome.get("verification_required"):
                            raise TiebaActionError(
                                message,
                                uncertain=bool(outcome.get("uncertain")),
                                verification_required=True,
                                verification={"url": selection["thread"]["url"], "type": "browser",
                                              "message": message},
                            )
                        raise TiebaActionError(message, uncertain=bool(outcome.get("uncertain")))
                pid = str(outcome.get("id") or "")
                confirmed_by = str(outcome.get("confirmed_by") or "")
                job.update(state="done", ok=True, sent_pid=pid, confirmed_by=confirmed_by,
                           message=("评论成功" if job["kind"] == "comment" else "回复成功")
                           + ("（接口回查确认）" if confirmed_by == "api" else ""),
                           verified=bool(outcome.get("ok")), submission_ack=outcome.get("ack", {}),
                           sent_at=now_tz(self.engine.settings.str("timezone")).isoformat(timespec="seconds"))
                self.save()
                if automatic:
                    self.engine.account_auto_action(job)
                self.engine.last_action = f"{'自动' if automatic else '手动'}{'评论' if job['kind'] == 'comment' else '回复'}了《{shorten(job['thread']['title'],36)}》"
                self.engine.last_action_at = job["at"]
                self.engine.last_error = ""
                self.engine.history.append({"at": job["at"], "kind": job["kind"], "platform": "tieba", "manual": not automatic,
                                            "title": job["thread"]["title"], "text": result.body, "url": job["thread"]["url"],
                                            "rpid": pid, "to": job["incoming"].get("author", ""),
                                            "incoming": job["incoming"].get("content", "")})
                stats = self.engine.stats()
                post_id = hashlib.sha1(job["thread"]["url"].encode()).hexdigest()[:16]
                if "tieba:" + post_id not in stats.seen_posts:
                    stats.seen_posts.append("tieba:" + post_id)
                if job.get("seen_key") and job["seen_key"] not in stats.seen_posts:
                    stats.seen_posts.append(job["seen_key"])
                if job["kind"] == "comment":
                    await self._maybe_at_floor(account.name, uid, job["thread"], request_id)
        except asyncio.CancelledError:
            job.update(state="uncertain" if submitted else "error", message="任务已中断；曾提交的目标不会自动重发")
            raise
        except Exception as exc:
            if job.get("ok") and positive(job.get("sent_pid")):
                job.update(state="done", message="已确认发送，但活动记录更新失败，请保留回复编号")
                return
            uncertain = submitted and (not isinstance(exc, TiebaActionError) or exc.uncertain)
            message = str(exc) if isinstance(exc, TiebaActionError) else f"执行失败（{type(exc).__name__}），请查看日志"
            job.update(state="uncertain" if uncertain else "error",
                       message=message + "；本轮结束，后续活动继续" + ("，该目标不自动重发" if uncertain else ""))
            self.engine.last_error = job["message"]
            if submitted and not uncertain:
                self.targets.pop(job.get("target_key", ""), None)
        finally:
            if job["state"] not in {"running", "submitting"}:
                job["stage"] = "结束"
            if not automatic:
                self.engine._busy = False
            self.save()
            self.engine.save()
            log = logger.info if job.get("ok") or job["state"] == "skipped" else logger.warning
            log("[cyber-life] action source=%s kind=%s state=%s request_id=%s tid=%s pid=%s message=%s",
                "automatic" if automatic else "manual",
                job["kind"], job["state"], job["id"], job.get("thread", {}).get("tid", ""),
                job.get("sent_pid", ""), job.get("message", ""))
