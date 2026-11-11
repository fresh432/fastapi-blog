"""
认证安全状态Redis操作模块
"""

import json
import logging
from typing import Optional

from app.core.config import settings
from app.core.cache import redis_client
from app.core import clock

logger = logging.getLogger(__name__)

## 重放检测进程内降级存储 (Redis不可用时兜底; 多进程部署下不共享)
_refresh_token: dict = {}       # 刷新令牌存储

# ========== refresh token 生命周期 ==========
def store_refresh_token(token_key: str) -> None:
    """存储刷新令牌"""
    try:
        redis_client.setex(f"refresh_token:{token_key}", settings.REFRESH_TOKEN_EXPIRE_MINUTES * 60, "1")
    except Exception as e:
        logger.warning(f"存储刷新令牌失败(Redis异常), 使用进程兜底,令牌: {token_key}, 原因: {e}")
        ts = clock.now()
        _refresh_token[token_key] = ts + settings.REFRESH_TOKEN_EXPIRE_MINUTES * 60

def refresh_token_exists(token_key: str ) -> bool:
    """刷新令牌是否存在"""
    try:
        return redis_client.get(f"refresh_token:{token_key}") == "1"
    except Exception as e:
        logger.warning(f"刷新令牌是否存在检查失败(Redis异常), 使用进程兜底,令牌: {token_key}, 原因: {e}")
        ts = clock.now()
        return ts < _refresh_token.get(token_key, 0)

def delete_refresh_token(token_key: str) -> None:
    """删除刷新令牌"""
    try:
        redis_client.delete(f"refresh_token:{token_key}")
    except Exception as e:
        logger.warning(f"删除刷新令牌失败(Redis异常), 使用进程兜底, 令牌: {token_key}, 原因: {e}")
        if token_key in _refresh_token:
            del _refresh_token[token_key]

# ========== 重放检测 ==========
def mark_token_used(token_key: str, ts: str) -> None:
    """标记令牌已使用"""
    try:
        redis_client.setex(f"refresh_token_used:{token_key}", settings.REFRESH_TOKEN_EXPIRE_MINUTES * 60 // 7, ts)
    except Exception as e:
        logger.warning(f"标记令牌已使用失败(Redis异常), 跳过重放检测相关功能, 令牌: {token_key}, 原因: {e}")

def get_token_used_time(token_key: str) -> Optional[int]:
    """获取令牌使用时间"""
    try:
        ts = redis_client.get(f"refresh_token_used:{token_key}")
        if ts is not None:
            return int(ts)
        return None
    except Exception as e:
        logger.warning(f"获取令牌使用时间失败(Redis异常), 跳过重放检测相关功能, 令牌: {token_key}, 原因: {e}")
        return None

def save_retry_pair(token_key: str, at: str, rt: str) -> None:
    """保存重试对"""
    try:
        redis_client.setex(f"refresh_retry_map:{token_key}", 3, json.dumps({"at": at, "rt": rt}))
    except Exception as e:
        logger.warning(f"保存重试对失败(Redis异常), 跳过重放检测相关功能, 令牌: {token_key}, 原因: {e}")

def load_retry_pair(token_key: str) -> Optional[dict]:
    """加载重试对"""
    try:
        value = redis_client.get(f"refresh_retry_map:{token_key}")
        if value is not None:
            return json.loads(value)
        return None
    except Exception as e:
        logger.warning(f"加载重试对失败(Redis异常), 跳过重放检测相关功能, 令牌: {token_key}, 原因: {e}")
        return None
