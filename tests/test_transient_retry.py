"""验证传输层瞬时错误的识别与人类可读报错(不含网络,纯逻辑)。"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.queue_worker import human_error, is_transient_error  # noqa: E402
from telethon import errors  # noqa: E402


def _rpc(cls, *args):
    """按 Telethon 各异常版本的签名兜底构造实例。"""
    for attempt in (lambda: cls(None, *(args or ("msg",))),
                    lambda: cls(*(args or ("msg",))),
                    lambda: cls(None, "msg"),
                    lambda: cls("msg")):
        try:
            return attempt()
        except TypeError:
            continue
    raise RuntimeError(f"无法构造 {cls.__name__}")


def main():
    cases = [
        (asyncio.IncompleteReadError(b"", 8), True, "0 bytes read 场景"),
        (asyncio.TimeoutError(), True, "协程超时"),
        (TimeoutError(), True, "内置 TimeoutError"),
        (ConnectionResetError(), True, "连接重置"),
        (ConnectionAbortedError(), True, "连接中断"),
        (BrokenPipeError(), True, "管道破裂"),
        (EOFError(), True, "EOF"),
        (OSError(28, "No space left on device"), False, "磁盘满 → 不该重试"),
        (OSError(13, "Permission denied"), False, "权限不足 → 不该重试"),
        (_rpc(errors.TimedOutError, "timed out"), True, "RPC 超时"),
        (_rpc(errors.RpcCallFailError), True, "RPC 失败(服务端瞬时)"),
        (_rpc(errors.ServerError), True, "服务端错误"),
        (errors.FloodWaitError(None, capture=5), False, "限流走专用分支"),
        (_rpc(errors.FileReferenceExpiredError), False, "引用过期走专用分支"),
        (ValueError("bad things"), False, "参数错误"),
        (RuntimeError("原消息中找不到可下载的媒体"), False, "业务错误"),
    ]
    for exc, want, why in cases:
        got = is_transient_error(exc)
        assert got == want, f"{type(exc).__name__} ({why}): got {got}, want {want}"
        print(f"OK  {type(exc).__name__:<28} transient={got}  # {why}")

    print("--- human_error ---")
    msg = human_error(asyncio.IncompleteReadError(b"", 8))
    assert "0 bytes read" in msg and "代理" in msg, msg
    print(msg)
    msg2 = human_error(asyncio.TimeoutError())
    assert "超时" in msg2, msg2
    print(msg2)
    assert human_error(ValueError("weird")) == "weird"
    print("ALL TRANSIENT TESTS PASSED")


if __name__ == "__main__":
    main()
