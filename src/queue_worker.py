"""串行下载队列:下载(并行分块)→ 命名分类 → 保存 → 通知。

支持暂停/恢复(断点续传)、取消,进度实时回写消息与内存供 Web 读取。
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from telethon import TelegramClient, errors

from . import fast_telethon, reply
from .classifier import Classifier
from .media import video_attributes, write_nfo
from .runtime_settings import RuntimeSettings
from .storage import Database

log = logging.getLogger(__name__)

# 单个任务的瞬时错误自动重试次数上限(FileReferenceExpired / FloodWait)
MAX_AUTO_RETRY = 3

EXT_BY_MIME = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/webm": ".webm",
    "video/mpeg": ".mpeg",
    "video/x-flv": ".flv",
    "video/3gpp": ".3gp",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/x-wav": ".wav",
    "audio/wav": ".wav",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-rar-compressed": ".rar",
    "application/x-7z-compressed": ".7z",
    "application/gzip": ".gz",
    "application/epub+zip": ".epub",
}


@dataclass
class Job:
    file_id: int
    chat_id: int
    message_id: int
    message: Any = None
    file_name: Optional[str] = None
    title_text: Optional[str] = None
    mime_type: str = ""
    size: int = 0
    file_unique_id: str = ""
    progress_msg: Any = None
    started_at: float = 0.0
    resume_from: int = 0            # 断点续传起始字节
    resume_path: Optional[str] = None
    video_meta: Optional[dict] = None
    use_user: bool = False          # 由主号(User Session)接管下载
    user_chat_id: int = 0           # 0=与Bot私聊; 非0=主号所在频道/群组 peer ID
    user_message_id: int = 0        # 主号会话中的消息 ID
    # 实时进度(worker 更新,Web 读取)
    current: int = 0
    speed: float = 0.0
    category: str = ""


def sanitize_filename(name: str, max_len: int = 160) -> Optional[str]:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    if not name:
        return None
    if len(name) > max_len:
        stem, ext = os.path.splitext(name)
        name = stem[: max_len - len(ext)] + ext
    return name


def unique_path(directory: Path, filename: str) -> Path:
    """同名文件自动追加 (1)、(2)…"""
    base = directory / filename
    if not base.exists():
        return base
    stem, ext = os.path.splitext(filename)
    for i in range(1, 1000):
        candidate = directory / f"{stem} ({i}){ext}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem} ({int(time.time())}){ext}"


def doc_filename(message) -> Optional[str]:
    if not message.document:
        return None
    for attr in message.document.attributes:
        if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
            return attr.file_name
    return None


def doc_mime(message) -> str:
    if not message.document:
        return ""
    return getattr(message.document, "mime_type", "") or ""


def media_size(message) -> int:
    """document 优先;压缩图片取最大(渐进)尺寸。"""
    if message.document:
        return message.document.size or 0
    photo = getattr(message, "photo", None)
    if photo:
        best = 0
        for s in (getattr(photo, "sizes", None) or []):
            progressive = getattr(s, "sizes", None)
            if progressive:
                best = max(best, max(progressive))
            else:
                candidate = getattr(s, "size", 0)
                if isinstance(candidate, int):
                    best = max(best, candidate)
        return best
    return 0


def media_unique_id(message) -> str:
    media = getattr(message, "document", None) or getattr(message, "photo", None)
    return str(media.id) if media else ""


def job_media(message):
    """可下载的媒体对象(document 或照片)。"""
    return getattr(message, "document", None) or getattr(message, "photo", None)


# DocumentAttributeFilename 延迟导入规避循环(实际从 telethon 导入)
from telethon.tl.types import DocumentAttributeFilename  # noqa: E402


class DownloadQueue:
    def __init__(
        self,
        client: TelegramClient,
        db: Database,
        store: RuntimeSettings,
        classifier: Classifier,
        settings,
        user_client: Optional[TelegramClient] = None,
        user_me: Any = None,
        bot_me: Any = None,
    ) -> None:
        self.client = client
        self.db = db
        self.store = store
        self.classifier = classifier
        self.settings = settings
        self.user_client = user_client
        self.user_me = user_me
        self.bot_me = bot_me
        self._bot_peer: Any = None
        self.q: "asyncio.Queue[Job]" = asyncio.Queue()
        self.active: Optional[dict] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._stop = False
        self._last_edit = 0.0
        self._editing = False
        self._progress_interval = 5.0
        # 取消/暂停控制
        self._download_task: Optional[asyncio.Task] = None
        self._cancel_requested: set = set()
        self._pause_requested: set = set()
        self._paused_queued: set = set()   # 尚未开始就被暂停的排队任务
        self._retry_counts: dict = {}      # file_id -> 已自动重试次数
        self._deferred: set = set()        # 延迟重排队的后台 task(持有引用防 GC)

    def set_user_client(
        self,
        user_client: Optional[TelegramClient],
        user_me: Any,
        bot_me: Any = None,
    ) -> None:
        self.user_client = user_client
        self.user_me = user_me
        if bot_me is not None:
            self.bot_me = bot_me
        self._bot_peer = None

    async def _get_bot_peer(self):
        if self._bot_peer is not None:
            return self._bot_peer
        if self.user_client is None or self.bot_me is None:
            raise RuntimeError("主号或 Bot 会话未就绪")
        if not self.user_client.is_connected():
            await self.user_client.connect()
        username = getattr(self.bot_me, "username", None)
        if username:
            try:
                self._bot_peer = await self.user_client.get_input_entity(username)
                return self._bot_peer
            except Exception:  # noqa: BLE001
                pass
        self._bot_peer = await self.user_client.get_input_entity(self.bot_me.id)
        return self._bot_peer

    async def resolve_user_entity(self, peer):
        """解析主号视角实体;若本地缓存未命中则拉取 dialogs 后重试。"""
        if self.user_client is None:
            raise RuntimeError("主号会话未就绪")
        if not self.user_client.is_connected():
            await self.user_client.connect()
        try:
            return await self.user_client.get_input_entity(peer)
        except ValueError:
            await self.user_client.get_dialogs(limit=200)
            return await self.user_client.get_input_entity(peer)

    async def resolve_user_message(
        self,
        file_unique_id: str,
        user_message_id: int = 0,
        user_chat_id: int = 0,
    ):
        """定位主号视角的消息(user_chat_id=0 为与 Bot 私聊; 非 0 为频道/群组)。"""
        if self.user_client is None:
            return None
        if not self.user_client.is_connected():
            await self.user_client.connect()
        if user_chat_id:
            if not user_message_id:
                return None
            peer = await self.resolve_user_entity(user_chat_id)
            msg = await self.user_client.get_messages(peer, ids=user_message_id)
            if msg is not None and (not file_unique_id or media_unique_id(msg) == file_unique_id):
                return msg
            return None
        if self.bot_me is None:
            return None
        bot_peer = await self._get_bot_peer()
        if user_message_id:
            try:
                msg = await self.user_client.get_messages(bot_peer, ids=user_message_id)
                if msg is not None and media_unique_id(msg) == file_unique_id:
                    return msg
            except Exception as exc:  # noqa: BLE001
                log.debug("按 user_message_id=%s 拉取主号消息失败: %s", user_message_id, exc)
        for attempt in range(2):
            async for msg in self.user_client.iter_messages(bot_peer, limit=100):
                if media_unique_id(msg) == file_unique_id:
                    return msg
            if attempt == 0:
                await asyncio.sleep(0.5)
        return None

    # ------------------------------------------------------------------
    def start(self) -> None:
        self._worker_task = asyncio.create_task(self._run(), name="download-worker")

    async def stop(self) -> None:
        self._stop = True
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except (asyncio.CancelledError, Exception):
                pass

    # ------------------------------------------------------------------
    async def enqueue(self, job: Job) -> int:
        position = self.q.qsize() + (1 if self.active else 0) + 1
        await self.q.put(job)
        return position

    def queued_jobs(self) -> list:
        """Web 用:未开始任务的快照(不含消息对象)。"""
        return [
            {
                "file_id": j.file_id,
                "file_name": j.file_name,
                "size": j.size,
                "category": j.category,
                "use_user": j.use_user,
            }
            for j in list(self.q._queue)  # noqa: SLF001 —— 只读快照
        ]

    def active_progress(self) -> Optional[dict]:
        if not self.active:
            return None
        snap = dict(self.active)
        total = snap.get("total") or 0
        snap["pct"] = round(snap.get("current", 0) / total * 100, 1) if total else 0.0
        return snap

    # ------------------------------------------------------------------
    def cancel(self, file_id: int) -> str:
        """取消任务。返回 'active' / 'queued' / 'not_found'。"""
        if self.active and self.active.get("file_id") == file_id and self._download_task:
            self._cancel_requested.add(file_id)
            self._download_task.cancel()
            return "active"
        if any(j.file_id == file_id for j in list(self.q._queue)):  # noqa: SLF001
            self._cancel_requested.add(file_id)
            return "queued"
        return "not_found"

    def pause(self, file_id: int) -> str:
        """暂停任务:排队中的冻结;下载中的断点保留。返回同 cancel。"""
        if self.active and self.active.get("file_id") == file_id and self._download_task:
            self._pause_requested.add(file_id)
            self._download_task.cancel()
            return "active"
        if any(j.file_id == file_id for j in list(self.q._queue)):  # noqa: SLF001
            self._paused_queued.add(file_id)
            return "queued"
        return "not_found"

    async def resume(self, file_id: int) -> str:
        """恢复暂停的任务(有断点则续传)。"""
        if file_id in self._paused_queued:
            self._paused_queued.discard(file_id)
            return "queued"
        row = self.db.get_file(file_id)
        if row is None or row["status"] != "paused":
            return "not_found"
        use_user = bool(row.get("use_user"))
        user_chat_id = row.get("user_chat_id") or 0
        try:
            if use_user:
                if self.user_client is None:
                    self.db.update_status(file_id, "failed", error="主号未登录,无法恢复任务")
                    return "failed"
                message = await self.resolve_user_message(
                    row["file_unique_id"] or "",
                    user_message_id=row.get("user_message_id") or 0,
                    user_chat_id=user_chat_id,
                )
            else:
                message = await self.client.get_messages(row["chat_id"], ids=row["message_id"])
        except Exception as exc:  # noqa: BLE001
            self.db.update_status(file_id, "failed", error=f"恢复失败: {exc}"[:500])
            return "failed"
        if message is None or not (message.document or getattr(message, "photo", None)):
            self.db.update_status(file_id, "failed", error="原消息已不存在,无法恢复")
            return "failed"
        self.db.update_status(file_id, "queued")
        received = row["received_bytes"] or 0
        job = Job(
            file_id=file_id,
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            message=message,
            file_name=row["file_name"],
            title_text=(message.text or "").strip() or None,
            mime_type=doc_mime(message),
            size=row["size"] or 0,
            file_unique_id=row["file_unique_id"] or "",
            resume_from=received,
            resume_path=row["path"] if received > 0 and row["path"] else None,
            use_user=use_user,
            user_chat_id=user_chat_id,
            user_message_id=message.id if use_user else 0,
        )
        await self.enqueue(job)
        return "resumed"

    # ------------------------------------------------------------------
    async def _run(self) -> None:
        while not self._stop:
            job = await self.q.get()
            if job.file_id in self._cancel_requested:
                self._cancel_requested.discard(job.file_id)
                self.db.update_status(job.file_id, "cancelled")
                await self._reply(job, reply.cancelled_text(job.file_name), buttons=None)
                self.q.task_done()
                continue
            if job.file_id in self._paused_queued:
                self._paused_queued.discard(job.file_id)
                self.db.update_status(job.file_id, "paused")
                await self._reply(
                    job, reply.paused_text(job.file_name),
                    buttons=reply.job_buttons(job.file_id, paused=True),
                )
                self.q.task_done()
                continue
            try:
                await self._process(job)
            except Exception as exc:  # noqa: BLE001 —— 保证 worker 不死
                log.exception("处理任务 %s 异常", job.file_id)
                if await self._retry_once(job, exc):
                    continue  # 已重新入队;finally 里的 task_done 对应本次取出
                await self._fail(job, str(exc) or exc.__class__.__name__)
            finally:
                self.active = None
                self.q.task_done()

    # ------------------------------------------------------------------
    async def _retry_once(self, job: Job, exc: Exception) -> bool:
        """瞬时错误的自动重试;返回 True 表示已重新入队(不必标 failed)。

        - FileReferenceExpiredError:Telegram 的文件引用过期(常见于任务放久了),
          重新 get_messages 拿新的 message 对象后即可继续下载。
        - FloodWaitError:等待 Telegram 要求的时间后重试。
        每个任务最多自动重试 MAX_AUTO_RETRY 次,避免无限循环。
        """
        attempts = self._retry_counts.get(job.file_id, 0)
        if attempts >= MAX_AUTO_RETRY:
            self._retry_counts.pop(job.file_id, None)
            return False

        if isinstance(exc, errors.FloodWaitError):
            wait_s = int(getattr(exc, "seconds", 0) or 0)
            self._retry_counts[job.file_id] = attempts + 1
            log.warning("任务 %s 被限流,等待 %ss 后重新入队(%d/%d)",
                        job.file_id, wait_s, attempts + 1, MAX_AUTO_RETRY)

            async def _requeue_later(delay: float, item: Job) -> None:
                # 等待期间让出 worker,不阻塞队列里其他任务
                try:
                    await asyncio.sleep(min(delay, 900))
                    if not self._stop:
                        await self.q.put(item)
                except asyncio.CancelledError:
                    raise
                finally:
                    self._deferred.discard(task)

            task = asyncio.ensure_future(_requeue_later(wait_s, job))
            self._deferred.add(task)
            return True

        if isinstance(exc, errors.FileReferenceExpiredError):
            self._retry_counts[job.file_id] = attempts + 1
            log.warning("任务 %s 文件引用过期,重新解析消息后重试(%d/%d)",
                        job.file_id, attempts + 1, MAX_AUTO_RETRY)
            try:
                client = self.user_client if job.use_user else self.client
                if job.use_user and job.user_chat_id and job.user_message_id:
                    peer = await self.resolve_user_entity(job.user_chat_id)
                    fresh = await client.get_messages(peer, ids=job.user_message_id)
                else:
                    fresh = await client.get_messages(job.chat_id, ids=job.message_id)
                if fresh is None or not job_media(fresh):
                    return False
                job.message = fresh
                if job.use_user:
                    job.user_message_id = fresh.id
            except Exception as refresh_exc:  # noqa: BLE001
                log.warning("重新解析消息失败: %s", refresh_exc)
                self._retry_counts.pop(job.file_id, None)
                return False
            await self.q.put(job)
            return True

        return False

    # ------------------------------------------------------------------
    def _resolve_paths(self, job: Job, optimized_title: Optional[str], meta: dict):
        """按 模板/媒体库模式 解析出 (category_dir, final_name, safe_title)。"""
        download_dir = Path(self.settings.download_dir)
        if job.file_name:
            ext = os.path.splitext(job.file_name)[1]
        else:
            ext = EXT_BY_MIME.get(job.mime_type, ".bin")

        safe_title = optimized_title
        if not safe_title and job.file_name:
            stem = os.path.splitext(job.file_name)[0]
            safe_title = sanitize_filename(stem)
        if not safe_title:
            safe_title = f"media_{time.strftime('%Y%m%d_%H%M%S')}_{job.message_id}"

        if self.store.library_mode() and optimized_title:
            folder = sanitize_filename(
                f"{safe_title} ({meta['year']})" if meta.get("year") else safe_title
            )
            return download_dir / job.category / folder, f"{folder}{ext}", safe_title

        tokens = {
            "category": job.category,
            "title": safe_title,
            "date": time.strftime("%Y-%m-%d"),
        }
        try:
            rel = self.store.name_template().format(**tokens)
        except (KeyError, IndexError, ValueError):
            rel = f"{job.category}/{safe_title}"
        parts = [p for p in (sanitize_filename(seg) or "" for seg in rel.split("/")) if p]
        if not parts:
            parts = [job.category, safe_title]
        subdirs = parts[:-1]
        name = parts[-1]
        if not os.path.splitext(name)[1]:
            name += ext
        category_dir = download_dir
        for seg in subdirs:
            category_dir = category_dir / seg
        return category_dir, name, safe_title

    async def _process(self, job: Job) -> None:
        self.active = {
            "file_id": job.file_id,
            "file_name": job.file_name,
            "size": job.size,
            "category": "",
            "current": 0,
            "total": job.size,
            "speed": 0.0,
            "started_at": time.time(),
            "use_user": job.use_user,
        }
        self.db.update_status(job.file_id, "downloading")

        dl_client = self.client
        dl_message = job.message
        if job.use_user:
            if self.user_client is None:
                raise RuntimeError("主号未登录,无法下载该任务")
            user_msg = await self.resolve_user_message(
                job.file_unique_id,
                user_message_id=job.user_message_id,
                user_chat_id=job.user_chat_id,
            )
            if user_msg is None:
                raise RuntimeError("主号会话中未找到该消息(可能已被删除或已退出该频道)")
            if user_msg.id != job.user_message_id:
                job.user_message_id = user_msg.id
                self.db.set_user_message(job.file_id, user_msg.id, job.user_chat_id)
            dl_client = self.user_client
            dl_message = user_msg

        has_part = bool(job.resume_path and job.resume_from > 0)
        resume_path = Path(job.resume_path) if has_part else None
        meta = {"year": None, "plot": ""}
        optimized_title = None

        if has_part:
            category_dir = resume_path.parent
            final_name = resume_path.name[: -len(".part")]
            job.category = category_dir.name
        else:
            # 命名 + 分类:标题文字(caption)优先,其次原文件名
            source_text = job.title_text or job.file_name
            if source_text:
                job.category, optimized_title, meta = await self.classifier.name_and_classify(source_text)
            else:
                job.category = self.store.uncategorized_name()
            self.active["category"] = job.category
            self.active["file_name"] = optimized_title or job.file_name
            category_dir, final_name, _ = self._resolve_paths(job, optimized_title, meta)
            category_dir.mkdir(parents=True, exist_ok=True)

        self.active["file_name"] = final_name
        final_path = category_dir / final_name
        part_path = resume_path or final_path.with_suffix(final_path.suffix + ".part")

        # 下载(独立 task,支持取消/暂停)
        started = time.time()
        job.started_at = started
        self._last_edit = 0.0
        download_task = asyncio.create_task(
            self._download(
                job, part_path, job.resume_from if has_part else 0,
                dl_client=dl_client, dl_message=dl_message,
            )
        )
        self._download_task = download_task
        try:
            await download_task
        except asyncio.CancelledError:
            if self._download_task is download_task:
                self._download_task = None
            try:
                category_dir.rmdir()  # AI 新建的空分类目录顺手清掉(非空会失败,忽略)
            except OSError:
                pass
            if self._stop:
                # 进程停止:任务保留为 queued,重启后恢复
                self.db.update_status(job.file_id, "queued")
                return
            if job.file_id in self._pause_requested:
                self._pause_requested.discard(job.file_id)
                # 512KB 对齐:续传 offset 必须落在单个 1MB 块的请求边界上
                aligned = job.current - (job.current % fast_telethon.CHUNK)
                self.db.set_received(job.file_id, aligned)
                self.db.update_status(job.file_id, "paused", path=str(part_path))
                await self._reply(
                    job, reply.paused_text(final_name),
                    buttons=reply.job_buttons(job.file_id, paused=True),
                )
                log.info("已暂停: %s @ %d 字节", final_name, aligned)
                return
            self._cancel_requested.discard(job.file_id)
            self.db.update_status(job.file_id, "cancelled")
            part_path.unlink(missing_ok=True)
            await self._reply(job, reply.cancelled_text(final_name), buttons=None)
            log.info("已取消: %s", final_name)
            return
        except Exception as exc:  # noqa: BLE001
            part_path.unlink(missing_ok=True)
            raise
        finally:
            if self._download_task is download_task:
                self._download_task = None

        os.replace(part_path, final_path)

        # 后处理:字幕原文 / 海报 / NFO
        size = final_path.stat().st_size
        self._post_process(
            job, final_path, final_name, optimized_title, meta,
            skip_extras=has_part, dl_client=dl_client, dl_message=dl_message,
        )

        self.db.update_status(job.file_id, "done", category=job.category, path=str(final_path))
        text = reply.done_text(
            final_name, job.category, size, str(final_path),
            time.time() - started, video=job.video_meta,
        )
        await self._reply(job, text, buttons=None)
        self._retry_counts.pop(job.file_id, None)
        log.info("完成: %s -> %s", final_name, final_path)

    # ------------------------------------------------------------------
    def _post_process(self, job: Job, final_path: Path, final_name: str,
                      optimized_title: Optional[str], meta: dict, skip_extras: bool,
                      dl_client: Optional[TelegramClient] = None, dl_message: Any = None) -> None:
        # caption 原文 sidecar
        if self.store.sidecar_text() and job.title_text:
            try:
                sidecar = final_path.with_suffix(final_path.suffix + ".txt")
                sidecar.write_text(job.title_text, encoding="utf-8")
            except OSError as exc:
                log.debug("sidecar 写入失败: %s", exc)

        if skip_extras:
            return  # 断点续传的补完任务,不再重复生成海报/NFO

        vmeta = job.video_meta or {}
        # 媒体库模式:海报 + NFO(仅视频,其他文件类型不刮削)
        is_video = bool(job.video_meta) or job.mime_type.startswith("video/")
        msg = dl_message or job.message
        if self.store.library_mode() and optimized_title and is_video:
            nfo_path = final_path.with_suffix(".nfo")
            try:
                write_nfo(
                    str(nfo_path), title=optimized_title,
                    year=meta.get("year"), plot=meta.get("plot", ""),
                    duration=vmeta.get("duration"),
                    width=vmeta.get("width"), height=vmeta.get("height"),
                )
            except OSError as exc:
                log.debug("NFO 写入失败: %s", exc)
            if msg and msg.document and msg.document.thumbs:
                try:
                    poster = final_path.parent / "poster.jpg"
                    asyncio.ensure_future(
                        self._download_poster(job, str(poster), dl_client=dl_client, dl_message=msg)
                    )
                except Exception as exc:  # noqa: BLE001
                    log.debug("海报下载失败: %s", exc)

    async def _download_poster(
        self,
        job: Job,
        poster_path: str,
        dl_client: Optional[TelegramClient] = None,
        dl_message: Any = None,
    ) -> None:
        client = dl_client or self.client
        msg = dl_message or job.message
        try:
            await client.download_media(msg, file=poster_path, thumb=-1)
        except Exception as exc:  # noqa: BLE001
            log.debug("海报下载失败: %s", exc)

    async def _download(
        self,
        job: Job,
        part_path: Path,
        resume_from: int,
        dl_client: Optional[TelegramClient] = None,
        dl_message: Any = None,
    ) -> int:
        client = dl_client or self.client
        msg = dl_message or job.message
        cb = self._make_progress(job)
        media = job_media(msg)
        if media is None:
            raise RuntimeError("原消息中找不到可下载的媒体")
        if resume_from > 0:
            # 断点续传:截齐到 512KB 对齐后从偏移继续(单连接读到文件尾)。
            # offset 必须按 CHUNK 对齐,否则单次 GetFile 会跨 1MB 边界(LIMIT_INVALID);
            # limit 按剩余字节的精确块数收口,避免越界读到文件尾之后。
            aligned = resume_from - (resume_from % fast_telethon.CHUNK)
            remaining = (job.size or 0) - aligned
            with open(part_path, "r+b") as f:
                f.truncate(aligned)
            if job.size and remaining <= 0:
                return part_path.stat().st_size
            done = aligned
            with open(part_path, "ab") as f:
                async for chunk in client.iter_download(
                    media,
                    offset=aligned,
                    limit=math.ceil(remaining / fast_telethon.CHUNK) if remaining > 0 else None,
                    request_size=fast_telethon.CHUNK,
                ):
                    f.write(chunk)
                    done += len(chunk)
                    cb(done, job.size or done)
            return part_path.stat().st_size
        # 全新下载:并行分块(照片等小文件在 fast_telethon 内自动退化为顺序)
        with open(part_path, "wb") as f:
            await fast_telethon.download_file(client, media, f, progress_callback=cb)
        return part_path.stat().st_size

    def _synth_name(self, job: Job) -> str:
        ext = EXT_BY_MIME.get(job.mime_type, ".bin")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        return f"media_{stamp}_{job.message_id}{ext}"

    # ------------------------------------------------------------------
    def _make_progress(self, job: Job):
        first = {"t": None, "bytes": 0}

        def _cb(current: int, total: int) -> None:
            job.current = current
            if self.active:
                self.active["current"] = current
                self.active["total"] = total
            now = time.time()
            if first["t"] is None:
                first["t"], first["bytes"] = now, current
            elif now > first["t"]:
                job.speed = (current - first["bytes"]) / (now - first["t"])
                if self.active:
                    self.active["speed"] = job.speed
            if now - self._last_edit >= self._progress_interval and not self._editing:
                self._last_edit = now
                asyncio.create_task(self._edit_progress(job))

        return _cb

    async def _edit_progress(self, job: Job) -> None:
        if self._editing or job.progress_msg is None:
            return
        self._editing = True
        try:
            text = reply.progress_text(
                job.file_name, job.category, job.current, job.size or job.current,
                job.speed, job.started_at, use_user=job.use_user,
            )
            await job.progress_msg.edit(
                text, parse_mode="html",
                buttons=reply.job_buttons(job.file_id),
            )
        except (errors.FloodWaitError, errors.MessageNotModifiedError):
            pass
        except Exception as exc:  # noqa: BLE001
            log.debug("编辑进度消息失败: %s", exc)
        finally:
            self._editing = False

    async def _reply(self, job: Job, text: str, buttons: Any = None) -> None:
        # 空按钮列表会被 Telethon 渲染成零行 ReplyInlineMarkup(REPLY_MARKUP_INVALID),
        # 移除按钮必须传 None
        if buttons is not None and not buttons:
            buttons = None
        try:
            if job.progress_msg is not None:
                await job.progress_msg.edit(text, parse_mode="html", buttons=buttons)
            elif job.chat_id:
                await self.client.send_message(
                    job.chat_id, text, parse_mode="html", buttons=buttons
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("回复消息失败: %s", exc)

    async def _fail(self, job: Job, error: str) -> None:
        self.db.update_status(job.file_id, "failed", error=error[:500])
        await self._reply(job, reply.failed_text(job.file_name, error), buttons=None)

    # ------------------------------------------------------------------
    async def restore_pending(self) -> int:
        """重启恢复:queued/downloading 重新入队;paused 带断点入队。"""
        rows = self.db.list_files(limit=1000)
        restored = 0
        for item in rows["items"]:
            if item["status"] not in ("queued", "downloading", "paused"):
                continue
            if item["status"] == "downloading":
                self.db.update_status(item["id"], "queued")
            received = item["received_bytes"] or 0
            use_resume = item["status"] == "paused" and received > 0 and item["path"]
            use_user = bool(item.get("use_user"))
            user_chat_id = item.get("user_chat_id") or 0
            try:
                if use_user:
                    if self.user_client is None:
                        self.db.update_status(item["id"], "failed", error="主号未登录,无法恢复任务")
                        continue
                    message = await self.resolve_user_message(
                        item["file_unique_id"] or "",
                        user_message_id=item.get("user_message_id") or 0,
                        user_chat_id=user_chat_id,
                    )
                else:
                    message = await self.client.get_messages(item["chat_id"], ids=item["message_id"])
            except Exception as exc:  # noqa: BLE001
                self.db.update_status(item["id"], "failed", error=f"恢复失败: {exc}"[:500])
                continue
            if message is None or not (message.document or getattr(message, "photo", None)):
                self.db.update_status(item["id"], "failed", error="原消息已不存在")
                continue
            job = Job(
                file_id=item["id"],
                chat_id=item["chat_id"],
                message_id=item["message_id"],
                message=message,
                file_name=item["file_name"],
                title_text=(message.text or "").strip() or None,
                mime_type=doc_mime(message),
                size=item["size"] or 0,
                file_unique_id=item["file_unique_id"] or "",
                resume_from=received if use_resume else 0,
                resume_path=item["path"] if use_resume else None,
                use_user=use_user,
                user_chat_id=user_chat_id,
                user_message_id=message.id if use_user else 0,
            )
            await self.enqueue(job)
            restored += 1
        if restored:
            log.info("从数据库恢复 %d 个未完成任务", restored)
        return restored
