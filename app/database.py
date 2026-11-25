"""
FastAPI 博客系统 - 数据库配置(MySQL版)
"""

import logging
import time

from sqlalchemy import create_engine, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

from app.core.config import settings

logger = logging.getLogger(__name__)

# MySQL 配置从统一配置中心读取

SQLALCHEMY_DATABASE_URL = settings.DATABASE_URL

def _create_engine_with_retry(max_retries: int = 5, base_delay: float = 1.0):
    """
    有界指数退避重试建立数据库连接
    - 防就绪检查后仍偶发连接失败(healthcheck通过不代表应用此刻一定连得上)
    - 退避序列: 1s, 2s, 4s, 8s, 16s(封顶30s), 超限抛异常交由容器重启策略接管
    """
    delay = base_delay
    for attempt in range(1, max_retries + 1):
        try:
            engine = create_engine(
                SQLALCHEMY_DATABASE_URL,
                pool_pre_ping=True,     # 连接存活检测, 防止TCP半开连接
                pool_size=10,           # 常驻连接数, 减少三次握手开销
                max_overflow=20,        # 峰值额外连接
                pool_recycle=3600,      # 1小时回收, 配合MySQL wait_timeout
                pool_timeout=30,        # 获取连接超时
            )
            # 主动探活: create_engine是惰性的(不真正连接), 须执行一次查询验证连通性
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info("数据库连接成功")
            return engine
        except Exception as e:
            if attempt == max_retries:
                logger.error(f"数据库连接失败(已达最大重试{max_retries}次), 交由容器重启: {e}")
                raise
            logger.warning(f"数据库连接失败({attempt}/{max_retries}), {delay}秒后重试: {e}")
            time.sleep(delay)
            delay = min(delay * 2, 30)  # 指数退避, 封顶30秒

engine = _create_engine_with_retry()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    """依赖注入: 获取数据库会话"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
