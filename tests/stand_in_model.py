"""A stand-in for the language model, at the edge where a request leaves the process.

The addresses, keys and bodies are the real ones, so a provider that is asked
in a wrong way gets no answer here either.
"""

import json

import httpx
import pytest

KEYS = {
    "OPENAI_API_KEY": "openai-key",
    "XAI_API_KEY": "xai-key",
    "ANTHROPIC_API_KEY": "anthropic-key",
    "GOOGLE_API_KEY": "google-key",
}


class Model:
    """*answer* takes the prompt and gives a text, JSON data, or an HTTP status that refuses."""

    google_model = "gemini-3.6-flash"

    def __init__(self):
        self.asked: list[httpx.Request] = []
        self.prompts: list[str] = []
        self.answer = lambda prompt: {}

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)  # Such as the robots.txt of a site
        self.asked.append(request)
        body = json.loads(request.content)
        given = {
            ("api.openai.com", "/v1/chat/completions"): request.headers.get("authorization") == "Bearer openai-key",
            ("api.x.ai", "/v1/chat/completions"): request.headers.get("authorization") == "Bearer xai-key",
            ("localhost", "/v1/chat/completions"): "authorization" not in request.headers,
            ("ollama.com", "/v1/chat/completions"): request.headers.get("authorization") == "Bearer ollama-key",
            ("api.anthropic.com", "/v1/messages"): request.headers.get("x-api-key") == "anthropic-key",
            ("generativelanguage.googleapis.com", f"/v1beta/models/{self.google_model}:generateContent"): (
                request.headers.get("x-goog-api-key") == "google-key"
            ),
        }.get((request.url.host, request.url.path))
        if given is None:
            return httpx.Response(404)
        if not given:
            return httpx.Response(401)
        google = "contents" in body
        prompt = body["contents"][0]["parts"][0]["text"] if google else body["messages"][-1]["content"]
        self.prompts.append(prompt)
        answer = self.answer(prompt)
        if isinstance(answer, int):
            return httpx.Response(answer)
        text = answer if isinstance(answer, str) else json.dumps(answer)
        if google:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})
        if "max_tokens" in body:  # Anthropic, which thinks first
            content = [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": text}]
            return httpx.Response(200, json={"content": content})
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


@pytest.fixture
def model(monkeypatch):
    found = Model()

    async def handle(transport, request):
        await request.aread()
        return found.respond(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    return found
