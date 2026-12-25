from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.params import Depends
from fastapi.responses import StreamingResponse
from fastapi.concurrency import run_in_threadpool
from openai import APIError, APITimeoutError
from sqlalchemy.orm import Session
from langchain_core.messages import AIMessageChunk, ToolMessage

import json
import traceback
import os
import uuid
import re
import asyncio
import copy
import hashlib
import logging

from app.services.agent_memory import save_memory, load_memory, clear_memory
from app.services.agent import graph
from app.services.rag import process_document, hybrid_search, UPLOAD_DIR, delete_stale_versions
from app.schemas.ai import ChatRequest, ChatResponse, SummarizeResponse, SummarizeRequest, AgentRequest, AgentResponse
from app.services.llm import get_llm_client
from app.services.chat_history import get_history, add_to_history, clear_history
from app.services.document_registry import document_status, begin_indexing, mark_indexed
from app.core.dependencies import get_current_user
from app.database import get_db
from app.models import User, DocumentMeta
from app.core.config import settings

router = APIRouter(prefix="/ai", tags=["AI"])

logger = logging.getLogger(__name__)

MAX_FILE_SIZE = 5 * 1024 * 1024 # 5MB

def _build_messages(username: str, request: ChatRequest) -> list:
    """构建完整消息列表 (含历史) """
    messages = [{"role": "system", "content": "你是一个技术博客助手"}]

    if request.use_history:
        if request.clear_history:
            clear_history(username)
        else:
            messages.extend(get_history(username))

    for m in request.messages:
        messages.append({"role": m.role, "content": m.content})

    return messages

def _next_or_none(iterator):
    """
    在线程内吞掉StopIteration, 返回None作为流结束标记
    原因: StopIteration跨线程边界回到协程会被PEP 479转成RuntimeError, 无法被except捕获
    """
    return next(iterator, None)

@router.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest, current_user: User = Depends(get_current_user)):
    """非流式对话接口 (支持历史记录, 自动识别当前登录用户) """
    client = get_llm_client()
    model = request.model or settings.LLM_MODEL
    messages = _build_messages(current_user.username, request)

    try:
        # 同步LLM调用(10~30秒)放线程池, 避免阻塞事件循环
        response = await run_in_threadpool(
            lambda: client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
            )
        )

        content = response.choices[0].message.content

        if request.use_history:
            for m in request.messages:
                add_to_history(current_user.username, m.role, m.content)
            add_to_history(current_user.username, "assistant", content)

        return ChatResponse(
            content=content,
            model=model,
            usage=response.usage.model_dump() if response.usage else None
        )

    except APITimeoutError:
        raise HTTPException(status_code=504, detail="LLM请求超时")
    except APIError as e:
        raise HTTPException(status_code=502, detail=f"LLM服务错误: {e}")
    except Exception:
        raise HTTPException(status_code=500, detail="服务暂不可用")

async def _stream_generator(
        client, model, messages,
        temperature, max_tokens, username,
        request_messages, use_history
):
    """流式生成器"""
    content_parts = []

    try:
        # 建立流式连接本身是同步阻塞调用, 放线程池避免卡死事件循环
        stream = await run_in_threadpool(
            lambda: client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=True,
            )
        )

        it = iter(stream)
        while True:

            # 同步迭代: next()阻塞等LLM吐chunk, 放线程池执行,事件循环可调度其他请求
            chunk = await run_in_threadpool(_next_or_none, it)
            if chunk is None:
                break

            if chunk.choices[0].delta.content:
                part = chunk.choices[0].delta.content
                content_parts.append(part)
                yield f"data: {part}\n\n"
        yield "data: [DONE]\n\n"

        if use_history:
            for m in request_messages:
                add_to_history(username, m.role, m.content)
            add_to_history(username, "assistant", "".join(content_parts))

    except Exception as e:
        yield f"data: [ERROR] {str(e)}\n\n"

@router.post("/chat/stream")
async def chat_stream(request: ChatRequest, current_user: User = Depends(get_current_user)):
    """流式对话接口 (SSE, 支持历史记录, 自动识别当前登录用户) """
    client = get_llm_client()
    model = request.model or settings.LLM_MODEL
    message = _build_messages(current_user.username, request)

    return StreamingResponse(
        _stream_generator(
            client, model, message,
            request.temperature, request.max_tokens,
            current_user.username, request.messages, request.use_history
        ),
        media_type="text/event-stream",
    )

def _extract_keywords(text: str) -> set:
    """简单关键次提取: 英文单词, 中文词语(2字以上), 数字"""
    english = set(re.findall(r'[a-zA-Z]{2,}', text.lower()))
    chinese = set(re.findall(r'[\u4e00-\u9fa5]{2,4}', text))
    numbers = set(re.findall(r'\d+', text))
    return english | chinese | numbers

def _check_hallucination(summary: str, original: str, threshold: float = 0.5) -> dict:
    """检查摘要是否存在幻觉"""
    summary_kw = _extract_keywords(summary)
    original_kw = _extract_keywords(original)

    if not summary_kw:
        return {"has_hallucination": False, "ratio": 1.0}

    matched = summary_kw & original_kw
    ratio = len(matched) / len(summary_kw) if summary_kw else 1.0

    return {
        "has_hallucination": ratio < threshold,
        "ratio": round(ratio, 2),
        "matched_count": len(matched),
        "total_count": len(summary_kw),
    }

@router.post("/summarize", response_model=SummarizeResponse)
async def summarize_article(request: SummarizeRequest):
    """文章智能摘要 (结构化JSON输出 + 幻觉后处理) """
    client = get_llm_client()
    model = settings.LLM_MODEL

    system_prompt = f"""你是一个技术文章摘要助手。请为以下文章生成摘要、关键词和推荐分类。
要求：
1. 摘要长度不超过{request.max_length}字
2. 关键词3-5个
3. 推荐分类从以下中选择：前端、后端、数据库、DevOps、AI、其他
4. 摘要必须基于原文内容, 不要添加原文未提及的信息

请严格按照以下JSON格式输出，不要输出其他内容：
{{
    "title": "文章标题",
    "summary": "摘要内容",
    "keywords": ["关键词1", "关键词2"],
    "category": "推荐分类"
}}"""

    user_prompt = f"标题: {request.title}\n\n正文: {request.content}"

    try:
        # 同步LLM调用放线程池, 不阻塞事件循环
        response = await run_in_threadpool(
            lambda: client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.3,
                max_tokens=1000,
            )
        )

        result = json.loads(response.choices[0].message.content)

        check = _check_hallucination(result.get("summary", ""), request.content)
        if check["has_hallucination"]:
            result["hallucination_warning"] = (
                f"摘要可能包含原文未提及内容 (关键次匹配度{check['ratio']}) "
            )

        return SummarizeResponse(**result)

    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="LLM返回格式错误")
    except APITimeoutError:
        raise HTTPException(status_code=504, detail="LLM请求超时")
    except APIError as e:
        raise HTTPException(status_code=502, detail=f"LLM服务错误: {e}")
    except Exception as e:
        print(f"❌ 接口报错详情: {e}")
        traceback.print_exc()
    raise HTTPException(status_code=500, detail="服务暂不可用")

@router.post("/upload")
async def upload_document(
        file: UploadFile = File(...),
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
):
    """上传文档到知识库 (支持 txt/md, 限制5MB) """
    # 限制文件类型# 限制文件类型 (filename客户端可控: 先判空防500, 再拒绝路径穿越, 最后验扩展名)
    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    # 防御路径穿越: 文件名含路径分隔符或..时直接拒绝(存储名虽由服务端生成, 仍按最小信任原则校验)
    if "/" in file.filename or "\\" in file.filename or ".." in file.filename:
        raise HTTPException(status_code=400, detail="文件名不合法")

    if not file.filename.endswith((".txt", ".md")):
        raise HTTPException(status_code=400, detail="仅支持 .txt 和 .md 文件")

    # 限制文件大小
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="文件大小超过5MB限制")

    # 内容兜底校验: 知识库按文本处理, 二进制文件改名.txt无法通过UTF-8解码
    # (扩展名可伪造, 但内容无法伪装成合法文本)
    try:
        content.decode("utf-8")
    except UnicodeError:
        raise HTTPException(status_code=400, detail="文件内容必须是UTF-8编码的文本")

    content_hash = hashlib.sha256(content).hexdigest()
    verdict = document_status(file.filename, content_hash, db)

    if verdict["status"] == "unchanged":
        raise HTTPException(status_code=409, detail=f"文件内容未变化，无需上传，filename: {file.filename}")
    if verdict["status"] == "busy":
        raise HTTPException(status_code=409, detail=f"文件正在处理，请稍后再试，filename: {file.filename}")
    if verdict["status"] == "conflict":
        raise HTTPException(status_code=409, detail=f"该内容已存在于文件 {verdict['owner']}，请直接修改那一份")

    # 开启文档记录
    try:
        row = begin_indexing(verdict, db, file.filename, content_hash, content, current_user.id)
        doc_id = row["id"]
        old_hash = row["old_hash"]
    except IntegrityError:
        db.rollback()  # 并发：别人刚插了同名/同内容
        raise HTTPException(409, "该文件或内容刚被其他请求写入，请稍后重试")
    except Exception:
        db.rollback()
        raise HTTPException(500, "创建文档记录失败")

    # 保存文件
    ext = os.path.splitext(file.filename)[1].lower()
    file_path = os.path.join(UPLOAD_DIR, f"{doc_id}{ext}")
    with open(file_path, "wb") as f:
        f.write(content)

    # 处理文档 (切分+Embedding+存储)
    try:
        chunk_count = await run_in_threadpool(
            process_document, file_path, content_hash, str(doc_id), file.filename
        )
        await run_in_threadpool(delete_stale_versions, str(doc_id), content_hash)
    except Exception as e:
        try:
            await run_in_threadpool(delete_stale_versions, str(doc_id), old_hash)  # insert 时是 ""
        except Exception:
            logger.warning("向量库补偿清理失败 doc_id=%s", doc_id, exc_info=True)

        if verdict["status"] == "update":
            # 旧版本完好：状态回落即可
            db.query(DocumentMeta).filter(DocumentMeta.id == doc_id).update({"status": "indexed"})
        else:
            # 新建失败：这一行不该存在，删掉，下次重新走 insert
            db.query(DocumentMeta).filter(DocumentMeta.id == doc_id).delete()
            try:
                os.remove(file_path)
            except OSError:
                pass
        db.commit()
        raise HTTPException(500, f"文档处理失败: {e}")

    # 保存文档状态
    try:
        mark_indexed(doc_id, content_hash, content, chunk_count, db)
    except Exception:
        db.rollback()
        db.query(DocumentMeta).filter(DocumentMeta.id == doc_id).update({"status": "failed"})
        db.commit()
        raise HTTPException(500, "保存文档状态失败")

    return {
        "message": "上传成功",
        "filename": file.filename,
        "chunks": chunk_count,
    }

@router.post("/ask")
async def ask_knowledge(
        request: ChatRequest,
        current_user: User = Depends(get_current_user)
):
    """
    基于知识库问答（Hybrid Search），无相关文档时降级为直接LLM回答
    返回结果增加source溯源
    """
    # 消息非空由Pydantic校验保证(messages必填, 空列表触发422), 无需重复检查
    # 获取用户最后一条问题
    query = request.messages[-1].content

    # 混合检索
    try:
        results = hybrid_search(query, k=3)
    except Exception:
        raise HTTPException(status_code=500, detail="知识库检索失败")

    # 构造 RAG Prompt (增加source标注)
    if results:
        contexts = []
        sources = []
        for r in results:
            contexts.append(r["content"])
            sources.append(r["source"])

        context_text = "\n\n".join([f"[来自 {s}]\n{c}" for c, s in zip(contexts, sources)])

        prompt = f"""基于以下文档片段回答问题：
    
        {context_text}
    
        问题：{query}
        请用中文简洁回答，如果文档中没有相关信息，请明确说明。"""
    else:
        # 降级: 直接问LLM, 不强制404
        prompt = query
        logger.warning("无相关文档，降级为直接问LLM")

    # 调用 LLM
    client = get_llm_client()
    model = request.model or settings.LLM_MODEL

    try:
        # 同步LLM调用放线程池, 不阻塞事件循环
        response = await run_in_threadpool(
            lambda: client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "你是一个知识库问答助手"},
                    {"role": "user", "content": prompt},
                ],
                temperature=request.temperature,
                max_tokens=request.max_tokens,
            )
        )

        return ChatResponse(
            content=response.choices[0].message.content,
            model=model,
            usage=response.usage.model_dump() if response.usage else None,
        )

    except APITimeoutError:
        raise HTTPException(status_code=504, detail="LLM请求超时")
    except APIError as e:
        raise HTTPException(status_code=502, detail=f"LLM服务错误: {e}")
    except Exception as e:
        print(e)
        raise HTTPException(status_code=500, detail="服务暂不可用")

@router.post("/agent", response_model=AgentResponse)
async def agent_chat(
        request: AgentRequest,
        current_user: User = Depends(get_current_user)
):
    """
    Agent 智能体对话接口（支持记忆持久化 + 最大迭代限制 + 整体超时）
    - 传 thread_id 自动关联历史对话
    - 传 clear_memory=true 清空历史
    """
    model = request.model or settings.LLM_MODEL

    # 构建消息列表
    messages = []
    history = []

    if request.thread_id:
        if request.clear_memory:
            clear_memory(current_user.id, request.thread_id)
        else:
            history = load_memory(current_user.id, request.thread_id)
            messages.extend(history)

    # 添加本次消息
    for m in request.messages:
        messages.append({"role": m.role, "content": m.content})

    try:
        # 运行 Agent, 整体超时控制: 60秒
        result = await asyncio.wait_for(
            run_in_threadpool(
                lambda: graph.invoke({
                    "messages": messages,
                    "iteration_count": 0,
                    "model": model,
                    "temperature": request.temperature,
                })
            ),
            timeout=60.0
        )
        final_msg = result["messages"][-1]
        content = final_msg.content if hasattr(final_msg, "content") else str(final_msg)

        # 保存完整对话到 Redis
        if request.thread_id:
            new_msgs = result["messages"][len(history):]
            save_memory(current_user.id, request.thread_id, new_msgs)

        return AgentResponse(
            content=content,
            model=model,
        )

    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Agent执行超时, 请简化问题后重试")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Agent 执行失败: {e}")

def _sse(data: str) -> str:
    lines = data.splitlines() or [""]
    return "".join(f"data: {line}\n" for line in lines) + "\n"

@router.post("/agent/stream")
async def agent_chat_stream(
        request: AgentRequest,
        current_user: User = Depends(get_current_user)
):
    """
    Agent 智能体对话接口（SSE 流式，支持记忆持久化）
    """

    # 构建消息列表 (同非流式)
    messages = []
    history = []

    if request.thread_id:
        if request.clear_memory:
            clear_memory(current_user.id, request.thread_id)
        else:
            history = load_memory(current_user.id, request.thread_id)
            messages.extend(history)

    for m in request.messages:
        messages.append({"role": m.role, "content": m.content})

    async def _stream():
        # 深拷贝消息列表, 避免引用赋值意外修改原始状态
        all_messages = copy.deepcopy(list(messages)) # 复制一份用于保存

        event_iter = iter(graph.stream({"messages": messages}, stream_mode=["messages", "values"]))
        while True:
            item = await run_in_threadpool(_next_or_none, event_iter)
            if item is None:
                break

            mode, data = item

            # 完整状态快照: 只用来更新记忆, 不推给前端
            if mode == "values":
                all_messages = copy.deepcopy(data["messages"])
                continue

            # mode == "messages": data 是 (chunk, metadata)
            chunk, metadata = data

            # 工具结果: 不推正文, 给个简短状态即可
            if isinstance(chunk, ToolMessage):
                preview = (chunk.content or "")[:80]
                yield _sse(f"[工具结果] {preview}")
                continue

            # LLM token 片段
            if isinstance(chunk, AIMessageChunk):
                # 带 tool_calls → LLM 正在决定调工具 (arguments 是分片累积的, 只在有 name 时推一次)
                if chunk.tool_calls:
                    for tc in chunk.tool_calls:
                        if tc.get("name"):
                            yield _sse(f"[调用工具] {tc['name']}({tc.get('args', '')})")
                    continue
                # 纯文本 token
                if chunk.content:
                    yield _sse(chunk.content)
                continue

            # 兜底
            if getattr(chunk, "content", None):
                yield _sse(chunk.content)

        yield "data: [DONE]\n\n"

        # 保存到 Redis
        if request.thread_id:
            new_msgs = all_messages[len(history):]
            save_memory(current_user.id, request.thread_id, new_msgs)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
    )