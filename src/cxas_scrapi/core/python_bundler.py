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

"""Shared Python bundler and pythonEnvFiles.yaml synthesis."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import warnings
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

MAX_BUNDLE_BYTES_PER_FILE = 64 * 1024
MAX_TOTAL_ARCHIVE_BYTES = 32 * 1024 * 1024

PYTHON_LIB_DIR_NAME = "python_lib"
PYTHON_LIB_MODULE_PREFIX = f"{PYTHON_LIB_DIR_NAME}."
PYTHON_ENV_FILES_DIR_NAME = "pythonEnvFiles"
PYTHON_ENV_CONTENT_DIR_NAME = "content"
PYTHON_ENV_MANIFEST_FILENAME = "pythonEnvFiles.yaml"
PYTHON_ENV_MANIFEST_KEY = PYTHON_ENV_FILES_DIR_NAME
PYTHON_ENV_ENTRY_NAME_KEY = "name"
PYTHON_ENV_ENTRY_FILE_PATH_KEY = "filePath"

AGENTS_DIR_NAME = "agents"
TOOLS_DIR_NAME = "tools"
CALLBACKS_DIR_NAME = "callbacks"
CALLBACKS_DIR_TOKEN = "_callbacks"
PYTHON_FUNCTION_DIR_NAME = "python_function"
PYTHON_CODE_FILENAME = "python_code.py"
PYCACHE_DIR_NAME = "__pycache__"
PY_FILE_SUFFIX = ".py"
INIT_STEM_NAME = "__init__"
INIT_PY_FILENAME = f"{INIT_STEM_NAME}{PY_FILE_SUFFIX}"
INIT_MODULE_SUFFIX = f".{INIT_STEM_NAME}"

BUNDLE_SENTINEL_NAME = "_CXAS_SHARED_BUNDLE"
BUNDLE_DIGEST_HEX_LEN = 64
MODULE_DIGEST_ATTR = "__cxas_digest__"
FUTURE_MODULE_NAME = "__future__"
TYPE_CHECKING_NAME = "TYPE_CHECKING"
UTF8_BOM = "\ufeff"

_HEX_CHARS = frozenset("0123456789abcdef")
_PYTHON_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)")
_PEP263_CODING_RE = re.compile(
    r"^[ \t\f]*#.*?coding[:=][ \t]*([-_.a-zA-Z0-9]+)"
)
_APP_DIR_LABEL = "app_dir"
_SHARED_MODULE_LABEL = "Shared module"
_ENTRYPOINT_MODULE_NAME = "entrypoint"
_BUNDLE_MODS_VAR = "_CXAS_MODS"
_BUNDLE_FINDER_MARKER = "_cxas_meta_finder"

_BUNDLE_LOADER_BODY = (
    "    import importlib.machinery as _cxas_mach, sys as _cxas_sys, "
    "types as _cxas_types\n"
    "    _cxas_finder = next(\n"
    "        (\n"
    "            _cxas_f\n"
    "            for _cxas_f in _cxas_sys.meta_path\n"
    f'            if getattr(_cxas_f, "{_BUNDLE_FINDER_MARKER}", False)\n'
    "        ),\n"
    "        None,\n"
    "    )\n"
    "    if _cxas_finder is None:\n"
    "        class _CxasFinder:\n"
    f"            {_BUNDLE_FINDER_MARKER} = True\n"
    "            _sys = _cxas_sys\n"
    "            _types = _cxas_types\n"
    "            _mach = _cxas_mach\n"
    "            def __init__(self):\n"
    "                self._specs = {}\n"
    "                self._pkgs = set()\n"
    "            def find_spec(self, fullname, path=None, target=None):\n"
    "                if fullname in self._specs or fullname in self._pkgs:\n"
    "                    return self._mach.ModuleSpec(\n"
    "                        fullname, self, "
    "is_package=fullname in self._pkgs\n"
    "                    )\n"
    "                return None\n"
    "            def create_module(self, spec):\n"
    "                return None\n"
    "            def exec_module(self, module):\n"
    "                name = module.__name__\n"
    "                entry = self._specs.get(name)\n"
    "                if entry is not None:\n"
    '                    exec(compile(entry[2], entry[0], "exec"), '
    "module.__dict__)\n"
    f'                    setattr(module, "{MODULE_DIGEST_ATTR}", entry[1])\n'
    "                if name in self._pkgs:\n"
    '                    prefix = name + "."\n'
    "                    for mod_name, child in "
    "list(self._sys.modules.items()):\n"
    "                        if (\n"
    "                            mod_name.startswith(prefix)\n"
    "                            and isinstance("
    "child, self._types.ModuleType)\n"
    "                        ):\n"
    "                            tail = mod_name[len(prefix):]\n"
    '                            if "." not in tail:\n'
    "                                module.__dict__.setdefault(tail, child)\n"
    "        _cxas_finder = _CxasFinder()\n"
    "        _cxas_sys.meta_path.insert(0, _cxas_finder)\n"
    "        del _CxasFinder\n"
    "    _cxas_evicted = set()\n"
    "    _cxas_m = _cxas_is_pkg = _cxas_fn = _cxas_dig = _cxas_src = None\n"
    "    _cxas_p = _cxas_attr = _cxas_old = _cxas_pm = None\n"
    "    for _cxas_m, _cxas_is_pkg, _cxas_fn, _cxas_dig, _cxas_src in "
    f"{_BUNDLE_MODS_VAR}:\n"
    "        _cxas_finder._specs[_cxas_m] = (_cxas_fn, _cxas_dig, _cxas_src)\n"
    "        if _cxas_is_pkg:\n"
    "            _cxas_finder._pkgs.add(_cxas_m)\n"
    "        _cxas_p = _cxas_m\n"
    '        while "." in _cxas_p:\n'
    '            _cxas_p = _cxas_p.rsplit(".", 1)[0]\n'
    "            _cxas_finder._pkgs.add(_cxas_p)\n"
    "        _cxas_old = _cxas_sys.modules.get(_cxas_m)\n"
    "        if (\n"
    "            _cxas_old is not None\n"
    f'            and getattr(_cxas_old, "{MODULE_DIGEST_ATTR}", None) != '
    "_cxas_dig\n"
    "        ):\n"
    "            _cxas_sys.modules.pop(_cxas_m, None)\n"
    "            _cxas_evicted.add(_cxas_m)\n"
    '            if "." in _cxas_m:\n'
    '                _cxas_p, _cxas_attr = _cxas_m.rsplit(".", 1)\n'
    "                _cxas_pm = _cxas_sys.modules.get(_cxas_p)\n"
    "                if (\n"
    "                    _cxas_pm is not None\n"
    "                    and getattr(_cxas_pm, _cxas_attr, None) is "
    "_cxas_old\n"
    "                ):\n"
    "                    delattr(_cxas_pm, _cxas_attr)\n"
    "    if _cxas_evicted:\n"
    "        for _cxas_m, _cxas_is_pkg, _cxas_fn, _cxas_dig, _cxas_src in "
    f"{_BUNDLE_MODS_VAR}:\n"
    "            _cxas_p = _cxas_m\n"
    '            while "." in _cxas_p:\n'
    '                _cxas_p = _cxas_p.rsplit(".", 1)[0]\n'
    "                if _cxas_p in _cxas_evicted:\n"
    "                    _cxas_sys.modules.pop(_cxas_m, None)\n"
    "                    break\n"
    "    del _cxas_mach, _cxas_sys, _cxas_types, _cxas_finder, "
    f"{_BUNDLE_MODS_VAR}, _cxas_evicted, _cxas_m, _cxas_is_pkg, _cxas_fn, "
    "_cxas_dig, _cxas_src, _cxas_p, _cxas_attr, _cxas_old, _cxas_pm"
)


class PythonBundlerError(Exception):
    pass


class BundleSizeError(PythonBundlerError):
    pass


class BundleDigestMismatchError(PythonBundlerError):
    pass


def _strip_bom(text: str) -> tuple[str, str]:
    """Return ``(bom_prefix, body)`` splitting off a leading UTF-8 BOM."""
    if text.startswith(UTF8_BOM):
        return UTF8_BOM, text[1:]
    return "", text


def _split_python_lines(content: str) -> list[str]:
    """Split ``content`` strictly on CRLF/LF/CR to match CPython AST lines."""
    lines = _PYTHON_LINE_RE.findall(content)
    consumed = sum(len(line) for line in lines)
    if consumed < len(content):
        lines.append(content[consumed:])
    return lines


def _assert_safe_subpath(path: Path, root: Path, *, label: str) -> None:
    """Reject symlinks (including ancestor dirs) and paths outside ``root``."""
    if path.is_symlink():
        raise PythonBundlerError(
            f"Symlinks are not permitted in {label}: {path}"
        )
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = None
    if rel is not None:
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise PythonBundlerError(
                    f"Symlinks are not permitted in {label}: {cur}"
                )
    resolved_root = root.resolve()
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise PythonBundlerError(
            f"Path escapes {label} root ({resolved_root}): {path}"
        )


def _walk_callback_py_files(cb_root: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(cb_root, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d != PYCACHE_DIR_NAME and not d.startswith(".")
        )
        if PYTHON_CODE_FILENAME in files:
            found.append(Path(root) / PYTHON_CODE_FILENAME)
    return found


def _iter_agent_callback_files(agents_dir: Path) -> list[Path]:
    if not agents_dir.is_dir():
        return []
    found: list[Path] = []
    for agent in sorted(agents_dir.iterdir()):
        if not agent.is_dir() or agent.name.startswith("."):
            continue
        for entry in sorted(agent.iterdir()):
            if entry.is_dir() and (
                entry.name == CALLBACKS_DIR_NAME
                or CALLBACKS_DIR_TOKEN in entry.name
            ):
                found.extend(_walk_callback_py_files(entry))
    return found


def _iter_tool_files(tools_dir: Path) -> list[Path]:
    if not tools_dir.is_dir():
        return []
    found: list[Path] = []
    for tool in sorted(tools_dir.iterdir()):
        py_file = tool / PYTHON_FUNCTION_DIR_NAME / PYTHON_CODE_FILENAME
        if tool.is_dir() and py_file.is_file():
            found.append(py_file)
    return found


def _discover_entrypoints(app_dir: Path) -> list[Path]:
    """Return sorted callback and Python tool entrypoint files in app_dir."""
    entrypoints: list[Path] = []
    seen: set[Path] = set()
    candidates = _iter_agent_callback_files(
        app_dir / AGENTS_DIR_NAME
    ) + _iter_tool_files(app_dir / TOOLS_DIR_NAME)
    for path in candidates:
        if path not in seen:
            seen.add(path)
            entrypoints.append(path)
    return entrypoints


def _reject_symlink_chain(paths: tuple[Path, ...], *, label: str) -> None:
    for candidate in paths:
        if candidate.is_symlink():
            raise PythonBundlerError(
                f"Symlinks are not permitted in {label}: {candidate}"
            )


def _locate_python_lib(app_dir: Path) -> Path | None:
    python_lib = app_dir / PYTHON_LIB_DIR_NAME
    _reject_symlink_chain((python_lib,), label=PYTHON_LIB_DIR_NAME)
    if python_lib.is_dir():
        _assert_safe_subpath(python_lib, app_dir, label=PYTHON_LIB_DIR_NAME)
        return python_lib

    env_dir = app_dir / PYTHON_ENV_FILES_DIR_NAME
    env_content = env_dir / PYTHON_ENV_CONTENT_DIR_NAME
    content_lib = env_content / PYTHON_LIB_DIR_NAME
    _reject_symlink_chain(
        (env_dir, env_content, content_lib), label=PYTHON_LIB_DIR_NAME
    )
    if not content_lib.is_dir():
        return None
    _assert_safe_subpath(content_lib, app_dir, label=PYTHON_LIB_DIR_NAME)
    return content_lib


def _collect_safe_py_files(root_dir: Path) -> list[Path]:
    py_files: list[Path] = []
    for root, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(
            d for d in dirs if d != PYCACHE_DIR_NAME and not d.startswith(".")
        )
        for d in dirs:
            _assert_safe_subpath(
                Path(root) / d, root_dir, label=PYTHON_LIB_DIR_NAME
            )
        for file in sorted(files):
            if file.endswith(PY_FILE_SUFFIX) and not file.startswith("."):
                fpath = Path(root) / file
                _assert_safe_subpath(fpath, root_dir, label=PYTHON_LIB_DIR_NAME)
                py_files.append(fpath)
    return py_files


def _compile_python_source(src: str, filename: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        compile(src, filename, "exec")


def _validate_py_file_syntax(path: Path, *, label: str) -> None:
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"{label} ({path}) is not valid UTF-8: {exc}"
        ) from exc
    _, src = _strip_bom(raw)
    try:
        _compile_python_source(src, str(path))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"{label} ({path}) is not valid Python: {exc}"
        ) from exc


def _copy_python_lib_tree(python_lib: Path, dest_lib: Path) -> None:
    if dest_lib.resolve() == python_lib.resolve():
        return
    _reject_symlink_chain((dest_lib,), label=PYTHON_ENV_FILES_DIR_NAME)
    src_files = _collect_safe_py_files(python_lib)
    for src in src_files:
        _validate_py_file_syntax(src, label=_SHARED_MODULE_LABEL)
    if dest_lib.exists():
        shutil.rmtree(dest_lib)
    dest_lib.mkdir(parents=True, exist_ok=True)
    for src in src_files:
        dst = dest_lib / src.relative_to(python_lib)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _make_env_file_id(
    rel_content: str, rel_env: str, used_ids: set[str]
) -> str:
    raw_id = (
        rel_content.replace("/", "-")
        .replace(PY_FILE_SUFFIX, "")
        .replace(INIT_STEM_NAME, "init")
        .replace("_", "-")
    )
    clean_id = re.sub(r"[^a-zA-Z0-9-_]", "-", raw_id).strip("-_")
    if len(clean_id) < 5:  # noqa: PLR2004
        clean_id = f"pyenv-{clean_id}"
    clean_id = clean_id[:36].rstrip("-_")
    if clean_id in used_ids:
        base_id = clean_id[:29].rstrip("-_")
        suffix = hashlib.sha256(rel_env.encode("utf-8")).hexdigest()[:6]
        clean_id = f"{base_id}-{suffix}"
        nonce = 1
        while clean_id in used_ids:
            suffix = hashlib.sha256(f"{rel_env}:{nonce}".encode()).hexdigest()[
                :6
            ]
            clean_id = f"{base_id}-{suffix}"
            nonce += 1
    used_ids.add(clean_id)
    return clean_id


def _load_preserved_env_entries(
    python_env_dir: Path, dest_dir: Path
) -> list[dict[str, object]]:
    yaml_path = python_env_dir / PYTHON_ENV_MANIFEST_FILENAME
    _reject_symlink_chain(
        (python_env_dir, yaml_path), label=PYTHON_ENV_FILES_DIR_NAME
    )
    if not yaml_path.is_file():
        return []
    _assert_safe_subpath(yaml_path, dest_dir, label=PYTHON_ENV_FILES_DIR_NAME)
    try:
        parsed = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PythonBundlerError(
            f"Existing {PYTHON_ENV_MANIFEST_FILENAME} ({yaml_path}) is not "
            f"valid UTF-8 YAML: {exc}"
        ) from exc
    if not isinstance(parsed, dict) or not isinstance(
        parsed.get(PYTHON_ENV_MANIFEST_KEY), list
    ):
        return []
    managed_prefix = f"{PYTHON_ENV_CONTENT_DIR_NAME}/{PYTHON_LIB_DIR_NAME}/"
    managed_root = managed_prefix.rstrip("/")
    preserved: list[dict[str, object]] = []
    for entry in parsed[PYTHON_ENV_MANIFEST_KEY]:
        if not isinstance(entry, dict):
            continue
        fp = entry.get(PYTHON_ENV_ENTRY_FILE_PATH_KEY)
        if isinstance(fp, str):
            norm_fp = PurePosixPath(fp).as_posix()
            if norm_fp.startswith(managed_prefix) or norm_fp == managed_root:
                continue
        preserved.append(dict(entry))
    return preserved


def synthesize_python_env_files(
    app_dir: Path, dest_dir: Path | None = None
) -> Path | None:
    """Synthesize pythonEnvFiles/content/ and pythonEnvFiles.yaml."""
    if dest_dir is None:
        dest_dir = app_dir

    python_lib = _locate_python_lib(app_dir)
    if python_lib is None:
        return None

    python_env_dir = dest_dir / PYTHON_ENV_FILES_DIR_NAME
    content_dir = python_env_dir / PYTHON_ENV_CONTENT_DIR_NAME
    dest_lib = content_dir / PYTHON_LIB_DIR_NAME
    preserved_entries = _load_preserved_env_entries(python_env_dir, dest_dir)
    _copy_python_lib_tree(python_lib, dest_lib)

    py_files = sorted(
        _collect_safe_py_files(dest_lib),
        key=lambda p: p.relative_to(python_env_dir).as_posix(),
    )
    for path in py_files:
        _validate_py_file_syntax(path, label=_SHARED_MODULE_LABEL)

    manifest_entries: list[dict[str, object]] = list(preserved_entries)
    used_ids: set[str] = {
        name
        for entry in preserved_entries
        if isinstance((name := entry.get(PYTHON_ENV_ENTRY_NAME_KEY)), str)
        and name
    }
    for path in py_files:
        rel_content = path.relative_to(content_dir).as_posix()
        rel_env = path.relative_to(python_env_dir).as_posix()
        manifest_entries.append(
            {
                PYTHON_ENV_ENTRY_NAME_KEY: _make_env_file_id(
                    rel_content, rel_env, used_ids
                ),
                PYTHON_ENV_ENTRY_FILE_PATH_KEY: rel_env,
            }
        )

    manifest_entries.sort(
        key=lambda item: str(item.get(PYTHON_ENV_ENTRY_FILE_PATH_KEY, ""))
    )
    python_env_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = python_env_dir / PYTHON_ENV_MANIFEST_FILENAME
    with yaml_path.open("w", encoding="utf-8") as f:
        yaml.dump(
            {PYTHON_ENV_MANIFEST_KEY: manifest_entries},
            f,
            default_flow_style=False,
            sort_keys=False,
        )

    return python_env_dir


def _resolve_relative_base(
    module_name: str, level: int, *, is_package: bool
) -> list[str] | None:
    """Package parts that a `from <level dots> ...` import is relative to."""
    parts = module_name.split(".")
    pkg_parts = parts if is_package else parts[:-1]
    drop = level - 1
    if drop > len(pkg_parts):
        return None
    return pkg_parts[: len(pkg_parts) - drop]


def _is_type_checking_guard(expr: ast.expr) -> bool:
    if (isinstance(expr, ast.Name) and expr.id == TYPE_CHECKING_NAME) or (
        isinstance(expr, ast.Attribute) and expr.attr == TYPE_CHECKING_NAME
    ):
        return True
    return (
        isinstance(expr, ast.BoolOp)
        and isinstance(expr.op, ast.And)
        and any(_is_type_checking_guard(v) for v in expr.values)
    )


def _resolve_import_from_base(
    node: ast.ImportFrom, module_name: str, *, is_package: bool
) -> list[str] | None:
    if node.level == 0:
        return node.module.split(".") if node.module else None
    prefix = _resolve_relative_base(
        module_name, node.level, is_package=is_package
    )
    if prefix is None:
        return None
    return [*prefix, *(node.module.split(".") if node.module else [])]


class _ModuleDepVisitor(ast.NodeVisitor):
    """Collect candidate imported module names while skipping TYPE_CHECKING."""

    def __init__(self, module_name: str, *, is_package: bool) -> None:
        self._module_name = module_name
        self._is_package = is_package
        self.deps: set[str] = set()

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        if _is_type_checking_guard(test):
            for stmt in node.orelse:
                self.visit(stmt)
            return
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            op = test.operand
            if (isinstance(op, ast.Name) and op.id == TYPE_CHECKING_NAME) or (
                isinstance(op, ast.Attribute) and op.attr == TYPE_CHECKING_NAME
            ):
                for stmt in node.body:
                    self.visit(stmt)
                return
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.deps.add(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = _resolve_import_from_base(
            node, self._module_name, is_package=self._is_package
        )
        if base is None:
            return
        if base:
            self.deps.add(".".join(base))
        for alias in node.names:
            if alias.name != "*":
                self.deps.add(".".join([*base, alias.name]))


def _get_module_dependencies(
    module_name: str, source: str, *, is_package: bool = False
) -> set[str]:
    """Candidate module names imported by `source` (unknown names are ignored).

    `from pkg import name` records `pkg` AND `pkg.name` (a submodule if it
    exists); relative imports are resolved against `module_name`, which is a
    package (`__init__.py`) when `is_package` is true. Imports guarded by
    `if TYPE_CHECKING:` (or `if typing.TYPE_CHECKING:`) are skipped so
    type-only imports are not bundled or executed at runtime.
    """
    _, body = _strip_bom(source)
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        return set()

    visitor = _ModuleDepVisitor(module_name, is_package=is_package)
    visitor.visit(tree)
    return visitor.deps


def _parent_module_names(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts))]


def _depends_transitively(
    src: str,
    target: str,
    deps: dict[str, set[str]],
    modules: dict[str, str],
) -> bool:
    seen: set[str] = {src}
    stack = [d for d in deps.get(src, set()) if d in modules]
    while stack:
        curr = stack.pop()
        if curr == target:
            return True
        if curr in seen:
            continue
        seen.add(curr)
        stack.extend(
            d for d in deps.get(curr, set()) if d in modules and d not in seen
        )
    return False


def _non_cyclic_parents(
    candidate: str,
    owner: str,
    deps: dict[str, set[str]],
    modules: dict[str, str],
) -> list[str]:
    return [
        parent
        for parent in _parent_module_names(candidate)
        if parent in modules
        and not _depends_transitively(parent, owner, deps, modules)
    ]


def _topo_sort_modules(
    modules: dict[str, str], packages: frozenset[str] | set[str] = frozenset()
) -> list[tuple[str, str]]:
    deps = {
        mod: _get_module_dependencies(mod, src, is_package=mod in packages)
        for mod, src in modules.items()
    }
    visited: set[str] = set()
    temp: set[str] = set()
    order: list[str] = []

    def _neighbors(node: str) -> list[str]:
        result: list[str] = []
        for dep in sorted(deps.get(node, set())):
            if dep in modules:
                result.append(dep)
            result.extend(_non_cyclic_parents(dep, node, deps, modules))
        result.extend(_non_cyclic_parents(node, node, deps, modules))
        return result

    def visit(node: str) -> None:
        if node in temp or node in visited:
            return
        temp.add(node)
        for dep in _neighbors(node):
            visit(dep)
        temp.remove(node)
        visited.add(node)
        order.append(node)

    for mod in sorted(modules):
        visit(mod)

    return [(m, modules[m]) for m in order]


def _bundle_digest(sorted_modules: list[tuple[str, str]]) -> str:
    hasher = hashlib.sha256()
    for m, src in sorted_modules:
        hasher.update(m.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(src.encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def _module_digest(module_name: str, source: str) -> str:
    hasher = hashlib.sha256()
    hasher.update(module_name.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(source.encode("utf-8"))
    hasher.update(b"\0")
    return hasher.hexdigest()


def _module_filename(module_name: str, *, is_package: bool) -> str:
    base = module_name.replace(".", "/")
    return (
        f"{base}/{INIT_PY_FILENAME}"
        if is_package
        else f"{base}{PY_FILE_SUFFIX}"
    )


def _compute_ancestor_packages(
    module_names: list[str] | set[str] | dict[str, str],
    packages: frozenset[str] | set[str],
) -> set[str]:
    ancestors: set[str] = set(packages)
    for mod in module_names:
        ancestors.update(_parent_module_names(mod))
    return ancestors


def _format_tuple_assignment(
    var_name: str, entries: list[tuple[object, ...]]
) -> list[str]:
    return [
        f"    {var_name} = (",
        *(f"        {entry!r}," for entry in entries),
        "    )",
    ]


def _render_bundle(
    sorted_modules: list[tuple[str, str]], packages: frozenset[str] | set[str]
) -> tuple[str, str]:
    """Return `(digest, bundle_text)` for a topologically sorted module list.

    Single source of truth for the pure-Python AST bundle format:
    `bundle_shared_python` emits it and `strip_shared_bundles` /
    `inspect_shared_bundle` re-render it to verify an entrypoint's block.
    """
    digest = _bundle_digest(sorted_modules)
    mod_entries: list[tuple[object, ...]] = [
        (
            m,
            m in packages,
            _module_filename(m, is_package=m in packages),
            _module_digest(m, src),
            src,
        )
        for m, src in sorted_modules
    ]

    bundle_lines = [
        f'if {BUNDLE_SENTINEL_NAME} := "{digest}":',
        *_format_tuple_assignment(_BUNDLE_MODS_VAR, mod_entries),
        _BUNDLE_LOADER_BODY,
    ]
    return digest, "\n".join(bundle_lines) + "\n"


def _is_valid_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == BUNDLE_DIGEST_HEX_LEN
        and all(ch in _HEX_CHARS for ch in value)
    )


def _node_references_sentinel(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == BUNDLE_SENTINEL_NAME
        for child in ast.walk(node)
    )


def _extract_valid_bundle_header_digest(node: ast.If) -> str | None:
    """Return 64-char hex digest if ``node`` is a valid bundle ``if`` header."""
    if node.orelse:
        return None
    test = node.test
    if (
        isinstance(test, ast.NamedExpr)
        and isinstance(test.target, ast.Name)
        and test.target.id == BUNDLE_SENTINEL_NAME
        and isinstance(test.value, ast.Constant)
        and _is_valid_digest(test.value.value)
    ):
        return test.value.value
    return None


@dataclass(frozen=True)
class _BundleAstScan:
    """Result of scanning a Python source file's AST for bundle blocks."""

    bundle_nodes: tuple[ast.If, ...] = ()
    error: str | None = None


def _scan_bundle_ast(content: str, ep: Path) -> _BundleAstScan:
    _, body = _strip_bom(content)
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        if BUNDLE_SENTINEL_NAME in content:
            return _BundleAstScan(
                error=f"Unparsable {BUNDLE_SENTINEL_NAME} block in {ep}"
            )
        return _BundleAstScan()

    sentinel_names = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id == BUNDLE_SENTINEL_NAME
    ]
    if not sentinel_names:
        return _BundleAstScan()

    top_level_ifs = tuple(
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.If) and _node_references_sentinel(stmt.test)
    )
    if not top_level_ifs:
        return _BundleAstScan(
            error=(
                f"Malformed or stray {BUNDLE_SENTINEL_NAME} reference in {ep}"
            )
        )
    if len(top_level_ifs) > 1:
        return _BundleAstScan(
            bundle_nodes=top_level_ifs,
            error=(
                f"Block tampered in Console: {len(top_level_ifs)} shared "
                f"bundle blocks in {ep} (expected 1)"
            ),
        )
    node = top_level_ifs[0]
    if _extract_valid_bundle_header_digest(node) is None:
        return _BundleAstScan(
            bundle_nodes=top_level_ifs,
            error=(
                f"Malformed {BUNDLE_SENTINEL_NAME} header in {ep} "
                f"(expected top-level `if {BUNDLE_SENTINEL_NAME} := "
                f'"<64-hex>":` with no else clause).'
            ),
        )
    if len(sentinel_names) != 1:
        return _BundleAstScan(
            bundle_nodes=top_level_ifs,
            error=(
                f"Block tampered in Console: stray {BUNDLE_SENTINEL_NAME} "
                f"reference in {ep}"
            ),
        )
    return _BundleAstScan(bundle_nodes=top_level_ifs)


def _slice_node_lines(content: str, node: ast.stmt) -> str:
    assert node.end_lineno is not None
    lines = _split_python_lines(content)
    return "".join(lines[node.lineno - 1 : node.end_lineno])


def _remove_nodes_from_source(content: str, nodes: tuple[ast.If, ...]) -> str:
    bom, body = _strip_bom(content)
    lines = _split_python_lines(body)
    for node in sorted(nodes, key=lambda n: n.lineno, reverse=True):
        assert node.end_lineno is not None
        del lines[node.lineno - 1 : node.end_lineno]
    return bom + "".join(lines)


def _leading_header_line_count(lines: list[str]) -> int:
    """Return number of leading shebang / PEP 263 coding lines (0, 1, or 2)."""
    if not lines:
        return 0
    count = 0
    if lines[0].startswith("#!") or _PEP263_CODING_RE.match(lines[0]):
        count = 1
    if len(lines) >= 2 and _PEP263_CODING_RE.match(lines[1]):  # noqa: PLR2004
        line0 = lines[0].lstrip(" \t\f")
        if not line0.strip() or line0.startswith("#"):
            count = 2
    return count


def _find_header_anchor_stmt(tree: ast.Module) -> ast.stmt | None:
    anchor: ast.stmt | None = None
    for i, node in enumerate(tree.body):
        if (
            i == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            anchor = node
            continue
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == FUTURE_MODULE_NAME
        ):
            anchor = node
            continue
        break
    return anchor


def _split_semicolon_after_stmt(
    lines: list[str], stmt: ast.stmt
) -> tuple[str, str] | None:
    if stmt.end_lineno is None or stmt.end_col_offset is None:
        return None
    line_idx = stmt.end_lineno - 1
    stmt_bytes = lines[line_idx].encode("utf-8")
    prefix_part = stmt_bytes[: stmt.end_col_offset].decode("utf-8")
    rest_part = stmt_bytes[stmt.end_col_offset :].decode("utf-8")
    stripped_rest = rest_part.lstrip(" \t")
    if not stripped_rest.startswith(";"):
        return None
    after_semi = stripped_rest[1:].lstrip(" \t")
    if not after_semi or after_semi.startswith(("\n", "\r", "#")):
        return None
    before_lines = "".join(lines[:line_idx])
    after_lines = "".join(lines[line_idx + 1 :])
    return before_lines + prefix_part + "\n", after_semi + after_lines


def _split_for_bundle_insert(content: str) -> tuple[str, str]:
    """Split ``content`` into ``(head, tail)`` after BOM, shebang, PEP 263
    coding cookie, optional leading module docstring, and ``from __future__``
    imports (splitting same-line semicolon statements cleanly).
    """
    bom, body = _strip_bom(content)
    lines = _split_python_lines(body)
    header_lines = _leading_header_line_count(lines)

    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        tree = None

    anchor = _find_header_anchor_stmt(tree) if tree is not None else None
    if anchor is not None and anchor.end_lineno is not None:
        semi_split = _split_semicolon_after_stmt(lines, anchor)
        if semi_split is not None:
            head_part, tail_part = semi_split
            return bom + head_part, tail_part
        split_line = max(header_lines, anchor.end_lineno)
    else:
        split_line = header_lines

    if split_line == 0:
        return bom, body

    head = "".join(lines[:split_line])
    tail = "".join(lines[split_line:])
    if head and not head.endswith(("\n", "\r")):
        head += "\n"
    return bom + head, tail


def _collect_search_paths(source_root: Path) -> list[Path]:
    search_paths: list[Path] = []
    env_dir = source_root / PYTHON_ENV_FILES_DIR_NAME
    env_content = env_dir / PYTHON_ENV_CONTENT_DIR_NAME
    env_plib = env_content / PYTHON_LIB_DIR_NAME
    _reject_symlink_chain(
        (env_dir, env_content, env_plib), label=PYTHON_LIB_DIR_NAME
    )
    if env_content.is_dir():
        search_paths.append(env_content)

    direct_plib = source_root / PYTHON_LIB_DIR_NAME
    _reject_symlink_chain((direct_plib,), label=PYTHON_LIB_DIR_NAME)
    if direct_plib.is_dir():
        search_paths.append(source_root)
    return search_paths


def _load_available_modules(
    source_root: Path,
) -> tuple[dict[str, str], dict[str, Path], set[str]]:
    available_modules: dict[str, str] = {}
    module_paths: dict[str, Path] = {}
    packages: set[str] = set()
    for sp in _collect_search_paths(source_root):
        plib = sp / PYTHON_LIB_DIR_NAME
        _reject_symlink_chain((plib,), label=PYTHON_LIB_DIR_NAME)
        if not plib.is_dir():
            continue
        _assert_safe_subpath(plib, source_root, label=PYTHON_LIB_DIR_NAME)
        for path in _collect_safe_py_files(plib):
            rel = path.relative_to(sp).as_posix()
            mod_name = rel.removesuffix(PY_FILE_SUFFIX).replace("/", ".")
            if mod_name.endswith(INIT_MODULE_SUFFIX):
                mod_name = mod_name.removesuffix(INIT_MODULE_SUFFIX)
                packages.add(mod_name)
            try:
                _, mod_src = _strip_bom(path.read_text(encoding="utf-8"))
                available_modules[mod_name] = mod_src
            except UnicodeDecodeError as exc:
                raise PythonBundlerError(
                    f"{_SHARED_MODULE_LABEL} {mod_name} ({path}) is not valid "
                    f"UTF-8: {exc}"
                ) from exc
            module_paths[mod_name] = path
    return available_modules, module_paths, packages


def _compute_dependency_closure(
    content: str, available_modules: dict[str, str], packages: set[str]
) -> set[str]:
    deps = _get_module_dependencies(_ENTRYPOINT_MODULE_NAME, content)
    closure: set[str] = set()
    queue = sorted(deps)
    while queue:
        curr = queue.pop(0)
        if curr not in available_modules or curr in closure:
            continue
        closure.add(curr)
        for parent in _parent_module_names(curr):
            if parent in available_modules and parent not in closure:
                queue.append(parent)
        mod_deps = _get_module_dependencies(
            curr, available_modules[curr], is_package=curr in packages
        )
        queue.extend(sorted(d for d in mod_deps if d not in closure))
    return closure


def _validate_closure_syntax(
    closure: set[str],
    validated: set[str],
    available_modules: dict[str, str],
    module_paths: dict[str, Path],
) -> None:
    for m in sorted(closure - validated):
        try:
            _compile_python_source(available_modules[m], str(module_paths[m]))
        except (SyntaxError, ValueError) as exc:
            raise PythonBundlerError(
                f"{_SHARED_MODULE_LABEL} {m} ({module_paths[m]}) is not valid "
                f"Python: {exc}"
            ) from exc
        validated.add(m)


def _strip_existing_bundles_for_rebundle(original: str, ep: Path) -> str:
    scan = _scan_bundle_ast(original, ep)
    if scan.error is not None:
        raise BundleDigestMismatchError(scan.error)
    if scan.bundle_nodes:
        return _remove_nodes_from_source(original, scan.bundle_nodes)
    return original


def _bundle_single_entrypoint(
    ep: Path,
    app_dir: Path,
    available_modules: dict[str, str],
    module_paths: dict[str, Path],
    packages: set[str],
    validated: set[str],
    *,
    max_bundle_bytes: int,
    native_python_env: bool,
) -> int:
    _assert_safe_subpath(ep, app_dir, label=_APP_DIR_LABEL)
    try:
        original = ep.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid UTF-8: {exc}"
        ) from exc

    content = _strip_existing_bundles_for_rebundle(original, ep)
    _, parse_body = _strip_bom(content)
    try:
        _compile_python_source(parse_body, str(ep))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid Python: {exc}"
        ) from exc

    if native_python_env:
        if content != original:
            ep.write_bytes(content.encode("utf-8"))
        return 0

    closure = _compute_dependency_closure(content, available_modules, packages)
    if not closure:
        if content != original:
            ep.write_bytes(content.encode("utf-8"))
        return 0

    _validate_closure_syntax(
        closure, validated, available_modules, module_paths
    )
    subset_modules = {m: available_modules[m] for m in closure}
    sorted_modules = _topo_sort_modules(subset_modules, packages)
    _digest, bundle_text = _render_bundle(sorted_modules, packages)

    bundle_size = len(bundle_text.encode("utf-8"))
    if bundle_size > max_bundle_bytes:
        raise BundleSizeError(
            f"Bundle for {ep} exceeded {max_bundle_bytes} bytes"
        )

    head, tail = _split_for_bundle_insert(content)
    ep.write_bytes((head + bundle_text + tail).encode("utf-8"))
    return bundle_size


def bundle_shared_python(
    app_dir: Path,
    *,
    source_root: Path | None = None,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES_PER_FILE,
    native_python_env: bool = False,
) -> dict[str, int]:
    """Tree-shaking pure-Python AST bundler.

    Inserts one `if _CXAS_SHARED_BUNDLE := "<sha256>":` block per entrypoint
    without touching any other byte of the entrypoint, so
    `strip_shared_bundles` restores it exactly. Raises `PythonBundlerError` if
    a bundled shared module or entrypoint is not valid UTF-8 Python or contains
    symlinks.
    """
    if source_root is None:
        source_root = app_dir

    available_modules, module_paths, packages = _load_available_modules(
        source_root
    )
    entrypoints = _discover_entrypoints(app_dir)

    validated: set[str] = set()
    results: dict[str, int] = {}
    for ep in entrypoints:
        results[str(ep)] = _bundle_single_entrypoint(
            ep,
            app_dir,
            available_modules,
            module_paths,
            packages,
            validated,
            max_bundle_bytes=max_bundle_bytes,
            native_python_env=native_python_env,
        )
    return results


def _parse_bundle_module_name(filename: str) -> tuple[str, bool] | None:
    """Validate a bundled module filename and return ``(mod_name, is_pkg)``."""
    if (
        not filename
        or filename.startswith("/")
        or "\\" in filename
        or ".." in filename.split("/")
        or not filename.endswith(PY_FILE_SUFFIX)
    ):
        return None
    mod_name = filename.removesuffix(PY_FILE_SUFFIX).replace("/", ".")
    is_pkg = False
    if mod_name.endswith(INIT_MODULE_SUFFIX):
        mod_name = mod_name.removesuffix(INIT_MODULE_SUFFIX)
        is_pkg = True
    if mod_name != PYTHON_LIB_DIR_NAME and not mod_name.startswith(
        PYTHON_LIB_MODULE_PREFIX
    ):
        return None
    if not all(part.isidentifier() for part in mod_name.split(".")):
        return None
    return mod_name, is_pkg


def _extract_mods_assign_value(tree: ast.Module, ep: Path) -> ast.expr:
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.If):
        raise BundleDigestMismatchError(
            f"Malformed shared bundle block in {ep}"
        )
    matches = [
        stmt.value
        for stmt in tree.body[0].body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == _BUNDLE_MODS_VAR
    ]
    if len(matches) != 1:
        raise BundleDigestMismatchError(
            f"Missing or duplicate {_BUNDLE_MODS_VAR} in {ep}"
        )
    return matches[0]


def _validate_bundle_mod_entry(
    entry: object, ep: Path
) -> tuple[str, bool, str]:
    if not isinstance(entry, tuple) or len(entry) != 5:  # noqa: PLR2004
        raise BundleDigestMismatchError(f"Tampered source repr in {ep}")
    declared_mod, is_pkg_flag, filename, mod_digest, src = entry
    if not (
        isinstance(declared_mod, str)
        and isinstance(is_pkg_flag, bool)
        and isinstance(filename, str)
        and isinstance(mod_digest, str)
        and isinstance(src, str)
    ):
        raise BundleDigestMismatchError(f"Tampered source repr in {ep}")
    parsed_name = _parse_bundle_module_name(filename)
    if parsed_name is None:
        raise BundleDigestMismatchError(
            f"Invalid bundled module filename {filename!r} in {ep}"
        )
    mod_name, is_pkg = parsed_name
    if mod_name != declared_mod or is_pkg != is_pkg_flag:
        raise BundleDigestMismatchError(
            f"Mismatched bundled module {declared_mod!r} vs {filename!r} "
            f"in {ep}"
        )
    return mod_name, is_pkg, src


def _parse_bundled_modules(
    bundle_text: str, ep: Path
) -> tuple[dict[str, str], set[str], ast.Module]:
    """Extract `({module: source}, packages, tree)` from a bundle block.

    Parses `_CXAS_MODS = (...)` with `ast.literal_eval`; any malformed,
    duplicate, or empty entry raises `BundleDigestMismatchError`.
    """
    try:
        tree = ast.parse(bundle_text)
    except (SyntaxError, ValueError):
        raise BundleDigestMismatchError(
            f"Unparsable shared bundle in {ep}"
        ) from None

    value_node = _extract_mods_assign_value(tree, ep)
    try:
        raw_entries = ast.literal_eval(value_node)
    except (SyntaxError, ValueError):
        raise BundleDigestMismatchError(
            f"Tampered {_BUNDLE_MODS_VAR} literal in {ep}"
        ) from None

    if not isinstance(raw_entries, tuple) or not raw_entries:
        raise BundleDigestMismatchError(f"Empty shared bundle in {ep}")

    parsed_modules: dict[str, str] = {}
    packages: set[str] = set()
    for entry in raw_entries:
        mod_name, is_pkg, src = _validate_bundle_mod_entry(entry, ep)
        if is_pkg:
            packages.add(mod_name)
        if mod_name in parsed_modules:
            raise BundleDigestMismatchError(
                f"Duplicate bundled module {mod_name!r} in {ep}"
            )
        parsed_modules[mod_name] = src
    return parsed_modules, packages, tree


def _local_module_source(local_source_dir: Path, module: str) -> str | None:
    """Local source of a bundled module (`python_lib.x` keyed from the root)."""
    rel = module.replace(".", "/")
    for root in (
        local_source_dir,
        local_source_dir
        / PYTHON_ENV_FILES_DIR_NAME
        / PYTHON_ENV_CONTENT_DIR_NAME,
    ):
        for candidate in (
            root / f"{rel}{PY_FILE_SUFFIX}",
            root / rel / INIT_PY_FILENAME,
        ):
            _reject_symlink_chain((candidate,), label=PYTHON_LIB_DIR_NAME)
            if candidate.is_file():
                _assert_safe_subpath(
                    candidate, local_source_dir, label=PYTHON_LIB_DIR_NAME
                )
                try:
                    _, local_src = _strip_bom(
                        candidate.read_text(encoding="utf-8")
                    )
                    return local_src
                except UnicodeDecodeError as exc:
                    raise PythonBundlerError(
                        f"{_SHARED_MODULE_LABEL} {module} ({candidate}) is "
                        f"not valid UTF-8: {exc}"
                    ) from exc
    return None


def _normalize_block(text: str) -> str:
    return text.replace("\r\n", "\n").strip("\r\n")


def _verify_bundle_node(
    content: str, node: ast.If, ep: Path
) -> tuple[dict[str, str], set[str]]:
    expected_digest = _extract_valid_bundle_header_digest(node)
    assert expected_digest is not None
    _, body = _strip_bom(content)
    bundle_text = _slice_node_lines(body, node)

    parsed_modules, packages, tree = _parse_bundled_modules(bundle_text, ep)
    sorted_modules = _topo_sort_modules(parsed_modules, packages)
    actual_digest, expected_text = _render_bundle(sorted_modules, packages)

    if actual_digest != expected_digest:
        raise BundleDigestMismatchError(
            "Block tampered in Console: digest mismatch "
            f"({actual_digest} != {expected_digest})"
        )
    if ast.dump(ast.parse(expected_text)) != ast.dump(tree):
        raise BundleDigestMismatchError(
            f"Block tampered in Console: unexpected statements in {ep}"
        )
    if _normalize_block(bundle_text) != _normalize_block(expected_text):
        raise BundleDigestMismatchError(
            f"Block tampered in Console: unexpected content in {ep}"
        )
    return parsed_modules, packages


def _check_local_drift(
    parsed_modules: dict[str, str], local_source_dir: Path, ep: Path
) -> None:
    for m, src in parsed_modules.items():
        local_src = _local_module_source(local_source_dir, m)
        if local_src is not None and local_src != src:
            raise BundleDigestMismatchError(
                f"Drift between pulled block and local {PYTHON_LIB_DIR_NAME} "
                f"for {ep} ({m})"
            )


def _strip_single_entrypoint(
    ep: Path, *, app_dir: Path, local_source_dir: Path, force: bool
) -> bool:
    _assert_safe_subpath(ep, app_dir, label=_APP_DIR_LABEL)
    try:
        content = ep.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid UTF-8: {exc}"
        ) from exc

    scan = _scan_bundle_ast(content, ep)
    if not scan.bundle_nodes and scan.error is None:
        return False

    if force:
        if not scan.bundle_nodes:
            return False
        ep.write_bytes(
            _remove_nodes_from_source(content, scan.bundle_nodes).encode(
                "utf-8"
            )
        )
        return True

    if scan.error is not None:
        raise BundleDigestMismatchError(scan.error)

    node = scan.bundle_nodes[0]
    parsed_modules, _packages = _verify_bundle_node(content, node, ep)
    _check_local_drift(parsed_modules, local_source_dir, ep)
    ep.write_bytes(_remove_nodes_from_source(content, (node,)).encode("utf-8"))
    return True


def strip_shared_bundles(
    app_dir: Path, *, local_source_dir: Path | None = None, force: bool = False
) -> list[Path]:
    """Digest-checked strip helper for bundled entrypoints.

    Without `force`, an entrypoint must contain exactly one top-level
    `if _CXAS_SHARED_BUNDLE := "<64-hex>":` block (and no stray references)
    that matches `_render_bundle` verbatim (CRLF-normalized; same digest, AST,
    and text, including comments), and no embedded module may have drifted from
    `local_source_dir`; otherwise `BundleDigestMismatchError` is raised and the
    file is untouched. With `force`, every top-level bundle block is removed
    unchecked.
    """
    if local_source_dir is None:
        local_source_dir = app_dir

    stripped: list[Path] = []
    for ep in _discover_entrypoints(app_dir):
        if _strip_single_entrypoint(
            ep, app_dir=app_dir, local_source_dir=local_source_dir, force=force
        ):
            stripped.append(ep)
    return stripped


@dataclass(frozen=True)
class SharedBundleInspection:
    """Result of inspecting an entrypoint for ``_CXAS_SHARED_BUNDLE``."""

    has_bundle: bool
    bundled_modules: frozenset[str] = frozenset()
    ancestor_packages: frozenset[str] = frozenset()
    error: str | None = None


def inspect_shared_bundle(content: str, ep: Path) -> SharedBundleInspection:
    """Validate an entrypoint's ``_CXAS_SHARED_BUNDLE`` AST block, if present.

    Checks for a single top-level ``if _CXAS_SHARED_BUNDLE := "<64-hex>":``
    block (ignoring strings/docstrings), exact digest/AST/byte match against
    ``_render_bundle``, and returns the embedded module and ancestor package
    sets.
    """
    scan = _scan_bundle_ast(content, ep)
    if not scan.bundle_nodes and scan.error is None:
        return SharedBundleInspection(has_bundle=False)
    if scan.error is not None:
        return SharedBundleInspection(has_bundle=True, error=scan.error)

    try:
        parsed_modules, packages = _verify_bundle_node(
            content, scan.bundle_nodes[0], ep
        )
    except BundleDigestMismatchError as exc:
        return SharedBundleInspection(
            has_bundle=True,
            error=f"Invalid {BUNDLE_SENTINEL_NAME} block: {exc}",
        )

    ancestor_packages = _compute_ancestor_packages(parsed_modules, packages)
    return SharedBundleInspection(
        has_bundle=True,
        bundled_modules=frozenset(parsed_modules),
        ancestor_packages=frozenset(ancestor_packages),
    )
