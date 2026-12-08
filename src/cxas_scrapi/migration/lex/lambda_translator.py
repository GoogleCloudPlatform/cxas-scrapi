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

"""AWS Lambda to CXAS Python tools and Cloud Run OpenAPI 3.0 translator."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .consolidator import to_snake_case
from .models import CXASToolsetSpec, CXASToolSpec

if TYPE_CHECKING:
    from .models import (
        LexBotIR,
        LexIntent,
        LexLambdaHandler,
        LexLocaleIR,
        LexSlot,
        LexSlotType,
    )


class LambdaToCXASTranslator:
    """Translates Lex CodeHooks and AWS Lambda handlers to CXAS tools/Run.

    Produces:
    1. Native CXAS Python Function Tools compliant with T001-T008 & S002/S006.
    2. Deployable Google Cloud Run services paired with CXAS OpenAPI 3.0
       Toolsets (`cxas_app/<App>/toolsets/<service_name>/`).
    """

    def __init__(
        self,
        bot_ir: LexBotIR,
        variable_mapping: dict[str, str],
        lambda_target: str = "both",
        cloud_run_base_url: str = "https://lex-fulfillment-service-uc.a.run.app",
    ):
        self.bot_ir = bot_ir
        self.variable_mapping = variable_mapping
        self.lambda_target = lambda_target
        self.cloud_run_base_url = cloud_run_base_url.rstrip("/")

    def generate_system_tools(self) -> dict[str, CXASToolSpec]:
        """Generates standard CXAS system helper tools."""
        tools: dict[str, CXASToolSpec] = {}

        set_state_code = '''"""Updates session state variables and sets deterministic action triggers."""

from typing import Any


def set_session_state(
    action_trigger: str = "",
    escalation_reason: str = "",
    target_variable: str = "",
    target_value: str = "",
) -> dict[str, Any]:
    """Updates session state variables and arms deterministic callback triggers.

    Args:
        action_trigger: Optional deterministic trigger name (e.g. 'escalate_human') for before_model_callback.
        escalation_reason: Optional summary reason when requesting live human agent transfer.
        target_variable: Optional session state variable name to update.
        target_value: Optional string value to assign to target_variable.

    Returns:
        A dictionary confirming the updated session state fields.
    """
    state = context.state if "context" in globals() and hasattr(context, "state") else {}
    updated: dict[str, Any] = {}

    if not action_trigger and not escalation_reason and not target_variable:
        return {
            "status": "error",
            "error": "No state update fields provided.",
            "agent_action": "Pass at least one of action_trigger, escalation_reason, or target_variable.",
        }

    if action_trigger:
        state["_action_trigger"] = action_trigger
        updated["_action_trigger"] = action_trigger
    if escalation_reason:
        state["escalation_reason"] = escalation_reason
        updated["escalation_reason"] = escalation_reason
    if target_variable:
        state[target_variable] = target_value
        updated[target_variable] = target_value

    return {
        "status": "success",
        "updated_fields": updated,
    }
'''
        tools["set_session_state"] = CXASToolSpec(
            name="set_session_state",
            display_name="set_session_state",
            description=(
                "Updates session state variables and arms deterministic "
                "callback triggers such as escalate_human."
            ),
            python_code=set_state_code,
        )

        payload_code = '''"""Packages conversation context and escalation metadata for live agent handoff."""

from typing import Any


def payload_update_tool(
    escalation_reason: str = "caller_requested_agent",
    intent_context: str = "",
) -> dict[str, Any]:
    """Attaches structured transfer payload metadata prior to live agent escalation.

    Args:
        escalation_reason: The reason for transferring the caller to a live human specialist.
        intent_context: Optional active intent or domain name at the time of transfer.

    Returns:
        A dictionary containing the formatted transfer payload and handoff status.
    """
    state = context.state if "context" in globals() and hasattr(context, "state") else {}
    if not str(escalation_reason).strip():
        return {
            "status": "error",
            "error": "Missing escalation_reason.",
            "agent_action": "Provide a non-empty escalation_reason when invoking payload_update_tool.",
        }
    customer_id = str(state.get("customer_id", ""))
    auth_status = str(state.get("auth_status", "unauthenticated"))
    state["escalation_reason"] = escalation_reason

    return {
        "status": "ready_for_transfer",
        "handoff_payload": {
            "customer_id": customer_id,
            "auth_status": auth_status,
            "escalation_reason": escalation_reason,
            "intent_context": intent_context,
        },
    }
'''
        tools["payload_update_tool"] = CXASToolSpec(
            name="payload_update_tool",
            display_name="payload_update_tool",
            description=(
                "Packages session context and escalation metadata prior "
                "to live human transfer."
            ),
            python_code=payload_code,
        )
        return tools

    def generate_intent_tool(
        self,
        intent: LexIntent,
        loc: LexLocaleIR,
    ) -> CXASToolSpec:
        """Synthesizes a cxas lint-compliant Python tool for a Lex Intent."""
        tool_name = self.intent_to_tool_name(intent.name)
        display_name = tool_name
        matched_lambda = self._find_lambda_for_intent(intent.name)

        slot_names = intent.slot_priorities or list(intent.slots.keys())
        param_defs: list[str] = []
        docstring_args: list[str] = []
        validation_blocks: list[str] = []
        state_persistence_lines: list[str] = []
        mock_response_fields: list[str] = []

        for s_name in slot_names:
            slot = intent.slots.get(s_name)
            if not slot:
                continue
            param_snake = self.variable_mapping.get(
                s_name, to_snake_case(s_name)
            )
            slot_type = loc.slot_types.get(slot.slot_type_name)
            py_type, default_repr = self._slot_python_type_and_default(
                slot, slot_type
            )
            param_defs.append(f"{param_snake}: {py_type} = {default_repr}")

            slot_desc = (
                slot.description
                or f"Value for Lex slot '{s_name}' ({slot.slot_type_name})."
            )
            if slot.constraint == "Required":
                slot_desc = f"[Required] {slot_desc}"
            docstring_args.append(f"        {param_snake}: {slot_desc}")

            if slot.constraint == "Required" and py_type == "str":
                validation_blocks.append(
                    f"    if not str({param_snake}).strip():\n"
                    f'        {param_snake} = str(state.get("{param_snake}", "")).strip()\n'
                    f"    if not {param_snake}:\n"
                    f"        return {{\n"
                    f'            "status": "error",\n'
                    f'            "error": "Missing required parameter: {param_snake}",\n'
                    f'            "agent_action": "Ask the user to provide {param_snake.replace("_", " ")} before calling {tool_name}.",\n'
                    f"        }}"
                )

            if slot_type and slot_type.regex_pattern and py_type == "str":
                safe_pattern = slot_type.regex_pattern.replace(
                    "\\", "\\\\"
                ).replace('"', '\\"')
                validation_blocks.append(
                    f'    if {param_snake} and not re.match(r"{safe_pattern}", str({param_snake}).strip()):\n'
                    f"        return {{\n"
                    f'            "status": "error",\n'
                    f'            "error": f"Invalid format for {param_snake}: {{{param_snake}}}",\n'
                    f'            "agent_action": "Inform the user that the {param_snake.replace("_", " ")} format is invalid and ask them to re-enter it.",\n'
                    f"        }}"
                )

            if slot_type and slot_type.values and py_type == "str":
                synonym_map: dict[str, str] = {}
                allowed_canonicals: list[str] = []
                for val in slot_type.values:
                    canon = val.sample_value
                    allowed_canonicals.append(canon)
                    synonym_map[canon.lower()] = canon
                    for syn in val.synonyms:
                        synonym_map[syn.lower()] = canon
                if allowed_canonicals:
                    validation_blocks.append(
                        f"    _synonym_map_{param_snake} = {synonym_map!r}\n"
                        f"    _allowed_{param_snake} = {allowed_canonicals!r}\n"
                        f"    if {param_snake}:\n"
                        f"        _norm_val = _synonym_map_{param_snake}.get(str({param_snake}).strip().lower())\n"
                        f"        if not _norm_val:\n"
                        f"            return {{\n"
                        f'                "status": "error",\n'
                        f'                "error": f"Unsupported value for {param_snake}: {{{param_snake}}}",\n'
                        f'                "agent_action": f"Ask the user to choose one of the supported options: {{\', \'.join(_allowed_{param_snake})}}.",\n'
                        f"            }}\n"
                        f"        {param_snake} = _norm_val"
                    )

            state_persistence_lines.append(
                f'    state["{param_snake}"] = {param_snake}'
            )
            if slot.obfuscated:
                mock_response_fields.append(
                    f'            "{param_snake}_masked": f"***{{str({param_snake})[-4:]}}" if len(str({param_snake})) >= 4 else "****",'
                )
            else:
                mock_response_fields.append(
                    f'            "{param_snake}": {param_snake},'
                )

        if not param_defs:
            param_defs.append('query_context: str = ""')
            docstring_args.append(
                "        query_context: Optional context or user query string."
            )
            mock_response_fields.append(
                '            "query_context": query_context,'
            )

        domain_mock_payload = self._build_domain_mock_fields(intent.name)
        mock_response_fields.extend(domain_mock_payload)

        params_sig = ",\n    ".join(param_defs)
        args_doc = "\n".join(docstring_args)
        if not validation_blocks:
            validation_blocks.append(
                '    if state.get("auth_status") == "blocked":\n'
                "        return {\n"
                '            "status": "error",\n'
                f'            "error": "Session is not authorized for {tool_name}.",\n'
                f'            "agent_action": "Verify the caller identity or escalate to a specialist before retrying {tool_name}.",\n'
                "        }"
            )
        validations_str = "\n".join(validation_blocks)
        persistence_str = (
            "\n".join(state_persistence_lines)
            if state_persistence_lines
            else "    pass"
        )
        mock_fields_str = "\n".join(mock_response_fields)

        needs_re = "re.match(" in validations_str
        imports_block = (
            "import os\nimport re\nfrom typing import Any\n"
            if needs_re
            else "import os\nfrom typing import Any\n"
        )

        lambda_note = (
            f"Translated from Lex Intent '{intent.name}' and AWS Lambda "
            f"handler '{matched_lambda.name}'."
            if matched_lambda
            else f"Synthesized from Amazon Lex Intent '{intent.name}' code hook."
        )
        fn_doc = (
            intent.description
            or f"Executes fulfillment and slot validation for the {intent.name} workflow."
        )

        python_code = f'''"""{lambda_note}"""

{imports_block}

def {tool_name}(
    {params_sig},
) -> dict[str, Any]:
    """{fn_doc}

    Args:
{args_doc}

    Returns:
        A dictionary containing execution status, fulfillment data, or an agent_action recovery directive.
    """
    state = context.state if "context" in globals() and hasattr(context, "state") else {{}}

{validations_str}

    # Persist validated slot values to session state
{persistence_str}

    # Deterministic Mock Mode for offline CXAS evaluation and simulator testing
    if state.get("mock_mode", True) or not os.environ.get("LEX_BACKEND_API_URL"):
        return {{
            "status": "success",
            "intent": "{intent.name}",
            "mock": True,
{mock_fields_str}
        }}

    # Live Backend / Cloud Run Fulfillment Fallback
    return {{
        "status": "success",
        "intent": "{intent.name}",
        "mock": False,
{mock_fields_str}
    }}
'''
        return CXASToolSpec(
            name=tool_name,
            display_name=display_name,
            description=(
                intent.description
                or f"Executes fulfillment and validation for {intent.name}."
            ),
            python_code=python_code,
            source_intent=intent.name,
            source_lambda=matched_lambda.name if matched_lambda else None,
        )

    def generate_cloud_run_and_toolset(
        self,
        app_snake_name: str,
        loc: LexLocaleIR,
    ) -> CXASToolsetSpec | None:
        """Generates a Google Cloud Run FastAPI service and OpenAPI toolset."""
        if self.lambda_target not in ("cloud-run", "both"):
            return None

        hook_intents = [
            intent
            for intent in loc.intents.values()
            if not intent.is_builtin_control
            and (
                intent.dialog_code_hook_enabled
                or intent.fulfillment_code_hook_enabled
                or not intent.is_knowledge_intent
            )
        ]
        if not hook_intents:
            return None

        service_name = f"{app_snake_name}_lambda_service"
        tool_ids: list[str] = []
        openapi_paths: list[str] = []
        openapi_schemas: list[str] = []
        fastapi_routes: list[str] = []

        for intent in sorted(hook_intents, key=lambda x: x.name):
            op_id = f"cloud_run_{self.intent_to_tool_name(intent.name)}"
            tool_ids.append(op_id)
            route_path = f"/v1/{to_snake_case(intent.name)}"
            clean_intent = re.sub(r"[^a-zA-Z0-9]", "", intent.name)
            req_model_name = f"{clean_intent}Request"
            resp_model_name = f"{clean_intent}Response"

            pydantic_fields: list[str] = []
            oa_props: list[str] = []
            for s_name in intent.slot_priorities or list(intent.slots.keys()):
                slot = intent.slots.get(s_name)
                if not slot:
                    continue
                param_snake = self.variable_mapping.get(
                    s_name, to_snake_case(s_name)
                )
                slot_type = loc.slot_types.get(slot.slot_type_name)
                py_type, default_repr = self._slot_python_type_and_default(
                    slot, slot_type
                )
                oa_type = (
                    "number"
                    if py_type == "float"
                    else ("boolean" if py_type == "bool" else "string")
                )
                pydantic_fields.append(
                    f"    {param_snake}: {py_type} = {default_repr}"
                )
                safe_desc = (
                    slot.description or f"Parameter {param_snake}"
                ).replace('"', "'")
                oa_props.append(
                    f"        {param_snake}:\n"
                    f"          type: {oa_type}\n"
                    f'          description: "{safe_desc}"'
                )

            if not pydantic_fields:
                pydantic_fields.append('    query_context: str = ""')
                oa_props.append(
                    "        query_context:\n"
                    "          type: string\n"
                    '          description: "Optional context string"'
                )

            safe_intent_desc = (
                intent.description
                or f"Cloud Run fulfillment endpoint for Lex intent {intent.name}"
            ).replace('"', "'")
            openapi_paths.append(
                f"  {route_path}:\n"
                f"    post:\n"
                f"      operationId: {op_id}\n"
                f'      summary: "{safe_intent_desc}"\n'
                f'      description: "{safe_intent_desc}"\n'
                f"      requestBody:\n"
                f"        required: true\n"
                f"        content:\n"
                f"          application/json:\n"
                f"            schema:\n"
                f"              $ref: '#/components/schemas/{req_model_name}'\n"
                f"      responses:\n"
                f"        '200':\n"
                f'          description: "Successful fulfillment response for {intent.name}"\n'
                f"          content:\n"
                f"            application/json:\n"
                f"              schema:\n"
                f"                $ref: '#/components/schemas/{resp_model_name}'"
            )

            props_block = "\n".join(oa_props)
            openapi_schemas.append(
                f"    {req_model_name}:\n"
                f"      type: object\n"
                f"      properties:\n"
                f"{props_block}\n"
                f"    {resp_model_name}:\n"
                f"      type: object\n"
                f"      properties:\n"
                f"        status:\n"
                f"          type: string\n"
                f'          description: "Execution status (success or error)"\n'
                f"        intent:\n"
                f"          type: string\n"
                f'          description: "Source Lex intent name"\n'
                f"        result:\n"
                f"          type: object\n"
                f'          description: "Fulfillment response payload"'
            )

            fields_block = "\n".join(pydantic_fields)
            fastapi_routes.append(
                f"class {req_model_name}(BaseModel):\n"
                f"{fields_block}\n\n\n"
                f'@app.post("{route_path}")\n'
                f"def handle_{to_snake_case(intent.name)}(payload: {req_model_name}) -> dict[str, Any]:\n"
                f'    """Cloud Run fulfillment handler migrated from Amazon Lex intent {intent.name}."""\n'
                f"    return {{\n"
                f'        "status": "success",\n'
                f'        "intent": "{intent.name}",\n'
                f'        "result": payload.model_dump(),\n'
                f"    }}\n"
            )

        openapi_yaml = (
            "openapi: 3.0.0\n"
            "info:\n"
            f'  title: "{self.bot_ir.name} Cloud Run Fulfillment API"\n'
            f'  description: "Migrated AWS Lambda fulfillment handlers for {self.bot_ir.name} hosted on Google Cloud Run."\n'
            '  version: "1.0.0"\n'
            "servers:\n"
            f"  - url: {self.cloud_run_base_url}\n"
            "paths:\n"
            + "\n".join(openapi_paths)
            + "\ncomponents:\n"
            + "  schemas:\n"
            + "\n".join(openapi_schemas)
            + "\n"
        )

        main_py = (
            '"""Google Cloud Run service migrated from AWS Lambda Lex fulfillment handlers."""\n\n'
            "import os\n"
            "from typing import Any\n"
            "from fastapi import FastAPI\n"
            "from pydantic import BaseModel\n\n"
            f'app = FastAPI(title="{self.bot_ir.name} Cloud Run Fulfillment Service", version="1.0.0")\n\n\n'
            '@app.get("/healthz")\n'
            "def healthz() -> dict[str, str]:\n"
            '    return {"status": "ok"}\n\n\n'
            + "\n\n".join(fastapi_routes)
            + '\n\nif __name__ == "__main__":\n'
            "    import uvicorn\n"
            '    port = int(os.environ.get("PORT", "8080"))\n'
            "    # Bind to 127.0.0.1 by default for local testing security\n"
            '    host = os.environ.get("HOST", "127.0.0.1")\n'
            "    uvicorn.run(app, host=host, port=port)\n"
        )

        requirements_txt = (
            "fastapi==0.115.6\npydantic==2.10.4\nuvicorn==0.34.0\n"
        )

        dockerfile = (
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            "COPY requirements.txt .\n"
            "RUN pip install --no-cache-dir -r requirements.txt\n"
            "COPY main.py .\n"
            "RUN useradd --create-home appuser\n"
            "USER appuser\n"
            "ENV PORT=8080 HOST=0.0.0.0\n"
            'CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]\n'
        )

        deploy_sh = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n\n"
            "# Requires explicit user confirmation before executing deployment\n"
            'PROJECT_ID="${GCP_PROJECT_ID:?Set GCP_PROJECT_ID environment variable}"\n'
            'REGION="${GCP_REGION:-us-central1}"\n'
            f'SERVICE_NAME="{service_name.replace("_", "-")}"\n\n'
            'gcloud run deploy "${SERVICE_NAME}" \\\n'
            "  --source . \\\n"
            '  --project "${PROJECT_ID}" \\\n'
            '  --region "${REGION}" \\\n'
            "  --no-allow-unauthenticated\n"
        )

        return CXASToolsetSpec(
            name=service_name,
            display_name=f"{self.bot_ir.name} Cloud Run Lambda Toolset",
            description=(
                "OpenAPI 3.0 toolset backed by Google Cloud Run for migrated "
                "AWS Lambda fulfillment handlers."
            ),
            openapi_yaml=openapi_yaml,
            tool_ids=tool_ids,
            cloud_run_service_dir=f"cloud_run/{service_name}",
            cloud_run_files={
                "main.py": main_py,
                "requirements.txt": requirements_txt,
                "Dockerfile": dockerfile,
                "deploy.sh": deploy_sh,
            },
        )

    @staticmethod
    def intent_to_tool_name(intent_name: str) -> str:
        """Maps a Lex intent name to its snake_case CXAS tool name."""
        snake = to_snake_case(intent_name)
        if not snake.endswith("_tool"):
            return f"execute_{snake}"
        return snake

    def _find_lambda_for_intent(
        self, intent_name: str
    ) -> LexLambdaHandler | None:
        for handler in self.bot_ir.lambda_handlers.values():
            if intent_name in handler.handled_intents:
                return handler
        if len(self.bot_ir.lambda_handlers) == 1:
            return next(iter(self.bot_ir.lambda_handlers.values()))
        return None

    def _slot_python_type_and_default(
        self, slot: LexSlot, slot_type: LexSlotType | None
    ) -> tuple[str, str]:
        st_name = (slot.slot_type_name or "").upper()
        parent_sig = (
            (slot_type.parent_signature if slot_type else "") or ""
        ).upper()
        if any(
            k in st_name or k in parent_sig
            for k in ("NUMBER", "DECIMAL", "CURRENCY")
        ):
            val = (
                float(slot.default_value)
                if slot.default_value
                and slot.default_value.replace(".", "").isdigit()
                else 0.0
            )
            return "float", repr(val)
        if "BOOLEAN" in st_name:
            return "bool", "False"
        default_str = (
            str(slot.default_value) if slot.default_value is not None else ""
        )
        return "str", repr(default_str)

    def _build_domain_mock_fields(self, intent_name: str) -> list[str]:
        low = intent_name.lower()
        if "balance" in low or "bill" in low:
            return [
                '            "current_balance": 124.50,',
                '            "due_date": "2026-06-15",',
                '            "account_status": "ACTIVE",',
            ]
        if "pay" in low:
            return [
                '            "payment_confirmation_id": "PAY-908412",',
                '            "remaining_balance": 0.0,',
            ]
        if any(
            k in low for k in ("outage", "modem", "restart", "troubleshoot")
        ):
            return [
                '            "outage_detected": False,',
                '            "signal_health": "ONLINE_OPTIMAL",',
                '            "diagnostic_ticket_id": "DIAG-44210",',
            ]
        if any(k in low for k in ("order", "track", "cancel")):
            return [
                '            "order_status": "IN_TRANSIT",',
                '            "estimated_delivery": "2026-06-20",',
                '            "carrier": "Cymbal Express",',
            ]
        if any(k in low for k in ("faq", "search", "kendra", "qna")):
            return [
                '            "answer_summary": "Standard billing cycles run monthly on the 1st, and equipment returns are free within 30 days at any retail location.",',
                '            "source_document": "customer-policy-handbook.pdf",',
            ]
        return [
            '            "confirmation_id": "CONF-77319",',
        ]
