"""
文档登记与判重： 判重决策 + 元数据读写
"""

from sqlalchemy.orm import Session

from app.models.document import DocumentMeta


def document_status(filename: str, content_hash: str, db: Session) -> dict:
    """只读裁决：unchanged / conflict / update / insert / busy"""
    by_name = db.query(DocumentMeta).filter(DocumentMeta.filename == filename).first()
    by_hash = db.query(DocumentMeta).filter(DocumentMeta.content_hash == content_hash).first()

    for r in (by_name, by_hash):
        if r is not None and r.status == "indexing":
            return {"status": "busy"}

    # 同名 + 同内容
    if by_name and by_name.content_hash == content_hash and by_name.status == "indexed":
        return {"status": "unchanged", "id": by_name.id}

    # 内容已被“别的文件”占用：异名同内容，或同名文件想改成别人的内容
    if by_hash is not None and (by_name is None or by_hash.id != by_name.id):
        return {"status": "conflict", "owner": by_hash.filename}

    # 同名 + 不同内容，且新内容没人占
    if by_name:
        return {"status": "update", "id": by_name.id}

    return {"status": "insert"}

def begin_indexing(verdict: dict, db: Session, filename: str, content_hash: str, content: str, user_id: int) -> dict:
    """开始登记：insert / update"""
    if verdict["status"] == "update":
        doc = db.query(DocumentMeta).filter(DocumentMeta.id == verdict["id"]).first()
        old_hash = doc.content_hash
        doc.status = "indexing"
    else:
        doc = DocumentMeta(filename=filename, content_hash=content_hash,
                           size=len(content), uploader_id=user_id,
                           status="indexing")
        db.add(doc)
        old_hash = ""
    db.commit()
    return {"id": doc.id, "old_hash": old_hash}

def mark_indexed(doc_id: int, content_hash: str, content: str, chunk_count: int, db: Session):
    """结束登记：indexing -> indexed"""
    db.query(DocumentMeta).filter(DocumentMeta.id == doc_id).update({
        "content_hash": content_hash,
        "size": len(content),
        "chunk_count": chunk_count,
        "status": "indexed",
    })
    db.commit()