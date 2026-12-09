"""媒体库辅助:NFO 生成、视频属性提取(Telegram 自带元数据,无需 ffmpeg)。"""
from __future__ import annotations

from typing import Optional
from xml.sax.saxutils import escape

from telethon.tl.types import DocumentAttributeVideo


def video_attributes(document) -> dict:
    """从 Telegram document 属性提取时长/分辨率。"""
    meta = {"duration": None, "width": None, "height": None}
    if not document:
        return meta
    for attr in (document.attributes or []):
        if isinstance(attr, DocumentAttributeVideo):
            meta["duration"] = int(attr.duration or 0) or None
            meta["width"] = attr.w or None
            meta["height"] = attr.h or None
            break
    return meta


def write_nfo(
    path: str,
    title: str,
    year: Optional[int] = None,
    plot: str = "",
    duration: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> None:
    """写 Kodi/Emby/Jellyfin 兼容的 movie NFO。"""
    lines = ["<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>", "<movie>"]
    lines.append(f"  <title>{escape(title)}</title>")
    if year:
        lines.append(f"  <year>{year}</year>")
    if plot:
        lines.append(f"  <plot>{escape(plot)}</plot>")
        lines.append(f"  <outline>{escape(plot)}</outline>")
    if duration:
        lines.append(f"  <runtime>{duration // 60}</runtime>")
        lines.append(f"  <durationinseconds>{duration}</durationinseconds>")
    if width and height:
        lines.append(f"  <width>{width}</width>")
        lines.append(f"  <height>{height}</height>")
    lines.append("  <mpaa>NR</mpaa>")
    lines.append("</movie>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
