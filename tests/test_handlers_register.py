"""handler 注册冒烟测试:命令正则兼容 /cmd@botname,群组监听按 chat 白名单过滤。"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeClient:
    """只捕获 @client.on(builder) 注册结果,不连网。"""

    def __init__(self):
        self.handlers = []  # [(builder, func)]

    def on(self, builder):
        def deco(fn):
            self.handlers.append((builder, fn))
            return fn

        return deco


def main():
    from src import handlers

    client = FakeClient()
    handlers.register_handlers(
        client=client,
        db=SimpleNamespace(),
        store=SimpleNamespace(),
        queue=SimpleNamespace(),
        allowed_ids=[2033515347],
        max_file_size=0,
        max_file_size_gb=0,
        channels=None,
    )

    names = [fn.__name__ for _, fn in client.handlers]
    print("registered:", names)
    assert "_on_group_media" in names, names
    assert "_chatid_cmd" in names, names
    # 原有 handler 不能丢
    for expect in ("_job_buttons", "_pause_cmd", "_resume_cmd", "_start",
                   "_status", "_cancel_cmd", "_on_media"):
        assert expect in names, f"缺 handler: {expect}"

    # 群组 handler 的 func 只接受非私聊
    grp = next(fn for b, fn in client.handlers if fn.__name__ == "_on_group_media")
    builder = next(b for b, fn in client.handlers if fn.__name__ == "_on_group_media")
    func = getattr(builder, "_func", None) or getattr(builder, "func", None)
    assert func is not None, "群组 handler 未带 func 过滤"
    assert func(SimpleNamespace(is_private=False)) is True
    assert func(SimpleNamespace(is_private=True)) is False

    # 私聊 handler 反之
    b2 = next(b for b, fn in client.handlers if fn.__name__ == "_on_media")
    f2 = getattr(b2, "_func", None) or getattr(b2, "func", None)
    assert f2(SimpleNamespace(is_private=True)) is True
    assert f2(SimpleNamespace(is_private=False)) is False

    # 命令正则:必须匹配带 @botname 后缀(群里命令都是 /cmd@bot)
    import re

    patterns = {}
    for b, fn in client.handlers:
        pat = getattr(b, "pattern", None) or getattr(b, "_pattern", None)
        if pat is None:
            continue
        # telethon 把 pattern 存成 re.Pattern.match(绑定方法),剥出真正的 Pattern
        rx = getattr(pat, "__self__", None)
        if not isinstance(rx, re.Pattern):
            rx = re.compile(pat)
        patterns[fn.__name__] = rx

    def matches(name, text):
        return bool(patterns[name].match(text))

    cases = [
        ("_pause_cmd", "/pause", True),
        ("_pause_cmd", "/pause@yunchui_bot", True),
        ("_pause_cmd", "/pause@yunchui_bot 12", True),
        ("_pause_cmd", "/pause 12", True),
        ("_resume_cmd", "/resume@yunchui_bot 3", True),
        ("_cancel_cmd", "/cancel@yunchui_bot", True),
        ("_status", "/status@yunchui_bot", True),
        ("_start", "/start@yunchui_bot", True),
        ("_start", "/help@yunchui_bot", True),
        ("_chatid_cmd", "/chatid", True),
        ("_chatid_cmd", "/chatid@yunchui_bot", True),
    ]
    for name, text, expect in cases:
        got = matches(name, text)
        assert got is expect, (name, text, got)
        print(f"OK  {name:12s} {text!r} -> {got}")

    print("ALL HANDLER REGISTER TESTS PASSED")

    group_gate_tests()


def group_gate_tests():
    """群组 handler 的白名单闸门:非白名单群 / 非白名单发言人 / 无媒体 都必须静默 return。"""
    import asyncio
    import tempfile

    from src import handlers
    from src.runtime_settings import RuntimeSettings

    with tempfile.TemporaryDirectory() as d:
        s = SimpleNamespace(
            data_dir=d, categories="默认", uncategorized_name="未分类",
            llm_base_url="", llm_api_key="", llm_model="", llm_timeout=60,
            api_id="", api_hash="", bot_token="", allowed_user_ids="",
            group_chats="", group_any_sender=False,
            proxy_type="", proxy_host="", proxy_port="", proxy_user="", proxy_pass="",
            proxy_secret="", proxy_rdns=True, library_mode=False,
            name_template="{category}/{title}", sidecar_text=False,
            max_file_size=0, max_file_size_gb=0,
        )
        store = RuntimeSettings(s)

        client = FakeClient()
        handlers.register_handlers(
            client=client, db=SimpleNamespace(), store=store, queue=SimpleNamespace(),
            allowed_ids=[2033515347], max_file_size=0, max_file_size_gb=0, channels=None,
        )
        fn = next(f for _, f in client.handlers if f.__name__ == "_on_group_media")

        class FakeEvent:
            def __init__(self, chat_id, sender_id, msg):
                self.chat_id = chat_id
                self.sender_id = sender_id
                self.message = msg
                self.is_private = False
                self.replied = False

            async def reply(self, *a, **kw):
                self.replied = True

        class FakeMsg:
            def __init__(self, text="", document=None, photo=None):
                self.text = text
                self.document = document
                self.photo = photo

        async def run(ev):
            await fn(ev)
            return ev.replied

        # 未配置群组 → 任何群都不处理,且不回应
        ev = FakeEvent(-1001234567890, 2033515347, FakeMsg(document=object()))
        assert asyncio.run(run(ev)) is False
        assert store.group_config()["chat_ids"] == []

        # 配置白名单群
        store.update({"group_chats": "-1001234567890"})

        # 不在白名单的群 → 静默
        ev = FakeEvent(-1009999999999, 2033515347, FakeMsg(document=object()))
        assert asyncio.run(run(ev)) is False

        # 白名单群,但发言人不在白名单(any_sender=False) → 静默
        ev = FakeEvent(-1001234567890, 555, FakeMsg(document=object()))
        assert asyncio.run(run(ev)) is False

        # 白名单群 + 白名单发言人 + 无媒体(纯文本) → 静默不回应
        ev = FakeEvent(-1001234567890, 2033515347, FakeMsg(text="hello"))
        assert asyncio.run(run(ev)) is False

        # any_sender=True 时陌生人无媒体也不回应(仍只处理媒体)
        store.update({"group_any_sender": True})
        ev = FakeEvent(-1001234567890, 555, FakeMsg(text="hello"))
        assert asyncio.run(run(ev)) is False

    print("ALL GROUP GATE TESTS PASSED")


if __name__ == "__main__":
    main()
