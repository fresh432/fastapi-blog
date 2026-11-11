import os
os.environ["TESTING"] = "1"
import pytest
import time
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base, get_db
from app.main import app
from app.core.cache import redis_client
from app.core import clock
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch
from redis.exceptions import ConnectionError as RedisConnectionError

# 测试数据库 (内存SQLite)
SQLALCHEMY_DATABASE_URL = "sqlite:///./test.db"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

_redis_store = {}

@pytest.fixture(autouse=True)
def mock_cache_redis(monkeypatch):
    """全局 mock Redis：patch 实例方法, 对所有 import 方式生效"""
    _redis_store.clear()
    mock = MagicMock()

    def mock_cache_set(key, value, *args, **kwargs):
        old_value = _redis_store.get(key, None)
        _redis_store[key] = [value, None]
        if kwargs.get("get"):
            if old_value:
                return old_value[0] if old_value[1] is None or old_value[1] > clock.now() else None
            return None
        return True

    def mock_cache_get(key, *args, **kwargs):
        value = _redis_store.get(key, None)
        if value:
            if value[1] is None or value[1] > clock.now():
                return value[0]
            else:
                _redis_store.pop(key, None)
        return None

    def mock_cache_delete(key, *args, **kwargs):
        _redis_store.pop(key, None)

    def mock_cache_setex(key, expire, value, *args, **kwargs):
        _redis_store[key] = [value, clock.now() + expire]

    mock.get.side_effect = mock_cache_get
    mock.set.side_effect = mock_cache_set
    mock.delete.side_effect = mock_cache_delete
    mock.setex.side_effect = mock_cache_setex

    mock.scan_iter.return_value = iter([])
    monkeypatch.setattr(redis_client, "ping", mock.ping)
    monkeypatch.setattr(redis_client, "get", mock.get)
    monkeypatch.setattr(redis_client, "setex", mock.setex)
    monkeypatch.setattr(redis_client, "set", mock.set)
    monkeypatch.setattr(redis_client, "delete", mock.delete)
    monkeypatch.setattr(redis_client, "scan_iter", mock.scan_iter)
    return mock

@pytest.fixture(scope="function")
def db():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)

@pytest.fixture
def client(db):
    def override_get_db():
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()

@pytest.fixture
def auth_headers(client):
    """注册+登录, 返回认证头 (各测试文件共用)"""
    client.post("/register", json={"username": "testuser", "password": "testpass123"})
    r = client.post("/login", json={"username": "testuser", "password": "testpass123"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}

@pytest.fixture(autouse=True)
def no_celery_dispatch():
    with patch("app.routers.users.safe_delay") as m:
        m.return_value = None
        yield m

@pytest.fixture
def advance_time(monkeypatch):
    state = {"offset": 0}

    def fake_now():
        return time.time() + state["offset"]

    monkeypatch.setattr("app.core.clock.now", fake_now)

    def _advance(seconds):
        state["offset"] += seconds

    return _advance

class _DeadRedis:
    def __getattr__(self, name):          # 访问任何不存在的方法名时返回 _boom
        def _boom(*args, **kwargs):
            raise RedisConnectionError("Connection refused (simulated outage)")
        return _boom

@pytest.fixture
def mock_redis_down(monkeypatch):
    """模拟 Redis 宕机：任何操作都抛 ConnectionError"""
    monkeypatch.setattr("app.services.auth_cache.redis_client", _DeadRedis())
