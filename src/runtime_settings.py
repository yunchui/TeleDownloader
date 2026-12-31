"""运行时可编辑设置(通过 Web 修改),持久化到 data/settings.json。

覆盖 config.py 中同名环境变量默认值,进程重启后仍然生效。
Telegram 凭证也走这里:Web 控制台保存后热生效,无需重建容器;
未在 Web 填写过时回退到环境变量(兼容 .env / fpk tele.env 注入)。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path

from .config import Settings

log = logging.getLogger(__name__)

# 允许通过 Web 修改的键
EDITABLE_KEYS = (
    "api_id",              # str(数字字符串)
    "api_hash",            # str
    "bot_token",           # str
    "allowed_user_ids",    # str(逗号分隔)
    "group_chats",         # str(逗号分隔的群/频道 chat_id,负数)
    "group_any_sender",    # bool:该群内任何人发的媒体都下
    "categories",          # list[str]
    "llm_base_url",        # str
    "llm_api_key",         # str
    "llm_model",           # str
    "uncategorized_name",  # str
    "proxy_type",          # "" / socks5 / http / mtproxy
    "proxy_host",          # str
    "proxy_port",          # str(数字)
    "proxy_user",          # str
    "proxy_pass",          # str
    "proxy_secret",        # str
    "proxy_rdns",          # bool:SOCKS5 是否远程解析域名
    "library_mode",        # bool
    "name_template",       # str,如 "{category}/{title}"
    "sidecar_text",        # bool
)

# 分类数量上限(含 LLM 自行创建的),防止失控
MAX_CATEGORIES = 30

# Telethon 支持的代理协议(socks4 未在 UI 暴露,但解析层兼容)
PROXY_TYPES = ("socks5", "http", "mtproxy", "socks4")


def _mask(value: str) -> str:
    if not value:
        return ""
    return (value[:4] + "…" + value[-4:]) if len(value) > 10 else "…"


class RuntimeSettings:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._path = Path(settings.data_dir) / "settings.json"
        self._bak_path = self._path.with_name("settings.json.bak")
        self._overrides = {}
        self._load()

    # ------------------------------------------------------------------
    def _read_json(self, path: Path) -> dict:
        """读取一个 JSON 对象文件;不存在返回 {}, 内容不合法抛 ValueError。"""
        if not path.exists():
            return {}
        data = json.loads(path.read_text("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{path.name} 顶层不是 JSON 对象")
        return data

    def _load(self) -> None:
        """加载 settings.json;损坏时保留现场并尝试用 .bak 恢复,绝不静默清空。"""
        try:
            raw = self._read_json(self._path)
        except (ValueError, OSError) as exc:
            # 旧实现这里直接 self._overrides = {},导致进程被强杀时
            # 写坏的 settings.json 会让 Web 里所有凭证(含 Telegram)凭空"消失"。
            log.warning("读取 settings.json 失败: %s", exc)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            corrupt = self._path.with_name(f"settings.json.corrupt-{stamp}")
            seq = 1
            while corrupt.exists():
                corrupt = self._path.with_name(f"settings.json.corrupt-{stamp}-{seq}")
                seq += 1
            try:
                shutil.copy2(self._path, corrupt)
                log.warning("已备份损坏的 settings.json 到 %s", corrupt.name)
            except OSError as copy_exc:
                log.warning("备份损坏的 settings.json 失败: %s", copy_exc)
            try:
                raw = self._read_json(self._bak_path)
            except (ValueError, OSError) as bak_exc:
                log.warning("settings.json.bak 也不可用(%s),本次以空设置启动", bak_exc)
                raw = {}
            else:
                if raw:
                    log.warning("已从 settings.json.bak 恢复 %d 项设置", len(raw))
        self._overrides = {k: v for k, v in raw.items() if k in EDITABLE_KEYS}
        if raw and len(self._overrides) != len(raw):
            dropped = sorted(set(raw) - set(self._overrides))
            log.info("settings.json 忽略不可编辑键: %s", ", ".join(dropped))
        log.info("已载入 data/settings.json 中的 %d 项 Web 设置", len(self._overrides))

    def _save_locked(self) -> None:
        """原子写入:先写同目录临时文件,fsync 后 os.replace,并保留 .bak 快照。

        非原子写是"停止应用后凭证丢失"的根源:write_text 覆盖期间被
        SIGKILL/SIGTERM 打断会留下空文件或半截 JSON。
        """
        payload = json.dumps(self._overrides, ensure_ascii=False, indent=2)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name("settings.json.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        # 上一份完好的内容留作 .bak,下次读坏了还能救回来
        try:
            if self._path.exists():
                shutil.copy2(self._path, self._bak_path)
                os.chmod(self._bak_path, 0o600)
        except OSError as exc:
            log.warning("写入 settings.json.bak 失败: %s", exc)
        os.replace(tmp_path, self._path)
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    # ------------------------------------------------------------------
    def categories(self) -> list:
        raw = self._overrides.get("categories")
        if raw is None:
            raw = [
                c.strip()
                for c in self._settings.categories.replace("，", ",").split(",")
                if c.strip()
            ]
        return list(raw)

    def uncategorized_name(self) -> str:
        return self._overrides.get("uncategorized_name") or self._settings.uncategorized_name

    def all_categories(self) -> list:
        """分类列表 + 未分类(去重,未分类永远在最后)。"""
        names = list(self.categories())
        unc = self.uncategorized_name()
        if unc in names:
            names.remove(unc)
        names.append(unc)
        return names

    def llm_config(self) -> dict:
        return {
            "base_url": self._overrides.get("llm_base_url", self._settings.llm_base_url) or "",
            "api_key": self._overrides.get("llm_api_key", self._settings.llm_api_key) or "",
            "model": self._overrides.get("llm_model", self._settings.llm_model) or "",
            "timeout": self._settings.llm_timeout,
        }

    def llm_ready(self) -> bool:
        cfg = self.llm_config()
        return bool(cfg["base_url"] and cfg["api_key"] and cfg["model"])

    # ------------------------------------------------------------------
    def telegram_config(self) -> dict:
        raw_ids = self._overrides.get("allowed_user_ids")
        if raw_ids is None:
            raw_ids = self._settings.allowed_user_ids or ""
        ids = []
        ignored = []
        for part in str(raw_ids).replace("，", ",").split(","):
            token = part.strip()
            if not token:
                continue
            if token.isdigit():
                ids.append(int(token))
            else:
                # @username 或 -100…(群/频道 id)无法作为私聊白名单使用,
                # 以前被 isdigit() 静默丢弃,这里记录下来好让 Web 提示。
                ignored.append(token)
        return {
            "api_id": str(self._overrides.get("api_id") or self._settings.api_id or ""),
            "api_hash": self._overrides.get("api_hash") or self._settings.api_hash or "",
            "bot_token": self._overrides.get("bot_token") or self._settings.bot_token or "",
            "allowed_user_ids": str(raw_ids or ""),
            "allowed_ids": ids,
            "ignored_allowed_ids": ignored,
        }

    def group_config(self) -> dict:
        """群组/频道监听配置。chat_ids 为空表示只在私聊工作。"""
        raw = self._overrides.get("group_chats")
        if raw is None:
            raw = getattr(self._settings, "group_chats", "") or ""
        ids, ignored = [], []
        for part in str(raw).replace("，", ",").split(","):
            token = part.strip()
            if not token:
                continue
            try:
                ids.append(int(token))
            except ValueError:
                ignored.append(token)
        raw_any = self._overrides.get("group_any_sender")
        if raw_any is None:
            raw_any = getattr(self._settings, "group_any_sender", False)
        return {
            "group_chats": str(raw or ""),
            "chat_ids": ids,
            "ignored": ignored,
            "any_sender": bool(raw_any),
        }

    def group_allowed(self, chat_id: int) -> bool:
        """该 chat 是否在群监听白名单里。"""
        return chat_id in self.group_config()["chat_ids"]

    def telegram_missing(self) -> list:
        """返回还缺哪些必填项,供 Web 精确提示(不再笼统说"未配置凭证")。"""
        cfg = self.telegram_config()
        missing = []
        if not cfg["api_id"]:
            missing.append("api_id")
        if not cfg["api_hash"]:
            missing.append("api_hash")
        if not cfg["bot_token"]:
            missing.append("bot_token")
        if not cfg["allowed_ids"]:
            missing.append("allowed_user_ids")
        return missing

    def telegram_ready(self) -> bool:
        return not self.telegram_missing()

    # ------------------------------------------------------------------
    @staticmethod
    def sanitize_category(name) -> str:
        """分类名校验:会用作目录名,含路径分隔符等非法字符直接拒绝;长度 1-24。"""
        if not isinstance(name, str):
            return ""
        name = name.strip()
        if not name or len(name) > 24 or name in (".", ".."):
            return ""
        if re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
            return ""
        return name

    def add_category(self, name: str) -> bool:
        """LLM 自行创建的新分类:校验、查重、限额后追加到列表。返回是否新增。"""
        name = self.sanitize_category(name)
        if not name:
            return False
        with self._lock:
            names = self.categories()
            if name in names or name == self.uncategorized_name():
                return False
            if len(names) >= MAX_CATEGORIES:
                return False
            names.append(name)
            self._overrides["categories"] = names
            self._save_locked()
            return True

    # ------------------------------------------------------------------
    def proxy_config(self) -> dict:
        ptype = (self._overrides.get("proxy_type") or self._settings.proxy_type or "").strip().lower()
        raw_rdns = self._overrides.get("proxy_rdns")
        if raw_rdns is None:
            raw_rdns = self._settings.proxy_rdns
        return {
            "type": ptype if ptype in PROXY_TYPES else "",
            "host": self._overrides.get("proxy_host") or self._settings.proxy_host or "",
            "port": str(self._overrides.get("proxy_port") or self._settings.proxy_port or ""),
            "user": self._overrides.get("proxy_user") or self._settings.proxy_user or "",
            "pass": self._overrides.get("proxy_pass") or self._settings.proxy_pass or "",
            "secret": self._overrides.get("proxy_secret") or self._settings.proxy_secret or "",
            "rdns": bool(raw_rdns),
        }

    def proxy_ready(self) -> bool:
        p = self.proxy_config()
        return bool(p["type"] and p["host"] and p["port"])

    def library_mode(self) -> bool:
        raw = self._overrides.get("library_mode")
        if raw is None:
            raw = self._settings.library_mode
        return bool(raw)

    def name_template(self) -> str:
        raw = (self._overrides.get("name_template")
               or self._settings.name_template
               or "{category}/{title}").strip()
        return raw

    def sidecar_text(self) -> bool:
        raw = self._overrides.get("sidecar_text")
        if raw is None:
            raw = self._settings.sidecar_text
        return bool(raw)

    # ------------------------------------------------------------------
    def update(self, changes: dict) -> None:
        clean = {}
        for key, value in changes.items():
            if key not in EDITABLE_KEYS:
                continue
            if key == "categories":
                if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
                    raise ValueError("categories 必须是字符串数组")
                names = []
                for c in value:
                    c = c.strip()
                    if c and c not in names:
                        names.append(c)
                clean["categories"] = names
            elif key in ("library_mode", "sidecar_text", "proxy_rdns", "group_any_sender"):
                clean[key] = bool(value) if isinstance(value, bool) else str(value).lower() in ("1", "true", "on", "yes")
            elif key == "proxy_port":
                text = str(value).strip()
                if text and not text.isdigit():
                    raise ValueError("proxy_port 必须是数字")
                clean[key] = text
            else:
                if not isinstance(value, str):
                    raise ValueError(f"{key} 必须是字符串")
                clean[key] = value.strip()
        with self._lock:
            self._overrides.update(clean)
            self._save_locked()

    def snapshot(self, mask_secrets: bool = True) -> dict:
        """返回给 Web 的视图,api_hash/bot_token/llm_key/proxy 密码打码。"""
        cfg = self.llm_config()
        tg = self.telegram_config()
        pc = self.proxy_config()
        pp = pc["pass"]
        ps = pc["secret"]
        return {
            "categories": self.categories(),
            "uncategorized_name": self.uncategorized_name(),
            "llm_base_url": cfg["base_url"],
            "llm_api_key": _mask(cfg["api_key"]) if mask_secrets else cfg["api_key"],
            "llm_api_key_set": bool(cfg["api_key"]),
            "llm_model": cfg["model"],
            "llm_ready": self.llm_ready(),
            "api_id": tg["api_id"],
            "api_id_set": bool(tg["api_id"]),
            "api_hash": _mask(tg["api_hash"]) if mask_secrets else tg["api_hash"],
            "api_hash_set": bool(tg["api_hash"]),
            "bot_token": _mask(tg["bot_token"]) if mask_secrets else tg["bot_token"],
            "bot_token_set": bool(tg["bot_token"]),
            "allowed_user_ids": tg["allowed_user_ids"],
            "allowed_user_ids_ignored": tg["ignored_allowed_ids"],
            "group_chats": self.group_config()["group_chats"],
            "group_chat_ids": self.group_config()["chat_ids"],
            "group_chats_ignored": self.group_config()["ignored"],
            "group_any_sender": self.group_config()["any_sender"],
            "telegram_ready": self.telegram_ready(),
            "telegram_missing": self.telegram_missing(),
            "proxy_type": pc["type"],
            "proxy_host": pc["host"],
            "proxy_port": pc["port"],
            "proxy_user": pc["user"],
            "proxy_pass": _mask(pp) if mask_secrets else pp,
            "proxy_pass_set": bool(pp),
            "proxy_secret": _mask(ps) if mask_secrets else ps,
            "proxy_secret_set": bool(ps),
            "proxy_rdns": pc["rdns"],
            "proxy_ready": self.proxy_ready(),
            "library_mode": self.library_mode(),
            "name_template": self.name_template(),
            "sidecar_text": self.sidecar_text(),
        }

    def filter_masked(self, changes: dict) -> dict:
        """Web 提交的密钥为空或为掩码时保留原值;其余密钥字段同理。返回真正要应用的变更。"""
        for key in ("llm_api_key", "api_hash", "bot_token", "proxy_pass", "proxy_secret"):
            if key in changes:
                value = str(changes[key]).strip()
                if not value or "…" in value:
                    changes = {k: v for k, v in changes.items() if k != key}
        for key in ("api_id", "allowed_user_ids"):
            if key in changes and not str(changes[key]).strip():
                changes = {k: v for k, v in changes.items() if k != key}
        # 空代理字段允许显式清空(关闭代理),不做保留
        return changes
