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

"""Masking and hashing detection heuristics for rule V108."""

from __future__ import annotations

import ast
import re

from cxas_scrapi.utils.lint_rules._flow.types import (
    EMPTY_VALUE,
    AbstractValue,
    SemanticTag,
    str_literal,
)

_MASK_NAME_STEMS: tuple[str, ...] = (
    "mask",
    "redact",
    "obfuscat",
    "anonymiz",
    "hash",
    "digest",
    "hmac",
)
_BACKREF_RE = re.compile(r"\\(?:\d+|g<[^>]+>)")
_MASK_LITERAL_RE = re.compile(
    r"\*{3,}|#{4,}|[xX]{4,}|\[(?:redacted|masked|anonymized)\]|"
    r"^(?:redacted|masked|anonymized)$",
    re.IGNORECASE,
)
_MASK_REPL_RE = re.compile(
    r"^\*+$|\*{2,}|#{2,}|redact|mask|anon|x{2,}|^[xX]$", re.IGNORECASE
)
_MASK_MULT_CHARS: frozenset[str] = frozenset({"*", "X", "x", "#"})


def is_mask_name(name: str) -> bool:
    """Return True when an identifier stem indicates masking or hashing."""
    lower = name.lower()
    if "unmask" in lower or "demask" in lower:
        return False
    if any(stem in lower for stem in _MASK_NAME_STEMS):
        return True
    return "pii" in lower and ("scrub" in lower or "sanitiz" in lower)


def is_mask_literal(raw: str) -> bool:
    """Return True when a string literal looks like a masked value/sentinel."""
    return bool(_MASK_LITERAL_RE.search(raw))


def is_mask_mult_operand(node: ast.AST) -> bool:
    """Return True when ``node`` is a string of repeated mask characters."""
    text = str_literal(node)
    return bool(text) and set(text) <= _MASK_MULT_CHARS


def _is_mask_repl_literal(literal: str) -> bool:
    stripped = _BACKREF_RE.sub("", literal)
    return bool(stripped) and bool(_MASK_REPL_RE.search(stripped))


def re_sub_repl_value(
    repl_pos: int,
    pos_vals: list[AbstractValue],
    kw_vals: list[tuple[str | None, AbstractValue]],
) -> AbstractValue:
    """Return the abstract value of the ``repl`` argument in ``re.sub``."""
    for kw_name, kw_val in kw_vals:
        if kw_name == "repl":
            return kw_val
    return pos_vals[repl_pos] if len(pos_vals) > repl_pos else EMPTY_VALUE


def is_mask_replacement(
    call: ast.Call, repl_pos: int, repl_val: AbstractValue
) -> bool:
    """Return True when ``re.sub`` replacement indicates masking/redaction."""
    repl_node = next(
        (kw.value for kw in call.keywords if kw.arg == "repl"),
        call.args[repl_pos] if len(call.args) > repl_pos else None,
    )
    if repl_node is None:
        return False
    literal = str_literal(repl_node)
    if literal is not None:
        return _is_mask_repl_literal(literal)
    if SemanticTag.MASKED in repl_val:
        return True
    if isinstance(repl_node, ast.Name) and is_mask_name(repl_node.id):
        return True
    if isinstance(repl_node, ast.Lambda):
        return _lambda_produces_mask(repl_node)
    return False


def _lambda_produces_mask(node: ast.Lambda) -> bool:
    for sub in ast.walk(node.body):
        if (
            isinstance(sub, ast.Constant)
            and isinstance(sub.value, str)
            and _is_mask_repl_literal(sub.value)
        ):
            return True
        if isinstance(sub, ast.Call):
            callee_name = getattr(sub.func, "id", "") or getattr(
                sub.func, "attr", ""
            )
            if is_mask_name(callee_name):
                return True
    return False
