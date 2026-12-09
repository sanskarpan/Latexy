"""Model-family request parameter contracts."""

from app.services.llm_model_params import completion_parameter_kwargs


def test_gpt6_uses_max_completion_tokens_and_default_temperature():
    kwargs = completion_parameter_kwargs(
        "gpt-6-luna", max_tokens=4000, temperature=0.7
    )

    assert kwargs == {"max_completion_tokens": 4000}
    assert "max_tokens" not in kwargs
    assert "temperature" not in kwargs


def test_gateway_prefixed_gpt6_uses_max_completion_tokens():
    kwargs = completion_parameter_kwargs(
        "openai/gpt-6-luna", max_tokens=4000, temperature=0.7
    )

    assert kwargs == {"max_completion_tokens": 4000}
    assert "max_tokens" not in kwargs
    assert "temperature" not in kwargs


def test_legacy_chat_model_keeps_max_tokens_and_temperature():
    kwargs = completion_parameter_kwargs(
        "gpt-4o-mini", max_tokens=4000, temperature=0.7
    )

    assert kwargs == {"max_tokens": 4000, "temperature": 0.7}
