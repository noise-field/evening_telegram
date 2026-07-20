"""OpenAI-compatible LLM client and token tracking.

Exposes a single entry point, :meth:`LLMClient.complete_json`, which always
returns a validated Pydantic model. The request path (plain JSON mode, a JSON
Schema via ``response_format``, or the SDK native parse helper) is selected by
``config.output_mode`` — callers never see the difference.
"""

import json
import re
from typing import Any, Type, TypeVar

import structlog
from openai import AsyncOpenAI
from pydantic import BaseModel

from .config import LLMConfig

logger = structlog.get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


class TokenTracker:
    """Accumulate token usage across all LLM calls."""

    def __init__(self) -> None:
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0

    def record(self, response: Any) -> None:
        """Record usage from an LLM API response."""
        if getattr(response, "usage", None):
            self.prompt_tokens += response.usage.prompt_tokens
            self.completion_tokens += response.usage.completion_tokens
            self.calls += 1
            logger.debug(
                "Recorded token usage",
                prompt_tokens=response.usage.prompt_tokens,
                completion_tokens=response.usage.completion_tokens,
            )

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "api_calls": self.calls,
        }


def _json_schema_response_format(schema: Type[BaseModel]) -> dict[str, Any]:
    """Build a ``response_format`` payload carrying ``schema`` as a JSON Schema."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema.__name__,
            "schema": schema.model_json_schema(),
        },
    }


def _clean_json_content(content: str) -> str:
    """Strip ``<think>`` reasoning tags and markdown code fences from a response."""
    if "<think>" in content and "</think>" in content:
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
    content = content.strip()

    if content.startswith("```json"):
        content = content[7:]
    elif content.startswith("```"):
        content = content[3:]
    if content.endswith("```"):
        content = content[:-3]

    return content.strip()


class LLMClient:
    """Thin OpenAI-compatible client returning validated Pydantic models."""

    def __init__(self, config: LLMConfig, token_tracker: TokenTracker):
        self.config = config
        self.token_tracker = token_tracker
        self.client = AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout,
        )

    async def complete_json(self, messages: list[dict[str, str]], schema: Type[T]) -> T:
        """Make a chat completion and return a validated instance of ``schema``.

        The request is shaped by ``config.output_mode``, which decides what
        ``response_format`` (if any) is sent:
        ``none`` (nothing), ``json_object`` (``{"type": "json_object"}``),
        ``json_schema`` (a JSON Schema), or ``parse`` (SDK native parse helper).
        All modes validate the reply against ``schema``.
        """
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        # Forward any extra configured params (top_p, seed, reasoning_effort, ...);
        # these win over the defaults above.
        kwargs.update(self.config.params)

        mode = self.config.output_mode
        if mode == "parse":
            return await self._complete_parse(kwargs, schema)
        if mode == "json_schema":
            response_format = _json_schema_response_format(schema)
        elif mode == "json_object":
            response_format = {"type": "json_object"}
        else:  # "none"
            response_format = None
        return await self._complete_create(kwargs, schema, response_format)

    async def _complete_create(
        self, kwargs: dict[str, Any], schema: Type[T], response_format: dict[str, Any] | None
    ) -> T:
        """Call chat.completions.create (optionally with ``response_format``) and validate."""
        if response_format is not None:
            kwargs = {**kwargs, "response_format": response_format}

        try:
            response = await self.client.chat.completions.create(**kwargs)
            self.token_tracker.record(response)
        except Exception as e:
            logger.error("LLM API error", error=str(e), error_type=type(e).__name__)
            raise

        content = response.choices[0].message.content
        if content is None:
            raise ValueError("Empty response from LLM")
        return self._parse(content, schema)

    async def _complete_parse(self, kwargs: dict[str, Any], schema: Type[T]) -> T:
        """Use the native SDK parse helper, falling back to manual parsing."""
        try:
            response = await self.client.beta.chat.completions.parse(
                **kwargs, response_format=schema
            )
            self.token_tracker.record(response)

            parsed = response.choices[0].message.parsed
            if parsed is not None:
                return parsed

            # Some providers (e.g. Fireworks) still emit thinking tags and leave
            # ``parsed`` empty even with structured output — parse manually.
            content = response.choices[0].message.content
            if not content:
                raise ValueError("Empty parsed response from LLM")
            logger.warning("Structured output returned None, falling back to manual parsing")
            return self._parse(content, schema)
        except Exception as e:
            logger.error("Structured output API error", error=str(e), error_type=type(e).__name__)
            raise

    @staticmethod
    def _parse(content: str, schema: Type[T]) -> T:
        """Clean, JSON-decode and validate raw content against ``schema``."""
        content = _clean_json_content(content)
        try:
            return schema.model_validate(json.loads(content))
        except json.JSONDecodeError as e:
            logger.error(
                "Failed to parse JSON response", content_preview=content[:200], error=str(e)
            )
            raise ValueError(f"Invalid JSON response from LLM: {e}")
        except Exception as e:
            logger.error(
                "Response does not match schema", error=str(e), response_preview=content[:200]
            )
            raise ValueError(f"Response does not match expected schema: {e}")
