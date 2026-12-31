"""bot 回复文案:队列确认、进度、完成/暂停/取消/失败通知。全部 HTML parse mode。"""
from __future__ import annotations

import html
import time
from typing import Optional

BAR_WIDTH = 14


def esc(text) -> str:
    return html.escape(str(text), quote=False)


def fmt_size(num) -> str:
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(num)} B"
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def fmt_duration(seconds) -> str:
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds} 秒"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m} 分 {s} 秒"
    h, m = divmod(m, 60)
    return f"{h} 时 {m} 分"


def fmt_clock(seconds) -> str:
    seconds = int(seconds or 0)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def progress_bar(pct: float, width: int = BAR_WIDTH) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = round(width * pct / 100)
    return "█" * filled + "░" * (width - filled)


def job_buttons(file_id: int, paused: bool = False) -> list:
    """任务消息的内联按钮(暂停/恢复/取消)。"""
    from telethon import Button

    if paused:
        return [
            [Button.inline("▶️ 恢复", f"job:resume:{file_id}".encode()),
             Button.inline("✖ 取消", f"job:cancel:{file_id}".encode())]
        ]
    return [
        [Button.inline("⏸ 暂停", f"job:pause:{file_id}".encode()),
         Button.inline("✖ 取消", f"job:cancel:{file_id}".encode())]
    ]


def queue_text(
    file_name: Optional[str],
    size: int,
    position: int,
    use_user: bool = False,
) -> str:
    name = esc(file_name) if file_name else "<i>(媒体消息,无文件名)</i>"
    tag = " (主号接管 &gt;2GB)" if use_user else ""
    return (
        f"📥 <b>已加入队列</b>{tag}\n"
        f"文件:{name}\n"
        f"大小:{fmt_size(size)}\n"
        f"排队位置:第 {position} 个\n"
        "下载开始后会在此消息上更新进度。"
    )


def skip_text() -> str:
    return "♻️ <b>该文件已下载过</b>,本次转发已自动跳过(去重)。"


def too_large_text(max_gb: float) -> str:
    return (
        f"⚠️ <b>文件超过 {max_gb:g} GB</b>,无法下载。\n"
        "Telegram 平台限制:bot 账号最大只能下载 2 GB 的文件。"
    )


def too_large_need_user_text() -> str:
    return (
        "⚠️ <b>文件超过 2 GB</b>,bot 账号无法下载。\n"
        "可在 Web 管理界面「设置 → 主号接管」登录你的个人账号,即可直接接管下载 2~4 GB 文件。"
    )


def too_large_wrong_user_text(user_id: int) -> str:
    return (
        "⚠️ <b>文件超过 2 GB</b>,bot 账号无法下载。\n"
        f"当前已登录主号(ID:<code>{user_id}</code>)与发送者不一致,无法读取此私聊消息;请用主号本人转发。"
    )


def too_large_4gb_text() -> str:
    return (
        "⚠️ <b>文件超过 4 GB</b>,无法下载。\n"
        "已超出 Telegram 平台个人账号单文件上限(4 GB)。"
    )


def link_need_user_text() -> str:
    return (
        "⚠️ <b>解析频道链接需要主号权限</b>。\n"
        "请先在 Web 管理界面「设置 → 主号接管」扫码或验证码登录你的个人账号。"
    )


def progress_text(
    file_name: Optional[str],
    category: str,
    current: int,
    total: int,
    speed: Optional[float],
    started_at: float,
    use_user: bool = False,
) -> str:
    pct = (current / total * 100) if total else 0.0
    tag = " (主号接管)" if use_user else ""
    lines = [
        f"⬇️ <b>下载中</b>{tag}",
        f"文件:{esc(file_name) if file_name else '<i>(无文件名)</i>'}",
        f"分类:{esc(category)}",
        f"[{progress_bar(pct)}] {pct:.1f}%",
        f"{fmt_size(current)} / {fmt_size(total)}",
    ]
    if speed:
        remaining = (total - current) / speed if total and speed > 0 else None
        eta = f" · 剩余 {fmt_duration(remaining)}" if remaining else ""
        lines[-1] += f" · {fmt_size(speed)}/s{eta}"
    lines.append(f"已用时 {fmt_duration(time.time() - started_at)}")
    return "\n".join(lines)


def done_text(
    file_name: str,
    category: str,
    size: int,
    path: str,
    elapsed: float,
    video: Optional[dict] = None,
) -> str:
    lines = [
        "✅ <b>下载完成</b>\n",
        f"文件:{esc(file_name)}\n",
        f"分类:{esc(category)}\n",
    ]
    if video:
        meta_bits = []
        if video.get("duration"):
            meta_bits.append(f"时长 {fmt_clock(video['duration'])}")
        if video.get("width") and video.get("height"):
            meta_bits.append(f"{video['width']}×{video['height']}")
        if meta_bits:
            lines.append(f"媒体:{' · '.join(meta_bits)}\n")
    lines.append(f"大小:{fmt_size(size)}\n")
    lines.append(f"位置:<code>{esc(path)}</code>\n")
    lines.append(f"用时 {fmt_duration(elapsed)}")
    return "".join(lines)


def paused_text(file_name: Optional[str]) -> str:
    return (
        "⏸ <b>任务已暂停</b>(断点已保留)\n"
        f"文件:{esc(file_name) if file_name else '<i>(无文件名)</i>'}\n"
        "点击下方「恢复」继续下载。"
    )


def cancelled_text(file_name: Optional[str]) -> str:
    return (
        "🚫 <b>任务已取消</b>\n"
        f"文件:{esc(file_name) if file_name else '<i>(无文件名)</i>'}"
    )


def failed_text(file_name: Optional[str], error: str) -> str:
    return (
        "❌ <b>下载失败</b>\n"
        f"文件:{esc(file_name) if file_name else '<i>(无文件名)</i>'}\n"
        f"原因:{esc(error)}\n"
        "点下方「重试」可重新排队(仅原消息仍在时有效)。"
    )


def retry_buttons(file_id: int) -> list:
    """失败消息上的重试按钮。"""
    from telethon import Button

    return [[Button.inline("🔄 重试", f"job:retry:{file_id}".encode()),
             Button.inline("✖ 忽略", f"job:ignore:{file_id}".encode())]]


def retry_ack_text() -> str:
    return "🔄 <b>已重新加入队列</b>,稍后自动开始下载。"


def ignored_text() -> str:
    return "✖ <b>已忽略该失败任务</b>。需要时可在 Web 管理界面重新下载。"


def not_authorized_text() -> str:
    return "🚫 未授权使用。请先在服务端配置 ALLOWED_USER_IDS 白名单并加入你的用户 ID。"


def startup_text(version: str, restored: int = 0) -> str:
    lines = [
        "🚀 <b>TeleDownloader 已启动</b>",
        f"版本 v{version} · 队列就绪,把视频转发给我即可自动下载并分类。",
    ]
    if restored:
        lines.append(f"已恢复上次未完成的 {restored} 个任务。")
    return "\n".join(lines)


def start_text() -> str:
    return (
        "👋 我是 TeleDownloader,把视频或任意文件直接转发给这个对话即可自动下载"
        "(图片、音乐、压缩包、文档都支持);禁止转发的受限频道可直接发送消息链接(<code>t.me/...</code>),由已登录主号直接下载。\n\n"
        "命名与分类规则:优先使用消息标题(频道说明文字)经 AI 优化后作为文件名并分类;"
        "没有合适类别时 AI 会自动创建新分类;都没有则存入「未分类」。\n\n"
        "命令:\n"
        "/status — 查看队列状态\n"
        "/pause 编号 — 暂停任务(进度消息上也有按钮)\n"
        "/resume 编号 — 恢复暂停的任务(断点续传)\n"
        "/cancel — 查看并取消进行中的任务\n"
        "/chatid — 在群里发一次,获取该群 chat_id(用于开启群组监听)\n"
        "/help — 使用说明\n\n"
        "群组下载:把 bot 拉进群并在 Web「设置 → 群组/频道监听」里加上群 chat_id 后,"
        "群里发的媒体也会自动下载(需先在 @BotFather 关闭隐私模式)。"
    )
