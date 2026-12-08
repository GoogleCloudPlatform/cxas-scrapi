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

"""Universal Amazon Lex (V2/V1) + AWS Lambda + Connect Flow parser."""

from __future__ import annotations

import ast
import contextlib
import json
import os
import posixpath
import re
import zipfile
from typing import Any

from .models import (
    LexBotIR,
    LexConditionalBranch,
    LexContext,
    LexDialogAction,
    LexIntent,
    LexLambdaHandler,
    LexLocaleIR,
    LexMessageVariant,
    LexPromptSpec,
    LexSlot,
    LexSlotType,
    LexSlotTypeValue,
)

MAX_ZIP_FILE_BYTES = 50 * 1024 * 1024  # 50 MB archive member cap

_STDLIB_IGNORED_DEPS = frozenset(
    {
        "datetime",
        "json",
        "logging",
        "math",
        "os",
        "re",
        "time",
        "typing",
    }
)

_CLOUD_RUN_HEAVY_LIBS = frozenset(
    {
        "boto3",
        "botocore",
        "httpx",
        "psycopg2",
        "pymysql",
        "sqlalchemy",
    }
)


def _normalize_locale(raw_locale: str) -> str:
    """Converts Lex locale format (e.g. 'en_US') to BCP-47 ('en-US')."""
    if not raw_locale:
        return "en-US"
    parts = raw_locale.replace("-", "_").split("_")
    if len(parts) == 2:
        return f"{parts[0].lower()}-{parts[1].upper()}"
    return raw_locale.replace("_", "-")


def _validate_archive_member_path(member_name: str) -> str:
    """Validates zip archive member names against path traversal (Zip Slip)."""
    normalized = posixpath.normpath(member_name.replace("\\", "/"))
    if (
        normalized.startswith("/")
        or normalized.startswith("..")
        or "/../" in f"/{normalized}/"
    ):
        raise ValueError(f"Unsafe archive member path rejected: {member_name}")
    return normalized


class LexParser:
    """Parses Amazon Lex V2 (.zip or dir) and V1 (.json) exports into IR."""

    def __init__(
        self,
        source_path: str,
        lambda_dir: str | None = None,
        connect_flow_path: str | None = None,
    ):
        self.source_path = os.path.abspath(source_path)
        self.lambda_dir = os.path.abspath(lambda_dir) if lambda_dir else None
        self.connect_flow_path = (
            os.path.abspath(connect_flow_path) if connect_flow_path else None
        )

    def parse(self) -> LexBotIR:
        """Parses the configured source and optional Lambda/Connect files."""
        if not os.path.exists(self.source_path):
            raise FileNotFoundError(
                f"Lex source path does not exist: {self.source_path}"
            )

        virtual_files: dict[str, Any] = {}
        raw_text_files: dict[str, str] = {}

        if os.path.isfile(self.source_path):
            if zipfile.is_zipfile(self.source_path):
                virtual_files, raw_text_files = self._load_from_zip(
                    self.source_path
                )
            elif self.source_path.endswith(".json"):
                with open(self.source_path, encoding="utf-8") as f:
                    data = json.load(f)
                bot_ir = self._parse_single_json(data)
                self._attach_external_artifacts(bot_ir, raw_text_files)
                return bot_ir
            else:
                raise ValueError(f"Unsupported file format: {self.source_path}")
        else:
            virtual_files, raw_text_files = self._load_from_directory(
                self.source_path
            )

        bot_ir = self._parse_virtual_tree(virtual_files)
        self._attach_external_artifacts(bot_ir, raw_text_files)
        return bot_ir

    def _load_from_zip(
        self, zip_path: str
    ) -> tuple[dict[str, Any], dict[str, str]]:
        virtual_files: dict[str, Any] = {}
        raw_text_files: dict[str, str] = {}
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if info.file_size > MAX_ZIP_FILE_BYTES:
                    raise ValueError(
                        f"Archive member exceeds size limit "
                        f"({info.file_size} bytes): {info.filename}"
                    )
                rel_path = _validate_archive_member_path(info.filename)
                base_fname = posixpath.basename(rel_path)
                if rel_path.startswith("__MACOSX/") or base_fname.startswith(
                    "._"
                ):
                    continue
                if rel_path.endswith(".json"):
                    raw_bytes = zf.read(info)
                    try:
                        raw = raw_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        raw = raw_bytes.decode("latin-1", errors="replace")
                    try:
                        virtual_files[rel_path] = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                elif rel_path.endswith((".py", ".js", ".mjs", ".ts")):
                    raw_text_files[rel_path] = zf.read(info).decode(
                        "utf-8", errors="replace"
                    )
        return virtual_files, raw_text_files

    def _load_from_directory(
        self, root_dir: str
    ) -> tuple[dict[str, Any], dict[str, str]]:
        virtual_files: dict[str, Any] = {}
        raw_text_files: dict[str, str] = {}
        real_root = os.path.realpath(root_dir)
        for current_root, _, files in os.walk(real_root):
            for fname in sorted(files):
                full_path = os.path.realpath(os.path.join(current_root, fname))
                if (
                    not full_path.startswith(real_root + os.sep)
                    and full_path != real_root
                ):
                    continue
                rel_path = os.path.relpath(full_path, real_root).replace(
                    "\\", "/"
                )
                if fname.endswith(".json"):
                    try:
                        with open(full_path, encoding="utf-8") as f:
                            virtual_files[rel_path] = json.load(f)
                    except (OSError, json.JSONDecodeError):
                        continue
                elif fname.endswith((".py", ".js", ".mjs", ".ts")):
                    try:
                        with open(full_path, encoding="utf-8") as f:
                            raw_text_files[rel_path] = f.read()
                    except OSError:
                        continue
        return virtual_files, raw_text_files

    def _parse_single_json(self, data: dict[str, Any]) -> LexBotIR:
        """Parses a single-file Lex V1 export or bundled JSON representation."""
        resource = data.get("resource", data)
        metadata = data.get("metadata", {})
        schema_version = str(
            metadata.get("schemaVersion", data.get("schemaVersion", "1.0"))
        )

        bot_name = resource.get("name", "LexMigratedBot")
        description = resource.get(
            "description", "Migrated from Amazon Lex V1 export."
        )
        idle_ttl = int(resource.get("idleSessionTTLInSeconds", 300))
        child_directed = bool(resource.get("childDirected", False))
        raw_locale = resource.get("locale", "en-US")
        locale_id = _normalize_locale(raw_locale)

        locale_ir = LexLocaleIR(
            locale_id=locale_id,
            raw_locale_id=raw_locale,
            description=description,
            nlu_confidence_threshold=float(
                resource.get("nluIntentConfidenceThreshold", 0.40)
            ),
            voice_id=resource.get("voiceId"),
        )

        for st_data in resource.get("slotTypes", []):
            st_ir = self._parse_v1_slot_type(st_data)
            locale_ir.slot_types[st_ir.name] = st_ir

        for intent_data in resource.get("intents", []):
            intent_ir = self._parse_v1_intent(intent_data)
            locale_ir.intents[intent_ir.name] = intent_ir

        if (
            "clarificationPrompt" in resource or "abortStatement" in resource
        ) and "FallbackIntent" not in locale_ir.intents:
            fb_prompt = self._parse_v1_prompt(
                resource.get("clarificationPrompt")
            )
            closing = self._parse_v1_statement(resource.get("abortStatement"))
            locale_ir.intents["FallbackIntent"] = LexIntent(
                name="FallbackIntent",
                description=(
                    "Built-in Fallback handler synthesized from Lex V1 "
                    "clarificationPrompt and abortStatement."
                ),
                parent_signature="AMAZON.FallbackIntent",
                initial_response=fb_prompt,
                closing_response=closing,
            )

        return LexBotIR(
            name=bot_name,
            description=description,
            schema_version=schema_version,
            idle_session_ttl_seconds=idle_ttl,
            child_directed=child_directed,
            locales={locale_id: locale_ir},
        )

    def _parse_virtual_tree(self, vfiles: dict[str, Any]) -> LexBotIR:
        """Parses an Amazon Lex V2 export directory or zip file tree."""
        if len(vfiles) == 1:
            only_payload = next(iter(vfiles.values()))
            if "resource" in only_payload or (
                "intents" in only_payload
                and isinstance(only_payload["intents"], list)
            ):
                return self._parse_single_json(only_payload)

        bot_json: dict[str, Any] = {}
        for path, payload in vfiles.items():
            if path == "Bot.json" or path.endswith("/Bot.json"):
                bot_json = payload
                break

        bot_name = bot_json.get("name", "LexV2Bot")
        bot_id = bot_json.get("identifier", "")
        description = bot_json.get("description", "")
        idle_ttl = int(bot_json.get("idleSessionTTLInSeconds", 300))
        child_directed = bool(
            bot_json.get("dataPrivacy", {}).get("childDirected", False)
        )

        bot_ir = LexBotIR(
            name=bot_name,
            identifier=bot_id,
            description=description,
            schema_version="2.0",
            idle_session_ttl_seconds=idle_ttl,
            child_directed=child_directed,
        )

        locale_prefixes: dict[str, LexLocaleIR] = {}
        for path, payload in vfiles.items():
            if path.endswith("/BotLocale.json") or path == "BotLocale.json":
                prefix = path[: -len("BotLocale.json")].rstrip("/")
                raw_loc = payload.get("localeId", "en_US")
                loc_id = _normalize_locale(raw_loc)
                voice_settings = payload.get("voiceSettings") or {}
                loc_ir = LexLocaleIR(
                    locale_id=loc_id,
                    raw_locale_id=raw_loc,
                    description=payload.get("description", ""),
                    nlu_confidence_threshold=float(
                        payload.get("nluConfidenceThreshold", 0.40)
                    ),
                    voice_id=voice_settings.get("voiceId"),
                    voice_engine=voice_settings.get("engine"),
                )
                bot_ir.locales[loc_id] = loc_ir
                locale_prefixes[prefix] = loc_ir

        if not bot_ir.locales:
            default_loc = LexLocaleIR(locale_id="en-US", raw_locale_id="en_US")
            bot_ir.locales["en-US"] = default_loc
            locale_prefixes[""] = default_loc

        def _match_locale(file_path: str) -> LexLocaleIR:
            for pref, loc_obj in sorted(
                locale_prefixes.items(), key=lambda x: len(x[0]), reverse=True
            ):
                if not pref or file_path.startswith(pref + "/"):
                    return loc_obj
            return next(iter(bot_ir.locales.values()))

        for path, payload in vfiles.items():
            if path.endswith("CustomVocabulary.json"):
                loc_ir = _match_locale(path)
                loc_ir.custom_vocabulary = payload.get(
                    "customVocabularyItems", []
                )

        for path, payload in vfiles.items():
            if path.endswith("/SlotType.json"):
                loc_ir = _match_locale(path)
                st_ir = self._parse_v2_slot_type(payload)
                loc_ir.slot_types[st_ir.name] = st_ir

        intent_prefixes: dict[str, tuple[LexLocaleIR, LexIntent]] = {}
        for path, payload in vfiles.items():
            if path.endswith("/Intent.json"):
                loc_ir = _match_locale(path)
                intent_ir = self._parse_v2_intent(payload)
                loc_ir.intents[intent_ir.name] = intent_ir
                intent_dir = path[: -len("/Intent.json")]
                intent_prefixes[intent_dir] = (loc_ir, intent_ir)

        for path, payload in vfiles.items():
            if path.endswith("/Slot.json"):
                for intent_dir, (_, intent_ir) in sorted(
                    intent_prefixes.items(),
                    key=lambda x: len(x[0]),
                    reverse=True,
                ):
                    if path.startswith(intent_dir + "/Slots/"):
                        slot_ir = self._parse_v2_slot(payload)
                        intent_ir.slots[slot_ir.name] = slot_ir
                        break

        for loc_ir in bot_ir.locales.values():
            for intent_ir in loc_ir.intents.values():
                id_to_name = {
                    s.identifier: s.name
                    for s in intent_ir.slots.values()
                    if s.identifier
                }
                resolved_priorities: list[str] = []
                for raw_ref in intent_ir.slot_priorities:
                    resolved_name = id_to_name.get(raw_ref, raw_ref)
                    if (
                        resolved_name in intent_ir.slots
                        and resolved_name not in resolved_priorities
                    ):
                        resolved_priorities.append(resolved_name)
                remaining = sorted(
                    [
                        s
                        for s in intent_ir.slots.values()
                        if s.name not in resolved_priorities
                    ],
                    key=lambda x: (x.priority, x.name),
                )
                resolved_priorities.extend(s.name for s in remaining)
                intent_ir.slot_priorities = resolved_priorities

        return bot_ir

    # ------------------------------------------------------------------------
    # Lex V2 Parsers
    # ------------------------------------------------------------------------

    def _parse_v2_slot_type(self, data: dict[str, Any]) -> LexSlotType:
        vs_setting = data.get("valueSelectionSetting") or {}
        resolution_strategy = vs_setting.get(
            "resolutionStrategy", "ORIGINAL_VALUE"
        )
        regex_filter = (vs_setting.get("regexFilter") or {}).get("pattern")

        values: list[LexSlotTypeValue] = []
        for item in data.get("slotTypeValues") or []:
            sample = (item.get("sampleValue") or {}).get("value", "")
            synonyms = [
                syn.get("value", "")
                for syn in (item.get("synonyms") or [])
                if syn.get("value")
            ]
            if sample:
                values.append(
                    LexSlotTypeValue(sample_value=sample, synonyms=synonyms)
                )

        sub_slots: list[dict[str, str]] = []
        comp_spec = data.get("compositeSlotTypeSetting") or {}
        for sub in comp_spec.get("subSlots") or []:
            sub_slots.append(
                {
                    "name": sub.get("name", ""),
                    "slot_type_id": sub.get("slotTypeId", ""),
                }
            )

        return LexSlotType(
            name=data.get("name", "UnknownSlotType"),
            identifier=data.get("identifier", ""),
            description=data.get("description") or "",
            parent_signature=data.get("parentSlotTypeSignature"),
            resolution_strategy=resolution_strategy,
            regex_pattern=regex_filter,
            values=values,
            sub_slots=sub_slots,
        )

    def _parse_v2_slot(self, data: dict[str, Any]) -> LexSlot:
        ve_setting = data.get("valueElicitationSetting") or {}
        constraint = ve_setting.get("slotConstraint", "Required")
        prompt_spec = self._parse_v2_prompt_spec(
            ve_setting.get("promptSpecification")
        )

        default_val = None
        default_list = (ve_setting.get("defaultValueSpecification") or {}).get(
            "defaultValueList"
        ) or []
        if default_list:
            default_val = default_list[0].get("defaultValue")

        sample_utterances = [
            u.get("utterance", "")
            for u in (ve_setting.get("sampleUtterances") or [])
            if u.get("utterance")
        ]

        cap_setting = ve_setting.get("slotCaptureSetting") or {}
        capture_response = self._parse_v2_response_spec(
            cap_setting.get("captureResponse")
        )
        capture_next_step = self._parse_v2_next_step(
            cap_setting.get("captureNextStep")
        )
        capture_conditional = self._parse_v2_conditional_spec(
            cap_setting.get("captureConditional")
        )
        failure_response = self._parse_v2_response_spec(
            cap_setting.get("failureResponse")
        )
        failure_next_step = self._parse_v2_next_step(
            cap_setting.get("failureNextStep")
        )
        elicitation_hook = bool(
            (cap_setting.get("codeHook") or {}).get(
                "enableCodeHookInvocation", False
            )
        )

        obf_setting = data.get("obfuscationSetting") or {}
        obfuscated = (
            obf_setting.get("obfuscationSettingType") == "DEFAULT_OBFUSCATION"
        )

        multi_values = data.get("multipleValuesSetting") or {}
        is_list = bool(multi_values.get("allowMultipleValues", False))

        sub_slots_map: dict[str, LexSlot] = {}
        sub_slot_specs = (data.get("subSlotSetting") or {}).get(
            "slotSpecifications"
        ) or {}
        for sub_name, sub_spec in sub_slot_specs.items():
            sub_ve = sub_spec.get("valueElicitationSetting") or {}
            sub_slots_map[sub_name] = LexSlot(
                name=sub_name,
                slot_type_name=(
                    sub_spec.get("slotTypeName")
                    or sub_spec.get("slotTypeId")
                    or "AMAZON.AlphaNumeric"
                ),
                constraint=sub_ve.get("slotConstraint", "Required"),
                prompt_spec=self._parse_v2_prompt_spec(
                    sub_ve.get("promptSpecification")
                ),
            )

        return LexSlot(
            name=data.get("name", "UnknownSlot"),
            slot_type_name=(
                data.get("slotTypeName")
                or data.get("slotTypeId")
                or "AMAZON.AlphaNumeric"
            ),
            identifier=data.get("identifier", ""),
            description=data.get("description") or "",
            constraint=constraint,
            priority=int(data.get("priority", 100)),
            obfuscated=obfuscated,
            default_value=default_val,
            is_list=is_list,
            prompt_spec=prompt_spec,
            sample_utterances=sample_utterances,
            capture_response=capture_response,
            capture_next_step=capture_next_step,
            capture_conditional=capture_conditional,
            failure_response=failure_response,
            failure_next_step=failure_next_step,
            elicitation_code_hook_enabled=elicitation_hook,
            sub_slots=sub_slots_map,
        )

    def _parse_v2_intent(self, data: dict[str, Any]) -> LexIntent:
        utterances = [
            u.get("utterance", "")
            for u in (data.get("sampleUtterances") or [])
            if u.get("utterance")
        ]

        raw_priorities = sorted(
            data.get("slotPriorities") or [],
            key=lambda x: int(x.get("priority", 100)),
        )
        priority_refs = [
            p.get("slotName") or p.get("slotId") or ""
            for p in raw_priorities
            if p.get("slotName") or p.get("slotId")
        ]

        init_setting = data.get("initialResponseSetting") or {}
        initial_response = self._parse_v2_response_spec(
            init_setting.get("initialResponse")
        )
        initial_next_step = self._parse_v2_next_step(
            init_setting.get("nextStep")
        )
        initial_conditional = self._parse_v2_conditional_spec(
            init_setting.get("conditional")
        )

        dialog_hook = bool(
            (data.get("dialogCodeHook") or {}).get("enabled", False)
        )
        if (init_setting.get("codeHook") or {}).get("enableCodeHookInvocation"):
            dialog_hook = True

        fulfill_setting = data.get("fulfillmentCodeHook") or {}
        fulfill_hook = bool(fulfill_setting.get("enabled", False))
        post_fulfill = (
            fulfill_setting.get("postFulfillmentStatusSpecification") or {}
        )
        fulfill_success = self._parse_v2_response_spec(
            post_fulfill.get("successResponse")
        )
        fulfill_failure = self._parse_v2_response_spec(
            post_fulfill.get("failureResponse")
        )
        fulfill_next = self._parse_v2_next_step(
            post_fulfill.get("successNextStep")
        )

        conf_setting = data.get("intentConfirmationSetting") or {}
        conf_prompt = self._parse_v2_prompt_spec(
            conf_setting.get("promptSpecification")
        )
        decl_response = self._parse_v2_response_spec(
            conf_setting.get("declinationResponse")
        )
        conf_next = self._parse_v2_next_step(
            conf_setting.get("confirmationNextStep")
        )
        conf_cond = self._parse_v2_conditional_spec(
            conf_setting.get("confirmationConditional")
        )
        decl_next = self._parse_v2_next_step(
            conf_setting.get("declinationNextStep")
        )
        decl_cond = self._parse_v2_conditional_spec(
            conf_setting.get("declinationConditional")
        )

        closing_setting = data.get("intentClosingSetting") or {}
        closing_response = self._parse_v2_response_spec(
            closing_setting.get("closingResponse")
        )
        closing_next = self._parse_v2_next_step(closing_setting.get("nextStep"))

        input_contexts = [
            LexContext(name=c.get("name", ""))
            for c in (data.get("inputContexts") or [])
            if c.get("name")
        ]
        output_contexts = [
            LexContext(
                name=c.get("name", ""),
                time_to_live_seconds=c.get("timeToLiveInSeconds"),
                turns_to_live=c.get("turnsToLive"),
            )
            for c in (data.get("outputContexts") or [])
            if c.get("name")
        ]

        return LexIntent(
            name=data.get("name", "UnknownIntent"),
            identifier=data.get("identifier", ""),
            description=data.get("description") or "",
            parent_signature=data.get("parentIntentSignature"),
            sample_utterances=utterances,
            slot_priorities=priority_refs,
            initial_response=initial_response,
            initial_response_next_step=initial_next_step,
            initial_response_conditional=initial_conditional,
            dialog_code_hook_enabled=dialog_hook,
            fulfillment_code_hook_enabled=fulfill_hook,
            fulfillment_success_response=fulfill_success,
            fulfillment_failure_response=fulfill_failure,
            fulfillment_next_step=fulfill_next,
            confirmation_prompt=conf_prompt,
            declination_response=decl_response,
            confirmation_next_step=conf_next,
            confirmation_conditional=conf_cond,
            declination_next_step=decl_next,
            declination_conditional=decl_cond,
            closing_response=closing_response,
            closing_next_step=closing_next,
            input_contexts=input_contexts,
            output_contexts=output_contexts,
            kendra_configuration=data.get("kendraConfiguration"),
            qna_configuration=(
                data.get("qInConnectIntentConfiguration")
                or data.get("qnAIntentConfiguration")
            ),
        )

    def _parse_v2_prompt_spec(
        self, spec: dict[str, Any] | None
    ) -> LexPromptSpec | None:
        if not spec:
            return None
        msg_groups = (
            spec.get("messageGroupsList") or spec.get("messageGroups") or []
        )
        variants = self._extract_v2_messages(msg_groups)
        if not variants:
            return None
        return LexPromptSpec(
            messages=variants,
            max_retries=int(spec.get("maxRetries", 2)),
            allow_interrupt=bool(spec.get("allowInterrupt", True)),
            message_selection_strategy=spec.get(
                "messageSelectionStrategy", "Random"
            ),
        )

    def _parse_v2_response_spec(
        self, spec: dict[str, Any] | None
    ) -> LexPromptSpec | None:
        if not spec:
            return None
        msg_groups = (
            spec.get("messageGroupsList") or spec.get("messageGroups") or []
        )
        variants = self._extract_v2_messages(msg_groups)
        if not variants:
            return None
        return LexPromptSpec(
            messages=variants,
            max_retries=0,
            allow_interrupt=bool(spec.get("allowInterrupt", True)),
        )

    def _extract_v2_messages(
        self, msg_groups: list[dict[str, Any]]
    ) -> list[LexMessageVariant]:
        variants: list[LexMessageVariant] = []
        for grp in msg_groups:
            primary = grp.get("message") or {}
            variations_raw = grp.get("variations") or []
            parsed_primary = self._parse_single_v2_message(primary)
            if parsed_primary:
                for var_msg in variations_raw:
                    parsed_var = self._parse_single_v2_message(var_msg)
                    if parsed_var:
                        parsed_primary.variations.append(
                            {
                                "content_type": parsed_var.content_type,
                                "content": parsed_var.content,
                            }
                        )
                variants.append(parsed_primary)
        return variants

    def _parse_single_v2_message(
        self, msg: dict[str, Any]
    ) -> LexMessageVariant | None:
        if msg.get("plainTextMessage"):
            return LexMessageVariant(
                content_type="PlainText",
                content=msg["plainTextMessage"].get("value", ""),
            )
        if msg.get("ssmlMessage"):
            return LexMessageVariant(
                content_type="SSML",
                content=msg["ssmlMessage"].get("value", ""),
            )
        if msg.get("imageResponseCard"):
            card = msg["imageResponseCard"]
            return LexMessageVariant(
                content_type="ImageResponseCard",
                content=card.get("title", ""),
                title=card.get("title"),
                subtitle=card.get("subtitle"),
                image_url=card.get("imageUrl"),
                buttons=card.get("buttons") or [],
            )
        if msg.get("customPayload"):
            return LexMessageVariant(
                content_type="CustomPayload",
                content=msg["customPayload"].get("value", ""),
            )
        return None

    def _parse_v2_next_step(
        self, step_data: dict[str, Any] | None
    ) -> LexDialogAction | None:
        if not step_data:
            return None
        da = step_data.get("dialogAction") or {}
        action_type = da.get("type")
        if not action_type:
            return None
        intent_block = step_data.get("intent") or {}
        target_intent = intent_block.get("name") or da.get("intentName")
        return LexDialogAction(
            action_type=action_type,
            slot_to_elicit=da.get("slotToElicit"),
            target_intent=target_intent,
            suppress_next_message=da.get("suppressNextMessage"),
            session_attributes=step_data.get("sessionAttributes") or {},
        )

    def _parse_v2_conditional_spec(
        self, cond_spec: dict[str, Any] | None
    ) -> list[LexConditionalBranch]:
        if not cond_spec or not cond_spec.get("isActive", True):
            return []
        branches: list[LexConditionalBranch] = []
        for idx, branch in enumerate(
            cond_spec.get("conditionalBranches") or []
        ):
            expr = (branch.get("condition") or {}).get("expressionString", "")
            next_step = self._parse_v2_next_step(
                branch.get("nextStep")
            ) or LexDialogAction(action_type="EndConversation")
            resp = self._parse_v2_response_spec(branch.get("response"))
            branches.append(
                LexConditionalBranch(
                    name=branch.get("name") or f"branch_{idx + 1}",
                    expression=expr,
                    next_step=next_step,
                    response=resp,
                    is_default=False,
                )
            )
        default_branch = cond_spec.get("defaultBranch")
        if default_branch:
            next_step = self._parse_v2_next_step(
                default_branch.get("nextStep")
            ) or LexDialogAction(action_type="EndConversation")
            resp = self._parse_v2_response_spec(default_branch.get("response"))
            branches.append(
                LexConditionalBranch(
                    name="default_branch",
                    expression="DEFAULT",
                    next_step=next_step,
                    response=resp,
                    is_default=True,
                )
            )
        return branches

    # ------------------------------------------------------------------------
    # Lex V1 Parsers
    # ------------------------------------------------------------------------

    def _parse_v1_slot_type(self, data: dict[str, Any]) -> LexSlotType:
        values: list[LexSlotTypeValue] = []
        for item in data.get("enumerationValues") or []:
            val = item.get("value", "")
            syns = item.get("synonyms") or []
            if val:
                values.append(LexSlotTypeValue(sample_value=val, synonyms=syns))
        return LexSlotType(
            name=data.get("name", "UnknownSlotType"),
            description=data.get("description") or "",
            resolution_strategy=data.get(
                "valueSelectionStrategy", "ORIGINAL_VALUE"
            ),
            values=values,
        )

    def _parse_v1_intent(self, data: dict[str, Any]) -> LexIntent:
        slots: dict[str, LexSlot] = {}
        priorities: list[tuple[int, str]] = []
        for s_data in data.get("slots") or []:
            s_name = s_data.get("name", "slot")
            prio = int(s_data.get("priority", 100))
            priorities.append((prio, s_name))
            slots[s_name] = LexSlot(
                name=s_name,
                slot_type_name=s_data.get("slotType", "AMAZON.AlphaNumeric"),
                description=s_data.get("description") or "",
                constraint=s_data.get("slotConstraint", "Required"),
                priority=prio,
                obfuscated=(
                    s_data.get("obfuscationSetting") == "DEFAULT_OBFUSCATION"
                ),
                prompt_spec=self._parse_v1_prompt(
                    s_data.get("valueElicitationPrompt")
                ),
                sample_utterances=s_data.get("sampleUtterances") or [],
            )
        priorities.sort(key=lambda x: x[0])
        fulfill_act = data.get("fulfillmentActivity") or {}
        fulfill_hook = fulfill_act.get("type") == "CodeHook"
        dialog_hook = "dialogCodeHook" in data

        return LexIntent(
            name=data.get("name", "UnknownIntent"),
            description=data.get("description") or "",
            parent_signature=data.get("parentIntentSignature"),
            sample_utterances=data.get("sampleUtterances") or [],
            slots=slots,
            slot_priorities=[name for _, name in priorities],
            dialog_code_hook_enabled=dialog_hook,
            fulfillment_code_hook_enabled=fulfill_hook,
            confirmation_prompt=self._parse_v1_prompt(
                data.get("confirmationPrompt")
            ),
            declination_response=self._parse_v1_statement(
                data.get("rejectionStatement")
            ),
            closing_response=self._parse_v1_statement(
                data.get("conclusionStatement")
            ),
            input_contexts=[
                LexContext(name=c.get("name", ""))
                for c in (data.get("inputContexts") or [])
                if c.get("name")
            ],
            output_contexts=[
                LexContext(
                    name=c.get("name", ""),
                    time_to_live_seconds=c.get("timeToLiveInSeconds"),
                    turns_to_live=c.get("turnsToLive"),
                )
                for c in (data.get("outputContexts") or [])
                if c.get("name")
            ],
        )

    def _parse_v1_prompt(
        self, prompt_data: dict[str, Any] | None
    ) -> LexPromptSpec | None:
        if not prompt_data:
            return None
        variants = self._parse_v1_messages(prompt_data.get("messages") or [])
        if not variants:
            return None
        return LexPromptSpec(
            messages=variants,
            max_retries=int(prompt_data.get("maxAttempts", 2)),
        )

    def _parse_v1_statement(
        self, stmt_data: dict[str, Any] | None
    ) -> LexPromptSpec | None:
        if not stmt_data:
            return None
        variants = self._parse_v1_messages(stmt_data.get("messages") or [])
        if not variants:
            return None
        return LexPromptSpec(messages=variants, max_retries=0)

    def _parse_v1_messages(
        self, messages: list[dict[str, Any]]
    ) -> list[LexMessageVariant]:
        variants: list[LexMessageVariant] = []
        for msg in messages:
            ctype = msg.get("contentType", "PlainText")
            content = msg.get("content", "")
            if "SSML" in ctype.upper():
                norm_type = "SSML"
            elif "CARD" in ctype.upper():
                norm_type = "ImageResponseCard"
            elif "CUSTOM" in ctype.upper():
                norm_type = "CustomPayload"
            else:
                norm_type = "PlainText"
            variants.append(
                LexMessageVariant(content_type=norm_type, content=content)
            )
        return variants

    # ------------------------------------------------------------------------
    # AWS Lambda & Amazon Connect Flow Ingestion
    # ------------------------------------------------------------------------

    def _attach_external_artifacts(
        self, bot_ir: LexBotIR, in_bundle_scripts: dict[str, str]
    ) -> None:
        """Attaches Lambda handlers (bundle or --lambda-dir) and Connect flows."""
        all_scripts = dict(in_bundle_scripts)
        if self.lambda_dir and os.path.exists(self.lambda_dir):
            if os.path.isfile(self.lambda_dir):
                with open(self.lambda_dir, encoding="utf-8") as f:
                    all_scripts[os.path.basename(self.lambda_dir)] = f.read()
            else:
                real_l_root = os.path.realpath(self.lambda_dir)
                for current_root, _, files in os.walk(real_l_root):
                    for fname in sorted(files):
                        if not fname.endswith((".py", ".js", ".mjs", ".ts")):
                            continue
                        full_path = os.path.realpath(
                            os.path.join(current_root, fname)
                        )
                        if (
                            full_path.startswith(real_l_root + os.sep)
                            or full_path == real_l_root
                        ):
                            rel = os.path.relpath(
                                full_path, real_l_root
                            ).replace("\\", "/")
                            with open(full_path, encoding="utf-8") as f:
                                all_scripts[rel] = f.read()

        known_intents: set[str] = set()
        for loc in bot_ir.locales.values():
            known_intents.update(loc.intents.keys())

        for rel_path, source_code in all_scripts.items():
            handler = self._analyze_lambda_script(
                rel_path, source_code, known_intents
            )
            bot_ir.lambda_handlers[handler.name] = handler

        if self.connect_flow_path and os.path.isfile(self.connect_flow_path):
            with open(self.connect_flow_path, encoding="utf-8") as f:
                flow_json = json.load(f)
            bot_ir.connect_flows.append(self._analyze_connect_flow(flow_json))

    def _analyze_lambda_script(
        self, rel_path: str, source_code: str, known_intents: set[str]
    ) -> LexLambdaHandler:
        base_name = os.path.splitext(os.path.basename(rel_path))[0]
        language = "python" if rel_path.endswith(".py") else "javascript"

        handled_intents: list[str] = [
            intent_name
            for intent_name in sorted(known_intents)
            if re.search(rf'["\']{re.escape(intent_name)}["\']', source_code)
        ]

        session_attrs_read = sorted(
            set(
                re.findall(
                    r"(?:sessionAttributes|session_attributes|session_attrs)"
                    r'(?:\.get\(|\[)\s*["\']([A-Za-z0-9_]+)["\']',
                    source_code,
                )
            )
        )
        session_attrs_written = sorted(
            set(
                re.findall(
                    r"(?:sessionAttributes|session_attributes|session_attrs)"
                    r'\[\s*["\']([A-Za-z0-9_]+)["\']\s*\]\s*=',
                    source_code,
                )
            )
        )
        slots_accessed = sorted(
            set(
                re.findall(
                    r'slots(?:\.get\(|\[)\s*["\']([A-Za-z0-9_]+)["\']',
                    source_code,
                )
            )
        )

        extracted_functions: list[dict[str, Any]] = []
        external_deps: list[str] = []

        if language == "python":
            with contextlib.suppress(SyntaxError):
                tree = ast.parse(source_code)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".")[0]
                            if top not in _STDLIB_IGNORED_DEPS:
                                external_deps.append(top)
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        top = node.module.split(".")[0]
                        if top not in _STDLIB_IGNORED_DEPS:
                            external_deps.append(top)
                    elif isinstance(node, ast.FunctionDef):
                        args = [a.arg for a in node.args.args]
                        doc = ast.get_docstring(node) or ""
                        extracted_functions.append(
                            {
                                "name": node.name,
                                "args": args,
                                "docstring": doc,
                                "lineno": node.lineno,
                                "end_lineno": getattr(
                                    node, "end_lineno", node.lineno
                                ),
                            }
                        )
        else:
            for match in re.finditer(
                r'require\(\s*["\']([^"\']+)["\']\s*\)', source_code
            ):
                external_deps.append(match.group(1))
            for match in re.finditer(
                r"(?:async\s+)?function\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)",
                source_code,
            ):
                extracted_functions.append(
                    {
                        "name": match.group(1),
                        "args": [
                            a.strip()
                            for a in match.group(2).split(",")
                            if a.strip()
                        ],
                        "docstring": "",
                    }
                )

        external_deps = sorted(set(external_deps))
        requires_cloud_run = (
            bool(set(external_deps) & _CLOUD_RUN_HEAVY_LIBS)
            or language == "javascript"
        )

        return LexLambdaHandler(
            name=base_name,
            file_path=rel_path,
            language=language,
            source_code=source_code,
            handled_intents=handled_intents,
            extracted_functions=extracted_functions,
            session_attributes_read=session_attrs_read,
            session_attributes_written=session_attrs_written,
            slots_accessed=slots_accessed,
            external_dependencies=external_deps,
            requires_cloud_run=requires_cloud_run,
        )

    def _analyze_connect_flow(
        self, flow_json: dict[str, Any]
    ) -> dict[str, Any]:
        """Extracts prompts, session attributes, and DTMF from Connect JSON."""
        actions = flow_json.get("Actions") or flow_json.get("modules") or []
        prompts: list[str] = []
        attributes_set: dict[str, str] = {}
        dtmf_branches: list[dict[str, str]] = []

        for act in actions:
            act_type = act.get("Type") or act.get("type") or ""
            params = act.get("Parameters") or act.get("parameters") or {}
            if "MessageParticipant" in act_type or act_type == "PlayPrompt":
                text = params.get("Text") or params.get("SSML") or ""
                if text:
                    prompts.append(text)
            elif (
                "UpdateContactAttributes" in act_type
                or act_type == "SetAttributes"
            ):
                attrs = params.get("Attributes") or {}
                if isinstance(attrs, dict):
                    for key, val in attrs.items():
                        attributes_set[str(key)] = str(val)
            elif "GetParticipantInput" in act_type:
                for cond in act.get("Transitions", {}).get("Conditions") or []:
                    dtmf_branches.append(
                        {
                            "dtmf": str(
                                (cond.get("Condition") or {}).get(
                                    "Operands", [""]
                                )[0]
                            ),
                            "next_action": str(cond.get("NextAction", "")),
                        }
                    )

        return {
            "name": flow_json.get("Metadata", {}).get(
                "name", "ConnectEntryFlow"
            ),
            "entry_prompts": prompts,
            "attributes_set": attributes_set,
            "dtmf_branches": dtmf_branches,
        }
