"""Bot 生命周期管理:凭证可在 Web 控制台填写,保存后热启动/热重启,无需重建容器。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

from telethon import TelegramClient, errors

from . import reply
from .__version__ import __version__
from .handlers import register_handlers
from .qrcode_svg import render_qr_svg
from .queue_worker import DownloadQueue
from .runtime_settings import RuntimeSettings

log = logging.getLogger(__name__)


class BotManager:
    def __init__(
        self,
        settings,
        db,
        store: RuntimeSettings,
        classifier,
        bot_state: dict,
        user_state: dict,
        holder: dict,
    ) -> None:
        self.settings = settings
        self.db = db
        self.store = store
        self.classifier = classifier
        self.bot_state = bot_state
        self.user_state = user_state
        self.holder = holder
        self.client = None
        self.bot_me = None
        self.user_client = None
        self.user_me = None
        self._pending_login: dict | None = None
        self.queue: DownloadQueue | None = None
        self._fingerprint = ""

    # ------------------------------------------------------------------
    def is_running(self) -> bool:
        return self.client is not None

    def _set_status(self, status: str, error: str = "") -> None:
        self.bot_state["status"] = status
        self.bot_state["error"] = error
        self.bot_state["connected"] = status == "running"

    @staticmethod
    def _display_name(user) -> str:
        if not user:
            return ""
        full = " ".join(p for p in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if p)
        return full or getattr(user, "username", None) or str(user.id)

    def _set_user_status(self, status: str, user=None, error: str = "") -> None:
        self.user_state["status"] = status
        self.user_state["connected"] = status == "running"
        self.user_state["error"] = error
        if user is not None:
            self.user_state["user_id"] = int(user.id)
            self.user_state["name"] = self._display_name(user)
            self.user_state["username"] = getattr(user, "username", None) or ""
            self.user_state["phone"] = getattr(user, "phone", None) or ""
        elif status != "running":
            self.user_state["user_id"] = 0
            self.user_state["name"] = ""
            self.user_state["username"] = ""
            self.user_state["phone"] = ""

    def _user_session_path(self) -> Path:
        return Path(self.settings.data_dir) / "user.session"

    def _remove_user_session_files(self) -> None:
        base = self._user_session_path()
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(base) + suffix).unlink(missing_ok=True)

    def _cred_fingerprint(self) -> str:
        cfg = self.store.telegram_config()
        proxy = self.store.proxy_config()
        return hashlib.sha256(
            f"{cfg['api_id']}|{cfg['api_hash']}|{cfg['bot_token']}|{cfg['allowed_user_ids']}|"
            f"{proxy['type']}|{proxy['host']}|{proxy['port']}|{proxy['user']}|{proxy['pass']}|"
            f"{proxy['secret']}|{proxy.get('rdns', True)}".encode()
        ).hexdigest()

    @staticmethod
    def _proxy_tuple(proxy: dict):
        """转换为 Telethon 的 proxy 参数;未配置返回 None。

        支持 socks5 / http / mtproxy。
        注意 rdns:Telethon 默认让代理解析域名(rdns=True),某些 SOCKS5 入口
        (例如 mihomo 的 socks-port)远程解析会握手超时 → 可置 False 改为本机
        解析后以 IP 直连代理。
        """
        if not (proxy["type"] and proxy["host"] and proxy["port"]):
            return None
        try:
            port = int(proxy["port"])
        except (TypeError, ValueError):
            return None
        if proxy["type"] == "mtproxy":
            return ("mtproxy", proxy["host"], port, proxy["secret"])
        rdns = bool(proxy.get("rdns", True))
        return (proxy["type"], proxy["host"], port, rdns, proxy["user"], proxy["pass"])

    # ------------------------------------------------------------------
    @staticmethod
    def _classify_error(exc: Exception) -> str:
        """把底层异常翻译成能指导排障的一句话。"""
        text = str(exc) or exc.__class__.__name__
        low = text.lower()
        if isinstance(exc, asyncio.TimeoutError) or "timed out" in low or "timeout" in low:
            return "连接超时(网络/代理不可达)"
        if "proxy" in low:
            return "代理握手失败"
        if "0 bytes read" in low or "connection closed" in low or "connection reset" in low:
            return "握手被对端断开(出口 IP 可能被 Telegram 限制)"
        if "api_id" in low or "api_hash" in low or "api_id_invalid" in low:
            return "API_ID / API_HASH 无效"
        if "unauthorized" in low or "token" in low:
            return "Bot Token 无效"
        if isinstance(exc, errors.FloodWaitError) or "flood" in low or "wait of" in low:
            return "被 Telegram 限流,稍后重试"
        return ""

    # ------------------------------------------------------------------
    async def start(self, retries: int = 3) -> bool:
        if not self.store.telegram_ready():
            self._set_status("unconfigured")
            return False
        if self.is_running():
            return True

        cfg = self.store.telegram_config()
        proxy = self._proxy_tuple(self.store.proxy_config())
        last_exc: Exception | None = None
        delay = 2.0
        for attempt in range(1, retries + 1):
            client = None
            try:
                client = TelegramClient(
                    str(Path(self.settings.data_dir) / "bot.session"),
                    int(cfg["api_id"]),
                    cfg["api_hash"],
                    proxy=proxy,
                    connection_retries=1,
                    retry_delay=1,
                )
                await client.start(bot_token=cfg["bot_token"])
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                hint = self._classify_error(exc)
                log.warning(
                    "bot 连接第 %d/%d 次失败: %s%s",
                    attempt, retries, exc, f" → {hint}" if hint else "",
                )
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                if attempt < retries:
                    await asyncio.sleep(delay)
                    delay *= 2

        if last_exc is not None:
            hint = self._classify_error(last_exc)
            msg = f"{last_exc}"[:300]
            if hint:
                msg = f"{hint}: {msg}"[:300]
            log.error("bot 启动失败(已重试 %d 次): %s", retries, msg)
            self._set_status("error", msg)
            return False

        try:
            me = await client.get_me()
            self.bot_me = me

            queue = DownloadQueue(
                client, self.db, self.store, self.classifier, self.settings, bot_me=me,
            )
            register_handlers(
                client, self.db, self.store, queue,
                allowed_ids=cfg["allowed_ids"],
                max_file_size=self.settings.max_file_size,
                max_file_size_gb=self.settings.max_file_size_gb,
                channels=self.holder.get("channels"),
            )
            self.client = client
            self.queue = queue
            self.holder["client"] = client
            self.holder["queue"] = queue
            self._fingerprint = self._cred_fingerprint()

            await self._start_user()
            restored = await queue.restore_pending()
            queue.start()
            self._set_status("running")
            log.info("bot 已上线: @%s", me.username)

            # 启动提醒:通知所有白名单用户(需要对方先给 bot 发过 /start)
            notice = reply.startup_text(__version__, restored)
            for uid in cfg["allowed_ids"]:
                try:
                    await client.send_message(uid, notice, parse_mode="html")
                except Exception as exc:  # noqa: BLE001 —— 提醒失败不影响服务
                    log.warning("启动提醒发送失败(uid=%s): %s", uid, exc)
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("bot 启动失败: %s", exc)
            self._set_status("error", str(exc)[:300])
            return False

    async def stop(self) -> None:
        await self._stop_user()
        if self.queue:
            await self.queue.stop()
        if self.client:
            await self.client.disconnect()
        self.client = None
        self.bot_me = None
        self.queue = None
        self.holder["client"] = None
        self.holder["queue"] = None
        self._set_status("unconfigured")

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    async def apply(self) -> None:
        """Web 保存设置后调用:按最新凭证决定 启动/重启/停止。"""
        ready = self.store.telegram_ready()
        if ready and not self.is_running():
            await self.start()
        elif ready and self.is_running() and self._cred_fingerprint() != self._fingerprint:
            log.info("Telegram 凭证/代理已变更,重启 bot…")
            await self.restart()
        elif not ready and self.is_running():
            log.info("凭证已清空,停止 bot")
            await self.stop()

    # ------------------------------------------------------------------
    # 主号(User Session)生命周期与 Web 登录
    # ------------------------------------------------------------------
    async def _attach_user_client(self, client: TelegramClient, user) -> None:
        if self.user_client is not None and self.user_client is not client:
            try:
                await self.user_client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self.user_client = client
        self.user_me = user
        self._set_user_status("running", user=user)
        if self.queue is not None:
            self.queue.set_user_client(client, user, self.bot_me)

    async def _start_user(self) -> None:
        if self.user_client is not None:
            if self.queue is not None:
                self.queue.set_user_client(self.user_client, self.user_me, self.bot_me)
            self._set_user_status("running", user=self.user_me)
            return
        session_path = self._user_session_path()
        if not session_path.exists():
            self._set_user_status("unconfigured")
            return
        cfg = self.store.telegram_config()
        if not (cfg["api_id"] and cfg["api_hash"]):
            self._set_user_status("unconfigured")
            return
        client = None
        try:
            client = TelegramClient(
                str(session_path),
                int(cfg["api_id"]),
                cfg["api_hash"],
                proxy=self._proxy_tuple(self.store.proxy_config()),
            )
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                self._remove_user_session_files()
                self._set_user_status("unconfigured")
                return
            me = await client.get_me()
            if getattr(me, "bot", False):
                await client.disconnect()
                self._remove_user_session_files()
                self._set_user_status("error", error="user.session 为 bot 会话,请重新登录个人账号")
                return
            await self._attach_user_client(client, me)
            log.info("主号已上线: %s (ID=%s)", self._display_name(me), me.id)
        except Exception as exc:  # noqa: BLE001
            log.warning("主号连接失败(不影响 bot 运行): %s", exc)
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
            self._set_user_status("error", error=str(exc)[:300])

    async def _stop_user(self) -> None:
        await self.cancel_user_login()
        if self.user_client is not None:
            try:
                await self.user_client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self.user_client = None
        self.user_me = None
        if self.queue is not None:
            self.queue.set_user_client(None, None)
        ch = self.holder.get("channels")
        if ch is not None:
            ch._dialogs_cache = None  # noqa: SLF001
            ch._thumb_cache.clear()  # noqa: SLF001
        self._set_user_status("unconfigured")

    async def send_user_code(self, phone: str) -> dict:
        cfg = self.store.telegram_config()
        if not (cfg["api_id"] and cfg["api_hash"]):
            raise ValueError("请先在上方填写并保存 API_ID 与 API_HASH")
        if not str(cfg["api_id"]).isdigit():
            raise ValueError("API_ID 必须是纯数字")
        phone = phone.strip()
        if not phone:
            raise ValueError("请输入带国际区号的手机号,例如 +8613800138000")

        await self.cancel_user_login()
        if self.user_client is not None:
            await self._stop_user()

        client = TelegramClient(
            str(self._user_session_path()),
            int(cfg["api_id"]),
            cfg["api_hash"],
            proxy=self._proxy_tuple(self.store.proxy_config()),
            connection_retries=2,
            retry_delay=1,
            timeout=10,
        )
        try:
            log.info("主号发送验证码: 开始连接 Telegram…")
            await asyncio.wait_for(client.connect(), timeout=15)
            if await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                me = await client.get_me()
                if me and not getattr(me, "bot", False):
                    await self._attach_user_client(client, me)
                    return {"status": "authorized", "user": dict(self.user_state)}
            sent = await asyncio.wait_for(client.send_code_request(phone), timeout=15)
            log.info("主号验证码已发送")
        except asyncio.TimeoutError:
            await client.disconnect()
            self._remove_user_session_files()
            log.warning("主号发送验证码超时")
            raise ValueError("连接 Telegram 超时,请检查代理配置后重试")
        except errors.PhoneNumberInvalidError:
            await client.disconnect()
            self._remove_user_session_files()
            raise ValueError("手机号格式无效,请带国际区号(如 +8613800138000)")
        except errors.ApiIdInvalidError:
            await client.disconnect()
            self._remove_user_session_files()
            raise ValueError("API_ID 或 API_HASH 无效,请检查后保存")
        except errors.FloodWaitError as exc:
            await client.disconnect()
            self._remove_user_session_files()
            raise ValueError(f"请求过于频繁,请等待 {exc.seconds} 秒后重试")
        except Exception as exc:
            await client.disconnect()
            self._remove_user_session_files()
            raise ValueError(f"发送验证码失败: {exc}")

        self._pending_login = {
            "mode": "phone",
            "client": client,
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
            "need_password": False,
        }
        return {"status": "code_sent", "phone": phone}

    async def start_user_qr_login(self) -> dict:
        cfg = self.store.telegram_config()
        if not (cfg["api_id"] and cfg["api_hash"]):
            raise ValueError("请先在上方填写并保存 API_ID 与 API_HASH")
        if not str(cfg["api_id"]).isdigit():
            raise ValueError("API_ID 必须是纯数字")

        await self.cancel_user_login()
        if self.user_client is not None:
            await self._stop_user()

        client = TelegramClient(
            str(self._user_session_path()),
            int(cfg["api_id"]),
            cfg["api_hash"],
            proxy=self._proxy_tuple(self.store.proxy_config()),
            connection_retries=2,
            retry_delay=1,
            timeout=10,
        )
        try:
            log.info("主号扫码登录: 开始连接 Telegram…")
            await asyncio.wait_for(client.connect(), timeout=15)
            if await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                me = await client.get_me()
                if me and not getattr(me, "bot", False):
                    await self._attach_user_client(client, me)
                    return {"status": "authorized", "user": dict(self.user_state)}
            qr = await asyncio.wait_for(client.qr_login(), timeout=15)
            svg = render_qr_svg(qr.url)
            log.info("主号扫码登录: 二维码已生成")
        except asyncio.TimeoutError:
            await client.disconnect()
            self._remove_user_session_files()
            log.warning("主号扫码登录: 连接 Telegram 超时")
            raise ValueError("连接 Telegram 超时,请检查代理配置后重试")
        except errors.ApiIdInvalidError:
            await client.disconnect()
            self._remove_user_session_files()
            log.warning("主号扫码登录: API_ID 或 API_HASH 无效")
            raise ValueError("API_ID 或 API_HASH 无效,请检查后保存")
        except errors.FloodWaitError as exc:
            await client.disconnect()
            self._remove_user_session_files()
            log.warning("主号扫码登录: 触发 FloodWait %ss", exc.seconds)
            raise ValueError(f"请求过于频繁,请等待 {exc.seconds} 秒后重试")
        except Exception as exc:
            await client.disconnect()
            self._remove_user_session_files()
            log.exception("主号扫码登录生成二维码异常")
            raise ValueError(f"生成二维码失败: {exc}")

        pending = {
            "mode": "qr",
            "client": client,
            "qr": qr,
            "status": "waiting",
            "url": qr.url,
            "svg": svg,
            "error": "",
            "need_password": False,
            "task": None,
        }
        self._pending_login = pending
        pending["task"] = asyncio.create_task(self._wait_qr_login(pending), name="qr-login")
        return {"status": "waiting", "url": pending["url"], "svg": pending["svg"]}

    async def _wait_qr_login(self, pending: dict) -> None:
        client: TelegramClient = pending["client"]
        qr = pending["qr"]
        try:
            for attempt in range(5):
                if self._pending_login is not pending:
                    return
                try:
                    user = await qr.wait()
                except asyncio.TimeoutError:
                    if self._pending_login is not pending:
                        return
                    if attempt < 4:
                        await qr.recreate()
                        pending["url"] = qr.url
                        pending["svg"] = render_qr_svg(qr.url)
                        log.info("主号扫码二维码已刷新 (%d/5)", attempt + 2)
                        continue
                    pending["status"] = "expired"
                    pending["error"] = "二维码已过期,请点击刷新重试"
                    log.info("主号扫码二维码已过期")
                    await client.disconnect()
                    self._remove_user_session_files()
                    return
                except errors.SessionPasswordNeededError:
                    if self._pending_login is not pending:
                        return
                    pending["status"] = "need_password"
                    pending["need_password"] = True
                    log.info("主号扫码成功,等待输入两步验证密码 (2FA)")
                    return

                if self._pending_login is not pending:
                    return
                self._pending_login = None
                pending["status"] = "authorized"
                await self._attach_user_client(client, user)
                log.info("主号扫码登录成功: %s (ID=%s)", self._display_name(user), user.id)
                return
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            if self._pending_login is pending:
                pending["status"] = "error"
                pending["error"] = f"扫码登录失败: {exc}"
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            if self.user_client is None:
                self._remove_user_session_files()

    def get_user_qr_status(self) -> dict:
        if self.user_client is not None and self.user_state.get("connected"):
            return {"status": "authorized", "user": dict(self.user_state)}
        pending = self._pending_login
        if pending and pending.get("mode") == "qr":
            res = {
                "status": pending["status"],
                "url": pending["url"],
                "svg": pending["svg"],
                "error": pending["error"],
            }
            if pending["status"] in ("error", "expired"):
                self._pending_login = None
            return res
        return {"status": "idle"}

    async def verify_user_login(self, code: str = "", password: str = "") -> dict:
        pending = self._pending_login
        if not pending:
            raise ValueError("请先输入手机号并发送验证码")
        client: TelegramClient = pending["client"]
        try:
            if not pending["need_password"]:
                code = code.strip()
                if not code:
                    raise ValueError("请输入收到的登录验证码")
                try:
                    user = await client.sign_in(
                        phone=pending["phone"],
                        code=code,
                        phone_code_hash=pending["phone_code_hash"],
                    )
                except errors.SessionPasswordNeededError:
                    pending["need_password"] = True
                    return {"status": "need_password"}
                except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
                    raise ValueError("验证码不正确,请检查后重试")
                except errors.PhoneCodeExpiredError:
                    await self.cancel_user_login()
                    raise ValueError("验证码已过期,请重新发送")
            else:
                if not password:
                    raise ValueError("请输入两步验证密码 (2FA)")
                try:
                    user = await client.sign_in(password=password)
                except errors.PasswordHashInvalidError:
                    raise ValueError("两步验证密码错误,请重试")
        except ValueError:
            raise
        except errors.FloodWaitError as exc:
            raise ValueError(f"操作过于频繁,请等待 {exc.seconds} 秒后重试")
        except Exception as exc:
            raise ValueError(f"登录失败: {exc}")

        self._pending_login = None
        await self._attach_user_client(client, user)
        log.info("主号登录成功: %s (ID=%s)", self._display_name(user), user.id)
        return {"status": "authorized", "user": dict(self.user_state)}

    async def cancel_user_login(self) -> None:
        pending = self._pending_login
        self._pending_login = None
        if not pending:
            return
        task = pending.get("task")
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if pending.get("client") is not None:
            try:
                await pending["client"].disconnect()
            except Exception:  # noqa: BLE001
                pass
            if self.user_client is None:
                self._remove_user_session_files()

    async def logout_user(self) -> None:
        await self.cancel_user_login()
        if self.user_client is not None:
            try:
                await self.user_client.log_out()
            except Exception:  # noqa: BLE001
                try:
                    await self.user_client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
            self.user_client = None
            self.user_me = None
        self._remove_user_session_files()
        if self.queue is not None:
            self.queue.set_user_client(None, None)
        ch = self.holder.get("channels")
        if ch is not None:
            ch._dialogs_cache = None  # noqa: SLF001
            ch._thumb_cache.clear()  # noqa: SLF001
        self._set_user_status("unconfigured")
        log.info("已退出主号登录")
