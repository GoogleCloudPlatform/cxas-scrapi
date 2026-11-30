# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Token-aware Python source and f-string renderer for ``cxas build``."""

from __future__ import annotations

import ast
import contextlib
import io
import itertools
import re
import tokenize
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.template_engine import (
    _TOKEN_RE,
    BuildError,
    _BuildRenderer,
    _find_dangling_tokens,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_FSTRING_START = getattr(tokenize, "FSTRING_START", None)
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)
_FSTRING_END = getattr(tokenize, "FSTRING_END", None)
_FSTRING_CONV_RE = re.compile(r"(!\s*[rsa]\s*)$")


def _split_py_string_prefix(raw: str) -> tuple[str, str]:
    idx = 0
    while idx < len(raw) and raw[idx] not in ("'", '"'):
        idx += 1
    if idx >= len(raw):
        return "", ""
    ch = raw[idx]
    return raw[:idx], (
        raw[idx : idx + 3] if raw[idx : idx + 3] == ch * 3 else ch
    )


def _raise_if_unclosed_tokens(text: str) -> None:
    if unclosed := _find_dangling_tokens(_TOKEN_RE.sub(" ", text)):
        raise BuildError(
            f"Unresolved or unclosed placeholders remain in string: {unclosed}"
        )


def _escape_fstring_value(val: str, quote: str, *, is_raw: bool) -> str:
    if is_raw:
        candidate = val.replace("{", "{{").replace("}", "}}")
        parsed: Any = None
        with contextlib.suppress(SyntaxError, ValueError):
            parsed = ast.literal_eval(f"r{quote}{candidate}{quote}")
        # Raw literals cannot escape quotes, so any quote character or a
        # trailing backslash could merge with adjacent body text and close
        # the literal early (body ``""`` + value ``"...`` closes ``"""``).
        unsafe = quote[0] in val or val.endswith("\\") or "\r" in val
        if parsed != candidate or unsafe:
            raise BuildError(
                "Cannot safely substitute value into a raw Python f-string."
            )
        return candidate
    literal = repr(val)
    escaped = literal[1:-1]
    if literal[0] != quote[0]:
        escaped = escaped.replace(quote[0], f"\\{quote[0]}")
    return escaped.replace("{", "{{").replace("}", "}}")


def _substitute_fstring_segment(
    body: str, quote: str, substitute: Callable[[str], str], *, is_raw: bool
) -> str:
    result = _TOKEN_RE.sub(
        lambda m: _escape_fstring_value(
            substitute(m.group(0)), quote, is_raw=is_raw
        ),
        body,
    )
    _raise_if_unclosed_tokens(body)
    return result


def _render_bytes_literal(val: bytes, substitute: Callable[[str], str]) -> str:
    text = val.decode("latin-1")
    parts: list[bytes] = []
    pos = 0
    for match in _TOKEN_RE.finditer(text):
        parts.append(val[pos : match.start()])
        parts.append(substitute(match.group(0)).encode("utf-8"))
        pos = match.end()
    parts.append(val[pos:])
    out = b"".join(parts)
    _raise_if_unclosed_tokens(text)
    return repr(out)


def _skip_py_string_literal(body: str, start: int) -> int:
    q = (
        body[start : start + 3]
        if body[start : start + 3] in ('"""', "'''")
        else body[start]
    )
    i = start + len(q)
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        if body.startswith(q, i):
            return i + len(q)
        i += 1
    return len(body)


def _scan_fstring_expr_end(body: str, start: int) -> tuple[int, int | None]:
    depth = 0
    colon_idx: int | None = None
    i = start
    while i < len(body):
        ch = body[i]
        if ch in ("'", '"'):
            i = _skip_py_string_literal(body, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if ch == "}" and depth == 0:
                return i, colon_idx
            depth = max(0, depth - 1)
        elif depth == 0 and colon_idx is None and ch == ":":
            colon_idx = i
        i += 1
    return -1, colon_idx


def _split_expr_and_conversion(raw_expr: str) -> tuple[str, str]:
    conv = ""
    expr = raw_expr
    if m := _FSTRING_CONV_RE.search(expr):
        conv = m.group(1)
        expr = expr[: m.start()]
    stripped = expr.rstrip()
    if stripped.endswith("=") and not stripped.endswith(
        ("==", "!=", "<=", ">=")
    ):
        eq_idx = expr.rfind("=")
        return expr[:eq_idx], f"{expr[eq_idx:]}{conv}"
    return expr, conv


def _format_legacy_expr_string(
    val: str, outer_quote: str, path: Path, line_no: int
) -> str:
    if "\\" in val or "\r" in val:
        raise BuildError(
            f"{path}:{line_no}: Backslash is not permitted inside f-string "
            "expression on Python < 3.12."
        )
    if outer_quote in val or (len(outer_quote) == 1 and "\n" in val):
        raise BuildError(
            f"{path}:{line_no}: Cannot safely substitute value containing "
            "outer quote or newline into f-string expression on Python < 3.12."
        )
    alt = "'" if outer_quote[0] == '"' else '"'
    for q in (alt, alt * 3):
        if q in val or val.endswith(alt) or (len(q) == 1 and "\n" in val):
            continue
        cand = f"{q}{val}{q}"
        with contextlib.suppress(SyntaxError, ValueError):
            if ast.literal_eval(cand) == val:
                return cand
    raise BuildError(
        f"{path}:{line_no}: Cannot safely substitute value into f-string "
        "expression on Python < 3.12 without backslash or conflicting quote."
    )


def _render_legacy_fstring_expr(
    raw_expr: str,
    outer_quote: str,
    path: Path,
    line_no: int,
    substitute: Callable[[str], str],
) -> str:
    if "@@" not in raw_expr:
        return raw_expr
    expr_src, suffix = _split_expr_and_conversion(raw_expr)
    edits = _collect_python_edits(
        expr_src, path, substitute, legacy_expr_quote=outer_quote
    )
    rendered = expr_src
    for start_off, end_off, repl in reversed(edits):
        rendered = rendered[:start_off] + repl + rendered[end_off:]
    if "\\" in rendered:
        raise BuildError(
            f"{path}:{line_no}: Backslash is not permitted inside f-string "
            "expression on Python < 3.12."
        )
    return f"{rendered}{suffix}"


def _render_legacy_fstring_body(
    body: str,
    quote: str,
    path: Path,
    line_no: int,
    substitute: Callable[[str], str],
    *,
    is_raw: bool,
) -> str:
    parts: list[str] = []
    lit_start = 0
    i = 0
    while i < len(body):
        if body[i : i + 2] in ("{{", "}}"):
            i += 2
            continue
        if body[i] != "{":
            i += 1
            continue
        if i > lit_start:
            parts.append(
                _substitute_fstring_segment(
                    body[lit_start:i], quote, substitute, is_raw=is_raw
                )
            )
        close_idx, colon_idx = _scan_fstring_expr_end(body, i + 1)
        if close_idx < 0:
            raise BuildError(
                f"{path}:{line_no}: invalid Python syntax: unmatched '{{' "
                "in f-string."
            )
        raw_expr = body[
            i + 1 : colon_idx if colon_idx is not None else close_idx
        ]
        rendered_expr = _render_legacy_fstring_expr(
            raw_expr, quote, path, line_no, substitute
        )
        if colon_idx is not None:
            spec = _render_legacy_fstring_body(
                body[colon_idx + 1 : close_idx],
                quote,
                path,
                line_no,
                substitute,
                is_raw=is_raw,
            )
            parts.append(f"{{{rendered_expr}:{spec}}}")
        else:
            parts.append(f"{{{rendered_expr}}}")
        i = lit_start = close_idx + 1
    if lit_start < len(body):
        parts.append(
            _substitute_fstring_segment(
                body[lit_start:], quote, substitute, is_raw=is_raw
            )
        )
    return "".join(parts)


def _render_string_token(
    tok: tokenize.TokenInfo,
    path: Path,
    substitute: Callable[[str], str],
    *,
    legacy_expr_quote: str | None = None,
) -> str:
    prefix, quote = _split_py_string_prefix(tok.string)
    if not quote:
        raise BuildError(f"{path}:{tok.start[0]}: unsupported string literal")
    if "f" not in prefix.lower():
        val = ast.literal_eval(tok.string)
        if isinstance(val, bytes):
            return _render_bytes_literal(val, substitute)
        rendered_val = substitute(val)
        if legacy_expr_quote is not None:
            return _format_legacy_expr_string(
                rendered_val, legacy_expr_quote, path, tok.start[0]
            )
        return repr(rendered_val)
    body = tok.string[len(prefix) + len(quote) : -len(quote)]
    new_body = _render_legacy_fstring_body(
        body,
        quote,
        path,
        tok.start[0],
        substitute,
        is_raw="r" in prefix.lower(),
    )
    return f"{prefix}{quote}{new_body}{quote}"


def _render_non_string_token(
    tok: tokenize.TokenInfo,
    path: Path,
    fstring_stack: list[tuple[str, str]],
    substitute: Callable[[str], str],
) -> str:
    if _FSTRING_MIDDLE is not None and tok.type == _FSTRING_MIDDLE:
        if not fstring_stack:
            raise BuildError(
                f"{path}:{tok.start[0]}: unexpected f-string segment"
            )
        prefix, quote = fstring_stack[-1]
        return _substitute_fstring_segment(
            tok.string, quote, substitute, is_raw="r" in prefix.lower()
        )
    if tok.type == tokenize.COMMENT:
        return substitute(tok.string).replace("\r", " ").replace("\n", " ")
    return substitute(tok.string)


def _advance_fstring_stack(
    tok: tokenize.TokenInfo, fstring_stack: list[tuple[str, str]]
) -> bool:
    if _FSTRING_START is not None and tok.type == _FSTRING_START:
        prefix, quote = _split_py_string_prefix(tok.string)
        if quote:
            fstring_stack.append((prefix, quote))
    elif _FSTRING_END is not None and tok.type == _FSTRING_END:
        if fstring_stack:
            fstring_stack.pop()
    else:
        return False
    return True


def _collect_python_edits(
    text: str,
    path: Path,
    substitute: Callable[[str], str],
    *,
    legacy_expr_quote: str | None = None,
) -> list[tuple[int, int, str]]:
    offsets = list(itertools.accumulate(map(len, io.StringIO(text)), initial=0))
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError) as exc:
        raise BuildError(f"{path}: invalid Python syntax: {exc}") from exc

    edits: list[tuple[int, int, str]] = []
    fstring_stack: list[tuple[str, str]] = []
    for tok in tokens:
        if _advance_fstring_stack(tok, fstring_stack) or "@@" not in tok.string:
            continue
        start_off = offsets[tok.start[0] - 1] + tok.start[1]
        end_off = offsets[tok.end[0] - 1] + tok.end[1]
        replacement = (
            _render_string_token(
                tok, path, substitute, legacy_expr_quote=legacy_expr_quote
            )
            if tok.type == tokenize.STRING
            else _render_non_string_token(tok, path, fstring_stack, substitute)
        )
        edits.append((start_off, end_off, replacement))
    return edits


def _render_python_source(
    source: str, path: Path, renderer: _BuildRenderer
) -> str:
    result = renderer.process_conditional_blocks(source)
    stage = "after build"
    if "@@" in result:
        stage = "after substitution"
        edits = _collect_python_edits(result, path, renderer.substitute_tokens)
        for start_off, end_off, replacement in reversed(edits):
            result = result[:start_off] + replacement + result[end_off:]
    try:
        ast.parse(result, filename=str(path))
    except (SyntaxError, ValueError) as exc:
        raise BuildError(
            f"{path}: invalid Python syntax {stage}: {exc}"
        ) from exc
    return result
