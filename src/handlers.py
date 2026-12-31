"""Telegram 事件处理:鉴权、命令、视频消息入队、内联按钮回调。"""
from __future__ import annotations

import logging

from telethon import TelegramClient, events
from telethon.tl.types import DocumentAttributeSticker, DocumentAttributeVideo

from . import reply
from .config import BOT_MAX_SIZE, USER_MAX_SIZE
from .media import video_attributes
from .queue_worker import (
    Job, DownloadQueue, doc_filename, doc_mime, media_size, media_unique_id,
)
from .runtime_settings import RuntimeSettings
from .storage import Database
from .user_channel import parse_telegram_links

log = logging.getLogger(__name__)


def register_handlers(
    client: TelegramClient,
    db: Database,
    store: RuntimeSettings,
    queue: DownloadQueue,
    allowed_ids: list,
    max_file_size: int,
    max_file_size_gb: float,
    channels=None,
) -> None:
    def authorized(uid: int) -> bool:
        return uid in allowed_ids

    async def _deny(event) -> None:
        """未授权:私聊提示一句,群里保持静默(不打扰其他成员)。"""
        if event.is_private:
            await event.reply(reply.not_authorized_text(), parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^job:(pause|resume|cancel|retry|ignore):(\d+)$"))
    async def _job_buttons(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            await event.answer("未授权", alert=True)
            return
        action, raw_id = event.data.decode().split(":")[1:]
        file_id = int(raw_id)
        if action == "cancel":
            scope = queue.cancel(file_id)
            await event.answer("已请求取消" if scope != "not_found" else "任务不在进行中",
                               alert=scope == "not_found")
        elif action == "pause":
            scope = queue.pause(file_id)
            await event.answer("正在暂停…" if scope != "not_found" else "任务不在进行中",
                               alert=scope == "not_found")
        elif action == "retry":
            scope = await queue.retry_failed(file_id)
            await event.answer(
                "已重新加入队列" if scope == "resumed" else
                ("原消息已不存在" if scope == "failed" else "无法重试"),
                alert=scope != "resumed",
            )
            if scope == "resumed":
                try:
                    await event.edit(reply.retry_ack_text(), parse_mode="html", buttons=None)
                except Exception:  # noqa: BLE001 —— 编辑失败不影响重试
                    pass
        elif action == "ignore":
            await event.answer("已忽略")
            try:
                await event.edit(reply.ignored_text(), parse_mode="html", buttons=None)
            except Exception:  # noqa: BLE001
                pass
        else:  # resume
            scope = await queue.resume(file_id)
            await event.answer("已恢复下载" if scope in ("resumed", "queued") else "无法恢复",
                               alert=scope not in ("resumed", "queued"))

    @client.on(events.NewMessage(pattern=r"^/pause(@\w+)?( .+)?$"))
    async def _pause_cmd(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            await _deny(event)
            return
        parts = (event.message.text or "").split()
        if len(parts) == 1:
            lines = ["📋 <b>可暂停任务</b>(发送 /pause 编号)"]
            active = queue.active_progress()
            if active:
                lines.append(f"[{active['file_id']}] ⬇️ {active.get('pct', 0):.0f}% — "
                             f"{reply.esc(active.get('file_name') or '(无文件名)')}")
            for job in queue.queued_jobs():
                lines.append(f"[{job['file_id']}] ⏳ {reply.esc(job['file_name'] or '(无文件名)')}")
            if len(lines) == 1:
                lines.append("当前没有进行中的任务。")
            await event.reply("\n".join(lines), parse_mode="html")
            return
        try:
            file_id = int(parts[1])
        except ValueError:
            await event.reply("用法:/pause 编号", parse_mode="html")
            return
        scope = queue.pause(file_id)
        await event.reply(
            "正在暂停…" if scope != "not_found" else "未找到该编号的任务。",
            parse_mode="html",
        )

    @client.on(events.NewMessage(pattern=r"^/resume(@\w+)?( .+)?$"))
    async def _resume_cmd(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            await _deny(event)
            return
        paused = db.get_paused()
        parts = (event.message.text or "").split()
        if len(parts) == 1:
            if not paused:
                await event.reply("当前没有暂停中的任务。", parse_mode="html")
                return
            lines = ["📋 <b>已暂停任务</b>(发送 /resume 编号 恢复)"]
            for row in paused:
                done = row["received_bytes"] or 0
                pct = f"{done / row['size'] * 100:.0f}%" if row["size"] else "?"
                lines.append(
                    f"[{row['id']}] ⏸ {pct} — {reply.esc(row['file_name'] or '(无文件名)')}"
                )
            await event.reply("\n".join(lines), parse_mode="html")
            return
        try:
            file_id = int(parts[1])
        except ValueError:
            await event.reply("用法:/resume 编号", parse_mode="html")
            return
        scope = await queue.resume(file_id)
        await event.reply(
            "▶️ 已恢复下载。" if scope in ("resumed", "queued") else "未找到该编号的暂停任务。",
            parse_mode="html",
        )

    @client.on(events.NewMessage(pattern=r"^/(start|help)(@\w+)?$"))
    async def _start(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            await _deny(event)
            return
        await event.reply(reply.start_text(), parse_mode="html")

    @client.on(events.NewMessage(pattern=r"^/status(@\w+)?$"))
    async def _status(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            await _deny(event)
            return
        stats = db.stats()
        active = queue.active_progress()
        parts = ["📊 <b>队列状态</b>"]
        parts.append(
            f"排队:{stats.get('queued', 0)} · 下载中:{stats.get('downloading', 0)}"
            f" · 暂停:{stats.get('paused', 0)}"
        )
        parts.append(
            f"已完成:{stats.get('done', 0)} · 失败:{stats.get('failed', 0)}"
            f" · 取消:{stats.get('cancelled', 0)}"
        )
        parts.append(f"已占用空间:{reply.fmt_size(stats.get('total_bytes', 0))}")
        if active:
            parts.append(
                f"\n⬇️ 当前:{active.get('file_name') or '(无文件名)'}"
                f" — {active.get('pct', 0):.1f}% @ {reply.fmt_size(active.get('speed', 0))}/s"
            )
        await event.reply("\n".join(parts), parse_mode="html")

    @client.on(events.NewMessage(pattern=r"^/cancel(@\w+)?( .+)?$"))
    async def _cancel_cmd(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            await _deny(event)
            return
        parts = (event.message.text or "").split()
        if len(parts) == 1:
            # 列出可取消的任务
            lines = ["📋 <b>当前任务</b>(发送 /cancel 编号 取消)"]
            active = queue.active_progress()
            if active:
                lines.append(
                    f"[{active['file_id']}] ⬇️ 下载中 {active.get('pct', 0):.0f}% — "
                    f"{reply.esc(active.get('file_name') or '(无文件名)')}"
                )
            for job in queue.queued_jobs():
                lines.append(
                    f"[{job['file_id']}] ⏳ 排队中 — "
                    f"{reply.esc(job['file_name'] or '(无文件名)')} ({reply.fmt_size(job['size'])})"
                )
            if len(lines) == 1:
                lines.append("当前没有可取消的任务。")
            await event.reply("\n".join(lines), parse_mode="html")
            return
        try:
            file_id = int(parts[1])
        except ValueError:
            await event.reply("用法:/cancel 编号(编号用 /cancel 查看)", parse_mode="html")
            return
        scope = queue.cancel(file_id)
        if scope == "active":
            await event.reply("🚫 正在取消下载中的任务…", parse_mode="html")
        elif scope == "queued":
            await event.reply("🚫 已请求取消排队中的任务。", parse_mode="html")
        else:
            await event.reply("未找到该编号对应的进行中任务(可能已完成)。", parse_mode="html")

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def _on_media(event) -> None:
        uid = event.sender_id
        if not authorized(uid):
            # 非白名单私聊只提示一次文本,不处理媒体
            if not event.message.media or event.message.text:
                return
            await event.reply(reply.not_authorized_text(), parse_mode="html")
            return

        msg = event.message
        if msg.text and msg.text.startswith("/") and not msg.document and not msg.photo:
            return  # 命令由专用 handler 处理

        if not msg.document and not msg.photo:
            links = parse_telegram_links(msg.text or "") if msg.text else []
            if links:
                if channels is None or queue.user_client is None:
                    await event.reply(reply.link_need_user_text(), parse_mode="html")
                    return

                async def _on_queued(job: Job, position: int) -> None:
                    confirm = await event.reply(
                        reply.queue_text(job.file_name, job.size, position, use_user=True),
                        parse_mode="html",
                        buttons=reply.job_buttons(job.file_id),
                    )
                    job.progress_msg = confirm

                res = await channels.download_links(
                    msg.text, notify_chat_id=event.chat_id, user_id=uid, on_queued=_on_queued,
                )
                notes = []
                if res["skipped"] and not res["queued"]:
                    notes.append(reply.skip_text())
                elif res["skipped"]:
                    notes.append(f"♻️ 已跳过 {len(res['skipped'])} 个重复文件。")
                for err in res["errors"][:5]:
                    notes.append(f"⚠️ {reply.esc(err.get('detail', '解析失败'))}")
                if notes:
                    await event.reply("\n".join(notes), parse_mode="html")
                return

            if msg.text and not msg.media:
                await event.reply(reply.start_text(), parse_mode="html")
            return  # 纯文本(无链接)、联系人、位置等忽略

        if msg.document and any(
            isinstance(a, DocumentAttributeSticker)
            for a in (msg.document.attributes or [])
        ):
            return  # 贴纸忽略

        attrs = (msg.document.attributes or []) if msg.document else []
        is_video = (
            bool(msg.video)
            or any(isinstance(a, DocumentAttributeVideo) for a in attrs)
            or doc_mime(msg).startswith("video/")
        )

        size = media_size(msg)
        use_user = False
        bot_limit = min(max_file_size, BOT_MAX_SIZE) if max_file_size > 0 else BOT_MAX_SIZE
        if size > USER_MAX_SIZE:
            await event.reply(reply.too_large_4gb_text(), parse_mode="html")
            return
        if size > bot_limit:
            if queue.user_client is None or queue.user_me is None:
                await event.reply(reply.too_large_need_user_text(), parse_mode="html")
                return
            if uid != queue.user_me.id:
                await event.reply(
                    reply.too_large_wrong_user_text(queue.user_me.id),
                    parse_mode="html",
                )
                return
            use_user = True

        file_unique_id = media_unique_id(msg)
        if db.has_active_or_done(file_unique_id):
            db.insert_file(
                chat_id=event.chat_id, message_id=msg.id, user_id=uid,
                file_unique_id=file_unique_id,
                file_name=doc_filename(msg), size=size, status="skipped",
            )
            await event.reply(reply.skip_text(), parse_mode="html")
            return

        user_message_id = 0
        if use_user:
            user_msg = await queue.resolve_user_message(file_unique_id)
            if user_msg is not None:
                user_message_id = user_msg.id

        file_id = db.insert_file(
            chat_id=event.chat_id, message_id=msg.id, user_id=uid,
            file_unique_id=file_unique_id,
            file_name=doc_filename(msg), size=size, status="queued",
            use_user=use_user, user_message_id=user_message_id,
        )
        job = Job(
            file_id=file_id,
            chat_id=event.chat_id,
            message_id=msg.id,
            message=msg,
            file_name=doc_filename(msg),
            title_text=(msg.text or "").strip() or None,
            mime_type=doc_mime(msg),
            size=size,
            file_unique_id=file_unique_id,
            video_meta=video_attributes(msg.document) if is_video else None,
            use_user=use_user,
            user_message_id=user_message_id,
        )
        position = await queue.enqueue(job)
        confirm = await event.reply(
            reply.queue_text(job.file_name, size, position, use_user=use_user),
            parse_mode="html",
            buttons=reply.job_buttons(file_id),
        )
        job.progress_msg = confirm
        log.info("入队 #%d: %s (%s)", file_id, job.file_name, reply.fmt_size(size))

    # ------------------------------------------------------------------
    # 群组 / 频道监听
    # ------------------------------------------------------------------
    @client.on(events.NewMessage(pattern=r"^/chatid(@\w+)?$"))
    async def _chatid_cmd(event) -> None:
        """/chatid — 在群里发一次就能拿到该群 chat_id,用来填进「群组监听」白名单。"""
        chat = await event.get_chat()
        chat_id = event.chat_id
        title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or ""
        is_group = bool(getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False))
        lines = [
            "🆔 <b>会话信息</b>",
            f"标题:{reply.esc(title) or '(私聊)'}",
            f"chat_id:<code>{chat_id}</code>",
            f"类型:{'频道/群组' if is_group else '私聊'} / {'超级群(可加白名单)' if getattr(chat, 'megagroup', False) else ('广播频道(可加白名单)' if getattr(chat, 'broadcast', False) else '普通群或私聊')}",
        ]
        if is_group:
            lines.append(
                "\n把上面的 chat_id 填到 Web「设置 → 群组/频道监听」即可。\n"
                "⚠️ 普通小群(非超级群)拿不到稳定 id,建议升级为超级群。\n"
                "⚠️ 还需要在 <b>@BotFather</b> 里 /setprivacy → Disable,"
                "否则 bot 收不到群里的普通消息(只收到命令和 @ 提及)。"
            )
        await event.reply("\n".join(lines), parse_mode="html")

    @client.on(events.NewMessage(incoming=True, func=lambda e: not e.is_private))
    async def _on_group_media(event) -> None:
        """白名单群/频道里的媒体自动入队(与私聊同一套下载流程)。"""
        group = store.group_config()
        chat_id = event.chat_id
        if chat_id not in group["chat_ids"]:
            return  # 未列入白名单的群,一律不管
        uid = event.sender_id
        if not group["any_sender"] and uid not in allowed_ids:
            return  # 只认白名单用户发的(默认更安全)
        msg = event.message
        if not (msg.document or msg.photo):
            return  # 群里只处理媒体,纯文本/命令不回应(避免打扰)
        if msg.document and any(
            isinstance(a, DocumentAttributeSticker)
            for a in (msg.document.attributes or [])
        ):
            return  # 贴纸忽略

        attrs = (msg.document.attributes or []) if msg.document else []
        is_video = (
            bool(msg.video)
            or any(isinstance(a, DocumentAttributeVideo) for a in attrs)
            or doc_mime(msg).startswith("video/")
        )

        size = media_size(msg)
        use_user = False
        bot_limit = min(max_file_size, BOT_MAX_SIZE) if max_file_size > 0 else BOT_MAX_SIZE
        if size > USER_MAX_SIZE:
            await event.reply(reply.too_large_4gb_text(), parse_mode="html")
            return
        if size > bot_limit:
            if queue.user_client is None or queue.user_me is None:
                await event.reply(reply.too_large_need_user_text(), parse_mode="html")
                return
            if uid != queue.user_me.id:
                await event.reply(reply.too_large_wrong_user_text(queue.user_me.id), parse_mode="html")
                return
            use_user = True

        file_unique_id = media_unique_id(msg)
        if db.has_active_or_done(file_unique_id):
            return  # 群里静默跳过重复文件,不刷屏

        user_message_id = 0
        if use_user:
            user_msg = await queue.resolve_user_message(file_unique_id)
            if user_msg is not None:
                user_message_id = user_msg.id

        file_id = db.insert_file(
            chat_id=chat_id, message_id=msg.id, user_id=uid,
            file_unique_id=file_unique_id,
            file_name=doc_filename(msg), size=size, status="queued",
            use_user=use_user, user_message_id=user_message_id,
        )
        job = Job(
            file_id=file_id,
            chat_id=chat_id,
            message_id=msg.id,
            message=msg,
            file_name=doc_filename(msg),
            title_text=(msg.text or "").strip() or None,
            mime_type=doc_mime(msg),
            size=size,
            file_unique_id=file_unique_id,
            video_meta=video_attributes(msg.document) if is_video else None,
            use_user=use_user,
            user_message_id=user_message_id,
        )
        position = await queue.enqueue(job)
        confirm = await event.reply(
            reply.queue_text(job.file_name, size, position, use_user=use_user),
            parse_mode="html",
            buttons=reply.job_buttons(file_id),
        )
        job.progress_msg = confirm
        log.info(
            "群组入队 #%d: %s (%s) chat=%s sender=%s",
            file_id, job.file_name, reply.fmt_size(size), chat_id, uid,
        )
