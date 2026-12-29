"""Parsing the arguments the model passes to tools."""

import json


def parse_json_object_param(param_name: str, value: str, example: str = '{"key": "value"}') -> tuple[dict | None, str | None]:
    """Parse `value` (a JSON-encoded object) into a dict. Returns (parsed, None) on
    success, or (None, error_message) on failure.

    Tools take JSON text instead of a schema-less `object` parameter: given just
    `{"type": "object"}`, some models reliably send `{}` even when they can say what
    the value should hold, while filling a string with JSON works.
    """
    text = (value or "").strip()
    if not text:
        return {}, None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        return None, (
            f"Error: {param_name} must be valid JSON (a plain object, e.g. "
            f"'{example}') — got invalid JSON: {e}"
        )
    if not isinstance(parsed, dict):
        return None, (
            f"Error: {param_name} must be a JSON object (e.g. '{example}'), "
            f"not a {type(parsed).__name__}."
        )
    return parsed, None
