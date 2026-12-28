"""OpenAI-совместимый клиент и строгий разбор JSON без реальной сети."""
import asyncio
import json

import httpx
import pytest

from llm_consolidator import ChatClient, LLMError, parse_json_object


def test_parse_json_object_accepts_only_object_and_optional_fence():
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"operation": "ADD"}\n```') == {"operation": "ADD"}
    for bad in ("", "[]", "not json", '{"a":1} лишний текст', "```\n[1,2]\n```"):
        with pytest.raises(LLMError):
            parse_json_object(bad)


def test_chat_client_sends_model_auth_and_parses_fenced_json():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '```json\n{"operation":"NOOP","confidence":0.4}\n```'}}]})

    client = ChatClient("http://llm.invalid/v1/chat/completions", "unit-model",
                        api_key="unit-key", timeout=5,
                        transport=httpx.MockTransport(handler))
    out = asyncio.run(client.chat_json([{"role": "user", "content": "привет"}]))
    assert out == {"operation": "NOOP", "confidence": 0.4}
    assert seen["auth"] == "Bearer unit-key"
    assert seen["body"]["model"] == "unit-model"
    assert seen["body"]["temperature"] == 0
    assert seen["body"]["messages"][0]["content"] == "привет"


def test_chat_client_reports_http_error_without_leaking_key_or_prompt():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"code": "rate_limit",
                                                   "message": "secret prompt echoed"}})

    client = ChatClient("http://llm.invalid/v1/chat/completions", "unit-model",
                        api_key="TOP-SECRET-UNIT-KEY", timeout=5,
                        transport=httpx.MockTransport(handler))
    with pytest.raises(LLMError) as excinfo:
        asyncio.run(client.chat_json([{"role": "user", "content": "TOP-SECRET-PROMPT"}]))
    message = str(excinfo.value)
    assert "HTTP 500" in message and "rate_limit" in message
    assert "TOP-SECRET-UNIT-KEY" not in message
    assert "TOP-SECRET-PROMPT" not in message
    assert "secret prompt echoed" not in message


def test_chat_client_rejects_empty_or_malformed_provider_answer():
    async def empty(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    async def malformed(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "не JSON"}}]})

    for handler in (empty, malformed):
        client = ChatClient("http://llm.invalid/v1/chat/completions", "m",
                            transport=httpx.MockTransport(handler))
        with pytest.raises(LLMError):
            asyncio.run(client.chat_json([{"role": "user", "content": "x"}]))
