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

"""Session state read/write tracking and dictionary entry helpers."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.types import (
    DICT_VALUE,
    GUARDED_KEYS_KEY,
    UNCOMMITTED_WRITES_KEY,
    UNKNOWN_VALUE,
    AbstractValue,
    BoundDictKeys,
    DictEntry,
    Env,
    FileFlowResult,
    NotNoneGuard,
    SemanticTag,
    StateRef,
    StateValue,
    TruthyGuard,
    ValueKind,
    has_falsy_default,
    has_none_default,
    make_value,
    merge_env_set,
    str_literal,
    tags_of,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

STATE_READ_OPS: frozenset[str] = frozenset(
    {"get", "setdefault", "pop", "items", "keys", "values", "copy"}
)
STATE_WRITE_OPS: frozenset[str] = frozenset(
    {"setdefault", "pop", "clear", "append", "extend"}
)
STATE_OPS: frozenset[str] = (
    STATE_READ_OPS | STATE_WRITE_OPS | frozenset({"update"})
)


class StateOperations:
    """Tracks session state mutations, guards, and dictionary entry metadata."""

    def __init__(self, result: FileFlowResult) -> None:
        self._result = result

    def record_write(
        self,
        env: Env,
        key: str | None,
        masked: bool = False,
        line: int = 0,
    ) -> None:
        """Record a write to ``state[key]`` in both ``env`` and file facts."""
        merge_env_set(env, UNCOMMITTED_WRITES_KEY, {key or "*"})
        if not key or key == "*":
            return
        self._result.state_writes.add(key)
        merge_env_set(env, GUARDED_KEYS_KEY, {key})
        if masked:
            self._result.masked_keys.add(key)
            if line and key not in self._result.masked_lines:
                self._result.masked_lines[key] = line

    def record_delete(self, env: Env, key: str | None) -> None:
        """Invalidate KeyError guards and record a write on state deletion."""
        guards = env.get(GUARDED_KEYS_KEY)
        if guards:
            env[GUARDED_KEYS_KEY] = (
                (guards - {key}) if key else (guards & {"*"})
            )
        merge_env_set(env, UNCOMMITTED_WRITES_KEY, {key or "*"})

    def extract_dict_entries(
        self,
        pos_vals: list[AbstractValue],
        kw_vals: list[tuple[str | None, AbstractValue]],
    ) -> set[tuple[str, bool]]:
        """Collect ``(key, masked)`` pairs from positional and keyword args."""
        out = {
            (k, SemanticTag.MASKED in v) for k, v in kw_vals if k is not None
        }
        starred_or_pos = (*pos_vals, *(v for k, v in kw_vals if k is None))
        for arg_val in starred_or_pos:
            entries = tags_of(arg_val, DictEntry)
            if entries:
                out.update((e.key, e.masked) for e in entries if e.key)
            else:
                out.add(("*", False))
        return out

    def make_dict_value(
        self,
        pairs: list[tuple[str | None, AbstractValue]],
        extra: Iterable[Any] = (),
    ) -> AbstractValue:
        """Build an abstract dict value carrying literal entry metadata."""
        item_tags: set[Any] = {ValueKind.DICT, *extra}
        for key_str, val_abs in pairs:
            item_tags.add(
                DictEntry(
                    key=key_str or "*",
                    masked=SemanticTag.MASKED in val_abs,
                )
            )
        if not pairs and not tags_of(frozenset(extra), DictEntry):
            # Mark explicitly empty dict so `update({})` does not add `*`.
            item_tags.add(DictEntry(key="", masked=False))
        return frozenset(item_tags)

    def update_state(
        self,
        env: Env,
        state_keys: list[str | None],
        pos_vals: list[AbstractValue],
        kw_vals: list[tuple[str | None, AbstractValue]],
        line: int = 0,
    ) -> None:
        """Apply ``state.update(...)`` or ``state |= ...`` to ``env``."""
        merge_env_set(
            env,
            UNCOMMITTED_WRITES_KEY,
            {sk for sk in state_keys if sk is not None},
        )
        if None in state_keys:
            for key, masked in self.extract_dict_entries(pos_vals, kw_vals):
                self.record_write(env, key, masked, line)

    def write_subscript(
        self,
        target: ast.Subscript,
        env: Env,
        eval_expr: Callable[[ast.AST, Env], AbstractValue],
        masked: bool = False,
        is_delete: bool = False,
    ) -> None:
        """Record a subscript write or deletion on state or a local dict."""
        slice_val = eval_expr(target.slice, env)
        base_val = eval_expr(target.value, env)
        state_keys = [ref.key for ref in tags_of(base_val, StateRef)]
        if state_keys:
            merge_env_set(
                env,
                UNCOMMITTED_WRITES_KEY,
                {sk for sk in state_keys if sk is not None},
            )
            if None in state_keys:
                key = str_literal(target.slice)
                line = getattr(target, "lineno", 0)
                if is_delete:
                    self.record_delete(env, key)
                elif key is None and (
                    bound := tags_of(slice_val, BoundDictKeys)
                ):
                    for lit_key in frozenset().union(*(b.keys for b in bound)):
                        self.record_write(env, lit_key, masked, line)
                else:
                    self.record_write(env, key, masked, line)
            return

        if (
            not is_delete
            and isinstance(target.value, ast.Name)
            and ValueKind.DICT in base_val
        ):
            env[target.value.id] = base_val | {
                DictEntry(str_literal(target.slice) or "*", masked)
            }

    def eval_state_method(
        self,
        attr: str,
        call: ast.Call,
        state_keys: list[str | None],
        pos_vals: list[AbstractValue],
        kw_vals: list[tuple[str | None, AbstractValue]],
        env: Env,
    ) -> AbstractValue:
        """Evaluate a dict method invoked on ``context.state`` or a sub-key."""
        arg0 = str_literal(call.args[0] if call.args else None)
        if attr in STATE_READ_OPS:
            for sk in state_keys:
                if sk is not None:
                    self._result.all_reads.add(sk)
                elif attr in {"get", "setdefault", "pop"} and arg0:
                    self._result.all_reads.add(arg0)
                else:
                    self._result.all_reads.add("*")

        if attr == "update":
            self.update_state(env, state_keys, pos_vals, kw_vals, call.lineno)
        elif attr in STATE_WRITE_OPS:
            merge_env_set(
                env,
                UNCOMMITTED_WRITES_KEY,
                {sk for sk in state_keys if sk is not None},
            )
            if None in state_keys:
                if attr == "setdefault":
                    is_masked = (
                        len(pos_vals) > 1 and SemanticTag.MASKED in pos_vals[1]
                    )
                    self.record_write(env, arg0, is_masked, call.lineno)
                elif attr in {"pop", "clear"}:
                    self.record_delete(env, arg0 if attr == "pop" else None)

        if attr in {"get", "setdefault"}:
            out_tags: list[Any] = [
                StateRef(sk or (arg0 or "*")) for sk in state_keys
            ]
            if None in state_keys and arg0:
                out_tags.append(StateValue(arg0))
                if attr == "get" and has_falsy_default(call):
                    out_tags.append(TruthyGuard(arg0))
                    if has_none_default(call):
                        out_tags.append(NotNoneGuard(arg0))
            return make_value(ValueKind.UNKNOWN, *out_tags)
        if attr == "keys" and None in state_keys:
            return make_value(ValueKind.OTHER, SemanticTag.STATE_KEYS)
        return DICT_VALUE if attr == "copy" else UNKNOWN_VALUE
