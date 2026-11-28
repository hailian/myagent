"""An in-process OpenAI-compatible server used to exercise the real provider code.

It is a plain ASGI app wired into the SDK through ``httpx2.ASGITransport``, so
tests run the actual streaming parser, tool-call fragment handling and error
classification without opening a socket.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections import deque
from collections.abc import Callable
from typing import Any


class RawResponse:
    """Escape hatch: return an arbitrary status/body instead of a completion."""

    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.body = body


Handler = Callable[[dict[str, Any]], dict[str, Any] | RawResponse]


def http_error(status: int, message: str, error_type: str = "invalid_request_error") -> RawResponse:
    return RawResponse(status, {"error": {"message": message, "type": error_type, "code": None}})


def completion(
    content: str | None = None,
    *,
    tool_calls: list[tuple[str, dict[str, Any]]] | None = None,
    reasoning: str | None = None,
    finish_reason: str | None = None,
    model: str = "mock-model",
    usage: tuple[int, int] = (120, 40),
) -> dict[str, Any]:
    calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
        }
        for index, (name, arguments) in enumerate(tool_calls or [])
    ]
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    **({"reasoning_content": reasoning} if reasoning else {}),
                    **({"tool_calls": calls} if calls else {}),
                },
                "finish_reason": finish_reason or ("tool_calls" if calls else "stop"),
            }
        ],
        "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": usage[0] + usage[1]},
    }


def echo_handler(request: dict[str, Any]) -> dict[str, Any]:
    last = request["messages"][-1]["content"] or ""
    return completion(f"echo: {last}")


def _chunks_from(response: dict[str, Any], piece: int = 5) -> list[dict[str, Any]]:
    """Turn a completion into the chunk sequence a real endpoint emits."""
    base = {"id": response["id"], "object": "chat.completion.chunk", "created": response["created"], "model": response["model"]}
    choice = response["choices"][0]
    message = choice["message"]
    chunks = [{**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}]
    reasoning = message.get("reasoning_content")
    if reasoning:
        chunks.append({**base, "choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}]})
    if message.get("content"):
        text = message["content"]
        chunks.extend(
            {**base, "choices": [{"index": 0, "delta": {"content": text[i : i + piece]}, "finish_reason": None}]}
            for i in range(0, len(text), piece)
        )
    for index, call in enumerate(message.get("tool_calls", [])):
        # id+name first, then the arguments in two fragments — like the wire format.
        chunks.append(
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": call["id"],
                                    "type": "function",
                                    "function": {"name": call["function"]["name"], "arguments": ""},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            }
        )
        arguments = call["function"]["arguments"]
        half = max(1, len(arguments) // 2)
        for fragment in (arguments[:half], arguments[half:]):
            chunks.append(
                {
                    **base,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"tool_calls": [{"index": index, "function": {"arguments": fragment}}]},
                            "finish_reason": None,
                        }
                    ],
                }
            )
    chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]})
    usage = response.get("usage")
    if usage:
        chunks.append({**base, "choices": [], "usage": usage})
    return chunks


class MockOpenAIApp:
    def __init__(self, default: Handler = echo_handler) -> None:
        self.requests: list[dict[str, Any]] = []
        self.handlers: deque[Handler] = deque()
        self.default = default

    def enqueue(self, handler: Handler | dict[str, Any]) -> MockOpenAIApp:
        self.handlers.append(handler if callable(handler) else (lambda _request, r=handler: r))
        return self

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await _json(send, 404, {"error": {"message": "not found"}})
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        request = json.loads(body or b"{}")
        request["_path"] = scope["path"]
        self.requests.append(request)
        handler = self.handlers.popleft() if self.handlers else self.default
        try:
            result = handler(request)
        except Exception as exc:  # noqa: BLE001 - surfaced as a 500 to the client
            await _json(send, 500, {"error": {"message": str(exc), "type": "server_error"}})
            return
        if isinstance(result, RawResponse):
            await _json(send, result.status, result.body)
            return
        if scope["path"].endswith("/embeddings"):
            await _json(send, 200, result)
            return
        if request.get("stream"):
            frames = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in _chunks_from(result))
            frames += "data: [DONE]\n\n"
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
            await send({"type": "http.response.body", "body": frames.encode()})
        else:
            await _json(send, 200, result)


async def _json(send: Callable, status: int, body: Any) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": json.dumps(body).encode()})


def embedding_response(request: dict[str, Any]) -> dict[str, Any]:
    """Deterministic pseudo-embeddings so vector math is testable."""
    inputs = request["input"]
    if isinstance(inputs, str):
        inputs = [inputs]
    data = []
    for index, text in enumerate(inputs):
        vector = [0.0] * 16
        for token in text.lower().split():
            digest = hashlib.blake2b(token.encode(), digest_size=4).digest()
            vector[int.from_bytes(digest, "big") % 16] += 1.0
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        data.append({"object": "embedding", "index": index, "embedding": [value / norm for value in vector]})
    return {
        "object": "list",
        "data": data,
        "model": request.get("model"),
        "usage": {"prompt_tokens": len(inputs), "total_tokens": len(inputs)},
    }
