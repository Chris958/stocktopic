from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .board_quotes import read as read_board
from .board_quotes import read_pair, run_board
from .ccw_market import read_market
from .config import Settings
from .dashboard_diagnostics import (
    SCOPE_KEY,
    DashboardTiming,
    DashboardTimingMiddleware,
    DashboardTimingRoute,
)
from .feishu import redact_feishu_webhook
from .limit_reasons import history as reason_history
from .mood_comparison import read_comparison
from .radar_sync import read as read_radar
from .radar_sync import run_radar
from .sentiment_sync import read_overview, read_report, run_worker
from .service import StockTopicService
from .theme_graph_view import build_theme_graph

logger = logging.getLogger(__name__)


class ConfirmRequest(BaseModel):
    final_name: str | None = Field(default=None, max_length=40)
    catalyst_strength: float | None = Field(default=None, ge=0, le=100)
    catalyst_duration: str | None = Field(default=None, max_length=20)


class MergeRequest(BaseModel):
    source_ids: list[int] = Field(min_length=1)


class SplitRequest(BaseModel):
    member_codes: list[str] = Field(min_length=1)
    new_name: str = Field(min_length=1, max_length=40)


class PinRequest(BaseModel):
    pinned: bool


class TrackStockRequest(BaseModel):
    theme_id: int = Field(gt=0)
    code: str = Field(min_length=6, max_length=16)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=500)


SESSION_COOKIE = "stocktopic_session"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    service = StockTopicService(settings)
    dashboard_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dashboard")

    index_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="theme-index")

    async def run_background_services() -> None:
        try:
            await asyncio.to_thread(service.initialize_reference_data)
        except Exception:
            logger.exception("Background reference data initialization failed")
        radar = asyncio.create_task(run_radar(service), name="market-radar")
        board = asyncio.create_task(run_board(service), name="board-quotes")
        worker = asyncio.create_task(run_worker(service), name="sentiment-close")
        try:
            await service.run_scheduler()
        finally:
            service.stop()
            await asyncio.gather(worker, radar, board)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await asyncio.to_thread(service.initialize_storage)
        service.display.start()
        background_services = asyncio.create_task(
            run_background_services(), name="stocktopic-background-services"
        )
        try:
            yield
        finally:
            service.stop()
            try:
                await background_services
            finally:
                index_executor.shutdown(wait=False, cancel_futures=True)
                dashboard_executor.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(
        title="StockTopic API",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.service = service
    app.router.route_class = DashboardTimingRoute

    @app.middleware("http")
    async def authentication(request: Request, call_next):
        public_path = request.url.path in {
            "/",
            "/graph",
            "/sentiment",
            "/health",
            "/favicon.ico",
            "/api/v1/auth/login",
        } or request.url.path.startswith("/static/")
        auth_kind = _authorization_kind(request, settings)
        if not public_path and not auth_kind:
            response = JSONResponse(
                {"detail": "Unauthorized"},
                status_code=401,
            )
        elif (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.url.path != "/api/v1/auth/login"
            and auth_kind in {"basic", "session"}
            and request.headers.get("X-StockTopic-Request") != "1"
        ):
            response = JSONResponse({"detail": "CSRF check failed"}, status_code=403)
        else:
            response = await call_next(request)
        if (
            auth_kind == "session"
            and request.url.path.startswith("/api/")
            and request.url.path not in {"/api/v1/auth/login", "/api/v1/auth/logout"}
            and response.status_code < 400
        ):
            _set_session_cookie(response, settings)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path in {"/", "/graph", "/sentiment"} or request.url.path.startswith(
            "/static/"
        ):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response

    # Outermost application timing includes the authentication middleware.
    app.add_middleware(DashboardTimingMiddleware)

    static_dir = Path(__file__).with_name("static")
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/health")
    async def health():
        return await asyncio.to_thread(service.health)

    @app.get("/api/v1/limit-reasons")
    async def limit_reasons(day: str = Query(..., pattern=r"^[0-9]{8}$"),
                            code: str | None = Query(None, pattern=r"^[0-9]{6}[.](SH|SZ)$")):
        changes = await asyncio.to_thread(reason_history, service.database, day, code)
        return {"day": day, "code": code, "changes": changes}

    @app.get("/api/v1/radar")
    async def radar_snapshot(day: str | None = Query(None, pattern=r"^[0-9]{8}$")):
        result = await asyncio.to_thread(read_radar, service.database, service.settings, day)
        if not day and service.settings.board_quotes_enabled:
            board = await asyncio.to_thread(read_board, service.database, service.settings,
                                            include_rows=True)
            rows = board.pop("rows", {})
            result["board"] = board
            result["minute"] = await asyncio.to_thread(
                read_pair, service.database, service.settings, board, result
            )
            snap = result.get("snapshot")
            if (snap and result["state"] == board["state"] == "live"
                    and snap["day"] == board["snapshot"]["day"]
                    and snap["slot"] == board["snapshot"]["slot"]):
                for theme in snap["themes"]:
                    for member in theme["members"]:
                        if member["code"] in rows:
                            member["quote"] = rows[member["code"]]
        return result

    @app.get("/api/v1/board-quotes")
    async def board_quotes(code: str | None = Query(None, pattern=r"^[0-9]{6}[.](SH|SZ)$"),
                           page: int = Query(1, ge=1, le=100),
                           size: int = Query(100, ge=1, le=100)):
        data = await asyncio.to_thread(read_board, service.database, service.settings,
                                       include_rows=True)
        rows = data.pop("rows", {})
        keys = [code] if code else sorted(rows)[(page-1)*size:page*size]
        data.update(total=len(rows), rows=[rows[k] for k in keys if k in rows])
        return data

    @app.get("/api/v1/sentiment/overview")
    async def sentiment_overview():
        return await asyncio.to_thread(read_overview, service.database)

    @app.get("/api/v1/sentiment/comparison")
    async def comparison(days: int = Query(20, ge=1, le=60)):
        return await asyncio.to_thread(
            read_comparison, service.database, service.settings, days, detail=True
        )

    @app.get("/api/v1/sentiment")
    async def sentiment(day: str | None = Query(None, pattern=r"^[0-9]{8}$")):
        report = await asyncio.to_thread(read_report, service.database, day)
        if not day:
            report["board"] = await asyncio.to_thread(read_board, service.database,
                                                      service.settings)
            report["comparison"] = await asyncio.to_thread(
                read_comparison, service.database, service.settings
            )
            report["intraday"] = await asyncio.to_thread(
                read_market, service.database, service.settings, service.clock.china_now()
            )
        return report

    @app.get("/sentiment")
    @app.get("/")
    async def dashboard_page():
        return FileResponse(static_dir / "index.html")

    @app.get("/graph")
    async def graph_page():
        return FileResponse(static_dir / "graph.html")

    @app.post("/api/v1/auth/login")
    async def login(credentials: LoginRequest):
        valid = hmac.compare_digest(
            credentials.username, settings.admin_username
        ) and hmac.compare_digest(credentials.password, settings.admin_password)
        if not valid:
            raise HTTPException(status_code=401, detail="用户名或密码不正确")
        response = JSONResponse(
            {
                "ok": True,
                "expires_in_days": settings.session_cookie_days,
                "rolling": True,
            }
        )
        _set_session_cookie(response, settings)
        return response

    @app.get("/api/v1/auth/session")
    async def session_status():
        return {"ok": True, "rolling": True}

    @app.post("/api/v1/auth/logout")
    async def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(
            SESSION_COOKIE,
            path="/",
            secure=settings.public_base_url.startswith("https://"),
            httponly=True,
            samesite="strict",
        )
        return response

    def build_dashboard(timing: DashboardTiming) -> JSONResponse:
        now = service.clock.china_now()
        flow_date, flow_slot = timing.phase(
            "flow_context", lambda: service.fund_flow_display_context(now),
        )
        themes = timing.phase("list_themes", service.database.list_themes)
        timing.counts.update({
            "themes": len(themes),
            "members": sum(len(theme.get("members", [])) for theme in themes),
        })
        timing.phase("attach_fund_flows", lambda: service.database.attach_theme_fund_flows(
            themes, flow_date, flow_slot,
        ))
        rankings = timing.phase(
            "theme_ranking", lambda: service.database.theme_strength_ranking(flow_date),
        )
        for theme in themes:
            if theme["id"] in rankings:
                theme["market_rank"] = rankings[theme["id"]]
        panels = dashboard_panels(timing, now)
        payload = {**panels, "themes": themes}
        encoded = timing.phase("jsonable_encoder", lambda: jsonable_encoder(payload))
        return timing.phase("json_response", lambda: JSONResponse(encoded))

    def dashboard_panels(timing, now):
        health = timing.phase("health_exec", service.health)
        alerts = timing.phase("alerts", lambda: service.database.recent_alerts(100))
        backtest = timing.phase("backtest", lambda: service.test_pool.dashboard(now))
        cycles = timing.phase("market_cycles", lambda: service.market_cycles.dashboard(now))
        return {"health": health, "alerts": alerts, "backtest": backtest, "market_cycles": cycles}

    def build_index(timing):
        items = timing.phase("theme_index", service.database.theme_index)
        day, _ = service.fund_flow_display_context(service.clock.china_now())
        rankings = timing.phase(
            "theme_ranking", lambda: service.database.theme_strength_ranking(day),
        )
        for theme in items:
            if theme["id"] in rankings:
                theme["market_rank"] = rankings[theme["id"]]
        timing.counts["themes"] = len(items)
        return timing.phase("json_response", lambda: JSONResponse({"themes": items}))

    @app.get("/api/v1/dashboard")
    async def dashboard(request: Request, view: Literal["full", "index", "panels"] = "full"):
        timing = request.scope.get(SCOPE_KEY) or DashboardTiming()
        endpoint_started = time.perf_counter()
        try:
            if view == "index":
                return await timing.dashboard_worker(index_executor, lambda: build_index(timing))
            if view == "panels":
                return await timing.dashboard_worker(
                    dashboard_executor,
                    lambda: JSONResponse(dashboard_panels(timing, service.clock.china_now())),
                )
            return await timing.dashboard_worker(
                dashboard_executor, lambda: build_dashboard(timing),
            )
        finally:
            timing.elapsed("endpoint_total", endpoint_started)
            timing.endpoint_done = time.perf_counter()

    @app.get("/api/v1/theme-graph")
    async def theme_graph(
        trade_date: str | None = None,
        source: str = "all",
        q: str = "",
        min_members: int = 1,
    ):
        try:
            return await asyncio.to_thread(
                build_theme_graph,
                service.database,
                trade_date,
                source=source,
                query=q,
                min_members=min_members,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/v1/leader-pool")
    def leader_pool():
        return service.leaders.read(service.clock.china_now())

    @app.get("/api/v1/leader-pool/history")
    def leader_pool_history(
        before: str | None = Query(default=None, max_length=80),
        limit: int = Query(default=20, ge=1, le=50),
    ):
        return service.leaders.history(before=before, limit=limit)

    @app.get("/api/v1/test-pool")
    async def test_pool():
        return service.test_pool.dashboard(service.clock.china_now())

    @app.post("/api/v1/test-pool")
    async def track_stock(request: TrackStockRequest):
        try:
            entry, created = service.add_test_pool_stock(request.theme_id, request.code)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except (ValueError, RuntimeError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True, "created": created, "entry": entry}

    @app.get("/api/v1/fund-flow/{kind}/{owner}")
    async def flow_history(
        kind: str, owner: str, trade_date: str | None = None, as_of: str | None = None
    ):
        if kind not in {"stock", "theme"}:
            raise HTTPException(status_code=400, detail="kind必须是stock或theme")
        return {"history": service.database.flow_history(kind, owner, trade_date, as_of)}

    @app.get("/api/v1/themes")
    async def themes(status: str | None = None):
        if status not in {
            None,
            "pending",
            "watching",
            "confirmed",
            "rejected",
            "merged",
            "archived",
        }:
            raise HTTPException(status_code=400, detail="Invalid theme status")
        return {"items": await asyncio.to_thread(service.database.list_themes, status)}

    def detail_timing(request):
        timing = request.scope.get(SCOPE_KEY) or DashboardTiming()
        since_route = timing.started + timing.metrics.get("pre_handler", 0) / 1000
        timing.elapsed("detail_queue", since_route)
        return timing

    def detail_response(timing, payload):
        response = timing.phase("json_response", lambda: JSONResponse(payload))
        timing.endpoint_done = time.perf_counter()
        return response

    @app.get("/api/v1/theme-display")
    def display_index(request: Request):
        timing = detail_timing(request)
        service.display.start()
        result = timing.phase("snapshot_read", service.display.read_index)
        timing.counts["themes"] = len(result["themes"])
        return detail_response(timing, result)

    @app.get("/api/v1/theme-display/{theme_id}")
    def display_theme(
        theme_id: int, request: Request, section: Literal["core", "funds", "research"] = "core",
    ):
        timing = detail_timing(request)
        service.display.start()
        result = timing.phase(
            "snapshot_read", lambda: service.display.read_theme(theme_id, section),
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Theme not found")
        response = detail_response(timing, result)
        state = result["snapshot"]["state"]
        if state in {"building", "stale"}:
            service.display.request(theme_id, (section,))
        if state == "building":
            response.status_code = 202
            response.headers["Retry-After"] = "1"
        return response

    @app.get("/api/v1/themes/{theme_id}")
    def theme_detail(
        theme_id: int, request: Request, view: Literal["full", "focus", "core"] = "full",
    ):
        timing = detail_timing(request)
        theme = next(iter(timing.phase("detail_query", lambda: service.database.list_themes(
            theme_id=theme_id, focus_only=view != "full", include_research=view != "core",
            timing=timing,
        ))), None)
        if theme is None:
            raise HTTPException(status_code=404, detail="Theme not found")
        if view != "core":
            day, slot = service.fund_flow_display_context(service.clock.china_now())
            timing.phase("fund_flows", lambda: service.database.attach_theme_fund_flows(
                [theme], day, slot,
            ))
        else:
            theme["deferred_sections"] = ["fund-flows", "research"]
        if view != "full" and theme["status"] in {"confirmed", "archived"}:
            theme["focus_scope"] = json.loads(
                service.database.get_metadata("direction_member_scope") or "{}"
            )
        timing.counts["members"] = len(theme["members"])
        return detail_response(timing, theme)

    @app.get("/api/v1/themes/{theme_id}/research")
    def theme_research(theme_id: int, request: Request):
        timing = detail_timing(request)
        result = timing.phase("research", lambda: service.database.theme_research(theme_id))
        if result is None:
            raise HTTPException(status_code=404, detail="Theme not found")
        return detail_response(timing, result)

    @app.get("/api/v1/themes/{theme_id}/fund-flows")
    def theme_fund_flows(theme_id: int, request: Request):
        timing = detail_timing(request)
        result = timing.phase("flow_members", lambda: service.database.theme_flow_members(theme_id))
        if result is None:
            raise HTTPException(status_code=404, detail="Theme not found")
        day, slot = service.fund_flow_display_context(service.clock.china_now())
        timing.phase("fund_flows", lambda: service.database.attach_theme_fund_flows(
            [result], day, slot,
        ))
        return detail_response(timing, result)

    @app.post("/api/v1/themes/{theme_id}/pin")
    async def pin_theme(theme_id: int, request: PinRequest):
        try:
            service.database.set_theme_pin(theme_id, request.pinned)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True, "theme": service.database.get_theme(theme_id)}

    @app.post("/api/v1/themes/{theme_id}/archive")
    async def archive_theme(theme_id: int):
        try:
            service.database.archive_theme(theme_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @app.post("/api/v1/themes/{theme_id}/restore")
    async def restore_theme(theme_id: int):
        try:
            service.database.restore_theme(theme_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True, "theme": service.database.get_theme(theme_id)}

    @app.post("/api/v1/themes/{theme_id}/confirm")
    async def confirm_theme(theme_id: int, request: ConfirmRequest):
        try:
            service.discovery.confirm(
                theme_id,
                request.final_name,
                request.catalyst_strength,
                request.catalyst_duration,
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        score = service.scorer.calculate(
            service.database.get_theme(theme_id) or {}, service.clock.china_now()
        )
        if score:
            service.database.save_score(theme_id, score)
        return {"ok": True, "theme": service.database.get_theme(theme_id)}

    @app.post("/api/v1/themes/{theme_id}/reject")
    async def reject_theme(theme_id: int):
        try:
            service.discovery.reject(theme_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @app.post("/api/v1/themes/{theme_id}/merge")
    async def merge_theme(theme_id: int, request: MergeRequest):
        try:
            service.discovery.merge(theme_id, request.source_ids)
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True, "theme": service.database.get_theme(theme_id)}

    @app.post("/api/v1/themes/{theme_id}/split")
    async def split_theme(theme_id: int, request: SplitRequest):
        try:
            new_id = service.discovery.split(theme_id, request.member_codes, request.new_name)
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True, "new_theme": service.database.get_theme(new_id)}

    @app.post("/api/v1/themes/{theme_id}/explain")
    async def explain_theme(theme_id: int):
        theme = service.database.get_theme(theme_id)
        if not theme:
            raise HTTPException(status_code=404, detail="Theme not found")
        if not service.explainer.enabled:
            raise HTTPException(status_code=503, detail="OpenAI API not configured")
        names = [
            item.get("final_name") or item.get("suggested_name") or item["provisional_name"]
            for item in service.database.list_themes()
        ]
        item = await asyncio.to_thread(service.explainer.explain, theme, names)
        service.database.save_ai_explanation(theme_id, item)
        service.database.save_theme_catalysts(theme_id, item.get("catalysts", []))
        service.database.set_suggested_name(theme_id, item["suggested_name"])
        return {key: value for key, value in item.items() if key != "raw"}

    @app.post("/api/v1/admin/refresh-catalysts")
    async def refresh_catalysts():
        if not service.explainer.enabled:
            raise HTTPException(status_code=503, detail="OpenAI API not configured")
        return await asyncio.to_thread(service.refresh_theme_catalysts)

    @app.post("/api/v1/admin/refresh-test-pool")
    async def refresh_test_pool():
        return await asyncio.to_thread(service.refresh_test_pool_prices)

    @app.post("/api/v1/admin/refresh-fund-flow/{slot}")
    async def refresh_fund_flow(slot: str):
        if slot not in {"intraday", "close"}:
            raise HTTPException(status_code=400, detail="slot必须是intraday或close")
        return await asyncio.to_thread(service.refresh_fund_flows, slot)

    @app.post("/api/v1/admin/refresh-theme-graph")
    async def refresh_theme_graph():
        now = service.clock.china_now()
        compact = now.strftime("%Y%m%d")
        trade_date = None
        if service.database.calendar_status(compact) and now.hour >= 17:
            trade_date = compact
        if not trade_date:
            trade_date = service.database.previous_trade_date(compact)
        if not trade_date:
            dates = service.database.open_trade_dates(compact, 1)
            trade_date = dates[0] if dates else None
        if not trade_date:
            raise HTTPException(status_code=503, detail="交易日历尚未就绪，无法同步题材图谱")
        rows = await asyncio.to_thread(service.sync_kpl_concepts, trade_date)
        return {"ok": True, "trade_date": trade_date, "rows": rows}

    @app.post("/api/v1/admin/run-once")
    async def run_once():
        # This endpoint never bypasses the market clock or trading calendar.
        return await asyncio.to_thread(service.collect_once)

    @app.post("/api/v1/admin/backfill-discovery")
    async def backfill_discovery():
        return await asyncio.to_thread(
            service.backfill_recent_trade_days,
            service.clock.china_now(),
            refresh_sources=True,
            source="manual",
        )

    @app.post("/api/v1/admin/feishu-test")
    @app.post("/api/v1/admin/wecom-test", include_in_schema=False)
    async def feishu_test():
        if not service.notifier.enabled:
            raise HTTPException(status_code=503, detail="飞书机器人未配置")
        try:
            await asyncio.to_thread(
                service.notifier.send_text,
                "StockTopic连接测试",
                "Mac mini题材情绪系统已成功连接飞书机器人。本地早期观察仅在网页展示。",
            )
        except Exception as error:
            safe = _safe_integration_error(error)
            service.database.set_metadata("last_feishu_error", safe)
            logger.warning("Feishu connection test failed: %s", safe)
            raise HTTPException(
                status_code=502,
                detail=f"飞书机器人发送失败：{safe}",
            ) from error
        service.database.set_metadata("last_feishu_error", "")
        service.database.set_metadata(
            "last_feishu_success_at",
            service.clock.china_now().isoformat(timespec="seconds"),
        )
        return {"ok": True, "channel": "feishu"}

    return app


def _authorization_kind(request: Request, settings: Settings) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        supplied = header[7:].strip()
        if supplied and hmac.compare_digest(supplied, settings.app_api_token):
            return "bearer"
        return None
    if header.startswith("Basic "):
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            username, password = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return None
        if hmac.compare_digest(username, settings.admin_username) and hmac.compare_digest(
            password, settings.admin_password
        ):
            return "basic"
        return None
    token = request.cookies.get(SESSION_COOKIE, "")
    if token and _valid_session_token(settings, token):
        return "session"
    return None


def _session_key(settings: Settings) -> bytes:
    material = (
        f"stocktopic-session-v1\0{settings.app_api_token}\0{settings.admin_password}"
    ).encode()
    return hashlib.sha256(material).digest()


def _set_session_cookie(response: Response, settings: Settings) -> None:
    max_age = settings.session_cookie_days * 24 * 60 * 60
    response.set_cookie(
        SESSION_COOKIE,
        _make_session_token(
            settings,
            settings.admin_username,
            int(time.time()) + max_age,
        ),
        max_age=max_age,
        httponly=True,
        secure=settings.public_base_url.startswith("https://"),
        samesite="strict",
        path="/",
    )


def _make_session_token(settings: Settings, username: str, expires_at: int) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {"u": username, "exp": expires_at}, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
    ).decode("ascii").rstrip("=")
    signature = hmac.new(_session_key(settings), payload.encode("ascii"), hashlib.sha256).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return f"{payload}.{encoded_signature}"


def _valid_session_token(settings: Settings, token: str) -> bool:
    try:
        payload, supplied_signature = token.split(".", 1)
        expected = hmac.new(
            _session_key(settings), payload.encode("ascii"), hashlib.sha256
        ).digest()
        supplied = base64.urlsafe_b64decode(
            supplied_signature + "=" * (-len(supplied_signature) % 4)
        )
        if not hmac.compare_digest(supplied, expected):
            return False
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        data = json.loads(decoded.decode("utf-8"))
        return (
            hmac.compare_digest(str(data.get("u") or ""), settings.admin_username)
            and int(data.get("exp") or 0) > int(time.time())
        )
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return False


def _safe_integration_error(error: Exception) -> str:
    message = redact_feishu_webhook(str(error))
    message = re.sub(r"(?i)(access_token=)[^&\s]+", r"\1***", message)
    message = re.sub(r"(?i)(corpsecret=)[^&\s]+", r"\1***", message)
    message = re.sub(r"(?i)([?&]key=)[^&\s]+", r"\1***", message)
    message = re.sub(
        r'(?i)(["\']?(?:apikey|API_KEY)["\']?\s*[:=]\s*)[^,}\s]+',
        r"\1***",
        message,
    )
    return message[:500] or type(error).__name__
