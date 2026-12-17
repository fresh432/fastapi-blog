"""
RAG 知识库文档 ORM 模型
"""

from sqlalchemy import Column, Integer, String, DateTime, ForeignKey
from sqlalchemy.sql import func
from app.database import Base

class DocumentMeta(Base):
    """RAG 知识库文档登记表（文件级元数据，不含正文）"""
    __tablename__ = "document_meta"
    id = Column(Integer, primary_key=True)
    filename = Column(String(255), unique=True, nullable=False)
    content_hash = Column(String(64), unique=True, nullable=False)
    size = Column(Integer, nullable=False, default=0)
    chunk_count = Column(Integer, nullable=False, default=0)
    uploader_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    status = Column(String(20), default="indexing")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

