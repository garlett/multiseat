"""IPC between the unprivileged front-ends and the privileged agent."""

from __future__ import annotations

import json
from typing import Any

#: The agent prints exactly one line starting with this marker.
RESULT_MARKER = "@@MULTISEAT_RESULT@@"


def encode_result(payload: dict[str, Any]) -> str:
    return RESULT_MARKER + json.dumps(payload, sort_keys=True)


def decode_result(text: str) -> dict[str, Any] | None:
    for line in reversed(text.splitlines()):
        if line.startswith(RESULT_MARKER):
            try:
                data = json.loads(line[len(RESULT_MARKER):])
            except json.JSONDecodeError:
                return None
            return data if isinstance(data, dict) else None
    return None
