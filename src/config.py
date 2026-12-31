"""应用配置:全部来自环境变量 / .env 文件。"""
from __future__ import annotations

from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

GB = 1024 ** 3
# Telegram 平台限制:bot 账号实际下载上限约 2000 MiB;个人账号最高支持 4 GiB
BOT_MAX_SIZE = 2000 * 1024 * 1024
USER_MAX_SIZE = 4 * GB


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- Telegram ---
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    # 逗号分隔的用户 id 白名单;为空时拒绝所有人
    allowed_user_ids: str = ""

    # --- 群组/频道监听 ---
    # 逗号分隔的群 chat_id 白名单(如 -1001234567890)。为空 = 只在私聊工作。
    # 用 /chatid 在群里发一次即可拿到该群 id。
    group_chats: str = ""
    # True = 该群里任何人发的媒体都下;False = 只下白名单用户发的(默认,更安全)
    group_any_sender: bool = False

    # --- 存储 ---
    download_dir: str = "./downloads"
    data_dir: str = "./data"
    max_file_size_gb: float = 2.0

    # --- Web 管理 ---
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    # 为空表示不启用登录(仅限内网使用)
    web_password: str = ""

    # --- LLM 分类(OpenAI 兼容) ---
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout: float = 20.0

    # --- 分类 ---
    categories: str = "瑟瑟,常规"
    uncategorized_name: str = "未分类"

    # --- 行为 ---
    progress_interval: float = 5.0

    # --- 代理(空 = 直连) ---
    proxy_type: str = ""      # socks5 / http / mtproxy
    proxy_host: str = ""
    proxy_port: int = 0
    proxy_user: str = ""
    proxy_pass: str = ""
    proxy_secret: str = ""    # MTProxy secret
    # SOCKS5 是否让代理解析域名(True=远程解析)。
    # 某些 DNS 不稳的代理(如 mihomo/gost 的 socks 入口)远程解析会握手超时,
    # 此时可置 False 让本机解析后以 IP 连接。
    proxy_rdns: bool = True

    # --- 媒体库与命名 ---
    library_mode: bool = False          # 生成 NFO/海报,按「标题 (年份)」目录组织
    name_template: str = "{category}/{title}"
    sidecar_text: bool = True           # 有标题时保存同名 .txt 原文

    # compose 里可能出现空值环境变量(API_ID= 等),统一按未配置处理
    @field_validator("api_id", mode="before")
    @classmethod
    def _empty_api_id(cls, v):
        return 0 if v == "" else v

    @field_validator("proxy_rdns", mode="before")
    @classmethod
    def _empty_proxy_rdns(cls, v):
        if v == "" or v is None:
            return True
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "on", "yes")

    @field_validator("group_any_sender", mode="before")
    @classmethod
    def _empty_group_any_sender(cls, v):
        if v == "" or v is None:
            return False
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "on", "yes")

    @field_validator("proxy_port", mode="before")
    @classmethod
    def _empty_proxy_port(cls, v):
        return 0 if v == "" else v

    @field_validator("web_port", mode="before")
    @classmethod
    def _empty_port(cls, v):
        if v == "" or v is None:
            return 8080
        try:
            port = int(v)
        except (TypeError, ValueError) as exc:
            raise ValueError("web_port 必须是 1-65535 之间的整数") from exc
        if not (1 <= port <= 65535):
            raise ValueError("web_port 必须在 1-65535 之间")
        return port

    @field_validator("max_file_size_gb", mode="before")
    @classmethod
    def _empty_size(cls, v):
        return 2.0 if v == "" else v

    @field_validator("llm_timeout", mode="before")
    @classmethod
    def _empty_timeout(cls, v):
        return 20.0 if v == "" else v

    @field_validator("progress_interval", mode="before")
    @classmethod
    def _empty_interval(cls, v):
        return 5.0 if v == "" else v

    @property
    def allowed_ids(self) -> list:
        ids = []
        for part in self.allowed_user_ids.replace("，", ",").split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
        return ids

    @property
    def group_chat_ids(self) -> list:
        """群/频道 chat_id 列表(负数,-100 开头)。"""
        ids = []
        for part in self.group_chats.replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                ids.append(int(part))
            except ValueError:
                continue
        return ids

    @property
    def max_file_size(self) -> int:
        return int(self.max_file_size_gb * GB)

    @property
    def bot_ready(self) -> bool:
        return bool(self.api_id and self.api_hash and self.bot_token)

    def ensure_dirs(self) -> None:
        Path(self.download_dir).mkdir(parents=True, exist_ok=True)
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
