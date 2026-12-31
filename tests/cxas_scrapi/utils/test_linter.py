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


"""Tests for the linter framework, configuration, discovery, and runner."""

import json
import os
import typing
from pathlib import Path

import pytest
import yaml

from cxas_scrapi.core.app_tree import is_openapi_schema_file
from cxas_scrapi.utils.lint_context import (
    configured_model,
    extract_variable_schema,
    scan_category_manifests,
)
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    LintResult,
    Rule,
    RuleRegistry,
    Severity,
    _RuleRunner,
    build_context,
    build_registry,
    get_toolset_tools,
    reset_registry,
    rule,
    run_rules,
)

# ── Severity ─────────────────────────────────────────────────────────────


def test_severity_from_str() -> None:
    assert Severity.from_str("error") == Severity.ERROR
    assert Severity.from_str("WARNING") == Severity.WARNING
    assert Severity.from_str("Info") == Severity.INFO
    assert Severity.from_str("off") == Severity.OFF


def test_severity_from_str_invalid() -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        Severity.from_str("invalid")


# ── LintResult ───────────────────────────────────────────────────────────


def test_lint_result_str_format() -> None:
    result = LintResult(
        file="agents/root/instruction.txt",
        rule_id="I001",
        severity=Severity.ERROR,
        message="Missing required XML tag: <role>",
    )
    output = str(result)
    assert "[E]" in output
    assert "I001" in output
    assert "Missing required XML tag" in output


def test_lint_result_str_with_line() -> None:
    result = LintResult(
        file="agents/root/instruction.txt",
        rule_id="I004",
        severity=Severity.WARNING,
        message="Negative trigger",
        line=42,
    )
    output = str(result)
    assert "[W]" in output
    assert ":42" in output


def test_lint_result_to_dict() -> None:
    result = LintResult(
        file="app.json",
        rule_id="A001",
        severity=Severity.ERROR,
        message="Invalid JSON",
        line=5,
        fix_suggestion="Fix the JSON syntax",
    )
    d = result.to_dict()
    assert d["file"] == "app.json"
    assert d["rule_id"] == "A001"
    assert d["severity"] == "error"
    assert d["line"] == 5
    assert d["fix_suggestion"] == "Fix the JSON syntax"


# ── LintReport ───────────────────────────────────────────────────────────


def test_lint_report_add_and_counts() -> None:
    report = LintReport()
    report.add(LintResult("a.txt", "I001", Severity.ERROR, "err"))
    report.add(LintResult("b.txt", "I002", Severity.WARNING, "warn"))
    report.add(LintResult("c.txt", "I003", Severity.INFO, "info"))

    assert len(report.errors) == 1
    assert len(report.warnings) == 1
    assert len(report.results) == 3


def test_lint_report_to_json() -> None:
    report = LintReport()
    report.add(LintResult("a.txt", "I001", Severity.ERROR, "err"))

    parsed = json.loads(report.to_json())
    assert len(parsed) == 1
    assert parsed[0]["rule_id"] == "I001"
    assert parsed[0]["severity"] == "error"


def test_lint_report_empty(capsys: typing.Any) -> None:
    report = LintReport()
    report.print_summary()
    captured = capsys.readouterr()
    assert "All checks passed" in captured.out


# ── RuleRegistry ─────────────────────────────────────────────────────────


def test_rule_registry_lookup() -> None:
    registry = RuleRegistry()

    class DummyRule(Rule):
        id = "X001"
        name = "dummy"
        category = "test"
        default_severity = Severity.WARNING

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    r = DummyRule()
    registry.register(r)

    assert registry.get("X001") is r
    assert registry.get("X999") is None
    assert len(registry.rules_for_category("test")) == 1
    assert len(registry.rules_for_category("nonexistent")) == 0


def test_rule_decorator_deduplication() -> None:
    """@rule with same ID twice should not create duplicates."""
    from cxas_scrapi.utils.linter import _RULE_REGISTRY  # noqa: PLC0415

    # Record the initial count so the test is additive-safe
    initial_count = sum(len(v) for v in _RULE_REGISTRY.values())

    @rule("test_dedup")
    class DedupRule(Rule):
        id = "XDUP001"
        name = "dedup-test"
        description = "test"
        default_severity = Severity.INFO

        def check(
            self, fp: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    after_first = sum(len(v) for v in _RULE_REGISTRY.values())
    assert after_first == initial_count + 1

    # Applying @rule again with the same class/id should be a no-op
    @rule("test_dedup")
    class DedupRule2(Rule):
        id = "XDUP001"
        name = "dedup-test"
        description = "test"
        default_severity = Severity.INFO

        def check(
            self, fp: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    after_second = sum(len(v) for v in _RULE_REGISTRY.values())
    assert after_second == after_first, "Duplicate rule ID was registered twice"

    # Cleanup
    from cxas_scrapi.utils.linter import _REGISTERED_IDS  # noqa: PLC0415

    _RULE_REGISTRY["test_dedup"] = []
    _REGISTERED_IDS.discard(("XDUP001", "test_dedup", ""))


def test_reset_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """reset_registry() clears all registered rules."""
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        _REGISTERED_IDS,
        _RULE_REGISTRY,
    )

    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)

    # Ensure there are rules registered
    registry = build_registry()
    initial_count = len(registry.all_rules())
    assert initial_count >= 79  # noqa: PLR2004

    # Reset
    reset_registry()
    assert len(_RULE_REGISTRY) == 0
    assert len(_REGISTERED_IDS) == 0

    # build_registry re-imports, but since modules are already imported
    # the @rule decorators won't re-fire — registry stays empty
    registry_after = RuleRegistry()
    for _cat, rules in _RULE_REGISTRY.items():
        registry_after.register_all(rules)
    assert len(registry_after.all_rules()) == 0

    # Re-populate for other tests by forcing re-registration
    # (reload all rule submodules so decorators fire again)
    import importlib  # noqa: PLC0415
    import pkgutil  # noqa: PLC0415

    import cxas_scrapi.utils.lint_rules as lr_pkg  # noqa: PLC0415

    for mod_info in pkgutil.iter_modules(lr_pkg.__path__):
        mod = importlib.import_module(
            f"cxas_scrapi.utils.lint_rules.{mod_info.name}"
        )
        importlib.reload(mod)

    registry_restored = build_registry()
    restored_rules = registry_restored.all_rules()
    assert len(restored_rules) == initial_count
    assert len(restored_rules) == 112  # noqa: PLR2004
    assert {"V008", "S014", "A019", "S020"} <= {r.id for r in restored_rules}

    # Dynamic toggle to experimental profiles ON exposes C025 and P001-P006.
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    exp_rules = build_registry().all_rules()
    assert len(exp_rules) == 119  # noqa: PLR2004
    assert "C025" in {r.id for r in exp_rules}
    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    assert len(build_registry().all_rules()) == 112  # noqa: PLR2004


# ── LintConfig ───────────────────────────────────────────────────────────


def test_lint_config_load_defaults(tmp_path: typing.Any) -> None:
    config = LintConfig.load(tmp_path)
    assert config.app_dir == "."
    assert config.evals_dir == "evals/"
    assert config.rules == {}
    assert config.ignore == []


def test_lint_config_load_from_yaml(tmp_path: typing.Any) -> None:
    (tmp_path / "cxaslint.yaml").write_text(
        "app_dir: my_app/\n"
        "evals_dir: my_evals/\n"
        "rules:\n"
        "  I008: off\n"
        "  I003: error\n"
        "ignore:\n"
        "  - '**/__pycache__/**'\n"
    )
    config = LintConfig.load(tmp_path)
    assert config.app_dir == "my_app/"
    assert config.evals_dir == "my_evals/"
    assert config.rules["I008"] == Severity.OFF
    assert config.rules["I003"] == Severity.ERROR
    assert "**/__pycache__/**" in config.ignore


def test_lint_config_gecx_config_fallback(tmp_path: typing.Any) -> None:
    """LintConfig falls back to gecx-config.json for app_dir."""
    (tmp_path / "gecx-config.json").write_text(
        '{"app_dir": "cxas_app/", "gcp_project_id": "test"}'
    )
    config = LintConfig.load(tmp_path)
    assert config.app_dir == "cxas_app/"


def test_lint_config_cxaslint_overrides_gecx(tmp_path: typing.Any) -> None:
    """cxaslint.yaml app_dir takes precedence over gecx-config.json."""
    (tmp_path / "gecx-config.json").write_text('{"app_dir": "from_gecx/"}')
    (tmp_path / "cxaslint.yaml").write_text("app_dir: from_lint/\n")
    config = LintConfig.load(tmp_path)
    assert config.app_dir == "from_lint/"


def test_lint_config_severity_override() -> None:
    config = LintConfig()
    config.rules["I008"] = Severity.OFF

    class DummyRule(Rule):
        id = "I008"
        default_severity = Severity.ERROR

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    r = DummyRule()
    assert config.get_severity(r) == Severity.OFF


def test_lint_config_per_file_override() -> None:
    config = LintConfig()
    config.per_file = {"**/root_agent/**": {"I007": "off"}}

    class DummyRule(Rule):
        id = "I007"
        default_severity = Severity.INFO

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    r = DummyRule()
    root_path = "app/agents/root_agent/instruction.txt"
    assert config.get_severity(r, root_path) == Severity.OFF
    billing_path = "app/agents/billing/instruction.txt"
    assert config.get_severity(r, billing_path) == Severity.INFO


def test_lint_config_is_ignored() -> None:
    config = LintConfig()
    config.ignore = ["**/__pycache__/**", "**/test_*.py"]

    assert config.is_ignored("app/__pycache__/foo.pyc") is True
    assert config.is_ignored("tests/test_something.py") is True
    assert config.is_ignored("app/agents/root/instruction.txt") is False


def test_lint_config_find_project_root_resolves_relative_cwd(
    tmp_path: typing.Any,
    monkeypatch: typing.Any,
) -> None:
    """find_project_root(Path('.')) resolves cwd and finds ancestor config."""
    (tmp_path / "cxaslint.yaml").write_text("app_dir: cxas_app/Cymbal\n")
    nested_app = tmp_path / "cxas_app" / "Cymbal"
    nested_app.mkdir(parents=True)

    monkeypatch.chdir(nested_app)

    assert LintConfig.find_project_root(Path(".")) == tmp_path.resolve()


def test_lint_config_find_project_root_matches_gecx_config_json(
    tmp_path: typing.Any,
) -> None:
    """find_project_root matches ancestor gecx-config.json without cxaslint."""
    (tmp_path / "gecx-config.json").write_text(
        json.dumps({"app_dir": "cxas_app/Cymbal"}), encoding="utf-8"
    )
    nested_app = tmp_path / "cxas_app" / "Cymbal"
    nested_app.mkdir(parents=True)

    assert LintConfig.find_project_root(nested_app) == tmp_path.resolve()


def test_lint_config_find_project_root_handles_missing_home(
    tmp_path: typing.Any,
    monkeypatch: typing.Any,
) -> None:
    """find_project_root succeeds when Path.home() raises RuntimeError."""
    (tmp_path / "cxaslint.yaml").write_text("app_dir: cxas_app/Cymbal\n")
    nested_app = tmp_path / "cxas_app" / "Cymbal"
    nested_app.mkdir(parents=True)

    def _raise_no_home(cls: typing.Any) -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(_raise_no_home))

    assert LintConfig.find_project_root(nested_app) == tmp_path.resolve()


# ── Discovery ────────────────────────────────────────────────────────────


def _make_app(
    tmp_path: typing.Any, agents: typing.Any = None, tools: typing.Any = None
) -> None:
    """Helper to create a minimal app directory structure."""
    (tmp_path / "app.json").write_text(
        '{"name": "test", "displayName": "Test"}'
    )
    (tmp_path / "agents").mkdir()
    for name in agents or []:
        agent_dir = tmp_path / "agents" / name
        agent_dir.mkdir()
        (agent_dir / "instruction.txt").write_text("<role>test</role>")
        (agent_dir / f"{name}.json").write_text(f'{{"displayName": "{name}"}}')
    if tools:
        (tmp_path / "tools").mkdir()
        for name in tools:
            tool_dir = tmp_path / "tools" / name / "python_function"
            tool_dir.mkdir(parents=True)
            (tool_dir / "python_code.py").write_text(f"def {name}(): pass")


def test_discovery_direct_app_root(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent"])
    evals_dir = tmp_path / "evals"
    evals_dir.mkdir()

    discovery = Discovery(tmp_path, evals_dir)
    assert discovery.app_root == tmp_path


def test_discovery_nested_app_root(tmp_path: typing.Any) -> None:
    nested = tmp_path / "my_app"
    nested.mkdir()
    _make_app(nested, agents=["root_agent"])
    evals_dir = tmp_path / "evals"
    evals_dir.mkdir()

    discovery = Discovery(tmp_path, evals_dir)
    assert discovery.app_root == nested


def test_discovery_agents(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent", "billing_agent"])
    discovery = Discovery(tmp_path, tmp_path / "evals")

    agents = discovery.discover_agents()
    assert "root_agent" in agents
    assert "billing_agent" in agents
    assert agents["root_agent"].name == "instruction.txt"


def test_discovery_tools(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, tools=["get_balance", "transfer_funds"])
    discovery = Discovery(tmp_path, tmp_path / "evals")

    tools = discovery.discover_tools()
    assert "get_balance" in tools
    assert "transfer_funds" in tools


def test_discovery_callbacks(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent"])
    cb_dir = (
        tmp_path
        / "agents"
        / "root_agent"
        / "before_model_callbacks"
        / "greet_01"
    )
    cb_dir.mkdir(parents=True)
    (cb_dir / "python_code.py").write_text(
        "def before_model_callback(ctx, req): pass"
    )

    discovery = Discovery(tmp_path, tmp_path / "evals")
    callbacks = discovery.discover_callbacks()
    assert len(callbacks) == 1
    assert callbacks[0][0] == "root_agent"
    assert callbacks[0][1] == "before_model_callbacks"


def test_discovery_no_app(tmp_path: typing.Any) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    discovery = Discovery(empty, tmp_path / "evals")
    assert discovery.app_root is None
    assert discovery.discover_agents() == {}


def test_discovery_app_config(tmp_path: typing.Any) -> None:
    _make_app(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    assert discovery.discover_app_config().name == "app.json"


def test_discovery_agent_configs(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent"])
    discovery = Discovery(tmp_path, tmp_path / "evals")
    configs = discovery.discover_agent_configs()
    assert "root_agent" in configs


def test_discovery_nested_via_gecx_config(tmp_path: typing.Any) -> None:
    """gecx-config.json app_dir points to cxas_app/ which has a nested app."""
    cxas_app = tmp_path / "cxas_app" / "my-agent"
    cxas_app.mkdir(parents=True)
    _make_app(cxas_app, agents=["root_agent"])
    (tmp_path / "gecx-config.json").write_text('{"app_dir": "cxas_app/"}')

    config = LintConfig.load(tmp_path)
    app_dir = tmp_path / config.app_dir
    discovery = Discovery(app_dir, tmp_path / "evals")
    assert discovery.app_root == cxas_app


def test_discovery_toolsets_guardrails(tmp_path: typing.Any) -> None:
    _make_app(tmp_path)
    (tmp_path / "toolsets" / "crm_service").mkdir(parents=True)
    (tmp_path / "guardrails" / "profanity").mkdir(parents=True)

    discovery = Discovery(tmp_path, tmp_path / "evals")
    assert "crm_service" in discovery.discover_toolsets()
    assert "profanity" in discovery.discover_guardrails()


def test_discovery_tool_callbacks(tmp_path: typing.Any) -> None:
    """before_tool_callbacks and after_tool_callbacks are discovered."""
    _make_app(tmp_path, agents=["root_agent"])
    cb_dir = (
        tmp_path / "agents" / "root_agent" / "before_tool_callbacks" / "log_01"
    )
    cb_dir.mkdir(parents=True)
    (cb_dir / "python_code.py").write_text(
        "def before_tool_callback(t, i, ctx): pass"
    )

    discovery = Discovery(tmp_path, tmp_path / "evals")
    callbacks = discovery.discover_callbacks()
    tool_cbs = [cb for cb in callbacks if cb[1] == "before_tool_callbacks"]
    assert len(tool_cbs) == 1


def test_discovery_filtering(tmp_path: typing.Any) -> None:
    """Discovery filters agents, tools, callbacks, and configs if limited."""
    _make_app(
        tmp_path,
        agents=["root_agent", "billing_agent", "support_agent"],
        tools=["get_balance", "transfer_funds", "check_status"],
    )

    # Add a callback to root_agent and billing_agent
    for agent in ["root_agent", "billing_agent"]:
        cb_dir = (
            tmp_path / "agents" / agent / "before_model_callbacks" / "greet_01"
        )
        cb_dir.mkdir(parents=True)
        (cb_dir / "python_code.py").write_text("def cb(ctx, req): pass")

    # Discovery with limited agents and tools
    discovery = Discovery(
        tmp_path,
        tmp_path / "evals",
        limit_agents={"root_agent", "billing_agent"},
        limit_tools={"get_balance"},
    )

    # 1. Verify agents
    agents = discovery.discover_agents()
    assert "root_agent" in agents
    assert "billing_agent" in agents
    assert "support_agent" not in agents

    # 2. Verify tools
    tools = discovery.discover_tools()
    assert "get_balance" in tools
    assert "transfer_funds" not in tools
    assert "check_status" not in tools

    # 3. Verify callbacks
    callbacks = discovery.discover_callbacks()
    agent_names_in_callbacks = {cb[0] for cb in callbacks}
    assert "root_agent" in agent_names_in_callbacks
    assert "billing_agent" in agent_names_in_callbacks
    assert "support_agent" not in agent_names_in_callbacks

    # 4. Verify agent configs
    configs = discovery.discover_agent_configs()
    assert "root_agent" in configs
    assert "billing_agent" in configs
    assert "support_agent" not in configs


# ── Runner ───────────────────────────────────────────────────────────────


def test_build_registry_all_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    ga_registry = build_registry()
    ga_rules = ga_registry.all_rules()
    assert {"V008", "S014", "A019", "S020"} <= {r.id for r in ga_rules}
    assert len(ga_rules) == 112  # noqa: PLR2004
    for pid in ("C025", "P001", "P002", "P003", "P004", "P005", "P006"):
        assert ga_registry.get(pid) is None

    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    profiles_registry = build_registry()
    assert len(profiles_registry.all_rules()) == 119  # noqa: PLR2004
    for pid in ("C025", "P001", "P002", "P003", "P004", "P005", "P006"):
        assert profiles_registry.get(pid) is not None

    # Disabling the flag dynamically hides experimental rules on an existing registry.
    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    assert len(profiles_registry.all_rules()) == 112  # noqa: PLR2004
    for pid in ("C025", "P001", "P002", "P003", "P004", "P005", "P006"):
        assert profiles_registry.get(pid) is None


def test_build_context(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent"], tools=["get_info"])
    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")

    context = build_context(tmp_path, config, discovery)
    assert "root_agent" in context.all_agent_names
    assert "get_info" in context.all_tool_names
    assert "end_session" in context.platform_tools


def test_build_context_agent_to_parents(tmp_path: typing.Any) -> None:
    _make_app(
        tmp_path,
        agents=["parent_a", "parent_b", "shared_child", "sole_child"],
    )

    parent_a_dir = tmp_path / "agents" / "parent_a"
    (parent_a_dir / "parent_a.json").write_text(
        '{"displayName": "parent a", "childAgents": ["shared_child",'
        ' "sole_child"]}'
    )

    parent_b_dir = tmp_path / "agents" / "parent_b"
    (parent_b_dir / "parent_b.json").write_text(
        '{"displayName": "parent b", "childAgents": ["shared_child"]}'
    )

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")

    context = build_context(tmp_path, config, discovery)

    assert context.agent_to_parents["shared_child"] == {"parent_a", "parent_b"}
    assert context.agent_to_parents["sole_child"] == {"parent_a"}
    assert "parent_a" not in context.agent_to_parents
    assert "parent_b" not in context.agent_to_parents


def test_build_context_agent_to_parents_resolution(
    tmp_path: typing.Any,
) -> None:
    _make_app(tmp_path, agents=["parent_a", "shared_child"])

    parent_a_dir = tmp_path / "agents" / "parent_a"
    (parent_a_dir / "parent_a.json").write_text(
        '{"displayName": "parent a", "childAgents": ["shared child"]}'
    )

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")

    context = build_context(tmp_path, config, discovery)

    assert context.agent_to_parents["shared_child"] == {"parent_a"}


def test_run_rules_categories_filter(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent"])
    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    registry = build_registry()

    # Run only config rules
    report = LintReport()
    run_rules(
        registry, config, context, discovery, report, categories=["config"]
    )

    # Should only have config rule results (A-prefixed)
    for r in report.results:
        assert r.rule_id.startswith("A"), f"Expected A-rule, got {r.rule_id}"


def test_run_rules_specific_rules_filter(tmp_path: typing.Any) -> None:
    _make_app(tmp_path, agents=["root_agent"])
    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    registry = build_registry()

    report = LintReport()
    run_rules(
        registry, config, context, discovery, report, specific_rules={"I015"}
    )

    for r in report.results:
        assert r.rule_id == "I015", f"Expected I015, got {r.rule_id}"


def test_run_rules_handles_directory_targets(tmp_path: typing.Any) -> None:
    """Schema rules receive directory paths (not files).
    The runner must not crash on read_text() for directories."""
    _make_app(tmp_path, agents=["root_agent"], tools=["my_tool"])
    # Add a toolset directory (has no python files, just a dir)
    (tmp_path / "toolsets" / "crm").mkdir(parents=True)
    (tmp_path / "toolsets" / "crm" / "crm.yaml").write_text("displayName: crm")

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    registry = build_registry()

    from unittest.mock import patch  # noqa: PLC0415

    with patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"):
        report = LintReport()
        run_rules(
            registry,
            config,
            context,
            discovery,
            report,
            categories=["schema"],
        )

    # Should not crash -- directories are handled gracefully
    assert isinstance(report.results, list)


def test_run_rules_with_gecx_nested_layout(tmp_path: typing.Any) -> None:
    """Full lint on gecx-style nested layout."""
    app_root = tmp_path / "cxas_app" / "my-agent"
    app_root.mkdir(parents=True)
    _make_app(app_root, agents=["root_agent"])
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        "<Agent>test</Agent>"
    )
    (tmp_path / "gecx-config.json").write_text('{"app_dir": "cxas_app/"}')

    config = LintConfig.load(tmp_path)
    app_dir = tmp_path / config.app_dir
    discovery = Discovery(app_dir, tmp_path / "evals")
    assert discovery.app_root == app_root

    context = build_context(tmp_path, config, discovery)
    registry = build_registry()

    from unittest.mock import patch  # noqa: PLC0415

    with patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"):
        report = LintReport()
        run_rules(
            registry,
            config,
            context,
            discovery,
            report,
            specific_rules={"I015"},
        )

    # I015 checks banned legacy XML tags — our instruction has <Agent>
    assert any(r.rule_id == "I015" for r in report.results)


def test_structure_rules_dispatched_by_target(tmp_path: typing.Any) -> None:
    """Structure rules are dispatched by target property."""
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        _REGISTERED_IDS,
        _RULE_REGISTRY,
    )

    _make_app(tmp_path, agents=["root_agent"])
    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)

    # Create a custom structure rule with target="agent_config"
    @rule("structure")
    class FakeStructureRule(Rule):
        id = "S999"
        name = "fake-structure"
        description = "Test target dispatch"
        default_severity = Severity.WARNING
        target = "agent_config"

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return [
                self.make_result(
                    str(file_path), "S999 was dispatched correctly"
                )
            ]

    registry = build_registry()
    report = LintReport()
    run_rules(
        registry,
        config,
        context,
        discovery,
        report,
        categories=["structure"],
        specific_rules={"S999"},
    )

    assert any(r.rule_id == "S999" for r in report.results), (
        "S999 with target='agent_config' was not dispatched by the runner"
    )

    # Cleanup: remove the fake rule so it doesn't affect other tests
    _RULE_REGISTRY["structure"] = [
        r for r in _RULE_REGISTRY["structure"] if r.id != "S999"
    ]
    _REGISTERED_IDS.discard(("S999", "structure", "agent_config"))


# ── Model-Specific Lint Rules Tests ──────────────────────────────────────


def test_rule_model_applicability() -> None:
    class AgnosticRule(Rule):
        id = "M001"

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    class CompositeRule(Rule):
        id = "M002"
        models = ["gemini-composite-v1"]

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    class FlashRule(Rule):
        id = "M003"
        models = ["gemini-2.5-flash", "gemini-1.5-flash"]

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    r_agnostic = AgnosticRule()
    r_composite = CompositeRule()
    r_flash = FlashRule()

    # Agnostic rule applies to everything
    assert r_agnostic.is_applicable_for_model(None) is True
    assert r_agnostic.is_applicable_for_model("gemini-composite-v1") is True
    assert r_agnostic.is_applicable_for_model("gemini-2.5-flash") is True

    # Composite rule
    assert r_composite.is_applicable_for_model(None) is False
    assert r_composite.is_applicable_for_model("gemini-composite-v1") is True
    assert r_composite.is_applicable_for_model("GEMINI-COMPOSITE-V1") is True
    # Substrings or prefixes that are not exact matches should NOT match
    assert r_composite.is_applicable_for_model("gemini-composite") is False
    assert r_composite.is_applicable_for_model("gemini-composite-v2") is False
    assert r_composite.is_applicable_for_model("gemini-2.5-flash") is False

    # Flash rule
    assert r_flash.is_applicable_for_model(None) is False
    assert r_flash.is_applicable_for_model("gemini-2.5-flash") is True
    assert r_flash.is_applicable_for_model("gemini-1.5-flash") is True
    assert r_flash.is_applicable_for_model("gemini-2.5") is False
    assert r_flash.is_applicable_for_model("gemini-composite-v1") is False


def test_rule_decorator_with_models() -> None:
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        _REGISTERED_IDS,
        _RULE_REGISTRY,
    )

    @rule("instructions", models=["gemini-composite-v1"])
    class DecoratedModelRule(Rule):
        id = "M004"

        def check(
            self,
            file_path: typing.Any,
            content: typing.Any,
            context: typing.Any,
        ) -> typing.Any:
            return []

    assert DecoratedModelRule.models == ["gemini-composite-v1"]

    _RULE_REGISTRY["instructions"] = [
        r for r in _RULE_REGISTRY["instructions"] if r.id != "M004"
    ]
    _REGISTERED_IDS.discard(("M004", "instructions", ""))


def test_discovery_and_context_model_resolution(tmp_path: typing.Any) -> None:
    # App with modelSettings in app.json
    app_data = {
        "name": "test-app",
        "displayName": "Test App",
        "rootAgent": "agent1",
        "modelSettings": {"model": "gemini-composite-v1"},
    }
    (tmp_path / "app.json").write_text(json.dumps(app_data))

    agents_dir = tmp_path / "agents"
    agent1_dir = agents_dir / "agent1"
    agent1_dir.mkdir(parents=True)
    (agent1_dir / "instruction.txt").write_text("Instruction for agent 1")
    # agent1 has no modelSettings -> inherits app model
    (agent1_dir / "agent1.json").write_text(
        json.dumps({"displayName": "Agent 1"})
    )

    agent2_dir = agents_dir / "agent2"
    agent2_dir.mkdir(parents=True)
    (agent2_dir / "instruction.txt").write_text("Instruction for agent 2")
    # agent2 has specific modelSettings
    (agent2_dir / "agent2.json").write_text(
        json.dumps(
            {
                "displayName": "Agent 2",
                "modelSettings": {"model": "gemini-2.5-flash"},
            }
        )
    )

    discovery = Discovery(tmp_path, tmp_path / "evals")
    assert discovery.discover_app_model() == "gemini-composite-v1"
    agent_models = discovery.discover_agent_models()
    assert agent_models == {"agent2": "gemini-2.5-flash"}

    # build_context without override
    config = LintConfig()
    context = build_context(tmp_path, config, discovery)
    assert context.model == "gemini-composite-v1"
    assert (
        context.get_model_for_file(agent1_dir / "instruction.txt")
        == "gemini-composite-v1"
    )
    assert (
        context.get_model_for_file(agent2_dir / "instruction.txt")
        == "gemini-2.5-flash"
    )
    assert (
        context.get_model_for_file(tmp_path / "app.json")
        == "gemini-composite-v1"
    )

    # build_context with CLI override
    context_cli = build_context(
        tmp_path, config, discovery, model_override="gemini-1.5-pro"
    )
    assert context_cli.model == "gemini-1.5-pro"
    assert (
        context_cli.get_model_for_file(agent1_dir / "instruction.txt")
        == "gemini-1.5-pro"
    )
    # agent2 still has its specific override if defined
    assert (
        context_cli.get_model_for_file(agent2_dir / "instruction.txt")
        == "gemini-2.5-flash"
    )


@pytest.mark.parametrize(
    "bad_model",
    [123, {"id": "gemini-2.5-flash"}, ["gemini-2.5-flash"], True, ""],
)
def test_configured_model_and_run_rules_ignore_non_string_model_setting(
    tmp_path: Path, bad_model: typing.Any
) -> None:
    assert configured_model({"modelSettings": {"model": bad_model}}) is None

    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "name": "test-app",
                "displayName": "Test App",
                "rootAgent": "agent1",
                "modelSettings": {"model": bad_model},
            }
        ),
        encoding="utf-8",
    )
    agent_dir = tmp_path / "agents" / "agent1"
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent1.json").write_text(
        json.dumps(
            {
                "displayName": "Agent 1",
                "tools": ["end_session"],
                "modelSettings": {"model": bad_model},
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "instruction.txt").write_text(
        "<role>Assistant</role>\n", encoding="utf-8"
    )

    discovery = Discovery(tmp_path, tmp_path / "evals")
    assert discovery.discover_app_model() is None
    assert discovery.discover_agent_models() == {}

    config = LintConfig()
    context = build_context(tmp_path, config, discovery)
    assert context.model is None
    report = LintReport()
    run_rules(build_registry(), config, context, discovery, report)


def test_run_rules_with_model_filtering(tmp_path: typing.Any) -> None:
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        _REGISTERED_IDS,
        _RULE_REGISTRY,
    )

    _make_app(tmp_path, agents=["agent1"])
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "name": "app",
                "displayName": "App",
                "rootAgent": "agent1",
                "modelSettings": {"model": "gemini-composite-v1"},
            }
        )
    )

    @rule("instructions")
    class AgnosticTestRule(Rule):
        id = "M101"
        name = "agnostic-test"
        description = "Test agnostic rule"
        default_severity = Severity.WARNING

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return [self.make_result(str(file_path), "Agnostic rule fired")]

    @rule("instructions", models=["gemini-composite-v1"])
    class CompositeTestRule(Rule):
        id = "M102"
        name = "composite-test"
        description = "Test composite rule"
        default_severity = Severity.WARNING

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return [self.make_result(str(file_path), "Composite rule fired")]

    @rule("instructions", models=["gemini-2.5-flash"])
    class FlashTestRule(Rule):
        id = "M103"
        name = "flash-test"
        description = "Test flash rule"
        default_severity = Severity.WARNING

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return [self.make_result(str(file_path), "Flash rule fired")]

    registry = build_registry()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    config = LintConfig()

    # Case 1: Model is gemini-composite-v1 (inferred from app.json)
    context_composite = build_context(tmp_path, config, discovery)
    report_composite = LintReport()
    run_rules(
        registry,
        config,
        context_composite,
        discovery,
        report_composite,
        categories=["instructions"],
        specific_rules={"M101", "M102", "M103"},
    )
    rule_ids_composite = {r.rule_id for r in report_composite.results}
    assert "M101" in rule_ids_composite
    assert "M102" in rule_ids_composite
    assert "M103" not in rule_ids_composite

    # Case 2: CLI overrides to gemini-2.5-flash
    context_flash = build_context(
        tmp_path, config, discovery, model_override="gemini-2.5-flash"
    )
    report_flash = LintReport()
    run_rules(
        registry,
        config,
        context_flash,
        discovery,
        report_flash,
        categories=["instructions"],
        specific_rules={"M101", "M102", "M103"},
    )
    rule_ids_flash = {r.rule_id for r in report_flash.results}
    assert "M101" in rule_ids_flash
    assert "M102" not in rule_ids_flash
    assert "M103" in rule_ids_flash

    # Case 3: model_only=True for gemini-composite-v1
    report_composite_only = LintReport()
    run_rules(
        registry,
        config,
        context_composite,
        discovery,
        report_composite_only,
        categories=["instructions"],
        specific_rules={"M101", "M102", "M103"},
        model_only=True,
    )
    rule_ids_composite_only = {r.rule_id for r in report_composite_only.results}
    assert "M101" not in rule_ids_composite_only  # Agnostic excluded
    assert "M102" in rule_ids_composite_only
    assert "M103" not in rule_ids_composite_only

    # Cleanup
    _RULE_REGISTRY["instructions"] = [
        r
        for r in _RULE_REGISTRY["instructions"]
        if r.id not in {"M101", "M102", "M103"}
    ]
    _REGISTERED_IDS.discard(("M101", "instructions", ""))
    _REGISTERED_IDS.discard(("M102", "instructions", ""))
    _REGISTERED_IDS.discard(("M103", "instructions", ""))


def test_rules_for_model() -> None:
    registry = RuleRegistry()

    class AgnosticRule(Rule):
        id = "T001"
        name = "agnostic"
        description = "Agnostic"
        category = "instructions"

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    class CompositeRule(Rule):
        id = "T002"
        name = "composite"
        description = "Composite"
        category = "instructions"
        models = ["gemini-composite-v1"]

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    class FlashRule(Rule):
        id = "T003"
        name = "flash"
        description = "Flash"
        category = "instructions"
        models = ["gemini-2.5-flash"]

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    registry.register(AgnosticRule())
    registry.register(CompositeRule())
    registry.register(FlashRule())

    # All rules applicable to gemini-composite-v1 (including agnostic)
    comp_rules = registry.rules_for_model("gemini-composite-v1")
    comp_ids = {r.id for r in comp_rules}
    assert comp_ids == {"T001", "T002"}

    # Model-only rules for gemini-composite-v1 (excluding agnostic)
    comp_only_rules = registry.rules_for_model(
        "gemini-composite-v1", model_only=True
    )
    comp_only_ids = {r.id for r in comp_only_rules}
    assert comp_only_ids == {"T002"}

    # Model-only rules for flash
    flash_only_rules = registry.rules_for_model(
        "gemini-2.5-flash", model_only=True
    )
    assert {r.id for r in flash_only_rules} == {"T003"}


def test_list_rules_with_model_filter(capsys: typing.Any) -> None:
    registry = RuleRegistry()

    class AgnosticRule(Rule):
        id = "T001"
        name = "agnostic"
        description = "Agnostic rule desc"
        category = "instructions"

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    class CompositeRule(Rule):
        id = "T002"
        name = "composite"
        description = "Composite rule desc"
        category = "instructions"
        models = ["gemini-composite-v1"]

        def check(
            self, file_path: typing.Any, content: typing.Any, ctx: typing.Any
        ) -> typing.Any:
            return []

    registry.register(AgnosticRule())
    registry.register(CompositeRule())

    # Listing with model_only=True
    registry.list_rules(model="gemini-composite-v1", model_only=True)
    captured = capsys.readouterr()
    assert "T002" in captured.out
    assert "T001" not in captured.out

    # Listing without model_only
    registry.list_rules(model="gemini-composite-v1", model_only=False)
    captured = capsys.readouterr()
    assert "T001" in captured.out
    assert "T002" in captured.out


def test_lint_context_model_resolution(tmp_path: typing.Any) -> None:
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evals",
        model="gemini-composite-v1",
        agent_models={"agent_a": "gemini-2.5-flash"},
        app_root=tmp_path,
    )

    agent_a_file = tmp_path / "agents" / "agent_a" / "instruction.txt"
    agent_b_file = tmp_path / "agents" / "agent_b" / "instruction.txt"
    assert ctx.get_model_for_agent("agent_a") == "gemini-2.5-flash"
    assert ctx.get_model_for_agent("agent_b") == "gemini-composite-v1"
    assert ctx.get_model_for_file(agent_a_file) == "gemini-2.5-flash"
    assert ctx.get_model_for_file(agent_b_file) == "gemini-composite-v1"


def test_app_yml_lint_a014_parity(tmp_path: typing.Any) -> None:
    registry = build_registry()
    cfg = LintConfig(app_dir=".")
    app_text = "displayName: Async Tool App\n"
    tool_text = json.dumps(
        {"displayName": "slow_tool", "executionType": "ASYNCHRONOUS"}
    )

    reports = {}
    for ext in ("yaml", "yml"):
        app_dir = tmp_path / f"async_{ext}"
        tool_dir = app_dir / "tools" / "slow_tool"
        tool_dir.mkdir(parents=True)
        (app_dir / f"app.{ext}").write_text(app_text, encoding="utf-8")
        (tool_dir / "slow_tool.json").write_text(tool_text, encoding="utf-8")

        disc = Discovery(app_dir, app_dir / "evals")
        rep = LintReport()
        run_rules(
            registry,
            cfg,
            build_context(app_dir, cfg, disc),
            disc,
            rep,
            specific_rules={"A014"},
        )
        reports[ext] = rep

    assert len(reports["yml"].results) == len(reports["yaml"].results) == 1
    assert reports["yml"].results[0].rule_id == "A014"
    assert "inactivityTimeout" in reports["yml"].results[0].message


def test_extract_variable_schema_and_build_context_handle_malformed_decls(
    tmp_path: Path,
) -> None:
    assert extract_variable_schema({"variableDeclarations": {"a": 1}}) == {}
    assert extract_variable_schema({"variableDeclarations": "not-list"}) == {}
    assert extract_variable_schema(
        {
            "variableDeclarations": [
                {"name": ["unhashable"], "schema": {"type": "STRING"}},
                {"name": {"k": "v"}, "schema": {"type": "STRING"}},
                {"name": "scalar_schema", "schema": "STRING"},
                {"name": "valid_var", "schema": {"type": "STRING"}},
                "not-a-dict",
            ]
        }
    ) == {
        "scalar_schema": {},
        "valid_var": {"type": "STRING"},
    }

    yaml_app = tmp_path / "malformed_yaml_app"
    yaml_app.mkdir()
    (yaml_app / "app.yaml").write_text(
        "displayName: Demo\nvariableDeclarations:\n  bad_key: 1\n",
        encoding="utf-8",
    )
    disc_yaml = Discovery(yaml_app, yaml_app / "evals")
    ctx_yaml = build_context(yaml_app, LintConfig(app_dir="."), disc_yaml)
    assert ctx_yaml.get_variable_schema() == {}

    json_app = tmp_path / "malformed_json_app"
    json_app.mkdir()
    (json_app / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Demo",
                "variableDeclarations": [
                    {"name": ["bad"], "schema": {"type": "STRING"}},
                    {"name": "ok_var", "schema": "not-a-dict"},
                ],
            }
        ),
        encoding="utf-8",
    )
    disc_json = Discovery(json_app, json_app / "evals")
    ctx_json = build_context(json_app, LintConfig(app_dir="."), disc_json)
    assert ctx_json.get_variable_schema() == {"ok_var": {}}


def test_build_context_ignores_non_list_child_agents(tmp_path: Path) -> None:
    (tmp_path / "app.yaml").write_text("displayName: Demo\n", encoding="utf-8")
    root_dir = tmp_path / "agents" / "root_agent"
    root_dir.mkdir(parents=True)
    (root_dir / "root_agent.yaml").write_text(
        "displayName: Root\nchildAgents: not-a-list\n",
        encoding="utf-8",
    )
    other_dir = tmp_path / "agents" / "other_agent"
    other_dir.mkdir(parents=True)
    (other_dir / "other_agent.yaml").write_text(
        "displayName: Other\nchildAgents:\n",
        encoding="utf-8",
    )

    disc = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, LintConfig(app_dir="."), disc)
    assert dict(ctx.agent_to_parents) == {}


@pytest.mark.parametrize(
    "paths_yaml",
    [
        "openapi: 3.0.0\npaths: null\n",
        "openapi: 3.0.0\npaths:\n  - /orders\n",
    ],
)
def test_get_toolset_tools_handles_non_dict_openapi_paths(
    tmp_path: Path, paths_yaml: str
) -> None:
    ts_dir = tmp_path / "toolsets" / "orders_api"
    (ts_dir / "open_api_toolset").mkdir(parents=True)
    (ts_dir / "orders_api.yaml").write_text(
        "displayName: orders_api\n"
        "openApiToolset:\n"
        "  openApiSchema: toolsets/orders_api/open_api_toolset/"
        "open_api_schema.yaml\n",
        encoding="utf-8",
    )
    (ts_dir / "open_api_toolset" / "open_api_schema.yaml").write_text(
        paths_yaml, encoding="utf-8"
    )

    res = get_toolset_tools(tmp_path, "orders_api")
    assert res.tools == []


def test_resolve_app_root_prefers_file_path_over_sibling_app_in_multi_app_dir(
    tmp_path: Path,
) -> None:
    app_a = tmp_path / "app_a"
    app_b = tmp_path / "app_b"
    app_a.mkdir()
    (app_b / "agents" / "root_agent").mkdir(parents=True)
    (app_b / "guardrails" / "safety").mkdir(parents=True)
    (app_a / "app.json").write_text('{"displayName": "A"}', encoding="utf-8")
    (app_b / "app.json").write_text('{"displayName": "B"}', encoding="utf-8")
    agent_file = app_b / "agents" / "root_agent" / "root_agent.json"
    agent_file.write_text('{"displayName": "root_agent"}', encoding="utf-8")

    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evals",
    )
    assert ctx.resolve_app_root(agent_file) == app_b
    assert ctx.resolve_app_root(app_b / "app.json") == app_b
    assert ctx.resolve_app_root(app_b / "guardrails" / "safety") == app_b


def test_discover_tools_a003_and_t013_support_yaml_and_flat_tools(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.yaml").write_text(
        "name: demo\ndisplayName: Demo\nrootAgent: root_agent\n",
        encoding="utf-8",
    )
    yaml_tool_dir = tmp_path / "tools" / "yaml_tool"
    yaml_tool_dir.mkdir(parents=True)
    (yaml_tool_dir / "yaml_tool.yaml").write_text(
        "displayName: YAML Tool\n"
        "description: Search via YAML tool\n"
        "openApiTool:\n"
        "  url: https://api.example.com\n",
        encoding="utf-8",
    )
    (tmp_path / "tools" / "flat_tool.yml").write_text(
        "displayName: Flat Tool\n"
        "description: Flat YML tool\n"
        "openApiTool:\n"
        "  url: https://flat.example.com\n",
        encoding="utf-8",
    )
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "root_agent.yaml").write_text(
        "displayName: root_agent\n"
        "tools:\n"
        "  - yaml_tool\n"
        "  - YAML Tool\n"
        "  - flat_tool\n"
        "  - Flat Tool\n"
        "  - end_session\n",
        encoding="utf-8",
    )
    (agent_dir / "instruction.txt").write_text("Help user.\n", encoding="utf-8")

    disc = Discovery(tmp_path, tmp_path / "evals")
    discovered = disc.discover_tools()
    assert set(discovered.keys()) == {"yaml_tool", "flat_tool"}
    assert discovered["yaml_tool"] == yaml_tool_dir / "yaml_tool.yaml"
    assert discovered["flat_tool"] == tmp_path / "tools" / "flat_tool.yml"

    cfg = LintConfig(app_dir=".")
    ctx = build_context(tmp_path, cfg, disc)
    assert {"yaml_tool", "YAML Tool", "flat_tool", "Flat Tool"}.issubset(
        ctx.all_known_tools
    )

    report = LintReport()
    run_rules(
        build_registry(),
        cfg,
        ctx,
        disc,
        report,
        specific_rules={"A003", "T008", "T012", "T013"},
    )
    assert report.results == []

    # Invalid YAML tool reports T013 without falsely assuming .json
    (tmp_path / "tools" / "flat_tool.yml").write_text(
        "displayName: [unclosed\n", encoding="utf-8"
    )
    bad_report = LintReport()
    run_rules(
        build_registry(),
        cfg,
        ctx,
        disc,
        bad_report,
        specific_rules={"T013"},
    )
    assert len(bad_report.results) == 1
    assert bad_report.results[0].rule_id == "T013"
    assert "YAML" in bad_report.results[0].message


def test_resolve_app_root_infers_root_for_nested_tool_and_callback_files(
    tmp_path: Path,
) -> None:
    app_a = tmp_path / "app_a"
    app_b = tmp_path / "app_b"
    app_a.mkdir()
    app_b.mkdir()
    (app_a / "app.json").write_text('{"displayName": "A"}', encoding="utf-8")
    (app_b / "app.json").write_text('{"displayName": "B"}', encoding="utf-8")
    tool_py = app_b / "tools" / "lookup" / "python_function" / "python_code.py"
    tool_py.parent.mkdir(parents=True)
    tool_py.write_text("def lookup(): pass\n", encoding="utf-8")
    cb_py = (
        app_b
        / "agents"
        / "root_agent"
        / "before_model_callbacks"
        / "cb_1"
        / "python_code.py"
    )
    cb_py.parent.mkdir(parents=True)
    cb_py.write_text("def cb(ctx): pass\n", encoding="utf-8")

    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evals",
    )
    assert ctx.resolve_app_root(tool_py) == app_b
    assert ctx.resolve_app_root(cb_py) == app_b


def test_discover_tools_skips_flat_openapi_schema_document(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.yaml").write_text(
        "displayName: Demo\nrootAgent: root_agent\n", encoding="utf-8"
    )
    tools_dir = tmp_path / "tools"
    (tools_dir / "search").mkdir(parents=True)
    (tools_dir / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo:\n  title: Shared\npaths: {}\n",
        encoding="utf-8",
    )
    (tools_dir / "search" / "search.yaml").write_text(
        "displayName: search\n"
        "openApiTool:\n"
        "  url: https://search.example.com\n"
        "  openApiSchema: tools/api.yaml\n",
        encoding="utf-8",
    )
    (tools_dir / "other.yaml").write_text(
        "displayName: other\nopenApiTool:\n  url: https://o.example.com\n",
        encoding="utf-8",
    )

    discovered = Discovery(tmp_path, tmp_path / "evals").discover_tools()

    assert discovered == {
        "other": tools_dir / "other.yaml",
        "search": tools_dir / "search" / "search.yaml",
    }


def test_toolset_custom_openapi_schema_path_passes_s002(tmp_path: Path) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "Demo", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "instruction": "agents/root_agent/instruction.txt",
                "toolsets": [{"toolset": "catalog"}],
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "instruction.txt").write_text(
        "Use {@TOOL: catalog_lookup} to query items.\n", encoding="utf-8"
    )
    ts_dir = tmp_path / "toolsets" / "catalog"
    ts_dir.mkdir(parents=True)
    (ts_dir / "catalog.json").write_text(
        json.dumps(
            {
                "displayName": "catalog",
                "openApiToolset": {
                    "openApiSchema": "toolsets/catalog/api.yaml"
                },
            }
        ),
        encoding="utf-8",
    )
    (ts_dir / "api.yaml").write_text(
        "openapi: '3.0.0'\n"
        "info:\n  title: Catalog\n  version: '1.0.0'\n"
        "paths:\n"
        "  /items:\n"
        "    get:\n"
        "      operationId: lookup\n"
        "      responses:\n"
        "        '200':\n"
        "          description: ok\n",
        encoding="utf-8",
    )

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"S002"},
    )
    assert [r for r in report.results if r.rule_id == "S002"] == []


def test_flat_tool_missing_openapi_schema_fails_s012(tmp_path: Path) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "Demo", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir(parents=True)
    (tools_dir / "lookup.json").write_text(
        json.dumps(
            {
                "displayName": "lookup",
                "openApiTool": {
                    "url": "https://lookup.example.com",
                    "openApiSchema": "schemas/missing.yaml",
                },
            }
        ),
        encoding="utf-8",
    )

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"S012"},
    )
    s012 = [r for r in report.results if r.rule_id == "S012"]
    assert len(s012) == 1
    assert "schemas/missing.yaml" in s012[0].message


def test_flat_openapi_schema_classified_consistently_across_linter_and_env_vars(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "Demo", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir(parents=True)
    schema_path = tools_dir / "api.yaml"
    schema_path.write_text(
        "openapi: '3.0.0'\ninfo:\n  title: Shared\npaths: {}\n",
        encoding="utf-8",
    )
    tool_path = tools_dir / "lookup.json"
    tool_path.write_text(
        json.dumps(
            {
                "displayName": "lookup",
                "openApiTool": {
                    "url": "https://lookup.example.com",
                    "openApiSchema": "tools/api.yaml",
                },
            }
        ),
        encoding="utf-8",
    )

    assert is_openapi_schema_file(schema_path) is True
    assert is_openapi_schema_file(tool_path) is False
    discovery = Discovery(tmp_path, tmp_path / "evals")
    assert set(discovery.discover_tools()) == {"lookup"}
    assert set(discovery.discover_tool_configs()) == {"lookup"}
    assert set(scan_category_manifests(tmp_path, "tools")) == {"lookup"}


def _make_app_with_deprecated_models(app_root: Path) -> None:
    agent_dir = app_root / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Demo",
                "rootAgent": "root_agent",
                "modelSettings": {"model": "default"},
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "modelSettings": {"model": "gemini-1.5-pro"},
            }
        ),
        encoding="utf-8",
    )


def test_app_config_rule_per_file_off_on_app_json_still_checks_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    _make_app_with_deprecated_models(tmp_path)
    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump({"per_file": {"app.json": {"P005": "off"}}}),
        encoding="utf-8",
    )
    config = LintConfig.load(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"P005"},
    )
    assert [r.file for r in report.results] == [
        "agents/root_agent/root_agent.json"
    ]


def test_app_config_rule_global_off_with_per_file_opt_in_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    _make_app_with_deprecated_models(tmp_path)
    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {
                "rules": {"P005": "off"},
                "per_file": {"agents/*": {"P005": "error"}},
            }
        ),
        encoding="utf-8",
    )
    config = LintConfig.load(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"P005"},
    )
    assert [r.file for r in report.results] == [
        "agents/root_agent/root_agent.json"
    ]
    assert report.results[0].severity == Severity.ERROR


def test_app_config_rule_ignore_app_json_still_checks_other_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    _make_app_with_deprecated_models(tmp_path)
    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump({"ignore": ["app.json"]}),
        encoding="utf-8",
    )
    config = LintConfig.load(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"P005"},
    )
    assert [r.file for r in report.results] == [
        "agents/root_agent/root_agent.json"
    ]


def _make_app_with_missing_tool_code(tmp_path: Path) -> None:
    (tmp_path / "tools" / "legacy_tool").mkdir(parents=True)
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "App"}), encoding="utf-8"
    )
    (tmp_path / "tools" / "legacy_tool" / "legacy_tool.json").write_text(
        json.dumps(
            {
                "displayName": "legacy_tool",
                "pythonFunction": {
                    "pythonCode": "tools/legacy_tool/missing.py"
                },
            }
        ),
        encoding="utf-8",
    )


def test_s012_child_file_preserves_parent_dir_per_file_downgrade(
    tmp_path: Path,
) -> None:
    """S012 runs on dir ``tools/legacy_tool`` and emits child file
    ``tools/legacy_tool/legacy_tool.json``; per_file downgrade on the parent
    dir must still apply."""
    _make_app_with_missing_tool_code(tmp_path)
    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {"per_file": {"tools/legacy_tool": {"S012": "warning"}}}
        ),
        encoding="utf-8",
    )
    config = LintConfig.load(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"S012"},
    )
    s012 = [r for r in report.results if r.rule_id == "S012"]
    assert len(s012) == 1
    assert s012[0].severity == Severity.WARNING


@pytest.mark.parametrize(
    "pattern",
    [
        "tools/legacy_tool*",
        "tools/legacy_tool",
        "tools/legacy_tool/legacy_tool.json",
        "tools/legacy_tool/*",
    ],
)
def test_s012_global_off_with_per_file_reenable_fires(
    tmp_path: Path, pattern: str
) -> None:
    """Global ``rules: {S012: off}`` plus ``per_file`` re-enable on a parent
    dir, glob, or child file still reports S012."""
    _make_app_with_missing_tool_code(tmp_path)
    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {
                "rules": {"S012": "off"},
                "per_file": {pattern: {"S012": "warning"}},
            }
        ),
        encoding="utf-8",
    )
    config = LintConfig.load(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"S012"},
    )
    s012 = [r for r in report.results if r.rule_id == "S012"]
    assert len(s012) == 1
    assert s012[0].severity == Severity.WARNING


def test_s012_dir_level_off_suppresses_unless_child_overrides(
    tmp_path: Path,
) -> None:
    """Directory-level ``per_file`` ``off`` suppresses child-file S012 findings
    unless the child file itself specifies an override."""
    _make_app_with_missing_tool_code(tmp_path)
    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump({"per_file": {"tools/legacy_tool": {"S012": "off"}}}),
        encoding="utf-8",
    )
    config = LintConfig.load(tmp_path)
    discovery = Discovery(tmp_path, tmp_path / "evals")
    ctx = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        ctx,
        discovery,
        report,
        specific_rules={"S012"},
    )
    assert not [r for r in report.results if r.rule_id == "S012"]

    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {
                "per_file": {
                    "tools/legacy_tool": {"S012": "off"},
                    "tools/legacy_tool/legacy_tool.json": {"S012": "warning"},
                }
            }
        ),
        encoding="utf-8",
    )
    config2 = LintConfig.load(tmp_path)
    report2 = LintReport()
    run_rules(
        build_registry(),
        config2,
        build_context(tmp_path, config2, discovery),
        discovery,
        report2,
        specific_rules={"S012"},
    )
    s012 = [r for r in report2.results if r.rule_id == "S012"]
    assert len(s012) == 1
    assert s012[0].severity == Severity.WARNING


def test_apply_result_overrides_normalizes_windows_backslashes(
    tmp_path: Path,
) -> None:
    """Windows-style backslash paths in ``rel`` preserve parent/child per_file
    overrides."""
    config = LintConfig(
        rules={"S012": Severity.OFF},
        per_file={"tools/legacy_tool": {"S012": "warning"}},
    )
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evals",
        app_root=tmp_path,
    )
    runner = _RuleRunner(config, ctx, LintReport())
    s012_rule = build_registry().get("S012")
    assert s012_rule is not None

    child_res = LintResult(
        file="tools/legacy_tool/legacy_tool.json",
        rule_id="S012",
        severity=Severity.ERROR,
        message="missing",
    )
    assert runner._apply_result_overrides(
        s012_rule,
        child_res,
        r"tools\legacy_tool",
        Severity.WARNING,
    )
    assert child_res.severity == Severity.WARNING

    parent_res = LintResult(
        file="tools/legacy_tool",
        rule_id="S012",
        severity=Severity.ERROR,
        message="missing",
    )
    assert runner._apply_result_overrides(
        s012_rule,
        parent_res,
        r"tools\legacy_tool\legacy_tool.json",
        Severity.WARNING,
    )
    assert parent_res.severity == Severity.WARNING


def test_t008_dispatch_file_per_file_off_and_reported_file_override(
    tmp_path: Path,
) -> None:
    """T008 dispatched on ``python_code.py`` and reporting on ``t.json`` honours
    a ``per_file`` ``off`` on the dispatch file, while an explicit override on
    the reported ``t.json`` takes precedence."""
    (tmp_path / "agents" / "root_agent").mkdir(parents=True)
    (tmp_path / "tools" / "t" / "python_function").mkdir(parents=True)
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (tmp_path / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps({"displayName": "root_agent", "tools": []}),
        encoding="utf-8",
    )
    (tmp_path / "tools" / "t" / "t.json").write_text(
        json.dumps(
            {
                "displayName": "t",
                "pythonFunction": {
                    "pythonCode": "tools/t/python_function/python_code.py"
                },
            }
        ),
        encoding="utf-8",
    )
    (
        tmp_path / "tools" / "t" / "python_function" / "python_code.py"
    ).write_text("def run():\n    return {}\n", encoding="utf-8")

    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {
                "per_file": {
                    "tools/*/python_function/python_code.py": {"T008": "off"}
                }
            }
        ),
        encoding="utf-8",
    )
    discovery = Discovery(tmp_path, tmp_path / "evals")
    config = LintConfig.load(tmp_path)
    report = LintReport()
    run_rules(
        build_registry(),
        config,
        build_context(tmp_path, config, discovery),
        discovery,
        report,
        specific_rules={"T008"},
    )
    assert not [r for r in report.results if r.rule_id == "T008"]

    (tmp_path / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {
                "per_file": {
                    "tools/*/python_function/python_code.py": {"T008": "off"},
                    "tools/t/t.json": {"T008": "error"},
                }
            }
        ),
        encoding="utf-8",
    )
    config2 = LintConfig.load(tmp_path)
    report2 = LintReport()
    run_rules(
        build_registry(),
        config2,
        build_context(tmp_path, config2, discovery),
        discovery,
        report2,
        specific_rules={"T008"},
    )
    t008 = [r for r in report2.results if r.rule_id == "T008"]
    assert len(t008) == 1
    assert t008[0].severity == Severity.ERROR


def test_discovery_python_lib(tmp_path: Path) -> None:
    _make_app(tmp_path, agents=["root_agent"])
    discovery = Discovery(tmp_path, tmp_path / "evals")
    assert discovery.discover_python_lib() == {}

    py_lib = tmp_path / "python_lib"
    files = {
        "z_mod.py": "Z = 1\n",
        "a_mod.py": "A = 1\n",
        "subpkg/__init__.py": "",
        "subpkg/helper.py": "H = 1\n",
        "notes.txt": "ignored\n",
        ".secret.py": "S = 1\n",
        "__pycache__/cached.py": "C = 1\n",
        ".hidden/skip.py": "K = 1\n",
    }
    for rel, body in files.items():
        p = py_lib / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("O = 1\n", encoding="utf-8")
    os.symlink(outside, py_lib / "escape.py")
    os.symlink(tmp_path / "missing.py", py_lib / "broken.py")

    discovered = discovery.discover_python_lib()
    assert list(discovered.keys()) == [
        "a_mod.py",
        "subpkg/__init__.py",
        "subpkg/helper.py",
        "z_mod.py",
    ]
    assert discovered["subpkg/helper.py"] == py_lib / "subpkg" / "helper.py"


def test_c019_registry_list_rules_and_config_overrides(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = build_registry()
    c019_rules = [r for r in registry.all_rules() if r.id == "C019"]
    assert [(r.category, r.target) for r in c019_rules] == [
        ("callbacks", ""),
        ("callbacks", "python_lib"),
        ("tools", ""),
    ]
    registry.list_rules()
    c019_lines = [
        ln for ln in capsys.readouterr().out.splitlines() if "C019" in ln
    ]
    assert len(c019_lines) == 2  # noqa: PLR2004

    _make_app(tmp_path, agents=["root_agent"])
    py_lib = tmp_path / "python_lib"
    py_lib.mkdir()
    (py_lib / "bad.py").write_text("import requests\n", encoding="utf-8")
    disc = Discovery(tmp_path, tmp_path / "evals")
    for cfg_data, expected in (
        ({"rules": {"C019": "off"}}, []),
        (
            {"per_file": {"python_lib/**": {"C019": "warning"}}},
            [("python_lib/bad.py", Severity.WARNING)],
        ),
    ):
        (tmp_path / "cxaslint.yaml").write_text(
            yaml.safe_dump(cfg_data), encoding="utf-8"
        )
        cfg = LintConfig.load(tmp_path)
        rep = LintReport()
        run_rules(
            registry,
            cfg,
            build_context(tmp_path, cfg, disc),
            disc,
            rep,
            specific_rules={"C019"},
        )
        assert [(r.file, r.severity) for r in rep.results] == expected
