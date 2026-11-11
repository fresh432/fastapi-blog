"""
刷新令牌测试
"""

from app.models.user import User
from tests.conftest import _DeadRedis
import logging

class TestRefreshToken:
    """刷新令牌测试"""

    def _get_refresh_token(self, client):
        client.post("/register", json={"username": "testuser", "password": "testpass123"})
        r = client.post("/login", json={"username": "testuser", "password": "testpass123"})
        return {"auth-token": f"Bearer {r.json()['refresh_token']}"}

    def test_refresh_success(self, client):
        """刷新成功拿到新 token 对"""
        refresh_token = self._get_refresh_token(client)
        r = client.post("/token/refresh", headers=refresh_token)

        assert r.status_code == 200
        assert "access_token" in r.json()
        assert "refresh_token" in r.json()

    def test_refresh_old_rt_retry_returns_new_pair(self, client):
        """旧 RT 窗口抖动重放 -> 返回200和重试对"""
        refresh_token = self._get_refresh_token(client)
        client.post("/token/refresh", headers=refresh_token)
        r = client.post("/token/refresh", headers=refresh_token)

        assert r.status_code == 200
        assert "bearer" in r.json()["token_type"]

    def test_refresh_replay_attack_reject(self, client, advance_time, db):
        """刷新令牌重放攻击 -> 401"""
        refresh_token = self._get_refresh_token(client)
        user = db.query(User).filter(User.username == "testuser").first()
        version = user.token_ver
        client.post("/token/refresh", headers=refresh_token)
        advance_time(4)
        r = client.post("/token/refresh", headers=refresh_token)
        db.expire_all()
        user = db.query(User).filter(User.username == "testuser").first()
        assert r.status_code == 401
        assert "刷新令牌已使用" in r.json()["detail"]
        assert user.token_ver == version + 1

    def test_refresh_redis_down_fallback_success(self, client, mock_redis_down, caplog):
        """Redis 下线 fallback -> 成功"""
        refresh_token = self._get_refresh_token(client)
        caplog.set_level(logging.WARNING, logger="app.services.auth_cache.logger")
        r = client.post("/token/refresh", headers=refresh_token)

        assert "(Redis异常), 使用进程兜底" in caplog.text
        assert r.status_code == 200
        assert "bearer" in r.json()["token_type"]

    def test_refresh_after_redis_recovery_old_rt_reject(self, client, monkeypatch, caplog):
        """Redis 恢复用降级 RT 刷新 -> 401"""
        caplog.set_level(logging.WARNING, logger="app.services.auth_cache.logger")
        with monkeypatch.context() as m:
            m.setattr("app.services.auth_cache.redis_client", _DeadRedis())
            refresh_token = self._get_refresh_token(client)
            r1 = client.post("/token/refresh", headers=refresh_token)
            assert "(Redis异常), 使用进程兜底" in caplog.text
            assert r1.status_code == 200
            assert "bearer" in r1.json()["token_type"]
            old_rt = {"auth-token": f"Bearer {r1.json()['refresh_token']}"}
        caplog.clear()
        r2 = client.post("/token/refresh", headers=old_rt)
        assert caplog.records == []
        assert r2.status_code == 401
        assert "刷新令牌无效" in r2.json()["detail"]

    def test_refresh_invalid_rt_401(self, client):
        """过期/伪造 RT -> 401"""
        r = client.post("/token/refresh", headers={"auth-token": "Bearer invalidtoken"})

        assert r.status_code == 401
        assert "刷新令牌无效" in r.json()["detail"]

    def test_refresh_missing_token_401(self, client):
        """未带 token -> 401"""
        r = client.post("/token/refresh", headers={"auth-token": "Bearer "})

        assert r.status_code == 401
        assert "刷新令牌为空" in r.json()["detail"]

    def test_refresh_access_token_rejected(self, client, auth_headers):
        """用 AT 请求 RT -> 401"""
        r = client.post("/token/refresh", headers={"auth-token": f"{auth_headers['Authorization']}"})
        assert r.status_code == 401
        assert "令牌类型错误" in r.json()["detail"]

    def test_refresh_after_logout_rejected(self, client):
        """登出后用旧 RT 刷新 -> 401"""
        refresh_token = self._get_refresh_token(client)
        client.post("/logout", headers=refresh_token)
        r = client.post("/token/refresh", headers=refresh_token)

        assert r.status_code == 401
        assert "刷新令牌无效" in r.json()["detail"]