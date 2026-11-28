"""TOML loader using stdlib `tomllib` on Python 3.11+, with a minimal fallback for 3.9/3.10."""

from __future__ import annotations

import ast
import pathlib

try:
    import tomllib as _tomllib
except ModuleNotFoundError:
    _tomllib = None


def _strip_comment(raw: str) -> str:
    in_str = False
    quote = ""
    escaped = False
    for idx, ch in enumerate(raw):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                in_str = False
        else:
            if ch in ('"', "'"):
                in_str = True
                quote = ch
            elif ch == "#":
                return raw[:idx]
    return raw


def _parse_key(raw: str) -> str:
    key = raw.strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ('"', "'"):
        return str(ast.literal_eval(key))
    return key


def loads(text: str) -> dict[str, object]:
    if _tomllib is not None:
        return _tomllib.loads(text)

    root: dict[str, object] = {}
    current: dict[str, object] = root
    for raw_line in text.splitlines():
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            sec_path = [_parse_key(part) for part in line[1:-1].strip().split(".")]
            target: dict[str, object] = root
            for part in sec_path:
                nxt = target.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[part] = nxt
                target = nxt
            current = target
            continue
        if "=" not in line:
            continue
        key_raw, val = line.split("=", 1)
        key = _parse_key(key_raw)
        val = val.strip()
        if val == "true":
            parsed: object = True
        elif val == "false":
            parsed = False
        else:
            parsed = ast.literal_eval(val)
        current[key] = parsed
    return root


def load_path(path: pathlib.Path) -> dict[str, object]:
    return loads(path.read_text(encoding="utf-8"))
