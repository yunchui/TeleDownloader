"""Web 管理后端(FastAPI):提供 REST API 与静态前端页面。"""
from __future__ import annotations

import logging
import secrets
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .__version__ import __version__
from .runtime_settings import RuntimeSettings
from .storage import Database

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
COOKIE_NAME = "td_session"


class LoginBody(BaseModel):
    password: str


class SettingsBody(BaseModel):
    categories: Optional[List[str]] = None
    uncategorized_name: Optional[str] = None
    llm_base_url: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_model: Optional[str] = None
    api_id: Optional[str] = None
    api_hash: Optional[str] = None
    bot_token: Optional[str] = None
    allowed_user_ids: Optional[str] = None
    proxy_type: Optional[str] = None
    proxy_host: Optional[str] = None
    proxy_port: Optional[str] = None
    proxy_user: Optional[str] = None
    proxy_pass: Optional[str] = None
    proxy_secret: Optional[str] = None
    proxy_rdns: Optional[bool] = None
    library_mode: Optional[bool] = None
    name_template: Optional[str] = None
    sidecar_text: Optional[bool] = None


class BatchDeleteBody(BaseModel):
    ids: List[int]


class UserSendCodeBody(BaseModel):
    phone: str


class UserVerifyBody(BaseModel):
    code: str = ""
    password: str = ""


class ChannelDownloadBody(BaseModel):
    message_ids: List[int]


class LinkDownloadBody(BaseModel):
    link: str


def create_app(
    db: Database,
    store: RuntimeSettings,
    settings,
    holder: dict,
    bot_state: dict,
    user_state: Optional[dict] = None,
) -> FastAPI:
    user_state = user_state or {}
    sessions: set = set()

    async def require_auth(request: Request) -> None:
        if not settings.web_password:
            return
        token = request.cookies.get(COOKIE_NAME)
        if not token or token not in sessions:
            raise HTTPException(status_code=401, detail="未登录")

    app = FastAPI(title="TeleDownloader", version=__version__, docs_url=None, redoc_url=None)

    # ------------------------------------------------------------------
    @app.post("/api/login")
    async def login(body: LoginBody, response: Response) -> dict:
        if not settings.web_password:
            return {"ok": True, "no_auth": True}
        if not secrets.compare_digest(body.password, settings.web_password):
            raise HTTPException(status_code=403, detail="密码错误")
        token = secrets.token_urlsafe(32)
        sessions.add(token)
        response.set_cookie(
            COOKIE_NAME, token, max_age=7 * 24 * 3600,
            httponly=True, samesite="lax", path="/",
        )
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response) -> dict:
        token = request.cookies.get(COOKIE_NAME)
        sessions.discard(token)
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True}

    # ------------------------------------------------------------------
    @app.get("/api/overview", dependencies=[Depends(require_auth)])
    async def overview() -> dict:
        queue = holder.get("queue")
        stats = db.stats()
        by_category = {c["category"]: c for c in stats.get("by_category", [])}
        categories = []
        for name in store.all_categories():
            item = by_category.pop(name, {"category": name, "n": 0, "bytes": 0})
            categories.append({"name": name, "count": item["n"], "bytes": item["bytes"]})
        # 数据库里还有已被移除配置的旧分类
        for name, item in by_category.items():
            categories.append({"name": name, "count": item["n"], "bytes": item["bytes"]})

        if queue is not None:
            active = queue.active_progress()
            queued = queue.queued_jobs()
        else:
            # web-only 模式:展示数据库里遗留的排队记录
            active = None
            queued = [
                {"file_id": it["id"], "file_name": it["file_name"],
                 "size": it["size"], "category": it["category"]}
                for it in db.list_files(status="queued", limit=50)["items"]
            ]

        status = bot_state.get("status", "unconfigured")
        return {
            "version": __version__,
            "bot_status": status,
            "bot_error": bot_state.get("error", ""),
            "bot_connected": status == "running",
            "telegram_missing": store.telegram_missing(),
            "user_status": user_state.get("status", "unconfigured"),
            "user_connected": bool(user_state.get("connected")),
            "user_info": {
                "user_id": user_state.get("user_id", 0),
                "name": user_state.get("name", ""),
                "username": user_state.get("username", ""),
            },
            "web_only": holder.get("queue") is None,
            "stats": {
                "done": stats.get("done", 0),
                "downloading": stats.get("downloading", 0),
                "queued": stats.get("queued", 0),
                "paused": stats.get("paused", 0),
                "failed": stats.get("failed", 0),
                "skipped": stats.get("skipped", 0),
                "cancelled": stats.get("cancelled", 0),
                "total_bytes": stats.get("total_bytes", 0),
            },
            "active": active,
            "queue": queued,
            "paused": db.list_files(status="paused", limit=50)["items"],
            "recent": db.recent_done(limit=8),
            "categories": categories,
        }

    @app.get("/api/files", dependencies=[Depends(require_auth)])
    async def files(
        status: Optional[str] = None,
        category: Optional[str] = None,
        q: Optional[str] = None,
        page: int = 1,
        page_size: int = 30,
    ) -> dict:
        page = max(1, page)
        page_size = max(1, min(200, page_size))
        result = db.list_files(
            status=status or None, category=category or None, q=q or None,
            limit=page_size, offset=(page - 1) * page_size,
        )
        result["page"] = page
        result["page_size"] = page_size
        return result

    @app.delete("/api/files/{file_id}", dependencies=[Depends(require_auth)])
    async def delete_file(file_id: int) -> dict:
        record = db.get_file(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        if record.get("status") in ("queued", "downloading", "paused"):
            raise HTTPException(status_code=409, detail="任务进行中,无法删除")
        deleted = db.delete_file(file_id, remove_from_disk=True)
        return {"ok": True, "deleted": deleted}

    @app.post("/api/files/delete-batch", dependencies=[Depends(require_auth)])
    async def delete_files_batch(body: BatchDeleteBody) -> dict:
        deleted, errors = [], []
        for file_id in body.ids:
            record = db.get_file(file_id)
            if record is None:
                errors.append({"id": file_id, "detail": "不存在"})
                continue
            if record.get("status") in ("queued", "downloading", "paused"):
                errors.append({"id": file_id, "detail": "任务进行中"})
                continue
            db.delete_file(file_id, remove_from_disk=True)
            deleted.append(file_id)
        return {"ok": True, "deleted": deleted, "errors": errors}

    @app.delete("/api/jobs/{file_id}", dependencies=[Depends(require_auth)])
    async def cancel_job(file_id: int) -> dict:
        queue = holder.get("queue")
        if queue is not None:
            scope = queue.cancel(file_id)
            if scope != "not_found":
                return {"ok": True, "scope": scope}
        # 队列里没有:可能是暂停中的任务 → 直接删除记录并清理断点文件
        record = db.get_file(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="任务不存在或已结束")
        if record.get("status") == "paused":
            part = record.get("path")
            if part:
                Path(part).unlink(missing_ok=True)
            db.delete_file(file_id, remove_from_disk=False)
            return {"ok": True, "scope": "paused-removed"}
        raise HTTPException(status_code=404, detail="任务不存在或已结束")

    @app.post("/api/jobs/{file_id}/pause", dependencies=[Depends(require_auth)])
    async def pause_job(file_id: int) -> dict:
        queue = holder.get("queue")
        if queue is None:
            raise HTTPException(status_code=409, detail="bot 未运行")
        scope = queue.pause(file_id)
        if scope == "not_found":
            raise HTTPException(status_code=404, detail="任务不存在或已结束")
        return {"ok": True, "scope": scope}

    @app.post("/api/jobs/{file_id}/resume", dependencies=[Depends(require_auth)])
    async def resume_job(file_id: int) -> dict:
        queue = holder.get("queue")
        if queue is None:
            raise HTTPException(status_code=409, detail="bot 未运行,无法恢复")
        scope = await queue.resume(file_id)
        if scope == "not_found":
            raise HTTPException(status_code=404, detail="没有该暂停任务")
        if scope == "failed":
            raise HTTPException(status_code=410, detail="原消息已不存在,无法恢复")
        return {"ok": True, "scope": scope}

    @app.get("/api/settings", dependencies=[Depends(require_auth)])
    async def get_settings() -> dict:
        snap = store.snapshot()
        snap["bot_status"] = bot_state.get("status", "unconfigured")
        snap["bot_error"] = bot_state.get("error", "")
        snap["user_status"] = user_state.get("status", "unconfigured")
        snap["user_connected"] = bool(user_state.get("connected"))
        snap["user_error"] = user_state.get("error", "")
        snap["user_info"] = {
            "user_id": user_state.get("user_id", 0),
            "name": user_state.get("name", ""),
            "username": user_state.get("username", ""),
            "phone": user_state.get("phone", ""),
        }
        return snap

    @app.post("/api/user/login/qr", dependencies=[Depends(require_auth)])
    async def user_qr_start() -> dict:
        manager = holder.get("manager")
        if manager is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        log.info("Web 请求生成主号登录二维码")
        try:
            return await manager.start_user_qr_login()
        except ValueError as exc:
            log.warning("生成主号二维码失败: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/user/login/qr/status", dependencies=[Depends(require_auth)])
    async def user_qr_status() -> dict:
        manager = holder.get("manager")
        if manager is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        return manager.get_user_qr_status()

    @app.post("/api/user/login/send-code", dependencies=[Depends(require_auth)])
    async def user_send_code(body: UserSendCodeBody) -> dict:
        manager = holder.get("manager")
        if manager is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        log.info("Web 请求发送主号登录验证码")
        try:
            return await manager.send_user_code(body.phone)
        except ValueError as exc:
            log.warning("发送主号验证码失败: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/user/login/verify", dependencies=[Depends(require_auth)])
    async def user_verify(body: UserVerifyBody) -> dict:
        manager = holder.get("manager")
        if manager is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        try:
            return await manager.verify_user_login(code=body.code, password=body.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/user/login/cancel", dependencies=[Depends(require_auth)])
    async def user_login_cancel() -> dict:
        manager = holder.get("manager")
        if manager is not None:
            await manager.cancel_user_login()
        return {"ok": True}

    @app.post("/api/user/logout", dependencies=[Depends(require_auth)])
    async def user_logout() -> dict:
        manager = holder.get("manager")
        if manager is not None:
            await manager.logout_user()
        return {"ok": True}

    # ------------------------------------------------------------------
    # 主号频道浏览 & 消息链接下载(支持禁止转发频道)
    # ------------------------------------------------------------------
    def _notify_target() -> tuple:
        cfg = store.telegram_config()
        allowed = cfg["allowed_ids"]
        uid = int(user_state.get("user_id") or 0)
        if uid and uid in allowed:
            return uid, uid
        if allowed:
            return allowed[0], uid or allowed[0]
        return 0, uid

    @app.get("/api/channels", dependencies=[Depends(require_auth)])
    async def list_channels(q: str = "", refresh: bool = False) -> dict:
        ch = holder.get("channels")
        if ch is None:
            return {"connected": False, "items": []}
        try:
            items = await ch.list_channels(q=q, refresh=refresh)
            return {"connected": True, "items": items}
        except ValueError:
            return {"connected": False, "items": []}
        except Exception as exc:  # noqa: BLE001
            log.warning("获取主号频道列表失败: %s", exc)
            raise HTTPException(status_code=500, detail=f"获取频道列表失败: {exc}")

    @app.get("/api/channels/{chat_id}/messages", dependencies=[Depends(require_auth)])
    async def list_channel_messages(
        chat_id: int,
        offset_id: int = 0,
        limit: int = 24,
        q: str = "",
        before_date: str = "",
        media_type: str = "",
        fuzzy: bool = False,
    ) -> dict:
        ch = holder.get("channels")
        if ch is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        try:
            return await ch.list_messages(
                chat_id=chat_id, offset_id=offset_id, limit=limit, q=q,
                before_date=before_date, media_type=media_type, fuzzy=fuzzy,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            log.warning("读取频道消息失败(chat=%s): %s", chat_id, exc)
            raise HTTPException(status_code=500, detail=f"读取频道消息失败: {exc}")

    @app.get("/api/channels/{chat_id}/messages/{message_id}/thumb", dependencies=[Depends(require_auth)])
    async def channel_message_thumb(chat_id: int, message_id: int) -> Response:
        ch = holder.get("channels")
        if ch is None:
            raise HTTPException(status_code=404, detail="未就绪")
        try:
            data = await ch.get_thumbnail(chat_id=chat_id, message_id=message_id)
        except Exception:  # noqa: BLE001
            data = None
        if not data:
            raise HTTPException(status_code=404, detail="无缩略图")
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.post("/api/channels/{chat_id}/download", dependencies=[Depends(require_auth)])
    async def download_channel_messages(chat_id: int, body: ChannelDownloadBody) -> dict:
        ch = holder.get("channels")
        if ch is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        if not body.message_ids:
            raise HTTPException(status_code=400, detail="请选择要下载的消息")
        notify_chat_id, uid = _notify_target()
        try:
            resolved_id, msgs = await ch.fetch_messages_by_ids(chat_id, body.message_ids)
            return await ch.enqueue_messages(
                msgs, source_chat_id=resolved_id,
                notify_chat_id=notify_chat_id, user_id=uid,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            log.warning("频道入队失败(chat=%s): %s", chat_id, exc)
            raise HTTPException(status_code=500, detail=f"入队失败: {exc}")

    @app.post("/api/channels/download-link", dependencies=[Depends(require_auth)])
    async def download_channel_link(body: LinkDownloadBody) -> dict:
        ch = holder.get("channels")
        if ch is None:
            raise HTTPException(status_code=503, detail="服务尚未就绪")
        notify_chat_id, uid = _notify_target()
        try:
            return await ch.download_links(
                body.link, notify_chat_id=notify_chat_id, user_id=uid,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            log.warning("链接入队失败: %s", exc)
            raise HTTPException(status_code=500, detail=f"入队失败: {exc}")

    @app.put("/api/settings", dependencies=[Depends(require_auth)])
    async def put_settings(body: SettingsBody) -> dict:
        changes = {k: v for k, v in body.model_dump().items() if v is not None}
        changes = store.filter_masked(changes)
        try:
            store.update(changes)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        # 凭证/代理等变更热应用:启动、重启或停止 bot
        manager = holder.get("manager")
        if manager is not None:
            await manager.apply()
        return store.snapshot()

    # ------------------------------------------------------------------
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> HTMLResponse:
            html_text = (STATIC_DIR / "index.html").read_text("utf-8")
            html_text = (
                html_text
                .replace('/static/app.css"', f'/static/app.css?v={__version__}"')
                .replace('/static/app.js"', f'/static/app.js?v={__version__}"')
            )
            return HTMLResponse(
                html_text,
                headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
            )

    return app
