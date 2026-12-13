"""Model calls: one place that times, retries and records them.

Every attempt is an `llm_call` event (stage, model, prompt name and version, attempt, latency,
tokens in/out, tool calls asked for, error) and feeds the agent_llm_* metrics. The model library's
own retries are off (max_retries=0) so each attempt is visible. Transient failures (rate limits,
5xx, timeouts, connection errors) are retried with exponential backoff; requests the API refuses
(auth, permission, bad request, unknown model, context too long) are not.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import BaseModel

from agent import metrics
from agent.config import Config
from agent.prompts import Prompt

PERMANENT = {
    "GoogleAuthenticationError",
    "GooglePermissionDeniedError",
    "GoogleInvalidRequestError",
    "GoogleModelNotFoundError",
    "GoogleContextOverflowError",
    "GoogleInteractionsContextOverflowError",
    "ValidationError",
    "TypeError",
    "KeyError",
    "AttributeError",
    "NotImplementedError",
}

Record = Callable[[str, dict[str, Any]], Awaitable[Any]]  # (event type, payload) -> seq
ModelFactory = Callable[[str, str], BaseChatModel]  # (stage, model name) -> chat model


class LLMFailed(Exception):
    """Every attempt failed (or a permanent error); the stage fails and escalates."""


def transient(exc: BaseException) -> bool:
    return not any(cls.__name__ in PERMANENT for cls in type(exc).__mro__)


def gemini(stage: str, model: str, config: Config) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(model=model, max_retries=0, timeout=config.llm_timeout_s)


@dataclass
class Usage:
    input: int = 0
    output: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output


def usage_of(message: BaseMessage | None) -> Usage:
    meta = getattr(message, "usage_metadata", None) or {}
    return Usage(int(meta.get("input_tokens") or 0), int(meta.get("output_tokens") or 0))


class Caller:
    """Calls one stage's model; `record` writes events for this incident."""

    def __init__(
        self,
        model: BaseChatModel,
        model_name: str,
        stage: str,
        prompt: Prompt,
        record: Record,
        config: Config,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.model, self.model_name, self.stage, self.prompt = model, model_name, stage, prompt
        self.record, self.config, self.sleep = record, config, sleep
        self.usage = Usage()

    async def _attempts(
        self, kind: str, run: Callable[[], Awaitable[Any]], raw: Callable[[Any], BaseMessage | None]
    ) -> Any:
        last: BaseException | None = None
        for attempt in range(1, self.config.llm_retries + 2):
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(run(), timeout=self.config.llm_timeout_s + 5)
            except Exception as exc:  # noqa: BLE001 - classified, recorded, retried or raised
                last = exc
                error = f"{type(exc).__name__}: {str(exc)[:1200]}"  # quota details are at the end
                metrics.LLM_ERRORS.labels(metrics.label(), self.stage, type(exc).__name__).inc()
                await self.record(
                    "llm_call",
                    self._payload(kind, attempt, started, None) | {"error": error},
                )
                if not transient(exc) or attempt > self.config.llm_retries:
                    break
                await self.sleep(self.config.llm_backoff_s * 2 ** (attempt - 1))
                continue
            message = raw(result)
            used = usage_of(message)
            self.usage.input += used.input
            self.usage.output += used.output
            metrics.LLM_TOKENS.labels(metrics.label(), self.stage, "input").inc(used.input)
            metrics.LLM_TOKENS.labels(metrics.label(), self.stage, "output").inc(used.output)
            payload = self._payload(kind, attempt, started, used)
            if isinstance(message, AIMessage) and message.tool_calls:
                payload["tool_calls"] = [c["name"] for c in message.tool_calls]
            await self.record("llm_call", payload)
            return result
        raise LLMFailed(
            f"{self.stage}: model call failed: {type(last).__name__}: {str(last)[:200]}"
        )

    def _payload(self, kind: str, attempt: int, started: float, used: Usage | None) -> dict:
        payload = {
            "stage": self.stage,
            "kind": kind,
            "model": self.model_name,
            "prompt": self.prompt.name,
            "prompt_version": self.prompt.version,
            "attempt": attempt,
            "latency_ms": round((time.monotonic() - started) * 1000),
        }
        if used is not None:
            payload |= {
                "input_tokens": used.input,
                "output_tokens": used.output,
                "total_tokens": used.total,
            }
        return payload

    async def step(self, messages: list[BaseMessage], tools: list) -> AIMessage:
        """One model step with tools bound (the model may ask for tool calls)."""
        bound = self.model.bind_tools(tools) if tools else self.model
        return await self._attempts("step", lambda: bound.ainvoke(messages), lambda r: r)

    async def answer(self, messages: list[BaseMessage], schema: type[BaseModel]) -> dict[str, Any]:
        """Structured answer: {"raw": AIMessage, "parsed": model or None, "parsing_error"}."""
        structured = self.model.with_structured_output(
            schema, method="json_schema", include_raw=True
        )
        return await self._attempts(
            "answer", lambda: structured.ainvoke(messages), lambda r: r.get("raw")
        )
