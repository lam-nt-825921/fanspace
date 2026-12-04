"""FanSpace Backend Application Entry Point.

This module sets up the FastAPI application wrapped with python-socketio ASGI server.
It defines lifespan lifecycle events (database and Redis pool initialization),
configures Cross-Origin Resource Sharing (CORS), mounts modular monolith routers,
and publishes OpenAPI / Swagger metadata.
"""

from contextlib import asynccontextmanager
import socketio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import engine, init_db
from app.core.redis import normalize_redis_url, redis_client
from app.modules.identity.router import auth_router, users_router
from app.modules.fandom.router import fandom_router
from app.modules.chat.router import chat_router, messages_router
from app.modules.media.router import media_router
from app.modules.billing.router import billing_router



settings = get_settings()

tags_metadata = [
    {
        "name": "Authentication & Identity",
        "description": "Các API xác thực, đăng ký, đăng nhập đa nền tảng, Google OAuth2, xác thực Email qua OTP (Redis), "
                       "cấp mật khẩu cho tài khoản mạng xã hội, quản lý phiên và thu hồi phiên từ xa.",
    },
    {
        "name": "Users",
        "description": "Quản lý hồ sơ người dùng cá nhân, trạng thái định danh và thông tin xác thực.",
    },
    {
        "name": "Fandoms",
        "description": "Khởi tạo, tìm kiếm và khám phá các cộng đồng người hâm mộ (Fandom) công khai.",
    },
    {
        "name": "Media",
        "description": "Tải lên, kiểm duyệt định dạng và dọn dẹp tệp phương tiện (Ảnh / Short Video) trên Cloudinary CDN.",
    },
    {
        "name": "System",
        "description": "Kiểm tra sức khỏe hệ thống (Health Check) và kết nối cơ sở hạ tầng (PostgreSQL, Redis).",
    },
]


def create_socketio_server(
    redis_url: str | None = None,
    use_redis_adapter: bool | None = None,
    debug: bool | None = None,
) -> socketio.AsyncServer:
    """Initializes the Socket.IO AsyncServer with an optional Redis Pub/Sub adapter."""
    enabled = settings.SOCKETIO_REDIS_ENABLED if use_redis_adapter is None else use_redis_adapter
    target_redis_url = settings.REDIS_URL if redis_url is None else redis_url
    client_manager = (
        socketio.AsyncRedisManager(
            normalize_redis_url(target_redis_url),
            channel="fanspace_socketio",
        )
        if enabled and target_redis_url
        else None
    )
    return socketio.AsyncServer(
        async_mode="asgi",
        client_manager=client_manager,
        cors_allowed_origins="*",
        logger=settings.DEBUG if debug is None else debug,
        engineio_logger=False,
    )


# Initialize Socket.IO Server (with Redis Pub/Sub adapter for horizontal scaling)
sio = create_socketio_server()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manages the startup and shutdown lifecycles of the application.

    On startup:
        Initializes PostgreSQL tables and applies idempotent column migrations.
    On shutdown:
        Disposes of database connection pools and closes Redis connections.

    Args:
        app (FastAPI): The running FastAPI instance.
    """
    # Startup: Initialize DB tables & connections
    await init_db()
    yield
    # Shutdown: Clean up connections
    await engine.dispose()
    await redis_client.aclose()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    description="""
    # FanSpace Backend API - Mạng Xã Hội Fandom & Giao Tiếp Thời Gian Thực

    Hệ thống Backend được xây dựng theo kiến trúc **Modular Monolith** chuẩn bảo mật cao:
    - **Authentication & Identity**: Đăng ký, đăng nhập bảo vệ bằng Argon2id, Google OAuth2, xác thực Email qua OTP (Redis 5m TTL).
    - **Single Platform Session**: Giới hạn tối đa 1 phiên hoạt động cho mỗi nền tảng (`MOBILE`, `DESKTOP`, `WEB`).
    - **Security & Rate Limiting**: Chống brute-force đăng nhập (khóa 15 phút sau 5 lần sai), rate limit đăng ký theo IP, và Refresh Token Rotation tuân thủ RFC 7519 (`jti`).
    - **Fandom Core**: Khởi tạo và khám phá cộng đồng người hâm mộ với slug tùy chỉnh và quản lý thành viên.
    - **Shared Media Storage**: Tải lên và quản lý vòng đời ảnh/short video qua Cloudinary CDN.
    """,
    openapi_tags=tags_metadata,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Routers
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(fandom_router)
app.include_router(chat_router)
app.include_router(messages_router)
app.include_router(media_router)
app.include_router(billing_router)


@app.get(
    "/",
    tags=["System"],
    summary="Thông tin cổng API FanSpace Backend",
)
async def root_info():
    """Returns basic metadata and links to interactive API documentation."""
    return {
        "service": settings.PROJECT_NAME,
        "status": "running",
        "environment": settings.ENVIRONMENT,
        "docs_url": "/docs",
        "health_url": "/health",
    }


@app.get(
    "/health",
    tags=["System"],
    summary="Kiểm tra trạng thái sức khỏe hệ thống (Health Check)",
    description="Kiểm tra kết nối trực tiếp tới cơ sở dữ liệu PostgreSQL và Redis cache.",
)
async def health_check():
    """Validates connectivity to PostgreSQL and Redis infrastructure components.

    Returns:
        dict: Operational statuses of database, cache, environment, and project name.
    """
    db_status = "disconnected"
    redis_status = "disconnected"

    # Test DB
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            db_status = "connected"
    except Exception as e:
        db_status = f"error: {str(e)}"

    # Test Redis
    try:
        if await redis_client.ping():
            redis_status = "connected"
    except Exception as e:
        redis_status = f"error: {str(e)}"

    is_healthy = db_status == "connected" and redis_status == "connected"

    return {
        "status": "healthy" if is_healthy else "degraded",
        "database": db_status,
        "redis": redis_status,
        "environment": settings.ENVIRONMENT,
        "project": settings.PROJECT_NAME,
    }


# Socket.IO Event Handlers
@sio.event
async def connect(sid: str, environ: dict, auth: dict | None = None) -> bool:
    """Socket.IO connection handshake event handler.

    Args:
        sid (str): Socket connection ID.
        environ (dict): ASGI environment dictionary.
        auth (dict | None): Authentication credentials sent in handshake.

    Returns:
        bool: True to accept the connection.
    """
    return True


@sio.event
async def join_channel(sid: str, data: dict) -> dict:
    """Subscribes a connected socket client to a channel real-time broadcast room.

    Enforces `Channel.max_members` concurrent occupancy limit when `max_members > 0`.

    Args:
        sid: Socket connection ID.
        data: Payload containing `channel_id` and optional `user_id`.

    Returns:
        dict: Acknowledgment payload.
    """
    channel_id = data.get("channel_id") if isinstance(data, dict) else None
    if not channel_id:
        return {"ok": False, "error": "Thiếu mã định danh kênh."}

    member_token = str(data.get("user_id") or sid)
    active_key = f"channel:active_members:{channel_id}"

    try:
        import uuid
        from sqlalchemy import select
        from app.core.database import AsyncSessionLocal
        from app.modules.chat.models import Channel

        parsed_channel_id = uuid.UUID(str(channel_id))
        async with AsyncSessionLocal() as db:
            res = await db.execute(
                select(Channel.max_members).where(Channel.id == parsed_channel_id)
            )
            max_members = int(res.scalar_one_or_none() or 0)
    except Exception:
        max_members = 0

    active_count = 0
    try:
        is_already_member = await redis_client.sismember(active_key, member_token)
        current_count = int(await redis_client.scard(active_key) or 0)
        if max_members > 0 and not is_already_member and current_count >= max_members:
            return {
                "ok": False,
                "error": f"Kênh đã đạt giới hạn tối đa {max_members} người tham gia đồng thời.",
                "active_members_count": current_count,
                "max_members": max_members,
            }
        await redis_client.sadd(active_key, member_token)
        await redis_client.expire(active_key, 3600)
        active_count = int(await redis_client.scard(active_key) or 1)
    except Exception:
        active_count = 1

    try:
        await sio.enter_room(sid, f"channel:{channel_id}")
    except ValueError:
        pass
    return {
        "ok": True,
        "room": f"channel:{channel_id}",
        "active_members_count": active_count,
        "max_members": max_members,
    }


@sio.event
async def leave_channel(sid: str, data: dict) -> dict:
    """Unsubscribes a connected socket client from a channel broadcast room.

    Args:
        sid: Socket connection ID.
        data: Payload containing `channel_id` and optional `user_id`.

    Returns:
        dict: Acknowledgment payload.
    """
    channel_id = data.get("channel_id") if isinstance(data, dict) else None
    if channel_id:
        member_token = str(data.get("user_id") or sid) if isinstance(data, dict) else sid
        try:
            await redis_client.srem(f"channel:active_members:{channel_id}", member_token)
        except Exception:
            pass
        try:
            await sio.leave_room(sid, f"channel:{channel_id}")
        except ValueError:
            pass
    return {"ok": True}


@sio.event
async def join_fandom(sid: str, data: dict) -> dict:
    """Subscribes a connected socket client to a fandom real-time broadcast room."""
    fandom_id = data.get("fandom_id") if isinstance(data, dict) else None
    if not fandom_id:
        return {"ok": False, "error": "Thiếu mã định danh Fandom."}
    room = f"fandom:{fandom_id}"
    try:
        await sio.enter_room(sid, room)
    except ValueError:
        pass
    return {"ok": True, "room": room}


@sio.event
async def leave_fandom(sid: str, data: dict) -> dict:
    """Unsubscribes a connected socket client from a fandom real-time broadcast room."""
    fandom_id = data.get("fandom_id") if isinstance(data, dict) else None
    if fandom_id:
        try:
            await sio.leave_room(sid, f"fandom:{fandom_id}")
        except ValueError:
            pass
    return {"ok": True}


@sio.event
async def typing_start(sid: str, data: dict) -> None:
    """Broadcasts typing indicator state to other members in the channel room.

    Args:
        sid: Socket connection ID.
        data: Payload containing `channel_id` and `display_name`.
    """
    if not isinstance(data, dict):
        return
    channel_id = data.get("channel_id")
    display_name = data.get("display_name")
    if channel_id and display_name:
        await sio.emit(
            "user_typing",
            {"channel_id": channel_id, "display_name": display_name, "is_typing": True},
            room=f"channel:{channel_id}",
            skip_sid=sid,
        )


@sio.event
async def typing_stop(sid: str, data: dict) -> None:
    """Broadcasts typing stop state to other members in the channel room.

    Args:
        sid: Socket connection ID.
        data: Payload containing `channel_id` and `display_name`.
    """
    if not isinstance(data, dict):
        return
    channel_id = data.get("channel_id")
    display_name = data.get("display_name")
    if channel_id and display_name:
        await sio.emit(
            "user_typing",
            {"channel_id": channel_id, "display_name": display_name, "is_typing": False},
            room=f"channel:{channel_id}",
            skip_sid=sid,
        )


@sio.event
async def disconnect(sid: str) -> None:
    """Socket.IO disconnection cleanup event handler.

    Args:
        sid (str): Socket connection ID that disconnected.
    """
    pass


# Wrap FastAPI with Socket.IO ASGI app
socket_app = socketio.ASGIApp(sio, other_asgi_app=app)

