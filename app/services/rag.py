"""
RAG 核心服务：混合检索（向量 + 关键词 BM25）
"""

import os
import jieba
import re
import logging

from typing import List
from collections import defaultdict

from langchain_community.document_loaders import TextLoader
from langchain_community.embeddings import DashScopeEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_community.vectorstores import Chroma
from rank_bm25 import BM25Okapi

from app.core.config import settings

logger = logging.getLogger(__name__)

UPLOAD_DIR = "./uploads"
CHROMA_DIR = "./chroma_db"
os.makedirs(UPLOAD_DIR, exist_ok=True)

VECTOR_CONFIDENT_SIMILARITY = 0.75  # 语义高置信：无需词面依据，直接准入
KEYWORD_MIN_SIMILARITY = 0.55       # 语义复核下限：有词面命中时，语义至少要到这个值
BM25_MIN_SCORE = 5.0                # BM25 词项命中线（> 0 即有有效词命中）

_STOPWORDS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "stopwords.txt"
)

_FALLBACK_STOPWORDS = {
    "的", "了", "是", "在", "和", "就", "都", "也", "吗", "呢", "啊",
    "我", "你", "他", "她", "它", "这", "那", "怎么", "什么", "如何",
    "可以", "请问", "一下",
}

def _load_stopwords(path: str) -> frozenset:
    if not os.path.isfile(path):
        logger.warning("停用词表不存在，使用内置兜底: %s", path)
        return frozenset(_FALLBACK_STOPWORDS)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            words = {
                w for line in f if (w := line.strip().lower()) and not w.startswith("#")
            }
    except OSError:
        logger.warning("停用词表读取失败，使用内置兜底: %s", path, exc_info=True)
        return frozenset(_FALLBACK_STOPWORDS)
    if not words:
        logger.warning("停用词表为空，使用内置兜底: %s", path)
        return frozenset(_FALLBACK_STOPWORDS)
    return frozenset(words)

_STOPWORDS = _load_stopwords(_STOPWORDS_FILE)

# Embedding 客户端 (复用 LLM 配置)
embeddings = DashScopeEmbeddings(
    dashscope_api_key=settings.QW_API_KEY,
    model="text-embedding-v3",
)

# 全局向量库实例
_vectorstore = None
_bm25 = None
_all_chunks = []

def _tokenize(text: str):
    out = []
    for w in jieba.lcut(text.lower()):
        w = w.strip()
        if not w or w in _STOPWORDS:
            continue
        if w.isdigit():
            continue
        if len(w) == 1 and w.isascii():
            continue
        if not re.search(r"[\w\u4e00-\u9fff]", w):
            continue
        out.append(w)
    return out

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

def _admitted(sim: float, bm25: float) -> bool:
    """统一准入：语义够确定直接收；否则需 BM25 词面命中超过阈值且语义达到复核线"""
    if sim >= VECTOR_CONFIDENT_SIMILARITY:
        return True
    return bm25 > BM25_MIN_SCORE and sim >= KEYWORD_MIN_SIMILARITY

def hybrid_search(query: str, k: int = 3) -> List[str]:
    """
    双路独立召回 + 统一准入 + RRF 融合
    - 向量通道: 召回候选，按 _admitted(sim, bm25) 过滤
    - 关键词通道: BM25 独立召回 top-k*2，语义复核后按同一 _admitted 过滤
    """
    # 向量检索
    vectorstore = get_vectorstore()
    col = vectorstore._collection

    # 检查向量库是否为空
    try:
        count = col.count()
        if count == 0:
            return []
    except Exception:
        return []

    # 查询向量只算一次：向量召回与 BM25 候选的语义复核共用
    qvec = embeddings.embed_query(query)

    # 向量通道：召回候选，记录 sim
    n = min(k * 4, count)
    res = col.query(
        query_embeddings=[qvec],
        n_results=n,
        include=["documents", "metadatas", "distances"],
    )
    vector_candidates = []
    for text, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
        sim = 1.0 - float(dist) / 2.0
        if sim >= KEYWORD_MIN_SIMILARITY:  # 低于 0.55 语义再高也没戏，先扔掉
            vector_candidates.append({
                "content": text,
                "source": (meta or {}).get("source", "unknown"),
                "sim": sim,
            })

    # BM25 全量打分：给向量候选提供词面证据，也给关键词通道独立召回
    if _bm25 is None:
        _build_bm25()
    if not _bm25 or not _all_chunks:
        return []

    documents = _all_chunks.get("documents") or []
    ids = _all_chunks.get("ids") or []
    metadatas = _all_chunks.get("metadatas") or []
    if not documents:
        return []

    bm25_scores = _bm25.get_scores(_tokenize(query))
    bm25_by_content = {doc: float(s) for doc, s in zip(documents, bm25_scores)}

    # 向量通道准入
    vector_results = [
        r for r in vector_candidates
        if _admitted(r["sim"], bm25_by_content.get(r["content"], 0.0))
    ]

    # 关键词通道：BM25 独立召回 top-k*2 -> 语义复核 -> 同一准入
    keyword_results = []
    top_indices = sorted(
        (i for i, s in enumerate(bm25_scores) if s > BM25_MIN_SCORE),
        key=lambda i: bm25_scores[i],
        reverse=True,
    )[:k * 2]

    if top_indices:
        got = col.get(ids=[ids[i] for i in top_indices if i < len(ids)],
                      include=["embeddings"])
        emb_by_id = dict(zip(got["ids"], got["embeddings"]))
        for i in top_indices:
            if i >= len(documents) or i >= len(ids):
                continue
            emb = emb_by_id.get(ids[i])
            if emb is None:
                continue
            # 库内向量与查询向量都是单位向量：点积即余弦
            sim = float(sum(a * b for a, b in zip(qvec, emb)))
            if _admitted(sim, bm25_scores[i]):
                keyword_results.append({
                    "content": documents[i],
                    "source": (metadatas[i] or {}).get("source", "unknown")
                    if i < len(metadatas) else "unknown",
                    "sim": sim,
                })

    # 两路都没准入 -> 空列表 -> /ask 自动走降级
    if not vector_results and not keyword_results:
        return []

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
