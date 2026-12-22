from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import httpx
import openai

from .config import setting


T = TypeVar("T")
FailureCallback = Callable[[dict[str, Any]], None]
ModelNameCallback = Callable[["str | None"], None]
CONNECT_TIMEOUT_SECONDS = 5.0


class ModelTimeoutError(RuntimeError):
    """Raised when a model request exceeds its configured timeout."""


class ModelUnavailableError(RuntimeError):
    """Raised when the model server cannot be reached or returns an HTTP error."""


class ModelConfigurationError(RuntimeError):
    """Raised when a model request setting is invalid."""


def read_request_timeout(path: str, default: float) -> float:
    """Read a request timeout from YAML. It must be a positive finite number."""
    raw = setting(path, default)  # YAML only; no environment override.
    invalid = ModelConfigurationError(
        f"Invalid {path} value {raw!r}: expected a positive number of seconds."
    )
    if isinstance(raw, bool):
        raise invalid
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        raise invalid from None
    if not math.isfinite(value) or value <= 0:
        raise invalid
    return value


@dataclass(frozen=True)
class StructuredModelFailure:
    task: str
    attempt: int
    max_attempts: int
    error: str
    finish_reason: str | None
    # Always None now that no output limit is sent. Kept so that stored
    # diagnostics keep their shape.
    max_tokens: int | None
    raw_response: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "error": self.error,
            "finish_reason": self.finish_reason,
            "max_tokens": self.max_tokens,
            "raw_response": self.raw_response[:8000],
        }


class StructuredModelError(RuntimeError):
    def __init__(self, task: str, failures: list[StructuredModelFailure]) -> None:
        self.task = task
        self.failures = failures
        latest = failures[-1] if failures else None
        detail = latest.error if latest else "unknown model response failure"
        finish = (
            f"; finish_reason={latest.finish_reason}"
            if latest and latest.finish_reason
            else ""
        )
        attempt_word = "attempt" if len(failures) == 1 else "attempts"
        super().__init__(
            f"{task} failed after {len(failures)} {attempt_word}: {detail}{finish}"
        )


def call_structured_completion(
    *,
    client,
    model: str,
    messages: list[dict[str, Any]],
    response_format: dict[str, Any],
    parser: Callable[[dict[str, Any]], T],
    task: str,
    max_attempts: int = 3,
    on_failure: FailureCallback | None = None,
    on_model: ModelNameCallback | None = None,
) -> T:
    """Call an OpenAI-compatible model until valid structured output is returned.

    Only an invalid, empty, incomplete or schema-breaking reply is retried, with
    a correction message. A timeout, connection error or HTTP error is raised at
    once as a typed error. No temperature or output limit is sent, so the model
    server's own settings apply. ``on_model`` receives the model name reported
    by the accepted reply, or None when the reply carries none.
    """

    attempts = max(1, max_attempts)
    failures: list[StructuredModelFailure] = []
    correction: str | None = None

    for attempt in range(1, attempts + 1):
        attempt_messages = list(messages)
        if correction:
            attempt_messages.append(
                {
                    "role": "user",
                    "content": (
                        "The previous response did not satisfy the required JSON "
                        f"contract: {correction}. Return only a complete object that "
                        "matches the supplied schema. Keep reason fields concise."
                    ),
                }
            )
        raw = ""
        finish_reason: str | None = None

        def record(error: str) -> None:
            failure = StructuredModelFailure(
                task=task,
                attempt=attempt,
                max_attempts=attempts,
                error=error,
                finish_reason=finish_reason,
                max_tokens=None,
                raw_response=raw,
            )
            failures.append(failure)
            if on_failure:
                try:
                    on_failure(failure.to_dict())
                except Exception:
                    pass

        try:
            response = client.chat.completions.create(
                model=model,
                messages=attempt_messages,
                response_format=response_format,
            )
            choice = response.choices[0]
            finish_value = getattr(choice, "finish_reason", None)
            finish_reason = str(finish_value) if finish_value is not None else None
            raw = _response_text(response)
            if not raw:
                raise ValueError("model returned an empty response")
            value = parser(_extract_json_object(raw))
        except openai.APIError as exc:
            error = _request_error(exc)
            record(str(error))
            raise error from exc
        except Exception as exc:
            record(str(exc))
            correction = str(exc)[:500]
        else:
            if on_model:
                on_model(_reported_model(response))
            return value

    raise StructuredModelError(task, failures)


def _request_error(exc: openai.APIError) -> RuntimeError:
    # APITimeoutError is a subclass of APIConnectionError, so test it first.
    if isinstance(exc, openai.APITimeoutError):
        # A connection that never opens means the server is unreachable.
        if isinstance(exc.__cause__, httpx.ConnectTimeout):
            return ModelUnavailableError("Could not connect to the model server")
        return ModelTimeoutError("The model request timed out")
    if isinstance(exc, openai.APIConnectionError):
        return ModelUnavailableError("Could not connect to the model server")
    if isinstance(exc, openai.APIStatusError):
        return ModelUnavailableError(
            f"The model server returned HTTP {exc.status_code}: {str(exc)[:300]}"
        )
    return ModelUnavailableError(f"The model request failed: {str(exc)[:300]}")


def _reported_model(response) -> str | None:
    name = getattr(response, "model", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("No JSON object found")
    value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("Structured response must be a JSON object")
    return value


def _response_text(response) -> str:
    choice = response.choices[0]
    message = choice.message
    for key in ("content", "reasoning_content", "reasoning", "text"):
        value = getattr(message, key, None)
        text = _stringify_content(value).strip()
        if text:
            return text
    return ""


def _stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                text = getattr(item, "text", None)
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return str(content)
