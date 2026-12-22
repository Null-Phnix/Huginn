"""
Tests for the extracted huginn.llm module.

Verifies the LLM provider config and summarize_text() helper are importable
from both huginn.llm (new canonical location) and huginn.api (back-compat
re-export) so existing callers don't break.
"""

import httpx
import pytest

from huginn.errors import HuginnRuntimeError
from huginn.llm import (
    _LLM_PROVIDER_CONFIG,  # back-compat alias
    LLM_PROVIDER_CONFIG,
    ask_model,
    summarize_text,
)


class TestLLMProviderConfig:
    """LLM_PROVIDER_CONFIG has all 5 supported providers."""

    def test_all_providers_present(self):
        """All 5 providers (openai, xai, ollama, anthropic, google) are configured."""
        expected = {"openai", "xai", "ollama", "anthropic", "google"}
        assert set(LLM_PROVIDER_CONFIG.keys()) == expected

    def test_each_provider_has_required_keys(self):
        """Each provider has base_url, key_env, default_model."""
        for name, cfg in LLM_PROVIDER_CONFIG.items():
            assert "base_url" in cfg, f"{name} missing base_url"
            assert "key_env" in cfg, f"{name} missing key_env"
            assert "default_model" in cfg, f"{name} missing default_model"

    def test_back_compat_alias_matches_canonical(self):
        """_LLM_PROVIDER_CONFIG is the same dict as LLM_PROVIDER_CONFIG."""
        assert _LLM_PROVIDER_CONFIG is LLM_PROVIDER_CONFIG


class TestSummarizeTextAPI:
    """summarize_text() has the right signature and best-effort behavior."""

    @pytest.mark.asyncio
    async def test_summarize_text_returns_none_for_short_text(self):
        """Text shorter than 20 chars returns None (no point summarizing)."""
        result = await summarize_text("hi")
        assert result is None

    @pytest.mark.asyncio
    async def test_summarize_text_returns_none_for_empty_text(self):
        """Empty text returns None."""
        result = await summarize_text("")
        assert result is None

    @pytest.mark.asyncio
    async def test_summarize_text_returns_none_without_api_key(self, monkeypatch):
        """Without an API key, returns None (best-effort, not an error)."""
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY", "OLLAMA_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        result = await summarize_text("This is a long enough text to be worth summarizing.")
        assert result is None

    @pytest.mark.asyncio
    async def test_summarize_text_raises_keeps_silent(self, monkeypatch):
        """If the LLM API raises, summarize_text returns None (best-effort, never raises)."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-abc")

        from huginn import llm as llm_module

        def erroring_client(*args, **kwargs):
            raise RuntimeError("API server down")

        monkeypatch.setattr(llm_module.httpx, "AsyncClient", erroring_client)

        # Should not raise — function catches all exceptions
        result = await summarize_text("Long enough text that would normally call the API.")
        assert result is None


class TestBackCompatReExports:
    """huginn.api re-exports the LLM helpers for back-compat."""

    def test_huginn_api_re_exports_provider_config(self):
        """huginn.api.LLM_PROVIDER_CONFIG and _LLM_PROVIDER_CONFIG both exist."""
        from huginn import api
        assert hasattr(api, "LLM_PROVIDER_CONFIG")
        assert hasattr(api, "_LLM_PROVIDER_CONFIG")
        assert api.LLM_PROVIDER_CONFIG is LLM_PROVIDER_CONFIG

    def test_huginn_api_re_exports_summarize_text(self):
        """huginn.api.summarize_text and _summarize_text both exist."""
        from huginn import api
        assert hasattr(api, "summarize_text")
        assert hasattr(api, "_summarize_text")
        assert api.summarize_text is summarize_text
        assert api._summarize_text is summarize_text


async def _answer(status_text_or_json):
    given = {"text": status_text_or_json} if isinstance(status_text_or_json, str) else {"json": status_text_or_json}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, **given))) as client:
        return await ask_model("Hello", client=client)


@pytest.mark.parametrize("answer", ["<html>Sign in</html>", [], ["x"], {"choices": ["x"]}, {"choices": {"a": 1}}, {"choices": [{"message": {"content": 5}}]}])
async def test_answer_of_another_shape_is_an_error_that_names_the_model(monkeypatch, answer):
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    with pytest.raises(HuginnRuntimeError, match="of 'openai' gave an answer"):
        await _answer(answer)


async def test_answer_in_parts_is_put_together(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    parts = [{"type": "text", "text": "Cats "}, {"type": "text", "text": "purr"}]
    assert await _answer({"choices": [{"message": {"content": parts}}]}) == "Cats purr"
