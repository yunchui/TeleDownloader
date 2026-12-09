"""并行分块下载器(单文件、无第三方依赖,基于 Telethon)。

设计参考 mautrix-telegram 的 parallel_file_transfer(MIT)思路:
将文件切成连续区间,用多个并发 iter_download 同时拉取,按序写入本地文件。
相比单连接顺序下载可显著提速(多个 GetFile 请求同时在途)。

upload.GetFile 的硬性约束(违反即 LIMIT_INVALID,见
https://core.telegram.org/api/files#downloading-files):
    offset 需按 4KB 对齐;单次请求不得跨越 1MB 边界。
因此区间边界一律按 CHUNK(512KB)对齐——512KB 整除 1MB,
凡 512KB 对齐的 offset + 512KB limit 天然落在单个 1MB 块内。
另外 Telethon iter_download 的 limit 参数是「返回的块数」而非字节数,
每个区间必须按精确块数收口,否则会一路读到文件尾(越界请求)。

对外暴露与原 FastTelethon 兼容的接口:
    await download_file(client, location, out_file, progress_callback=None)
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math

log = logging.getLogger(__name__)

# 单个并发区间的基础大小;文件太小不值得并行
MIN_PARALLEL_SIZE = 4 * 1024 * 1024
# GetFile 单次请求大小:整除 1MB,对齐后请求永不跨 1MB 块
CHUNK = 512 * 1024


def _round_up(value: int, multiple: int) -> int:
    return max(multiple, (value + multiple - 1) // multiple * multiple)


async def download_file(
    client,
    location,
    out,
    progress_callback=None,
    connections: int = 6,
):
    """把 location(document/file location)并行下载写入 out(二进制文件对象)。"""
    size = int(getattr(location, "size", 0) or 0)

    # 小文件或不可知大小:退化为顺序下载
    if size <= 0 or connections <= 1 or size < MIN_PARALLEL_SIZE:
        done = 0
        async for chunk in client.iter_download(location):
            out.write(chunk)
            done += len(chunk)
            if progress_callback:
                r = progress_callback(done, size or done)
                if inspect.isawaitable(r):
                    await r
        return out

    # 切分区间:边界按 CHUNK 对齐,末段到文件尾(不足一段的尾块由短读收口)
    step = _round_up(math.ceil(size / connections), CHUNK)
    ranges = []
    offset = 0
    while offset < size:
        end = min(offset + step, size)
        ranges.append((offset, end))
        offset = end

    pending: dict = {}          # offset -> bytes
    next_write = 0
    cond = asyncio.Condition()

    async def _report(n: int) -> None:
        if progress_callback:
            r = progress_callback(n, size)
            if inspect.isawaitable(r):
                await r

    async def _produce(start: int, end: int) -> None:
        try:
            # iter_download 的 limit 是块数:精确块数让迭代器恰好停在区间末尾,
            # 不会越过区间(更不会越过 EOF)继续请求
            async for chunk in client.iter_download(
                location,
                offset=start,
                limit=math.ceil((end - start) / CHUNK),
                request_size=CHUNK,
            ):
                if not chunk:
                    break
                async with cond:
                    pending[start] = chunk
                    cond.notify_all()
                start += len(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 单路失败交由主流程统一处理
            log.warning("并行下载区间(%s)失败: %s", start, exc)
            raise

    async def _write() -> None:
        nonlocal next_write
        while next_write < size:
            async with cond:
                while next_write not in pending:
                    await cond.wait()
                chunk = pending.pop(next_write)
            out.write(chunk)
            next_write += len(chunk)
            # 上报「已写入」而非「已接收」:断点续传以已落盘字节数为准
            await _report(next_write)

    await asyncio.gather(_write(), *(_produce(s, e) for s, e in ranges))

    if next_write != size:
        raise IOError(f"并行下载不完整: 期望 {size} 字节,实际 {next_write}")
    return out
