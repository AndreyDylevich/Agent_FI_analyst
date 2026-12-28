"""Повторы и кэш модели — без сети."""

import pytest

from agent.extract import llm


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(llm, "PAUSES", (0, 0))
    return object.__new__(llm.GigaChatProvider)


def test_busy_channel_is_retried_and_answer_cached(provider, monkeypatch):
    calls = []

    def ask(*args):
        calls.append(1)
        if len(calls) == 1:
            raise llm.LLMError("429")
        return llm.Answer({"rows": []}, 7)

    monkeypatch.setattr(provider, "_ask", ask)
    assert provider.ask_json("s", "t", {}).tokens == 7
    assert provider.ask_json("s", "t", {}).tokens == 0   # из кэша
    assert len(calls) == 2


def test_permanent_failure_is_raised_and_not_cached(provider, monkeypatch, tmp_path):
    def ask(*args):
        raise llm.LLMError("нет связи")
    monkeypatch.setattr(provider, "_ask", ask)
    with pytest.raises(llm.LLMError):
        provider.ask_json("s", "t", {})
    assert not list(tmp_path.iterdir())
