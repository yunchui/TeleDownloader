"""进程入口:同一个事件循环里跑 Web 管理 + Telethon bot(凭证可热配置)。

未配置 Telegram 凭证时自动进入 web-only 模式;在 Web 设置页填写凭证后
保存即可热启动 bot,无需重启进程或重建容器。
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import uvicorn

from .__version__ import __version__
from .bot_manager import BotManager
from .classifier import Classifier
from .config import Settings
from .runtime_settings import RuntimeSettings
from .storage import Database
from .user_channel import ChannelService
from .web import create_app

log = logging.getLogger("teledownloader")


async def run() -> None:
    settings = Settings()
    settings.ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    log.info("TeleDownloader v%s 启动中…", __version__)

    db = Database(str(Path(settings.data_dir) / "tele.db"))
    store = RuntimeSettings(settings)
    classifier = Classifier(store)
    holder: dict = {"queue": None, "client": None, "manager": None, "channels": None}
    channels = ChannelService(db=db, holder=holder, store=store)
    holder["channels"] = channels
    bot_state = {"connected": False, "status": "unconfigured", "error": ""}
    user_state = {
        "connected": False, "status": "unconfigured",
        "user_id": 0, "name": "", "username": "", "phone": "", "error": "",
    }

    app = create_app(
        db=db, store=store, settings=settings,
        holder=holder, bot_state=bot_state, user_state=user_state,
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host=settings.web_host, port=settings.web_port, log_level="warning")
    )
    server_task = asyncio.create_task(server.serve(), name="web")
    log.info("Web 管理界面: http://%s:%d", settings.web_host, settings.web_port)

    manager = BotManager(settings, db, store, classifier, bot_state, user_state, holder)
    holder["manager"] = manager

    if store.telegram_ready():
        await manager.start()
    else:
        log.warning(
            "Telegram 凭证不完整,缺少: %s。仅启动 Web 界面。"
            "打开 Web 管理界面 → 设置 → Telegram 连接,填写并保存即可连接(热生效,无需重启)。",
            ", ".join(store.telegram_missing()) or "未知",
        )

    try:
        await server_task
    finally:
        # 停止应用时 appcenter 只给有限的收尾时间;卡在网络断开会让进程被强杀,
        # 进而打断正在落盘的 settings.json。这里给个上限,超时就跳过。
        try:
            await asyncio.wait_for(manager.stop(), timeout=10)
        except asyncio.TimeoutError:
            log.warning("停止 bot 超时(10s),跳过优雅关闭")
        except Exception as exc:  # noqa: BLE001
            log.warning("停止 bot 时出错: %s", exc)
        db.close()
        log.info("已退出")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
