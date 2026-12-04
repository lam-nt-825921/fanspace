"""Unit tests for Socket.IO AsyncRedisManager Pub/Sub adapter configuration."""

import socketio

from app.core.redis import normalize_redis_url
from app.main import create_socketio_server, sio


def test_default_sio_uses_async_redis_manager():
    """Default global `sio` instance must attach `AsyncRedisManager` on `fanspace_socketio`."""
    assert isinstance(sio.manager, socketio.AsyncRedisManager)
    assert sio.manager.channel == "fanspace_socketio"


def test_create_socketio_server_normalizes_heroku_rediss_url():
    """`rediss://` URLs without `ssl_cert_reqs` receive `ssl_cert_reqs=none`."""
    server = create_socketio_server(
        redis_url="rediss://:secret@ec2-1-2-3-4.compute-1.amazonaws.com:6380",
        use_redis_adapter=True,
    )
    assert isinstance(server.manager, socketio.AsyncRedisManager)
    assert server.manager.redis_url.endswith("?ssl_cert_reqs=none")
    assert normalize_redis_url("redis://localhost:6379/0") == "redis://localhost:6379/0"


def test_create_socketio_server_can_disable_redis_adapter():
    """When `use_redis_adapter=False`, falls back to in-memory `AsyncManager`."""
    server = create_socketio_server(use_redis_adapter=False)
    assert not isinstance(server.manager, socketio.AsyncRedisManager)
