"""Deterministic mock provider for local development and tests."""

from pydantic import BaseModel


class MockProviderResult(BaseModel):
    """Result returned by the mock provider."""

    model: str
    content: str
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str = "stop"


async def call_mock_provider(
    model: str,
    messages: list[dict[str, str]],
) -> MockProviderResult:
    """Return a deterministic mock completion without any network or paid call."""
    resolved_model = "mock-model" if model == "auto" else model
    prompt_tokens = sum(max(1, len(m["content"].split())) for m in messages)
    content = "mock-reply: ok"
    completion_tokens = len(content.split())
    return MockProviderResult(
        model=resolved_model,
        content=content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
