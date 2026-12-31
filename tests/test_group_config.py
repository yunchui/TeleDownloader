"""群组/频道监听配置的解析与校验测试(_load / group_config / group_allowed / snapshot)。"""
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.runtime_settings import RuntimeSettings  # noqa: E402


def fake_settings(data_dir: str):
    return SimpleNamespace(
        data_dir=data_dir,
        categories="默认",
        uncategorized_name="未分类",
        llm_base_url="", llm_api_key="", llm_model="", llm_timeout=60,
        api_id="", api_hash="", bot_token="", allowed_user_ids="",
        group_chats="", group_any_sender=False,
        proxy_type="", proxy_host="", proxy_port="", proxy_user="", proxy_pass="",
        proxy_secret="", proxy_rdns=True,
        library_mode=False,
        name_template="{category}/{title}",
        sidecar_text=False,
        max_file_size=0, max_file_size_gb=0,
    )


def main():
    with tempfile.TemporaryDirectory() as d:
        s = fake_settings(d)
        st = RuntimeSettings(s)

        # 未配置 → 空,只在私聊工作
        cfg = st.group_config()
        assert cfg["chat_ids"] == [], cfg
        assert cfg["any_sender"] is False
        assert st.group_allowed(-1001234567890) is False

        # 逗号分隔(含中文逗号/空格/非法项)
        st.update({"group_chats": " -1001234567890 ， -1009999999999, @somechannel , abc ,"})
        cfg = st.group_config()
        assert cfg["chat_ids"] == [-1001234567890, -1009999999999], cfg
        assert cfg["ignored"] == ["@somechannel", "abc"], cfg
        assert st.group_allowed(-1001234567890) is True
        assert st.group_allowed(-1001111111111) is False

        # 落盘后重新加载仍生效(settings.json 持久化)
        st2 = RuntimeSettings(s)
        assert st2.group_config()["chat_ids"] == [-1001234567890, -1009999999999]

        # bool 开关:Web 可能传字符串 "1"/"true"
        for raw, expect in (("1", True), ("true", True), ("0", False), (True, True), (False, False)):
            st.update({"group_any_sender": raw})
            assert st.group_config()["any_sender"] is expect, (raw, st.group_config())

        # snapshot 暴露 4 个新字段
        st.update({"group_any_sender": True})
        snap = st.snapshot()
        for key in ("group_chats", "group_chat_ids", "group_chats_ignored", "group_any_sender"):
            assert key in snap, f"snapshot 缺少 {key}"
        assert snap["group_chat_ids"] == [-1001234567890, -1009999999999]
        assert snap["group_any_sender"] is True
        assert snap["group_chats_ignored"] == ["@somechannel", "abc"]

        # 显式清空 → 关闭群组监听
        st.update({"group_chats": ""})
        assert st.group_config()["chat_ids"] == []
        assert st.group_allowed(-1001234567890) is False

        # 非法类型仍报错(保持与其它键一致的校验行为)
        try:
            st.update({"group_chats": 12345})
        except ValueError:
            pass
        else:
            raise AssertionError("group_chats 非字符串应抛 ValueError")

        # 清空后重启仍为关闭状态
        st3 = RuntimeSettings(s)
        assert st3.group_config()["chat_ids"] == []

    # 环境变量默认值回退(独立的空数据目录)
    with tempfile.TemporaryDirectory() as d2:
        s2 = fake_settings(d2)
        s2.group_chats = "-1007777777777"      # 模拟 .env / tele.env 注入
        s2.group_any_sender = True
        st4 = RuntimeSettings(s2)
        cfg = st4.group_config()
        assert cfg["chat_ids"] == [-1007777777777], cfg
        assert cfg["any_sender"] is True
        # Web 覆盖优先于环境变量
        st4.update({"group_chats": "-1008888888888", "group_any_sender": False})
        cfg = st4.group_config()
        assert cfg["chat_ids"] == [-1008888888888], cfg
        assert cfg["any_sender"] is False

    # Settings.group_chat_ids property(pydantic 侧解析,供 config 直接用)
    try:
        from src.config import Settings
    except Exception as exc:  # pragma: no cover —— 容器内缺 pydantic 时跳过
        print(f"SKIP Settings property 检查: {exc}")
    else:
        st_obj = Settings(
            group_chats="-1001234567890, bad , -1009999999999",
            group_any_sender="",
        )
        assert st_obj.group_chat_ids == [-1001234567890, -1009999999999], st_obj.group_chat_ids
        assert st_obj.group_any_sender is False, st_obj.group_any_sender
        assert Settings(group_any_sender="true").group_any_sender is True
        assert Settings().group_chat_ids == []

    print("ALL GROUP CONFIG TESTS PASSED")


if __name__ == "__main__":
    main()
