"""
AI模块单元测试（fixture版 + mock外部依赖）
"""

import pytest
from unittest.mock import MagicMock, patch
from app.services.agent_memory import save_memory, load_memory
from langchain_core.messages import AIMessageChunk

class LLMRecorder:
    """记录每次 create 收到的参数, 供测试断言「接口喂了什么给 LLM」"""
    def __init__(self):
        self.calls = []

@pytest.fixture
def mock_llm(monkeypatch):
    """Mock LLM 客户端, 避免调用真实API (需要LLM响应的测试显示使用) """
    recorder = LLMRecorder()

    def mock_get_llm_client():
        client = MagicMock()

        def mock_create(*args, **kwargs):
            recorder.calls.append(kwargs)
            response = MagicMock()
            message = MagicMock()

            # 判断是否摘要请求 (JSON格式输出)
            if kwargs.get("response_format") == {"type": "json_object"}:
                message.content = '{"title":"模拟标题","summary":"测试摘要","keywords":["测试"],"category":"后端"}'
            else:
                message.content = "这是一个模拟的LLM回复"

            response.choices = [MagicMock(message=message)]
            response.usage = None
            return response

        client.chat.completions.create = mock_create
        return client

    monkeypatch.setattr("app.routers.ai.get_llm_client", mock_get_llm_client)
    return recorder

@pytest.fixture
def agent_memory_store(monkeypatch):
    """mock agent_memory 的 pipeline, 让 save/load/clear 真正落进本地 dict"""
    store = {}

    class _FakePipeline:
        def __init__(self):
            self._buf = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def watch(self, key):
            pass

        def get(self, key):
            return store.get(key)

        def multi(self):
            return self

        def setex(self, key, ttl, value):
            self._buf.append((key, value))

        def execute(self):
            for k, v in self._buf:
                store[k] = v
            self._buf = []

    import app.services.agent_memory as agent_memory
    monkeypatch.setattr(agent_memory.redis_client, "pipeline", _FakePipeline)
    monkeypatch.setattr(agent_memory.redis_client, "get", lambda key: store.get(key))
    monkeypatch.setattr(agent_memory.redis_client, "delete", lambda key: store.pop(key, None))
    return store


class TestAISummarize:
    """文章摘要接口测试"""

    def test_summarize_success(self, client, mock_llm):
        """正常摘要请求（mock LLM，不依赖真实API Key）"""
        response = client.post("/ai/summarize", json={
            "title": "FastAPI入门教程",
            "content": "FastAPI是一个现代、快速的Web框架，基于Python类型提示。它使用Starlette进行异步支持，使用Pydantic进行数据验证。",
            "max_length": 100
        })
        assert response.status_code == 200
        data = response.json()
        assert "summary" in data
        assert "keywords" in data
        assert "category" in data
        assert len(data["summary"]) <= 100

    def test_summarize_empty_content(self, client):
        """空内容应返回422（Pydantic校验阶段拦截，不走到LLM）"""
        response = client.post("/ai/summarize", json={
            "title": "测试",
            "content": "",
            "max_length": 100
        })
        assert response.status_code == 422  # Pydantic 校验失败

class TestAIChat:
    """LLM对话接口测试 (需登录) """

    def test_chat_unauthorized(self, client):
        """未登录应返回401"""
        response = client.post("/ai/chat", json={
            "messages": [{"role": "user", "content": "你好"}],
            "use_history": False
        })
        assert response.status_code == 401

    def test_chat_stream_unauthorized(self, client):
        """流式对话未登录应返回401"""
        response = client.post("/ai/chat/stream", json={
            "messages": [{"role": "user", "content": "你好"}],
            "use_history": False
        })
        assert response.status_code == 401

class TestAIRAG:
    """RAG知识库接口测试"""

    def test_ask_empty_messages(self, client, auth_headers):
        """空消息在 Pydantic 校验阶段拦截"""
        response = client.post("/ai/ask", json={"messages": []}, headers=auth_headers)
        assert response.status_code == 422

    def test_ask_falls_back_when_no_relevant_docs(self, client, auth_headers, mock_llm):
        with patch("app.routers.ai.hybrid_search", return_value=[]):
            resp = client.post("/ai/ask", json={
                "messages": [{"role": "user", "content": "1+1等于几"}],
            }, headers=auth_headers)

        assert resp.status_code == 200
        user_prompt = mock_llm.calls[0]["messages"][-1]["content"]
        assert user_prompt == "1+1等于几"
        assert "基于以下文档片段" not in user_prompt

class TestAIAgent:
    """Agent智能体接口测试 (需登录) """

    def test_agent_unauthorized(self, client):
        """未登录应返回401"""
        response = client.post("/ai/agent", json={
            "messages": [{"role": "user", "content": "现在几点"}],
            "thread_id": "test_thread"
        })
        assert response.status_code == 401

    @patch("app.routers.ai.graph.invoke")
    def test_agent_passes_model_and_temperature_to_graph(self, mock_graph_invoke, client, auth_headers):
        """测试接口是否正确将 model 和 temperature 传递给 Agent 状态"""

        mock_response = MagicMock()
        mock_response.content = "模拟的 Agent 回复"
        mock_graph_invoke.return_value = {"messages": [mock_response]}

        payload = {
            "messages": [{"role": "user", "content": "你好"}],
            "model": "gpt-4o-mini",
            "temperature": 0.85,
            "thread_id": "test_thread",
            "clear_memory": False
        }

        response = client.post("/ai/agent", json=payload, headers=auth_headers)

        assert response.status_code == 200
        called_state = mock_graph_invoke.call_args[0][0]
        assert called_state["model"] == "gpt-4o-mini"
        assert called_state["temperature"] == 0.85

    def test_same_thread_different_user_isolated(self, agent_memory_store):
        """核心隔离语义: key 里带 user_id, B 读不到 A 的记忆"""
        save_memory("userA", "t1", [{"role": "user", "content": "A 的秘密"}])

        # A 自己能读到
        assert load_memory("userA", "t1") != []
        # B 用同一个 thread_id, 读到的是空 (这才是隔离, 不是 key 长得不一样)
        assert load_memory("userB", "t1") == []
        # 顺带验证 key 确实按 user_id 区分
        assert "agent:thread:userA:t1" in agent_memory_store
        assert "agent:thread:userB:t1" not in agent_memory_store

    def test_agent_stream_sse_format_and_memory_slice(self, client, auth_headers):
        events = [
            ("values", {"messages": [{"type": "human", "content": "你好"}]}),
            ("messages", (AIMessageChunk(content="你"), {"langgraph_node": "agent"})),
            ("messages", (AIMessageChunk(content="好"), {"langgraph_node": "agent"})),
            ("messages", (AIMessageChunk(content="！"), {"langgraph_node": "agent"})),
            ("values", {"messages": [
                {"type": "human", "content": "你好"},
                {"type": "ai", "content": "你好！"},
            ]}),
        ]

        with patch("app.routers.ai.graph.stream", return_value=iter(events)), patch("app.routers.ai.save_memory") as mock_save:
            response = client.post("/ai/agent/stream", json={
                "messages": [{"role": "user", "content": "你好"}],
                "thread_id": "t1",
            }, headers=auth_headers)

        # content-type 正确
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")

        # 帧格式: token 逐帧 + [DONE] 结尾
        body = response.text
        assert "data: 你" in body
        assert "data: 好" in body
        assert "data: [DONE]" in body

        # 保存切片: 首次 history 为空 → new_msgs == 最终两条
        saved_msgs = mock_save.call_args[0][2]
        assert len(saved_msgs) == 2
        assert saved_msgs[-1]["content"] == "你好！"

