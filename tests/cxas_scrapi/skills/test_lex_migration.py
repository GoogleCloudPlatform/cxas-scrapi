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

"""Offline unit and linter integration tests for the cxas-lex-migration skill."""

from __future__ import annotations

import json
import pathlib
import sys
import zipfile
from types import SimpleNamespace
from typing import Any

import pytest

from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.migration.lex.consolidator import LexConsolidator
from cxas_scrapi.migration.lex.converter import LexToCXASConverter
from cxas_scrapi.migration.lex.dep_analyzer import LexDependencyAnalyzer
from cxas_scrapi.migration.lex.models import (
    LexBotIR,
    LexIntent,
    LexLocaleIR,
    LexSlot,
)
from cxas_scrapi.migration.lex.parser import LexParser
from cxas_scrapi.migration.lex.scaffolder import CXASFoundryScaffolder
from cxas_scrapi.migration.lex.ssml_and_voice import (
    convert_polly_ssml_to_composite_v2,
)
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintReport,
    build_context,
    build_registry,
    run_rules,
)


def _create_sample_lex_v2_zip(
    zip_path: pathlib.Path,
    *,
    include_macos_junk: bool = True,
) -> pathlib.Path:
    """Builds a generic Cymbal Support Lex V2 .zip archive for testing."""
    bot_json = {
        "name": "CymbalSupportBot",
        "identifier": "BOTCYMBAL01",
        "description": "Cymbal customer support voice and chat bot.",
        "idleSessionTTLInSeconds": 300,
        "dataPrivacy": {"childDirected": False},
    }
    locale_json = {
        "localeId": "en_US",
        "description": "English US locale",
        "nluConfidenceThreshold": 0.4,
        "voiceSettings": {"voiceId": "Joanna", "engine": "neural"},
    }
    payment_method_type = {
        "name": "PaymentMethodType",
        "identifier": "ST_PAY_01",
        "description": "Supported payment instruments",
        "valueSelectionSetting": {"resolutionStrategy": "TOP_RESOLUTION"},
        "slotTypeValues": [
            {
                "sampleValue": {"value": "CheckingAccount"},
                "synonyms": [{"value": "bank"}, {"value": "checking"}],
            },
            {
                "sampleValue": {"value": "DebitCard"},
                "synonyms": [{"value": "debit"}, {"value": "card"}],
            },
        ],
    }
    account_id_type = {
        "name": "AccountIdType",
        "identifier": "ST_ACCT_01",
        "description": "Cymbal account identifier format",
        "valueSelectionSetting": {
            "resolutionStrategy": "ORIGINAL_VALUE",
            "regexFilter": {"pattern": "^ACCT-[0-9]{6}$"},
        },
    }

    pay_bill_intent = {
        "name": "PayBill",
        "identifier": "INT_PAY_01",
        "description": "Process a one-time bill payment for a customer.",
        "sampleUtterances": [
            {"utterance": "I want to pay my bill"},
            {"utterance": "Make a payment of {PaymentAmount}"},
        ],
        "slotPriorities": [
            {"priority": 1, "slotName": "AcctNum"},
            {"priority": 2, "slotName": "PaymentAmount"},
            {"priority": 3, "slotName": "PaymentMethod"},
        ],
        "dialogCodeHook": {"enabled": True},
        "fulfillmentCodeHook": {"enabled": True},
        "intentConfirmationSetting": {
            "promptSpecification": {
                "messageGroupsList": [
                    {
                        "message": {
                            "ssmlMessage": {
                                "value": (
                                    "<speak>Confirming payment of "
                                    "{PaymentAmount} "
                                    '<break time="300ms"/> '
                                    "using {PaymentMethod}. Proceed?</speak>"
                                )
                            }
                        }
                    }
                ]
            },
            "declinationResponse": {
                "messageGroupsList": [
                    {
                        "message": {
                            "plainTextMessage": {
                                "value": "No problem, I canceled that payment."
                            }
                        }
                    }
                ]
            },
        },
        "outputContexts": [
            {
                "name": "verified_billing_session",
                "timeToLiveInSeconds": 300,
                "turnsToLive": 5,
            }
        ],
    }

    pay_bill_slots = {
        "AcctNum": {
            "name": "AcctNum",
            "identifier": "SL_ACCT_01",
            "slotTypeName": "AccountIdType",
            "description": "Customer account identifier",
            "obfuscationSetting": {
                "obfuscationSettingType": "DEFAULT_OBFUSCATION"
            },
            "valueElicitationSetting": {
                "slotConstraint": "Required",
                "promptSpecification": {
                    "messageGroupsList": [
                        {
                            "message": {
                                "plainTextMessage": {
                                    "value": "What is your account number?"
                                }
                            }
                        }
                    ]
                },
            },
        },
        "PaymentAmount": {
            "name": "PaymentAmount",
            "identifier": "SL_AMT_01",
            "slotTypeName": "AMAZON.Number",
            "description": "Payment amount in USD",
            "valueElicitationSetting": {
                "slotConstraint": "Required",
                "promptSpecification": {
                    "messageGroupsList": [
                        {
                            "message": {
                                "plainTextMessage": {
                                    "value": "How much would you like to pay?"
                                }
                            }
                        }
                    ]
                },
            },
        },
        "PaymentMethod": {
            "name": "PaymentMethod",
            "identifier": "SL_METH_01",
            "slotTypeName": "PaymentMethodType",
            "description": "Payment method choice",
            "valueElicitationSetting": {
                "slotConstraint": "Required",
                "promptSpecification": {
                    "messageGroupsList": [
                        {
                            "message": {
                                "imageResponseCard": {
                                    "title": "Select payment method",
                                    "subtitle": "Choose an option below",
                                    "buttons": [
                                        {
                                            "text": "Checking",
                                            "value": "CheckingAccount",
                                        },
                                        {
                                            "text": "Debit Card",
                                            "value": "DebitCard",
                                        },
                                    ],
                                }
                            }
                        },
                        {
                            "message": {
                                "ssmlMessage": {
                                    "value": (
                                        "<speak>Which payment method would "
                                        "you like to use?</speak>"
                                    )
                                }
                            }
                        },
                    ]
                },
            },
        },
    }

    track_order_intent = {
        "name": "TrackOrder",
        "identifier": "INT_ORD_01",
        "description": "Check shipment tracking status for an order.",
        "sampleUtterances": [
            {"utterance": "Where is my order {OrderNumber}"},
            {"utterance": "Track my shipment"},
        ],
        "slotPriorities": [{"priority": 1, "slotName": "OrderNumber"}],
        "fulfillmentCodeHook": {"enabled": True},
        "inputContexts": [{"name": "verified_billing_session"}],
        "intentClosingSetting": {
            "nextStep": {
                "dialogAction": {"type": "StartIntent"},
                "intent": {"name": "PayBill"},
            }
        },
    }
    order_slot = {
        "name": "OrderNumber",
        "identifier": "SL_ORD_01",
        "slotTypeName": "AMAZON.AlphaNumeric",
        "description": "Order tracking identifier",
        "valueElicitationSetting": {
            "slotConstraint": "Required",
            "promptSpecification": {
                "messageGroupsList": [
                    {
                        "message": {
                            "plainTextMessage": {
                                "value": "Please share your order number."
                            }
                        }
                    }
                ]
            },
        },
    }

    fallback_intent = {
        "name": "FallbackIntent",
        "identifier": "FALLBCKINT",
        "parentIntentSignature": "AMAZON.FallbackIntent",
        "initialResponseSetting": {
            "initialResponse": {
                "messageGroupsList": [
                    {
                        "message": {
                            "plainTextMessage": {
                                "value": (
                                    "I did not quite catch that. Are you "
                                    "calling about billing or an order?"
                                )
                            }
                        }
                    }
                ]
            }
        },
    }

    prefix = "CymbalSupportBot/BotLocales/en_US"
    files: dict[str, dict[str, Any]] = {
        "CymbalSupportBot/Bot.json": bot_json,
        f"{prefix}/BotLocale.json": locale_json,
        f"{prefix}/SlotTypes/PaymentMethodType/SlotType.json": (
            payment_method_type
        ),
        f"{prefix}/SlotTypes/AccountIdType/SlotType.json": account_id_type,
        f"{prefix}/Intents/PayBill/Intent.json": pay_bill_intent,
        f"{prefix}/Intents/TrackOrder/Intent.json": track_order_intent,
        f"{prefix}/Intents/TrackOrder/Slots/OrderNumber/Slot.json": order_slot,
        f"{prefix}/Intents/FallbackIntent/Intent.json": fallback_intent,
    }
    for s_name, s_data in pay_bill_slots.items():
        files[f"{prefix}/Intents/PayBill/Slots/{s_name}/Slot.json"] = s_data

    with zipfile.ZipFile(zip_path, "w") as zf:
        for rel, payload in files.items():
            zf.writestr(rel, json.dumps(payload, indent=2))
        if include_macos_junk:
            zf.writestr("__MACOSX/CymbalSupportBot/._Bot.json", b"\x00\x05\x16")
            zf.writestr("CymbalSupportBot/._Bot.json", b"\x00\x05\x16\x07")
    return zip_path


def _create_sample_lambda(lambda_dir: pathlib.Path) -> pathlib.Path:
    lambda_dir.mkdir(parents=True, exist_ok=True)
    code = '''"""Sample AWS Lambda fulfillment handler for CymbalSupportBot."""

import boto3


def lambda_handler(event, context):
    intent_name = event["sessionState"]["intent"]["name"]
    session_attributes = event["sessionState"].get("sessionAttributes", {})
    tier = session_attributes.get("loyalty_tier", "standard")
    if intent_name == "PayBill":
        session_attributes["last_payment_status"] = "posted"
        return {"status": "ok", "tier": tier}
    if intent_name == "TrackOrder":
        return {"status": "in_transit"}
    return {"status": "unknown"}
'''
    script_path = lambda_dir / "fulfillment.py"
    script_path.write_text(code, encoding="utf-8")
    return lambda_dir


def test_parse_lex_v2_zip_with_macos_metadata_and_lambda(
    tmp_path: pathlib.Path,
) -> None:
    """Parses Lex V2 zip with macOS AppleDouble entries and Lambda AST."""
    zip_path = _create_sample_lex_v2_zip(tmp_path / "cymbal_v2.zip")
    lambda_dir = _create_sample_lambda(tmp_path / "lambdas")

    bot_ir = LexParser(str(zip_path), lambda_dir=str(lambda_dir)).parse()

    assert bot_ir.name == "CymbalSupportBot"
    assert bot_ir.schema_version == "2.0"
    loc = bot_ir.primary_locale("en-US")
    assert set(loc.intents.keys()) == {
        "PayBill",
        "TrackOrder",
        "FallbackIntent",
    }
    assert loc.intents["PayBill"].slots["AcctNum"].obfuscated is True
    assert loc.intents["PayBill"].slot_priorities == [
        "AcctNum",
        "PaymentAmount",
        "PaymentMethod",
    ]

    assert "fulfillment" in bot_ir.lambda_handlers
    handler = bot_ir.lambda_handlers["fulfillment"]
    assert handler.handled_intents == ["PayBill", "TrackOrder"]
    assert "loyalty_tier" in handler.session_attributes_read
    assert "last_payment_status" in handler.session_attributes_written
    assert handler.requires_cloud_run is True


def test_parse_lex_v2_zip_rejects_zip_slip(tmp_path: pathlib.Path) -> None:
    """Rejects zip archives containing path-traversal member paths."""
    malicious_zip = tmp_path / "malicious.zip"
    with zipfile.ZipFile(malicious_zip, "w") as zf:
        zf.writestr("../escape.json", "{}")

    with pytest.raises(ValueError, match="Unsafe archive member path"):
        LexParser(str(malicious_zip)).parse()


def test_parse_lex_v1_json(tmp_path: pathlib.Path) -> None:
    """Parses a Lex V1 JSON export and synthesizes FallbackIntent."""
    v1_payload = {
        "metadata": {"schemaVersion": "1.0"},
        "resource": {
            "name": "CymbalBookingV1",
            "locale": "en-US",
            "clarificationPrompt": {
                "messages": [
                    {
                        "contentType": "PlainText",
                        "content": "Sorry, could you repeat that?",
                    }
                ],
                "maxAttempts": 2,
            },
            "abortStatement": {
                "messages": [
                    {
                        "contentType": "PlainText",
                        "content": "Unable to help right now.",
                    }
                ]
            },
            "intents": [
                {
                    "name": "BookAppointment",
                    "sampleUtterances": ["Book a technician visit"],
                    "slots": [
                        {
                            "name": "VisitDate",
                            "slotType": "AMAZON.DATE",
                            "slotConstraint": "Required",
                            "priority": 1,
                        }
                    ],
                    "fulfillmentActivity": {"type": "CodeHook"},
                }
            ],
        },
    }
    v1_path = tmp_path / "lex_v1.json"
    v1_path.write_text(json.dumps(v1_payload), encoding="utf-8")

    bot_ir = LexParser(str(v1_path)).parse()

    assert bot_ir.name == "CymbalBookingV1"
    loc = bot_ir.primary_locale()
    assert "BookAppointment" in loc.intents
    assert "FallbackIntent" in loc.intents
    assert loc.intents["FallbackIntent"].is_fallback is True


def test_dependency_analyzer_and_html_xss_escape(
    tmp_path: pathlib.Path,
) -> None:
    """Detects transitions, contexts, PII, and escapes HTML preview content."""
    zip_path = _create_sample_lex_v2_zip(tmp_path / "cymbal_v2.zip")
    bot_ir = LexParser(str(zip_path)).parse()
    bot_ir.name = 'Cymbal<script>alert("xss")</script>'

    analyzer = LexDependencyAnalyzer(bot_ir)
    report = analyzer.analyze()

    edge_types = {
        (e.source_intent, e.target_intent, e.edge_type) for e in report.edges
    }
    assert ("TrackOrder", "PayBill", "StartIntent") in edge_types
    assert ("PayBill", "TrackOrder", "ContextChain") in edge_types
    assert ("PayBill", "AcctNum") in report.pii_slots

    html_out = analyzer.render_html_preview(
        grouping={"billing_agent": ["PayBill"]},
        variable_mapping={"AcctNum": "account_number"},
    )
    assert "Content-Security-Policy" in html_out
    assert "<script>" not in html_out
    assert "&lt;script&gt;" in html_out


def test_polly_ssml_to_composite_v2_conversion() -> None:
    """Converts Amazon Polly SSML into Composite v2 CV210-CV215 tags."""
    ssml = (
        "<speak>Please hold "
        '<break time="300ms"/> '
        '<prosody rate="slow">1234</prosody> '
        '<break time="1200ms"/> '
        "<emphasis>Thank you.</emphasis></speak>"
    )
    converted = convert_polly_ssml_to_composite_v2(ssml)

    assert "<speak>" not in converted
    assert "</prosody>" not in converted
    assert "<short pause>" in converted
    assert "<long pause>" in converted
    assert '<prosody rate="75%">1234<prosody rate="100%">' in converted
    assert "<empathetic> Thank you." in converted


def test_stage1_variable_dedup_cap_and_no_current_date() -> None:
    """Enforces <=95 variable cap, semantic dedup, and omits current_date."""
    many_slots = {
        f"CustomField{idx}": LexSlot(
            name=f"CustomField{idx}",
            slot_type_name="AMAZON.AlphaNumeric",
        )
        for idx in range(110)
    }
    many_slots["AcctNum"] = LexSlot(
        name="AcctNum", slot_type_name="AMAZON.AlphaNumeric"
    )
    many_slots["AccountId"] = LexSlot(
        name="AccountId", slot_type_name="AMAZON.AlphaNumeric"
    )
    bot_ir = LexBotIR(
        name="LargeCymbalBot",
        locales={
            "en-US": LexLocaleIR(
                locale_id="en-US",
                intents={
                    "PayBill": LexIntent(
                        name="PayBill",
                        slots=many_slots,
                        slot_priorities=list(many_slots.keys()),
                    )
                },
            )
        },
    )

    stage1 = LexConsolidator(bot_ir).run_stage_1()
    declared_names = {v["name"] for v in stage1.variable_declarations}

    assert len(stage1.variable_declarations) <= 95
    assert "current_date" not in declared_names
    assert "extended_slot_context" in declared_names
    assert stage1.variable_mapping["AcctNum"] == "account_number"
    assert stage1.variable_mapping["AccountId"] == "account_number"


def test_end_to_end_scaffold_and_official_cxas_linter(
    tmp_path: pathlib.Path,
) -> None:
    """End-to-end scaffold passes both built-in checks and official cxas lint."""
    zip_path = _create_sample_lex_v2_zip(tmp_path / "cymbal_v2.zip")
    lambda_dir = _create_sample_lambda(tmp_path / "lambdas")
    connect_path = tmp_path / "connect_flow.json"
    connect_path.write_text(
        json.dumps(
            {
                "Metadata": {"name": "CymbalMainIVR"},
                "Actions": [
                    {
                        "Type": "MessageParticipant",
                        "Parameters": {"Text": "Welcome to Cymbal Support."},
                    },
                    {
                        "Type": "UpdateContactAttributes",
                        "Parameters": {"Attributes": {"channel": "voice"}},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    bot_ir = LexParser(
        str(zip_path),
        lambda_dir=str(lambda_dir),
        connect_flow_path=str(connect_path),
    ).parse()
    app_ir = LexToCXASConverter(
        bot_ir=bot_ir,
        target_name="Cymbal Support",
        modality="audio",
        model="gemini-composite-v2",
        lambda_target="both",
    ).convert()

    scaffolder = CXASFoundryScaffolder(
        bot_ir=bot_ir,
        app_ir=app_ir,
        output_root=str(tmp_path / "out"),
        project_id="your-gcp-project",
        location="us",
    )
    result = scaffolder.scaffold(preview_only=False)

    assert result["lint_passed"] is True
    assert result["lint_errors"] == 0
    assert result["lint_warnings"] == 0

    workspace_dir = pathlib.Path(result["workspace_dir"])
    cxas_app_dir = pathlib.Path(result["cxas_app_dir"])

    # Verify official gecx-config.json schema compatibility
    gecx_cfg = json.loads(
        (workspace_dir / "gecx-config.json").read_text(encoding="utf-8")
    )
    assert gecx_cfg["gcp_project_id"] == "your-gcp-project"
    assert gecx_cfg["location"] == "us"
    assert gecx_cfg["app_name"] == "Cymbal Support"
    assert gecx_cfg["app_dir"] == "cxas_app/cymbal_support"
    assert gecx_cfg["deployed_app_id"] is None
    assert gecx_cfg["model"] == "gemini-composite-v2"
    assert gecx_cfg["modality"] == "audio"

    # Verify live CES ImportApp invariants on app.json and agents
    app_json = json.loads(
        (cxas_app_dir / "app.json").read_text(encoding="utf-8")
    )
    assert app_json["modelSettings"]["model"] == "gemini-composite-v2"
    assert "clientCertificateSettings" not in app_json
    for var_decl in app_json["variableDeclarations"]:
        assert var_decl["name"] != "current_date"
        assert "default" not in var_decl

    for agent_dir in (cxas_app_dir / "agents").iterdir():
        if not agent_dir.is_dir():
            continue
        agent_json = json.loads(
            (agent_dir / f"{agent_dir.name}.json").read_text(encoding="utf-8")
        )
        assert agent_json["name"] == agent_dir.name
        assert agent_json["displayName"] == agent_dir.name
        assert "modelSettings" not in agent_json

    # Verify Cloud Run microservice and OpenAPI toolset scaffolding
    cr_dir = workspace_dir / "cloud_run" / "cymbal_support_lambda_service"
    assert (cr_dir / "main.py").is_file()
    assert (cr_dir / "Dockerfile").is_file()
    ts_json = json.loads(
        (
            cxas_app_dir
            / "toolsets"
            / "cymbal_support_lambda_service"
            / "cymbal_support_lambda_service.json"
        ).read_text(encoding="utf-8")
    )
    assert "apiAuthentication" in ts_json["openApiToolset"]

    # Run the official cxas_scrapi linter (60+ rules) on the generated app
    registry = build_registry()
    config = LintConfig.load(cxas_app_dir)
    discovery = Discovery(
        cxas_app_dir / config.app_dir, cxas_app_dir / config.evals_dir
    )
    assert discovery.app_root is not None
    context = build_context(cxas_app_dir, config, discovery)
    official_report = LintReport()
    run_rules(registry, config, context, discovery, official_report)

    assert not official_report.errors, [str(e) for e in official_report.errors]
    assert not official_report.warnings, [
        str(w) for w in official_report.warnings
    ]


def test_generated_callbacks_execute_cleanly(tmp_path: pathlib.Path) -> None:
    """Executes generated before_agent and before_model callbacks directly."""
    zip_path = _create_sample_lex_v2_zip(tmp_path / "cymbal_v2.zip")
    bot_ir = LexParser(str(zip_path)).parse()
    app_ir = LexToCXASConverter(
        bot_ir=bot_ir, target_name="Cymbal Support"
    ).convert()
    result = CXASFoundryScaffolder(
        bot_ir=bot_ir, app_ir=app_ir, output_root=str(tmp_path / "out")
    ).scaffold()

    cb_root = pathlib.Path(result["cxas_app_dir"]) / "agents" / "root_agent"

    # 1. Execute before_agent_callback
    ba_code = (
        cb_root
        / "before_agent_callbacks"
        / "before_agent_callbacks_01"
        / "python_code.py"
    ).read_text(encoding="utf-8")
    ba_ns: dict[str, Any] = {
        "CallbackContext": object,
        "Content": object,
        "Part": object,
    }
    exec(ba_code, ba_ns)
    ctx = SimpleNamespace(state={"customer_id": "CUST-100"})
    assert ba_ns["before_agent_callback"](ctx) is None
    assert ctx.state["auth_status"] == "authenticated"
    assert ctx.state["user_language"] == "en-US"
    assert ctx.state["mock_mode"] is True

    # C009 early-return guard preserves active state on subsequent turns
    ctx.state["user_language"] = "es-US"
    assert ba_ns["before_agent_callback"](ctx) is None
    assert ctx.state["user_language"] == "es-US"

    # 2. Execute before_model_callback
    bm_code = (
        cb_root
        / "before_model_callbacks"
        / "before_model_callbacks_01"
        / "python_code.py"
    ).read_text(encoding="utf-8")

    class _FakePart:
        def __init__(self, text: str = ""):
            self.text = text

        @classmethod
        def from_text(cls, text: str = "") -> _FakePart:
            return cls(text=text)

    class _FakeContent:
        def __init__(
            self, role: str = "model", parts: list[_FakePart] | None = None
        ):
            self.role = role
            self.parts = parts or []

    class _FakeLlmResponse:
        def __init__(self, contents: list[_FakeContent] | None = None):
            self.contents = contents or []

    tool_calls: list[tuple[str, dict[str, Any]]] = []
    bm_ns: dict[str, Any] = {
        "CallbackContext": object,
        "LlmRequest": object,
        "LlmResponse": _FakeLlmResponse,
        "Content": _FakeContent,
        "Part": _FakePart,
        "tools": SimpleNamespace(
            payload_update_tool=lambda **kw: tool_calls.append(
                ("payload_update_tool", kw)
            ),
            end_session=lambda: tool_calls.append(("end_session", {})),
        ),
    }
    exec(bm_code, bm_ns)

    welcome_req = SimpleNamespace(
        contents=[
            _FakeContent(
                role="user", parts=[_FakePart("<event>welcome</event>")]
            )
        ]
    )
    resp = bm_ns["before_model_callback"](
        SimpleNamespace(state={}), welcome_req
    )
    assert resp is not None

    esc_ctx = SimpleNamespace(
        state={
            "_action_trigger": "escalate_human",
            "escalation_reason": "caller_requested_live_agent",
        }
    )
    esc_resp = bm_ns["before_model_callback"](
        esc_ctx, SimpleNamespace(contents=[])
    )
    assert esc_resp is not None
    assert esc_ctx.state["_action_trigger"] == ""
    assert [name for name, _ in tool_calls] == [
        "payload_update_tool",
        "end_session",
    ]


def test_cli_cxas_migrate_lex_preview_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invokes `cxas migrate lex --preview-only` through the main CLI."""
    zip_path = _create_sample_lex_v2_zip(tmp_path / "cymbal_v2.zip")
    out_dir = tmp_path / "cli_preview"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cxas",
            "migrate",
            "lex",
            "--source",
            str(zip_path),
            "--target-name",
            "Cymbal Preview",
            "--target-dir",
            str(out_dir),
            "--preview-only",
        ],
    )

    cli_main.main()

    workspace = out_dir / "cymbal_preview"
    assert (workspace / "cymbal_preview_tree_preview.html").is_file()
    assert (workspace / "cymbal_preview_grouping.json").is_file()
    assert (workspace / "cymbal_preview_ir.json").is_file()
    assert not (workspace / "cxas_app").exists()


def test_cli_cxas_migrate_lex_end_to_end(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invokes full `cxas migrate lex` through the main CLI and runs linter."""
    zip_path = _create_sample_lex_v2_zip(tmp_path / "cymbal_v2.zip")
    lambda_dir = _create_sample_lambda(tmp_path / "lambdas")
    out_dir = tmp_path / "cli_full"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cxas",
            "migrate",
            "lex",
            "--source",
            str(zip_path),
            "--lambda-dir",
            str(lambda_dir),
            "--target-name",
            "Cymbal CLI Bot",
            "--project-id",
            "your-gcp-project",
            "--location",
            "us",
            "--target-dir",
            str(out_dir),
        ],
    )

    cli_main.main()

    cxas_app_dir = out_dir / "cymbal_cli_bot" / "cxas_app" / "cymbal_cli_bot"
    assert (cxas_app_dir / "app.json").is_file()
    assert (
        out_dir
        / "cymbal_cli_bot"
        / "cloud_run"
        / "cymbal_cli_bot_lambda_service"
        / "main.py"
    ).is_file()

    registry = build_registry()
    config = LintConfig.load(cxas_app_dir)
    discovery = Discovery(
        cxas_app_dir / config.app_dir, cxas_app_dir / config.evals_dir
    )
    context = build_context(cxas_app_dir, config, discovery)
    report = LintReport()
    run_rules(registry, config, context, discovery, report)
    assert not report.errors, [str(e) for e in report.errors]
    assert not report.warnings, [str(w) for w in report.warnings]
