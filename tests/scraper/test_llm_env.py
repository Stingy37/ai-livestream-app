"""Offline tests for pointing the shared LLM client at another OpenAI-compatible provider (e.g. OpenAI).

The first test is the guarantee: with none of the LLM_* settings present, the client builds and
calls exactly as it did before they existed.
"""

from types import SimpleNamespace

import httpx
import openai
import pytest

from models import llm_api
from models.llm_api import LumenClient, QuotaError, handle_error


def api_error(status, body=None, headers=None):
    response = httpx.Response(status, headers=headers or {}, request=httpx.Request("POST", "http://llm"))
    return openai.APIStatusError("boom", response=response, body=body)


def fake_reply(text="ok"):
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    return SimpleNamespace(usage=usage, choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def sdk(monkeypatch):
    """A fake OpenAI SDK that records how the client is built and what it is asked."""
    seen = {"init": None, "calls": []}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            seen["init"] = kwargs

            def create(**call):
                seen["calls"].append(call)
                return fake_reply()

            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.setenv("LUMEN_API_KEY", "test-key")
    for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_TOKEN_PARAM"):
        monkeypatch.delenv(name, raising=False)
    return seen


def test_defaults_are_unchanged_when_nothing_is_set(sdk):
    assert LumenClient().ask("sys", "hi", max_tokens=400) == "ok"
    assert sdk["init"]["base_url"] == llm_api.BASE_URL
    assert sdk["init"]["api_key"] == "test-key" and sdk["init"]["max_retries"] == 0
    call = sdk["calls"][0]
    assert call["model"] == llm_api.MODEL and call["max_tokens"] == 400
    assert "max_completion_tokens" not in call


def test_the_client_can_be_pointed_at_openai(sdk, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_TOKEN_PARAM", "max_completion_tokens")
    LumenClient().ask("sys", "hi", max_tokens=400)
    assert sdk["init"]["base_url"] == "https://api.openai.com/v1"
    call = sdk["calls"][0]
    assert call["model"] == "gpt-4o-mini" and call["max_completion_tokens"] == 400
    assert "max_tokens" not in call


def test_an_explicit_model_beats_the_environment(sdk, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    LumenClient(model="my-model").ask("sys", "hi")
    assert sdk["calls"][0]["model"] == "my-model"


def test_empty_values_mean_not_set(sdk, monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_TOKEN_PARAM"):
        monkeypatch.setenv(name, "")  # e.g. a blank line copied from .env.example
    LumenClient().ask("sys", "hi", max_tokens=400)
    assert sdk["init"]["base_url"] == llm_api.BASE_URL
    assert sdk["calls"][0]["model"] == llm_api.MODEL and sdk["calls"][0]["max_tokens"] == 400


def test_openais_spent_quota_error_stops_the_agent():
    body = {"error": {"message": "You exceeded your current quota", "type": "insufficient_quota", "code": "insufficient_quota"}}
    with pytest.raises(QuotaError):
        handle_error(api_error(429, body=body), 0)


def test_an_ordinary_openai_rate_limit_still_waits_and_retries():
    body = {"error": {"message": "Rate limit reached", "type": "rate_limit_exceeded", "code": "rate_limit_exceeded"}}
    assert handle_error(api_error(429, body=body), 0) == llm_api.DEFAULT_WAIT
