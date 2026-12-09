"""主号频道浏览与消息链接解析下载(支持禁止转发/受限频道)。"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from telethon import errors, utils
from telethon.tl.types import (
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    InputMessagesFilterDocument,
    InputMessagesFilterVideo,
)

from .config import USER_MAX_SIZE
from .media import video_attributes
from .queue_worker import (
    Job, doc_filename, doc_mime, media_size, media_unique_id,
)

log = logging.getLogger(__name__)

_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/([A-Za-z0-9_/+?&=%.-]+)",
    re.IGNORECASE,
)
_NON_CHANNEL_PREFIXES = {
    "c", "s", "joinchat", "addstickers", "addemoji", "iv", "proxy", "socks",
    "share", "login", "addlist", "boost", "giftcode",
}


def is_sticker(msg) -> bool:
    if not getattr(msg, "document", None):
        return False
    return any(
        isinstance(a, DocumentAttributeSticker)
        for a in (msg.document.attributes or [])
    )


def is_video_msg(msg) -> bool:
    doc = getattr(msg, "document", None)
    attrs = (doc.attributes or []) if doc else []
    return (
        bool(getattr(msg, "video", None))
        or any(isinstance(a, DocumentAttributeVideo) for a in attrs)
        or doc_mime(msg).startswith("video/")
    )


def parse_telegram_links(text: str) -> list:
    """从文本中提取 t.me 消息链接(支持公开/私有频道与话题链接)。"""
    results = []
    seen = set()
    for match in _LINK_RE.finditer(text or ""):
        raw = match.group(1).rstrip(".,;:!?)\"'】）」』")
        path_part, _, query = raw.partition("?")
        parts = [p for p in path_part.split("/") if p]
        if len(parts) < 2:
            continue

        peer: Any = None
        msg_id: int = 0
        if parts[0].lower() == "c":
            # t.me/c/<channel_id>/<msg_id> 或 t.me/c/<channel_id>/<topic_id>/<msg_id>
            if len(parts) >= 3 and parts[1].isdigit() and parts[-1].isdigit():
                peer = int(f"-100{parts[1]}")
                msg_id = int(parts[-1])
        else:
            head = parts[0]
            if head.startswith("+") or head.lower() in _NON_CHANNEL_PREFIXES:
                continue
            if re.fullmatch(r"[A-Za-z0-9_]{3,64}", head) and parts[-1].isdigit():
                peer = head
                msg_id = int(parts[-1])

        if peer is None or msg_id <= 0:
            continue
        key = (str(peer).lower(), msg_id)
        if key in seen:
            continue
        seen.add(key)
        query_parts = set(query.lower().split("&")) if query else set()
        results.append({
            "raw": match.group(0),
            "peer": peer,
            "msg_id": msg_id,
            "single": "single" in query_parts,
        })
    return results


class ChannelService:
    """封装主号频道列表、消息浏览、缩略图预览与统一入队逻辑。"""

    def __init__(self, db, holder: dict, store) -> None:
        self.db = db
        self.holder = holder
        self.store = store
        self._dialogs_cache: Optional[tuple] = None  # (ts, list[dict])
        self._thumb_cache: OrderedDict = OrderedDict()
        self._thumb_sem = asyncio.Semaphore(4)

    def _require_ready(self):
        queue = self.holder.get("queue")
        manager = self.holder.get("manager")
        user_client = getattr(manager, "user_client", None) or (queue.user_client if queue else None)
        user_me = getattr(manager, "user_me", None) or (queue.user_me if queue else None)
        if user_client is None or user_me is None:
            raise ValueError("主号未登录,请先在「设置 → 主号接管」扫码或验证码登录主号")
        return queue, user_client, user_me

    async def _resolve_peer(self, user_client, peer):
        if not user_client.is_connected():
            await user_client.connect()
        try:
            return await user_client.get_input_entity(peer)
        except ValueError:
            await user_client.get_dialogs(limit=200)
            return await user_client.get_input_entity(peer)

    # ------------------------------------------------------------------
    async def list_channels(self, q: str = "", refresh: bool = False) -> list:
        _, user_client, _ = self._require_ready()
        if not user_client.is_connected():
            await user_client.connect()

        now = time.time()
        items = None
        if not refresh and self._dialogs_cache and now - self._dialogs_cache[0] < 60:
            items = self._dialogs_cache[1]
        if items is None:
            items = []
            async for dlg in user_client.iter_dialogs(limit=200):
                if not (dlg.is_channel or dlg.is_group):
                    continue
                entity = dlg.entity
                is_broadcast = bool(getattr(entity, "broadcast", False))
                items.append({
                    "id": int(dlg.id),
                    "title": dlg.name or str(dlg.id),
                    "username": getattr(entity, "username", None) or "",
                    "kind": "channel" if is_broadcast else "group",
                    "noforwards": bool(getattr(entity, "noforwards", False)),
                    "unread_count": int(dlg.unread_count or 0),
                })
            self._dialogs_cache = (now, items)

        needle = q.strip().lower()
        if not needle:
            return items
        return [
            it for it in items
            if needle in it["title"].lower()
            or (it["username"] and needle in it["username"].lower())
            or needle in str(it["id"])
        ]

    async def list_messages(
        self,
        chat_id: int,
        offset_id: int = 0,
        limit: int = 24,
        q: str = "",
        before_date: str = "",
        media_type: str = "",
        fuzzy: bool = False,
    ) -> dict:
        _, user_client, _ = self._require_ready()
        peer = await self._resolve_peer(user_client, chat_id)
        limit = max(1, min(50, limit))
        needle = q.strip().lower()
        scan_limit = 500 if (fuzzy and needle) else 100

        items = []
        scanned = 0
        last_id = 0
        kwargs: dict = {"limit": scan_limit}
        if offset_id > 0:
            kwargs["offset_id"] = offset_id
        elif before_date.strip():
            try:
                dt = datetime.strptime(before_date.strip(), "%Y-%m-%d").replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc
                )
                kwargs["offset_date"] = dt
            except ValueError:
                raise ValueError("日期格式无效,请使用 YYYY-MM-DD")

        if media_type == "video":
            kwargs["filter"] = InputMessagesFilterVideo
        elif media_type == "document":
            kwargs["filter"] = InputMessagesFilterDocument

        if needle and not fuzzy:
            kwargs["search"] = q.strip()

        async for msg in user_client.iter_messages(peer, **kwargs):
            scanned += 1
            last_id = msg.id
            if not (getattr(msg, "document", None) or getattr(msg, "photo", None)):
                continue
            if is_sticker(msg):
                continue

            fname = doc_filename(msg) or ""
            caption = (msg.text or "").strip()
            if fuzzy and needle:
                if needle not in fname.lower() and needle not in caption.lower():
                    continue

            uid = media_unique_id(msg)
            size = media_size(msg)
            doc = getattr(msg, "document", None)
            video = is_video_msg(msg)
            vmeta = video_attributes(doc) if (doc and video) else None
            has_thumb = bool(
                (doc and getattr(doc, "thumbs", None))
                or getattr(msg, "photo", None)
            )
            items.append({
                "message_id": msg.id,
                "chat_id": int(chat_id),
                "date": msg.date.timestamp() if msg.date else 0,
                "file_name": fname,
                "caption": caption,
                "mime_type": doc_mime(msg),
                "size": size,
                "file_unique_id": uid,
                "is_video": video,
                "duration": vmeta.get("duration") if vmeta else None,
                "width": vmeta.get("width") if vmeta else None,
                "height": vmeta.get("height") if vmeta else None,
                "has_thumb": has_thumb,
                "downloaded": self.db.has_active_or_done(uid),
                "too_large": size > USER_MAX_SIZE,
            })
            if len(items) >= limit:
                break

        has_more = last_id > 1 and (len(items) >= limit or scanned == scan_limit)
        return {
            "chat_id": int(chat_id),
            "items": items,
            "next_offset_id": last_id,
            "has_more": has_more,
        }

    async def get_thumbnail(self, chat_id: int, message_id: int) -> Optional[bytes]:
        key = (int(chat_id), int(message_id))
        cached = self._thumb_cache.get(key)
        if cached is not None:
            self._thumb_cache.move_to_end(key)
            return cached

        _, user_client, _ = self._require_ready()
        async with self._thumb_sem:
            cached = self._thumb_cache.get(key)
            if cached is not None:
                return cached
            peer = await self._resolve_peer(user_client, chat_id)
            msg = await user_client.get_messages(peer, ids=message_id)
            if msg is None:
                return None
            doc = getattr(msg, "document", None)
            photo = getattr(msg, "photo", None)
            data = None
            if doc and getattr(doc, "thumbs", None):
                data = await user_client.download_media(msg, file=bytes, thumb=-1)
            elif photo:
                sizes = getattr(photo, "sizes", None) or []
                thumb_idx = 1 if len(sizes) > 1 else 0
                data = await user_client.download_media(msg, file=bytes, thumb=thumb_idx)
            if not isinstance(data, (bytes, bytearray)) or not data:
                return None
            raw = bytes(data)
            self._thumb_cache[key] = raw
            while len(self._thumb_cache) > 200:
                self._thumb_cache.popitem(last=False)
            return raw

    # ------------------------------------------------------------------
    async def _expand_grouped(self, user_client, peer, msg) -> list:
        gid = getattr(msg, "grouped_id", None)
        if not gid:
            return [msg]
        nearby_ids = list(range(max(1, msg.id - 9), msg.id + 10))
        nearby = await user_client.get_messages(peer, ids=nearby_ids)
        grouped = [
            m for m in (nearby or [])
            if m is not None and getattr(m, "grouped_id", None) == gid
        ]
        if grouped:
            grouped.sort(key=lambda m: m.id)
            return grouped
        return [msg]

    async def fetch_messages_by_ids(self, chat_id: int, message_ids: list) -> tuple:
        _, user_client, _ = self._require_ready()
        peer = await self._resolve_peer(user_client, chat_id)
        resolved_id = utils.get_peer_id(peer)
        fetched = await user_client.get_messages(peer, ids=message_ids)
        if not isinstance(fetched, list):
            fetched = [fetched] if fetched is not None else []
        out = []
        seen_ids = set()
        for m in fetched:
            if m is None:
                continue
            for item in await self._expand_grouped(user_client, peer, m):
                if item.id not in seen_ids:
                    seen_ids.add(item.id)
                    out.append(item)
        return resolved_id, out

    async def fetch_link_messages(self, parsed: dict) -> tuple:
        _, user_client, _ = self._require_ready()
        try:
            peer = await self._resolve_peer(user_client, parsed["peer"])
        except (ValueError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError):
            raise ValueError(f"无法解析频道 {parsed['peer']},请确认主号已加入该频道")
        except errors.ChannelPrivateError:
            raise ValueError("主号未加入该私有频道或无权访问")

        try:
            msg = await user_client.get_messages(peer, ids=parsed["msg_id"])
        except errors.ChannelPrivateError:
            raise ValueError("主号未加入该私有频道或无权访问")
        if msg is None:
            raise ValueError(f"消息不存在或已被删除({parsed['raw']})")

        resolved_id = utils.get_peer_id(getattr(msg, "chat_id", None) or peer)
        msgs = [msg] if parsed.get("single") else await self._expand_grouped(user_client, peer, msg)
        return resolved_id, msgs

    async def enqueue_messages(
        self,
        messages: list,
        source_chat_id: int,
        notify_chat_id: int,
        user_id: int,
        on_queued: Optional[Callable[[Job, int], Any]] = None,
    ) -> dict:
        queue, _, _ = self._require_ready()
        if queue is None:
            raise ValueError("下载队列未启动,请先完成 Bot 配置")

        queued, skipped, errors_list = [], [], []
        seen_uids = set()
        for msg in messages:
            if not (getattr(msg, "document", None) or getattr(msg, "photo", None)):
                errors_list.append({"message_id": getattr(msg, "id", 0), "detail": "消息不包含媒体文件"})
                continue
            if is_sticker(msg):
                continue

            uid = media_unique_id(msg)
            if uid and uid in seen_uids:
                continue
            if uid:
                seen_uids.add(uid)

            size = media_size(msg)
            fname = doc_filename(msg)
            if size > USER_MAX_SIZE:
                errors_list.append({"message_id": msg.id, "file_name": fname, "detail": "超过 4 GB 上限"})
                continue

            if self.db.has_active_or_done(uid):
                self.db.insert_file(
                    chat_id=notify_chat_id, message_id=msg.id, user_id=user_id,
                    file_unique_id=uid, file_name=fname, size=size, status="skipped",
                    use_user=True, user_chat_id=source_chat_id, user_message_id=msg.id,
                )
                skipped.append({"message_id": msg.id, "file_name": fname})
                continue

            file_id = self.db.insert_file(
                chat_id=notify_chat_id, message_id=msg.id, user_id=user_id,
                file_unique_id=uid, file_name=fname, size=size, status="queued",
                use_user=True, user_chat_id=source_chat_id, user_message_id=msg.id,
            )
            job = Job(
                file_id=file_id,
                chat_id=notify_chat_id,
                message_id=msg.id,
                message=msg,
                file_name=fname,
                title_text=(msg.text or "").strip() or None,
                mime_type=doc_mime(msg),
                size=size,
                file_unique_id=uid,
                video_meta=video_attributes(msg.document) if is_video_msg(msg) else None,
                use_user=True,
                user_chat_id=source_chat_id,
                user_message_id=msg.id,
            )
            position = await queue.enqueue(job)
            if on_queued is not None:
                res = on_queued(job, position)
                if asyncio.iscoroutine(res):
                    await res
            queued.append({
                "file_id": file_id,
                "message_id": msg.id,
                "file_name": fname,
                "size": size,
                "position": position,
            })
            log.info("频道/链接入队 #%d: %s (chat=%s, msg=%s)", file_id, fname, source_chat_id, msg.id)

        return {"queued": queued, "skipped": skipped, "errors": errors_list}

    async def download_links(
        self,
        text: str,
        notify_chat_id: int,
        user_id: int,
        on_queued: Optional[Callable[[Job, int], Any]] = None,
    ) -> dict:
        links = parse_telegram_links(text)
        if not links:
            raise ValueError("未识别到有效的 Telegram 消息链接(格式如 https://t.me/频道/123 或 https://t.me/c/数字/123)")
        all_queued, all_skipped, all_errors = [], [], []
        for parsed in links:
            try:
                source_chat_id, msgs = await self.fetch_link_messages(parsed)
                res = await self.enqueue_messages(
                    msgs, source_chat_id=source_chat_id,
                    notify_chat_id=notify_chat_id, user_id=user_id,
                    on_queued=on_queued,
                )
                all_queued.extend(res["queued"])
                all_skipped.extend(res["skipped"])
                all_errors.extend(res["errors"])
            except ValueError as exc:
                all_errors.append({"link": parsed["raw"], "detail": str(exc)})
            except Exception as exc:  # noqa: BLE001
                log.warning("解析链接失败(%s): %s", parsed["raw"], exc)
                all_errors.append({"link": parsed["raw"], "detail": str(exc)})
        return {"queued": all_queued, "skipped": all_skipped, "errors": all_errors}
