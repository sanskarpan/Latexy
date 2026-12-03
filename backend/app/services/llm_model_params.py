"""Provider request parameters that vary by OpenAI model family."""

from __future__ import annotations

from typing import Any


def completion_parameter_kwargs(
    model: str, *, max_tokens: int, temperature: float
) -> dict[str, Any]:
    """Return token/temperature kwargs accepted by the selected model.

    GPT-6 reasoning models reject ``max_tokens`` and any non-default
    ``temperature``. Older chat models keep the historical parameters.
    """
    normalized = (model or "").strip().lower()
    if normalized.startswith("gpt-6"):
        return {"max_completion_tokens": max_tokens}
    return {"max_tokens": max_tokens, "temperature": temperature}
