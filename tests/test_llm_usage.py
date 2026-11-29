"""DeepSeek's automatic prefix cache reports its effect in `usage`; the backend must keep it
visible so cache efficiency can be checked from traces instead of guessed."""

import time

import httpx

from twin.llm.api_backends import OpenAICompatAPI
from twin.llm.base import LLMError
from twin.llm.fallback import FallbackLLM
from twin.llm.usage import MeteredLLM, format_usage
from twin.memory.store import Store


def response(usage=None):
    class Response:
        status_code = 200
        text = ""

        def json(self):
            body = {"choices": [{"message": {"content": "hi"}}]}
            if usage is not None:
                body["usage"] = usage
            return body

    return Response()


async def test_openai_compat_records_prompt_cache_usage(monkeypatch):
    seen = {}

    async def post(self, url, json=None, headers=None):
        seen.update(url=url, body=json, headers=headers)
        return response({"prompt_tokens": 1200, "completion_tokens": 8,
                         "prompt_cache_hit_tokens": 1024, "prompt_cache_miss_tokens": 176})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    api = OpenAICompatAPI("https://api.deepseek.com", "k", "deepseek-flash")
    message = await api.chat([{"role": "user", "content": "hi"}])
    assert message["content"] == "hi"
    assert seen["url"] == "https://api.deepseek.com/chat/completions"
    assert seen["body"]["model"] == "deepseek-flash"
    assert api.last_usage == {"prompt_tokens": 1200, "completion_tokens": 8,
                              "cache_hit_tokens": 1024, "cache_miss_tokens": 176}


async def test_openai_compat_usage_does_not_leak_into_the_next_call(monkeypatch):
    usages = [{"prompt_tokens": 10, "prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 2}, None]

    async def post(self, url, json=None, headers=None):
        return response(usages.pop(0))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    api = OpenAICompatAPI("https://api.deepseek.com", "k", "deepseek-flash")
    await api.chat([{"role": "user", "content": "hi"}])
    assert api.last_usage["cache_hit_tokens"] == 8
    await api.chat([{"role": "user", "content": "again"}])
    assert api.last_usage["cache_hit_tokens"] is None      # reset, not the previous call's numbers


class FakeLLM:
    def __init__(self, name, usage=None, fail=False):
        self.name, self.last_usage, self.fail, self.calls = name, usage or {}, fail, 0

    async def complete(self, system, prompt):
        self.calls += 1
        if self.fail:
            raise LLMError("usage limit")
        return "ok"


async def test_metered_llm_records_per_answering_api(tmp_path):
    store = Store(tmp_path / "u.sqlite")
    inner = FakeLLM("deepseek:deepseek-flash",
                    {"prompt_tokens": 100, "completion_tokens": 7,
                     "cache_hit_tokens": 80, "cache_miss_tokens": 20})
    metered = MeteredLLM(inner, store, kind="focus")
    await metered.complete("sys", "hi")
    rows = store.usage_summary(time.time() - 60)
    assert len(rows) == 1
    row = rows[0]
    assert (row["provider"], row["model"], row["calls"]) == ("deepseek", "deepseek-flash", 1)
    assert (row["prompt"], row["hit"], row["miss"], row["completion"]) == (100, 80, 20, 7)
    text = format_usage(rows, time.time() - 86400)
    assert "deepseek/deepseek-flash" in text and "80%" in text
    store.db.close()


async def test_fallback_reports_the_backend_that_answered():
    primary = FakeLLM("codex_cli:gpt-5.6-luna", fail=True)
    fallback = FakeLLM("deepseek:deepseek-flash",
                       {"prompt_tokens": 10, "completion_tokens": 2,
                        "cache_hit_tokens": 8, "cache_miss_tokens": 2})
    chain = FallbackLLM([primary, fallback])
    assert await chain.complete("sys", "hi") == "ok"
    assert chain.last_used == "deepseek:deepseek-flash"
    assert chain.last_usage["cache_hit_tokens"] == 8
