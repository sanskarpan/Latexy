# Platform LLM outage and OpenRouter move (2026-12-09)

## Incident

The `latexy-llm-override` Modal secret pointed the platform LLM at
`OPENAI_MODEL=gpt-6-luna` on `https://api.openai.com/v1` with an OpenAI
service-account key. Every platform-key request returned:

```json
{
  "error": {
    "message": "You have no credits remaining. Add credits to continue using the API ...",
    "type": "insufficient_quota",
    "code": "credit_balance_exhausted"
  }
}
```

Impact: document conversion (`/formats/upload` → `document_conversion`),
`/ai/bullet-variants`, `/ai/document-assistant`, and other platform-key AI
features returned terminal failures. A TXT upload was accepted (HTTP 200) and
then failed in `document_conversion` with the provider 429; the worker
refunded the `ai_assists` quota and released ownership. The job reached a
terminal state in roughly 17 seconds, so this is a provider outage rather
than the indefinite conversion hang tracked by #1863.

## Model benchmark

The production prompt builder and the real LuaLaTeX sandbox were used for
two synthetic resumes. Cost is the measured provider charge for one
conversion, not list price.

| Model | First sample | Second sample | Cost / conversion | Latency | Notes |
|---|---|---:|---:|---:|---|
| `deepseek/deepseek-v4.1-flash-1017` | valid, compiled | valid, compiled | $0.000169 | 10.4 s / 15.2 s | Cheapest; 60+ OpenRouter endpoints with mixed fp4/fp8 quantization and data policies. |
| `openai/gpt-6-luna` | valid, compiled | valid, compiled | $0.000608 | 7.7 s / 8.5 s | Reputable OpenAI/Google/Bedrock/Azure endpoints; same family as the previous model. |
| `google/gemini-2.5-flash-lite` | marker-valid, **compile failed** | not run | $0.000364 | 4.8 s | Emitted invalid `\titlesec` usage; the current validator only checks document markers, so it would have shipped a broken PDF. |
| `qwen/qwen3.7-flash` | empty/invalid | not run | $0.000562 | 37.7 s | Returned no LaTeX in the harness. |
| `z-ai/glm-5.3-flash` | empty/invalid | not run | $0.000792 | 16.3 s | Returned no LaTeX in the harness. |

Both resumes included LaTeX-special characters (`100%`, `$5M`, `C++`, `R&D`,
accented names) and one included an embedded prompt-injection line. The two
selected models escaped the content and ignored the injection. Both outputs
compiled to PDFs through the production LuaLaTeX sandbox.

DeepSeek V4.1 Flash is the absolute cheapest option, but OpenRouter routes it
to dozens of third-party endpoints with different quantization and data
policies. Pinning a reputable provider would erase most of its price
advantage. GPT-6 Luna through OpenRouter is slightly more expensive per
conversion but routes only to OpenAI, Google, Amazon Bedrock, and Azure, and
keeps the same model family the product was already using.

## Decision

- Live path: point the already-bound `latexy-llm-override` secret at OpenRouter
  (`https://openrouter.ai/api/v1`) with `openai/gpt-6-luna` and restart the API
  container. OpenRouter accepts the app's existing `max_tokens`/temperature
  contract for this model, so no Modal code deploy was needed.
- GPT-6 Luna costs $0.10/$0.50 per 1M versus Gemini 3.1 Flash Lite at
  $0.25/$1.50. It passed 5/5 deep-ATS JSON runs, both conversion compiles, and
  the live bullet/document/conversion/ATS checks.
- DeepSeek V4 Flash/4.1 and Claude Haiku 5.5 consumed the 2000-token ATS
  budget with reasoning and were rejected. Gemini 3.1 Flash Lite was the
  reliable interim model but not the cost target. GPT-OSS-120B was 4/5;
  Ling 3.0, GPT-OSS-20B, Mistral Small 3.2 and Gemma 4 26B were reliable but
  lower quality.
- The provider-prefix fix remains useful for direct OpenAI/Azure GPT-6 routes
  and OpenRouter BYOK GPT-6 ids, but it is not required for the live
  OpenRouter path.

## Follow-up gates

1. Live verification is complete: `/ai/bullet-variants` 200,
   `/ai/document-assistant` 200, a TXT conversion completed with 683 tokens,
   and deep ATS completed with 815 tokens.
2. Keep the provider-prefix fix and `latexy-openrouter` as forward
   compatibility for direct GPT-6 and BYOK routes.
3. Record the incident and the OpenRouter change in the audit change log.
