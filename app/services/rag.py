"""
RAG 核心服务：混合检索（向量 + 关键词 BM25）
"""

import os
import jieba

from typing import List
from collections import defaultdict

from langchain_community.document_loaders import TextLoader
from langchain_community.embeddings import DashScopeEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_community.vectorstores import Chroma
from rank_bm25 import BM25Okapi

from app.core.config import settings

UPLOAD_DIR = "./uploads"
CHROMA_DIR = "./chroma_db"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Embedding 客户端 (复用 LLM 配置)
embeddings = DashScopeEmbeddings(
    dashscope_api_key=settings.QW_API_KEY,
    model="text-embedding-v3",
)

# 全局向量库实例
_vectorstore = None
_bm25 = None
_all_chunks = []

def _tokenize(text: str) -> List[str]:
    """
    统一分词: jieba中文分词 + 过滤空白符
    建索引(_build_bm25)和查询(hybrid_search)必须使用同一分词方式,
    否则索引和查询的"词"对不上, BM25失效
    """
    return [w for w in jieba.lcut(text) if w.strip()]

def get_vectorstore():
    """获取或创建向量库"""
    global _vectorstore
    if _vectorstore is None:
        _vectorstore = Chroma(
            persist_directory=CHROMA_DIR,
            embedding_function=embeddings,
        )

    return _vectorstore

def _build_bm25():
    """构建BM25关键词索引"""
    global _bm25, _all_chunks
    vectorstore = get_vectorstore()

    # 从Chroma获取所有文档
    _all_chunks = vectorstore.get()
    if not _all_chunks or not _all_chunks.get("documents"):
        return

    documents = _all_chunks.get("documents", []) if _all_chunks else []
    tokenized_docs = [_tokenize(doc) for doc in documents]
    _bm25 = BM25Okapi(tokenized_docs)

def _prefix(doc_id: str, content_hash: str) -> str:
    return f"{doc_id}:{content_hash[:12]}"

def process_document(file_path: str, content_hash: str, doc_id: str, source: str = None) -> int:
    """
    处理文档: 加载 -> 切分 -> 存入向量库 + 重建BM25
    返回切分后的 chunk 数量
    新增:
    - source: 文档来源标识 (如文件名)
    - 重复文件检查: 相同source不重复处理
    """
    global _bm25 # , _upload_files

    if not os.path.exists(file_path):
        raise FileNotFoundError(f"文件不存在: {file_path}")

    documents = TextLoader(file_path, encoding="utf-8").load()

    if not documents or not documents[0].page_content.strip():
        return 0 # 空文档,不处理

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=500,
        chunk_overlap=50,
        separators=["\n\n", "\n", ".", ",", " ", ""],
    )
    chunks = splitter.split_documents(documents)

    for i, chunk in enumerate(chunks):
        chunk.metadata.update({"doc_id": doc_id, "source": source, "chunk_index": i})

    prefix = _prefix(doc_id, content_hash)
    vectorstore = get_vectorstore()
    vectorstore.add_documents(
        documents=chunks,
        ids=[f"{prefix}:{i}" for i in range(len(chunks))]
    )

    # 重建BM25索引
    _bm25 = None

    return len(chunks)

def delete_stale_versions(doc_id: str, keep_hash: str) -> int:
    """删掉该 doc_id 下不属于 keep_hash 版本的片段；keep_hash 传 "" 表示全删"""
    vs = get_vectorstore()
    keep = _prefix(doc_id, keep_hash) if keep_hash else None
    all_ids = (vs.get(where={"doc_id": doc_id}) or {}).get("ids") or []
    stale = [i for i in all_ids if keep is None or not i.startswith(keep)]
    for k in range(0, len(stale), 1000):
        vs.delete(ids=stale[k:k+1000])
    if stale:
        global _bm25
        _bm25 = None
    return len(stale)

def _reciprocal_rank_fusion(vector_results: List[str], keyword_results: List[str], k: int = 60) -> List[str]:
    """
    RRF融合:Reciprocal Rank Fusion
    score = Σ 1/(k + rank)
    """
    scores = defaultdict(float)

    for rank, doc in enumerate(vector_results):
        scores[doc] += 1.0 / (k + rank + 1)

    for rank, doc in enumerate(keyword_results):
        scores[doc] += 1.0 / (k + rank + 1)

    # 按分数排序
    sorted_docs = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    return [doc for doc, _ in sorted_docs]

def hybrid_search(query: str, k: int = 3) -> List[str]:
    """
    混合检索: 向量相似度 + BM25关键词, RRF融合重排序
    返回结果增加source字段
    """
    # 向量检索
    vectorstore = get_vectorstore()

    # 检查向量库是否为空
    try:
        count = vectorstore._collection.count()
        if count == 0:
            return []
    except Exception:
        return []

    vector_docs = vectorstore.similarity_search(query, k=k*2)
    vector_results = [{"content": doc.page_content, "source": doc.metadata.get("source", "unknown")} for doc in vector_docs]

    # 关键词检索 (BM25)
    keyword_results = []
    if _bm25 is None:
        _build_bm25()

    if _bm25:
        tokenized_query = _tokenize(query)
        bm25_scores = _bm25.get_scores(tokenized_query)

        # 获取top-k索引
        top_indices = sorted(range(len(bm25_scores)), key=lambda i: bm25_scores[i], reverse=True)[:k*2]

        documents = _all_chunks.get("documents", []) if _all_chunks else []
        metadatas = _all_chunks.get("metadatas", []) if _all_chunks else []

        keyword_results = [
            {
                "content": documents[i],
                "source": metadatas[i].get("source", "unknown") if metadatas and i < len(metadatas) else "unknown"
            }
            for i in top_indices if i < len(documents)
        ]

    # RRF融合
    fused = _reciprocal_rank_fusion(
        [r["content"] for r in vector_results],
        [r["content"] for r in keyword_results]
    )

    # 返回带source的结果（取前k个content，查找对应source）
    final_results = []
    seen = set()
    for content in fused[:k]:
        if content not in seen:
            seen.add(content)
            # 查找source (优先从vector_results找)
            source = "unknown"
            for r in vector_results + keyword_results:
                if r["content"] == content:
                    source = r["source"]
                    break
            final_results.append({"content": content, "source": source})

    return final_results
