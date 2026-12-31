"""
FastAPI application entry point.
Main application factory and configuration.
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from time import perf_counter

import httpx
from fastapi import FastAPI, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app import models
from app.appointment_reminders import monitor_appointment_reminders
from app.chat_delivery import monitor_online_system_messages
from app.config import ENV_MODE, HOST, PORT
from app.database import init_db_tables
from app.private_playback import validate_private_playback_settings
from app.logging_config import RequestLoggingMiddleware, configure_logging, log_event, log_validation_error
from app.routers import user_feedback
from app.routers import acquisition, admin_presence, call_summary, discovery_operations, host_appointments, host_booking_schedule, host_signing
from app.routers import android_restore, auth, chat, orders, paypal_checkout, users, gifts, tasks, social, transactions, calls, realtime_calls, rtdn, hosts
from app.runtime_observability import monitor_runtime
from app.host_income_fx_refresh import monitor_host_income_fx
from app.host_settlement import monitor_host_settlements
from app.host_appointments import monitor_appointments
from app.security.android_restore import PACKAGE, fingerprints
from app.user_uploads import monitor_upload_deletions
from app.ws_manager import ws_manager


logger = logging.getLogger("app.lifecycle")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database tables on startup."""
    configure_logging()
    log_event(logger, logging.INFO, "app.starting", environment=ENV_MODE)
    start = perf_counter()
    try:
        validate_private_playback_settings()
    except ValueError:
        log_event(logger, logging.ERROR, "app.startup_failed", reason="private_playback_settings", exc_info=True)
        raise
    try:
        await init_db_tables()
    except Exception:
        log_event(logger, logging.ERROR, "app.startup_failed", reason="database_init", exc_info=True)
        raise
    log_event(logger, logging.INFO, "app.ready", duration_ms=round((perf_counter() - start) * 1000, 2))
    from app.presence_subscriptions import presence_subscriptions

    limits = httpx.Limits(max_connections=20, max_keepalive_connections=8, keepalive_expiry=30)
    async with httpx.AsyncClient(timeout=4, limits=limits) as client:
        app.state.livekit_http = client
        tasks = [asyncio.create_task(monitor()) for monitor in (
            ws_manager.monitor_sessions, presence_subscriptions.monitor, monitor_runtime, monitor_host_settlements,
            monitor_online_system_messages, monitor_upload_deletions, monitor_appointment_reminders,
            monitor_host_income_fx,
        )]
        tasks.append(asyncio.create_task(monitor_appointments(lambda: host_appointments.rtc_healthy(client))))
        try:
            try:
                settings = realtime_calls.load_config(client)
            except HTTPException:
                pass
            else:
                tasks.append(asyncio.create_task(realtime_calls.sessions.maintain(settings)))
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            log_event(logger, logging.INFO, "app.stopped")

api = FastAPI(
    title="ChatStar API",
    description="Chat and user management service",
    version="1.0.0",
    lifespan=lifespan,
)

origins = [
    "https://chatstarapp.xyz",
    "https://www.chatstarapp.xyz",
]

api.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)

api.add_exception_handler(RequestValidationError, log_validation_error)


# ===================== Health check endpoint =====================
@api.get("/")
async def home():
    """Health check endpoint."""
    return {
        "status": "ok",
        "service": "chatstar-api",
        "version": "1.0.0",
    }

@api.get("/health")
async def health_check():
    return {"status": "ok"}

@api.get("/.well-known/assetlinks.json", include_in_schema=False)
async def android_asset_links(response: Response):
    values = fingerprints()
    if not values:
        raise HTTPException(404, "Android Restore Credentials is not enabled")
    response.headers["Cache-Control"] = "public, max-age=300"
    return [{
        "relation": ["delegate_permission/common.get_login_creds"],
        "target": {"namespace": "android_app", "package_name": PACKAGE, "sha256_cert_fingerprints": list(values)},
    }]


# # ===================== Mount files =====================
# # static 
# api.mount("/static", StaticFiles(directory="web"), name="static")
# api.mount("/delete_account", StaticFiles(directory="web/delete_account", html=True), name="delete_account_static")

# ===================== Register routers =====================
api.include_router(auth.router)
api.include_router(acquisition.router)
api.include_router(android_restore.router)
api.include_router(users.router)
api.include_router(user_feedback.router)
api.include_router(discovery_operations.router)
api.include_router(host_booking_schedule.router)
api.include_router(host_appointments.router)
api.include_router(orders.router)
api.include_router(paypal_checkout.router)
api.include_router(gifts.router)
api.include_router(hosts.router)
api.include_router(hosts.public_router)
api.include_router(host_signing.router)
api.include_router(tasks.router)
api.include_router(chat.router)
api.include_router(social.router)
api.include_router(transactions.router)
api.include_router(calls.router)
api.include_router(call_summary.router)
api.include_router(realtime_calls.router)
api.include_router(rtdn.router)
api.include_router(admin_presence.router)

app = RequestLoggingMiddleware(api)

# ===================== Run application =====================
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=HOST,
        port=PORT,
        reload=True,
        access_log=False,
        ws_ping_interval=20,
        ws_ping_timeout=60,
    )
