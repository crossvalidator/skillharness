"""The recorded history: messages as JSON with image bytes replaced by their store key, and the
per-request usage series."""

from __future__ import annotations

from typing import Any

from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.usage import RequestUsage


def strip_images(messages: list[ModelMessage]) -> Any:
    """Messages as JSON-able data with image bytes replaced by their store key."""
    data = ModelMessagesTypeAdapter.dump_python(messages, mode="json")

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if node.get("kind") == "binary" and "data" in node:
                return {k: ("<see identifier>" if k == "data" else v) for k, v in node.items()}
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(data)


def usage_row(usage: RequestUsage) -> dict[str, int]:
    return {
        "input_tokens": usage.input_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "output_tokens": usage.output_tokens,
    }


def per_request_usage(messages: list[ModelMessage]) -> list[dict[str, int]]:
    """The series read off a history. After a compaction the folded responses are gone from it, so
    the runner records the rows as they happen and uses this only as a fallback."""
    return [usage_row(m.usage) for m in messages if isinstance(m, ModelResponse)]
