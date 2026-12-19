"""Language model API: Message Batches over plain HTTP.

A batch holds many requests, is answered within 24 hours (usually within one) and costs half
the normal price. Three calls are used:

  POST /v1/messages/batches                 send the requests; returns the batch id
  GET  /v1/messages/batches/{id}            processing_status: in_progress, canceling or ended
  GET  /v1/messages/batches/{id}/results    once ended: one JSON result per line, in any order

The model id and the API key are read from .env (LLM_MODEL, LLM_API_KEY) and are written
nowhere else: not in config.toml, the code, the logs or error messages.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from radar.http import request_with_retry

API_URL = "https://api.anthropic.com/v1"
API_VERSION = "2026-10-21"
KEY_VAR = "LLM_API_KEY"
MODEL_VAR = "LLM_MODEL"
# Each result is succeeded, errored, canceled or expired; only succeeded ones are billed.
RESULT_KINDS = ("succeeded", "errored", "canceled", "expired")


class LlmError(RuntimeError):
    """The API refused a call or answered something unexpected."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status, when the API answered with an error


class LlmAuthError(LlmError):
    """The API key was rejected."""


@dataclass(frozen=True)
class Batch:
    id: str
    status: str  # in_progress, canceling or ended
    counts: dict[str, int] = field(default_factory=dict)  # processing, succeeded, errored...


@dataclass(frozen=True)
class BatchResult:
    custom_id: str
    kind: str  # one of RESULT_KINDS
    message: dict[str, Any] | None = None  # the model's answer when kind is succeeded
    error: str | None = None


class LlmClient:
    def __init__(
        self,
        http: httpx.Client,
        api_key: str,
        *,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http
        self._headers = {
            "x-api-key": api_key,
            "anthropic-version": API_VERSION,
            "content-type": "application/json",
        }
        self._max_retries = max_retries
        self._sleep = sleep

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        response = request_with_retry(
            self._http, method, f"{API_URL}{path}", headers=self._headers, json=body,
            max_retries=self._max_retries, sleep=self._sleep,
        )
        if response.status_code in (401, 403):
            raise LlmAuthError(
                f"the API key in {KEY_VAR} was rejected (HTTP {response.status_code})",
                response.status_code,
            )
        if response.status_code >= 400:
            raise LlmError(f"HTTP {response.status_code}: {error_message(response)}",
                           response.status_code)
        return response

    def check_model(self, model: str) -> None:
        """Ask for one model's details: a free call (no tokens) that shows whether the key and
        the model id work."""
        try:
            self._call("GET", f"/models/{model}")
        except LlmError as exc:
            if exc.status == 404:  # the API's own text would repeat the model id
                raise LlmError(f"{MODEL_VAR} is not a model id this key can use (HTTP 404)",
                               404) from None
            raise

    def create_batch(self, requests: list[dict[str, Any]]) -> Batch:
        """Send requests as {"custom_id": ..., "params": {...Messages API body...}}."""
        return parse_batch(self._call("POST", "/messages/batches", {"requests": requests}).json())

    def get_batch(self, batch_id: str) -> Batch:
        return parse_batch(self._call("GET", f"/messages/batches/{batch_id}").json())

    def results(self, batch_id: str) -> list[BatchResult]:
        """The results of an ended batch."""
        response = self._call("GET", f"/messages/batches/{batch_id}/results")
        return [parse_result(json.loads(line)) for line in response.text.splitlines()
                if line.strip()]


def error_message(response: httpx.Response) -> str:
    """The API's own error text (it never repeats the key), at most 300 characters."""
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = response.text
    return " ".join(str(message).split())[:300]


def parse_batch(data: dict[str, Any]) -> Batch:
    if "id" not in data or "processing_status" not in data:
        raise LlmError("the API answered without a batch id or status")
    counts = {k: int(v) for k, v in (data.get("request_counts") or {}).items()}
    return Batch(data["id"], data["processing_status"], counts)


def parse_result(line: dict[str, Any]) -> BatchResult:
    result = line.get("result") or {}
    kind = result.get("type", "")
    if kind not in RESULT_KINDS:
        return BatchResult(line.get("custom_id", ""), "errored", error=f"unknown result {kind!r}")
    error = None
    if kind == "errored":
        error_body = (result.get("error") or {}).get("error") or result.get("error") or {}
        error = " ".join(str(error_body.get("message") or error_body).split())[:300]
    return BatchResult(line.get("custom_id", ""), kind, result.get("message"), error)


def answer_text(message: dict[str, Any]) -> str:
    """The text blocks of an answer, joined (thinking blocks are left out)."""
    return "".join(block.get("text", "") for block in message.get("content") or []
                   if block.get("type") == "text")


def token_usage(message: dict[str, Any]) -> tuple[int, int]:
    """(input, output) tokens of an answer. Cached input counts as input here, which
    overstates the cost a little rather than understating it."""
    usage = message.get("usage") or {}
    input_tokens = sum(int(usage.get(name) or 0) for name in (
        "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return input_tokens, int(usage.get("output_tokens") or 0)
