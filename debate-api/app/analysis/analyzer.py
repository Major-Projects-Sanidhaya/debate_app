import json
from typing import Any, NamedTuple, Protocol

import anthropic

from app.analysis.prompt import SYSTEM, user_prompt
from app.analysis.schema import AnalysisResult, Line, validate_result

# Thinking counts toward this too. Unused headroom costs nothing.
MAX_TOKENS = 32_000


class AnalysisError(Exception):
    """The analysis could not be produced."""


class Analysis(NamedTuple):
    result: AnalysisResult
    model: str
    usage: dict[str, Any]


class Analyzer(Protocol):
    async def analyze(self, topic: str, lines: list[Line]) -> Analysis:
        """Raises AnalysisError."""


class AnthropicAnalyzer:
    def __init__(self, api_key: str, model: str, client: Any = None):
        self._model = model
        self._client = client or anthropic.AsyncAnthropic(api_key=api_key)

    async def analyze(self, topic: str, lines: list[Line]) -> Analysis:
        try:
            async with self._client.messages.stream(
                model=self._model,
                max_tokens=MAX_TOKENS,
                system=SYSTEM,
                messages=[{"role": "user", "content": user_prompt(topic, lines)}],
                output_config={
                    "format": {
                        "type": "json_schema",
                        "schema": AnalysisResult.model_json_schema(),
                    }
                },
            ) as stream:
                message = await stream.get_final_message()
        except anthropic.APIError as exc:
            # Includes a model id that 404s: surfaced, never substituted.
            raise AnalysisError(f"{type(exc).__name__}: {exc}") from exc

        if message.stop_reason != "end_turn":
            raise AnalysisError(f"no usable output: {message.stop_reason}")
        texts = (b.text for b in reversed(message.content) if b.type == "text")  # type: ignore[union-attr]
        text = next(texts, "")
        try:
            result = validate_result(json.loads(text), lines)
        except ValueError as exc:  # includes JSON and pydantic errors
            raise AnalysisError(f"invalid output: {exc}") from exc
        usage = {
            "input_tokens": message.usage.input_tokens,
            "output_tokens": message.usage.output_tokens,
        }
        return Analysis(result, self._model, usage)
