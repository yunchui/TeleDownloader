"""Web 访问控制:密码哈希持久化、向导密码热生效、会话管理与登录限流(默认 fail-closed)。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

PBKDF2_ITERATIONS = 200_000
MAX_LOGIN_FAILURES = 10
LOGIN_WINDOW_SECONDS = 300
DEFAULT_SESSION_TTL = 7 * 24 * 3600


def _hash_password(password: str, salt_hex: Optional[str] = None) -> tuple[str, str]:
    salt_hex = salt_hex or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        PBKDF2_ITERATIONS,
    )
    return salt_hex, digest.hex()


def _fingerprint(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _verify_hash(password: str, salt_hex: str, expected_hex: str) -> bool:
    if not salt_hex or not expected_hex:
        return False
    try:
        _, actual_hex = _hash_password(password, salt_hex)
    except ValueError:
        return False
    return secrets.compare_digest(actual_hex, expected_hex)


class AuthManager:
    """管理 Web 登录密码(PBKDF2-HMAC-SHA256)与内存会话。

    安全原则:
    - 未配置密码时 fail-closed(拒绝访问受保护接口,需先完成初始化设置密码)。
    - 支持读取向导写入的 `data/.wizard_web_password` 热生效,读取后立即删除明文文件。
    - 密码变更时自动清空全部已有会话。
    """

    def __init__(self, data_dir: str, env_password: str = "") -> None:
        self._data_dir = Path(data_dir)
        self._auth_path = self._data_dir / "web_auth.json"
        self._wizard_pwd_path = self._data_dir / ".wizard_web_password"
        self._lock = threading.Lock()
        self._salt: str = ""
        self._hash: str = ""
        self._env_fingerprint: str = ""
        self._sessions: dict[str, dict] = {}
        self._failures: dict[str, deque[float]] = {}

        with self._lock:
            self._load_locked()
            self._sync_wizard_locked()

            env_pwd = (env_password or "").strip("\r\n")
            if env_pwd.strip():
                fp = _fingerprint(env_pwd)
                if not self._is_initialized_locked() or fp != self._env_fingerprint:
                    self._set_password_locked(env_pwd, env_fingerprint=fp)
                    log.info("已从环境变量 WEB_PASSWORD 应用 Web 访问密码")

    # ------------------------------------------------------------------
    def _is_initialized_locked(self) -> bool:
        return bool(self._salt and self._hash)

    def _load_locked(self) -> None:
        if not self._auth_path.exists():
            return
        try:
            data = json.loads(self._auth_path.read_text("utf-8"))
        except (ValueError, OSError) as exc:
            log.warning("读取 web_auth.json 失败: %s", exc)
            return
        if isinstance(data, dict):
            salt = str(data.get("salt") or "")
            pwd_hash = str(data.get("hash") or "")
            if salt and pwd_hash:
                self._salt = salt
                self._hash = pwd_hash
                self._env_fingerprint = str(data.get("env_fingerprint") or "")

    def _save_locked(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "salt": self._salt,
                "hash": self._hash,
                "env_fingerprint": self._env_fingerprint,
                "updated_at": int(time.time()),
            },
            ensure_ascii=False,
            indent=2,
        )
        tmp_path = self._auth_path.with_suffix(".json.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        os.replace(tmp_path, self._auth_path)
        try:
            os.chmod(self._auth_path, 0o600)
        except OSError:
            pass

    def _set_password_locked(self, password: str, env_fingerprint: Optional[str] = None) -> None:
        salt_hex, hash_hex = _hash_password(password)
        self._salt = salt_hex
        self._hash = hash_hex
        if env_fingerprint is not None:
            self._env_fingerprint = env_fingerprint
        self._save_locked()
        self._sessions.clear()

    def _sync_wizard_locked(self) -> bool:
        """检查并应用向导写入的临时密码文件,无论是否变更都尽量删除明文文件。"""
        if not self._wizard_pwd_path.exists():
            return False
        raw = ""
        try:
            raw = self._wizard_pwd_path.read_text("utf-8").strip("\r\n")
        except OSError as exc:
            log.warning("读取向导密码文件失败: %s", exc)
            return False
        finally:
            try:
                self._wizard_pwd_path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("删除向导密码临时文件失败: %s", exc)

        if not raw.strip():
            return False
        if self._is_initialized_locked() and _verify_hash(raw, self._salt, self._hash):
            return False
        self._set_password_locked(raw)
        log.info("已热更新向导设置的 Web 访问密码,现有会话已失效")
        return True

    # ------------------------------------------------------------------
    def sync_wizard_password(self) -> bool:
        with self._lock:
            return self._sync_wizard_locked()

    def is_initialized(self) -> bool:
        with self._lock:
            self._sync_wizard_locked()
            return self._is_initialized_locked()

    def setup_initial_password(self, password: str) -> None:
        pwd = (password or "").strip("\r\n")
        if not pwd.strip():
            raise ValueError("密码不能为空或纯空格")
        with self._lock:
            self._sync_wizard_locked()
            if self._is_initialized_locked():
                raise ValueError("访问密码已设置")
            self._set_password_locked(pwd)

    def verify_password(self, password: str) -> bool:
        pwd = (password or "").strip("\r\n")
        with self._lock:
            self._sync_wizard_locked()
            if not self._is_initialized_locked():
                return False
            return _verify_hash(pwd, self._salt, self._hash)

    # ------------------------------------------------------------------
    def create_session(self, role: str = "admin", ttl_seconds: int = DEFAULT_SESSION_TTL) -> str:
        now = time.time()
        token = secrets.token_urlsafe(32)
        with self._lock:
            expired = [k for k, v in self._sessions.items() if v.get("expires_at", 0) <= now]
            for k in expired:
                self._sessions.pop(k, None)
            self._sessions[token] = {
                "role": role,
                "created_at": now,
                "expires_at": now + ttl_seconds,
            }
        return token

    def get_session(self, token: Optional[str]) -> Optional[dict]:
        if not token:
            return None
        now = time.time()
        with self._lock:
            self._sync_wizard_locked()
            sess = self._sessions.get(token)
            if sess is None:
                return None
            if sess.get("expires_at", 0) <= now:
                self._sessions.pop(token, None)
                return None
            return dict(sess)

    def delete_session(self, token: Optional[str]) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def clear_sessions(self) -> None:
        with self._lock:
            self._sessions.clear()

    # ------------------------------------------------------------------
    def _prune_failures_locked(self, client_ip: str, now: float) -> deque[float]:
        q = self._failures.get(client_ip)
        if q is None:
            q = deque()
            self._failures[client_ip] = q
        cutoff = now - LOGIN_WINDOW_SECONDS
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def check_rate_limit(self, client_ip: str) -> bool:
        key = client_ip or "unknown"
        now = time.time()
        with self._lock:
            q = self._prune_failures_locked(key, now)
            return len(q) < MAX_LOGIN_FAILURES

    def record_login_failure(self, client_ip: str) -> None:
        key = client_ip or "unknown"
        now = time.time()
        with self._lock:
            q = self._prune_failures_locked(key, now)
            q.append(now)

    def clear_login_failures(self, client_ip: str) -> None:
        key = client_ip or "unknown"
        with self._lock:
            self._failures.pop(key, None)
