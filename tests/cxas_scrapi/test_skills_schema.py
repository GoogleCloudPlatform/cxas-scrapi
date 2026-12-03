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

"""Schema validation tests for `.agents/skills/` SKILL.md files."""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

ROOT_DIR = pathlib.Path(__file__).resolve().parents[2]
SKILLS_DIR = ROOT_DIR / ".agents" / "skills"

ALLOWED_FRONTMATTER_KEYS = frozenset(
    {
        "name",
        "description",
        "license",
        "compatibility",
        "metadata",
        "allowed-tools",
    }
)
SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_COMPATIBILITY_LENGTH = 500


def validate_skill_markdown(
    skill_md_path: pathlib.Path,
    *,
    require_name_matches_dir: bool,
) -> dict[str, object]:
    """Validate a SKILL.md file against the Agent Skills frontmatter spec.

    Args:
        skill_md_path: Path to the SKILL.md file to validate.
        require_name_matches_dir: Whether ``frontmatter["name"]`` must equal
            the parent directory name (enforced for top-level skills).

    Returns:
        Parsed YAML frontmatter mapping when valid.

    Raises:
        ValueError: If frontmatter delimiters, YAML, schema fields, or body
            fail validation.
    """
    content = skill_md_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(
            f"{skill_md_path}: frontmatter must start on line 1 with '---'"
        )

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break
    if closing_idx is None:
        raise ValueError(
            f"{skill_md_path}: frontmatter missing closing '---' delimiter"
        )

    frontmatter_raw = "\n".join(lines[1:closing_idx])
    try:
        frontmatter = yaml.safe_load(frontmatter_raw)
    except yaml.YAMLError as exc:
        raise ValueError(
            f"{skill_md_path}: invalid YAML frontmatter: {exc}"
        ) from exc

    if not isinstance(frontmatter, dict):
        raise ValueError(
            f"{skill_md_path}: frontmatter must parse as a YAML mapping"
        )

    unknown_keys = set(frontmatter.keys()) - ALLOWED_FRONTMATTER_KEYS
    if unknown_keys:
        raise ValueError(
            f"{skill_md_path}: unknown frontmatter keys: {sorted(unknown_keys)}"
        )

    name = frontmatter.get("name")
    if not isinstance(name, str) or not (1 <= len(name) <= MAX_NAME_LENGTH):
        raise ValueError(
            f"{skill_md_path}: 'name' must be a string of 1..{MAX_NAME_LENGTH} chars"
        )
    if not SKILL_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"{skill_md_path}: 'name' ({name!r}) must match {SKILL_NAME_PATTERN.pattern}"
        )
    if require_name_matches_dir and name != skill_md_path.parent.name:
        raise ValueError(
            f"{skill_md_path}: top-level 'name' ({name!r}) must match directory "
            f"name ({skill_md_path.parent.name!r})"
        )

    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(
            f"{skill_md_path}: 'description' must be a non-empty string"
        )
    if len(description.strip()) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(
            f"{skill_md_path}: 'description' length ({len(description.strip())}) "
            f"exceeds {MAX_DESCRIPTION_LENGTH} chars"
        )

    if "compatibility" in frontmatter:
        compatibility = frontmatter["compatibility"]
        if not isinstance(compatibility, str):
            raise ValueError(
                f"{skill_md_path}: 'compatibility' must be a string"
            )
        if len(compatibility.strip()) > MAX_COMPATIBILITY_LENGTH:
            raise ValueError(
                f"{skill_md_path}: 'compatibility' length "
                f"({len(compatibility.strip())}) exceeds {MAX_COMPATIBILITY_LENGTH} chars"
            )

    for optional_str_key in ("license", "allowed-tools"):
        if optional_str_key in frontmatter and not isinstance(
            frontmatter[optional_str_key], str
        ):
            raise ValueError(
                f"{skill_md_path}: '{optional_str_key}' must be a string"
            )

    if "metadata" in frontmatter:
        metadata = frontmatter["metadata"]
        if not isinstance(metadata, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in metadata.items()
        ):
            raise ValueError(
                f"{skill_md_path}: 'metadata' must be a string-to-string mapping"
            )

    body = "\n".join(lines[closing_idx + 1 :]).strip()
    if not body:
        raise ValueError(
            f"{skill_md_path}: markdown body after frontmatter must not be empty"
        )

    return frontmatter


def _get_top_level_skill_dirs() -> list[pathlib.Path]:
    if not SKILLS_DIR.exists():
        return []
    return sorted(
        entry
        for entry in SKILLS_DIR.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(".")
        and entry.name != "__pycache__"
    )


def _get_all_skill_markdowns() -> list[tuple[pathlib.Path, bool]]:
    if not SKILLS_DIR.exists():
        return []
    results: list[tuple[pathlib.Path, bool]] = []
    for skill_md in sorted(SKILLS_DIR.rglob("SKILL.md")):
        # Name == directory is enforced only on top-level skills because some
        # nested sub-skills (e.g., under ingestors/) use prefixed names.
        is_top_level = skill_md.parent.parent == SKILLS_DIR
        results.append((skill_md, is_top_level))
    return results


@pytest.mark.parametrize(
    "skill_dir",
    _get_top_level_skill_dirs(),
    ids=lambda p: p.name,
)
def test_top_level_skill_directory_has_skill_md(
    skill_dir: pathlib.Path,
) -> None:
    assert (skill_dir / "SKILL.md").is_file(), (
        f"Missing SKILL.md in top-level skill directory: {skill_dir}"
    )


@pytest.mark.parametrize(
    ("skill_md_path", "is_top_level"),
    _get_all_skill_markdowns(),
    ids=lambda item: (
        str(item.relative_to(ROOT_DIR))
        if isinstance(item, pathlib.Path)
        else ("top-level" if item else "nested")
    ),
)
def test_skill_markdown_matches_schema(
    skill_md_path: pathlib.Path,
    is_top_level: bool,
) -> None:
    validate_skill_markdown(
        skill_md_path,
        require_name_matches_dir=is_top_level,
    )


def test_validator_accepts_valid_skill_with_optional_fields(
    tmp_path: pathlib.Path,
) -> None:
    skill_dir = tmp_path / "valid-skill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\n"
        "name: valid-skill\n"
        "description: Useful skill description.\n"
        "license: Apache-2.0\n"
        "compatibility: Works with standard CLI tooling.\n"
        "allowed-tools: Bash Read\n"
        "metadata:\n"
        "  author: example\n"
        "  version: '1.0'\n"
        "---\n\n"
        "# Valid Skill\n\nBody instructions.\n",
        encoding="utf-8",
    )

    parsed = validate_skill_markdown(skill_md, require_name_matches_dir=True)
    assert parsed["name"] == "valid-skill"


INVALID_SKILL_CASES = [
    (
        "missing-fm",
        "# No frontmatter here\n",
        True,
        "must start on line 1",
    ),
    (
        "unclosed-fm",
        "---\nname: unclosed-fm\ndescription: Desc\n",
        True,
        "missing closing",
    ),
    (
        "bad-yaml",
        "---\nname: bad-yaml\ndescription: [unterminated\n---\n\nBody\n",
        True,
        "invalid YAML",
    ),
    (
        "unknown-key",
        "---\nname: unknown-key\ndescription: Desc\nextra: nope\n---\n\nBody\n",
        True,
        "unknown frontmatter keys",
    ),
    (
        "UpperCase",
        "---\nname: UpperCase\ndescription: Desc\n---\n\nBody\n",
        True,
        "must match",
    ),
    (
        "double--hyphen",
        "---\nname: double--hyphen\ndescription: Desc\n---\n\nBody\n",
        True,
        "must match",
    ),
    (
        "-leading-hyphen",
        "---\nname: -leading-hyphen\ndescription: Desc\n---\n\nBody\n",
        True,
        "must match",
    ),
    (
        "actual-dir",
        "---\nname: different-name\ndescription: Desc\n---\n\nBody\n",
        True,
        "must match directory",
    ),
    (
        "empty-desc",
        "---\nname: empty-desc\ndescription: '   '\n---\n\nBody\n",
        True,
        "non-empty string",
    ),
    (
        "long-desc",
        f"---\nname: long-desc\ndescription: {'a' * 1025}\n---\n\nBody\n",
        True,
        "exceeds 1024",
    ),
    (
        "long-compat",
        (
            "---\nname: long-compat\ndescription: Desc\n"
            f"compatibility: {'b' * 501}\n---\n\nBody\n"
        ),
        True,
        "exceeds 500",
    ),
    (
        "empty-body",
        "---\nname: empty-body\ndescription: Desc\n---\n\n   \n",
        True,
        "must not be empty",
    ),
]


@pytest.mark.parametrize(
    ("dir_name", "content", "require_match", "expected_error"),
    INVALID_SKILL_CASES,
    ids=[case[0] for case in INVALID_SKILL_CASES],
)
def test_validator_rejects_invalid_skill_markdown(
    tmp_path: pathlib.Path,
    dir_name: str,
    content: str,
    require_match: bool,
    expected_error: str,
) -> None:
    skill_dir = tmp_path / dir_name
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=expected_error):
        validate_skill_markdown(
            skill_md,
            require_name_matches_dir=require_match,
        )
