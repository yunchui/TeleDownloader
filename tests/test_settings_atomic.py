import json
import os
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
        assert st.telegram_missing() == ["api_id", "api_hash", "bot_token", "allowed_user_ids"], st.telegram_missing()

        st.update({"api_id": "123", "api_hash": "h" * 32, "bot_token": "1:x", "allowed_user_ids": "2033515347"})
        assert st.telegram_ready() is True
        p = Path(d) / "settings.json"
        assert p.exists()
        assert oct(p.stat().st_mode & 0o777) == "0o600", oct(p.stat().st_mode)
        assert not (Path(d) / "settings.json.tmp").exists()

        # 再保存一次 → .bak 出现且内容为上一版
        st.update({"llm_model": "m2"})
        bak = Path(d) / "settings.json.bak"
        assert bak.exists(), "缺少 .bak"
        assert json.loads(bak.read_text())["api_id"] == "123"

        # 模拟被强杀写坏:settings.json 截断为半截 JSON → 应从 .bak 恢复
        p.write_text('{"api_id": "123", "api_h')
        st2 = RuntimeSettings(s)
        assert st2.telegram_ready() is True, "损坏后未从 .bak 恢复"
        assert st2.snapshot()["api_id"] == "123"
        corrupts = list(Path(d).glob("settings.json.corrupt-*"))
        assert corrupts, "未留下损坏现场备份"

        # 两者都坏 → 空启动但不崩
        for f in Path(d).glob("settings.json*"):
            f.write_text("{broken")
        st3 = RuntimeSettings(s)
        assert st3.telegram_ready() is False
        assert len(list(Path(d).glob("settings.json.corrupt-*"))) >= 2

        # 空文件(0 字节)也不能崩
        (Path(d) / "settings.json").write_text("")
        st4 = RuntimeSettings(s)
        assert st4.telegram_missing()  # 非空

    print("ALL SETTINGS TESTS PASSED")


if __name__ == "__main__":
    main()
