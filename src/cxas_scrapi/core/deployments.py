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


"""Core Deployments class for CXAS Scrapi."""

import contextlib
import os
import typing
from enum import Enum
from typing import Any

from google.auth.transport.requests import AuthorizedSession
from google.cloud.ces_v1beta import types
from google.protobuf import field_mask_pb2, json_format

from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.common import DEFAULT_API_ENDPOINT, Common
from cxas_scrapi.core.versions import Versions


class Deployments(Apps):
    """Core Class for managing Deployment Resources."""

    class ChannelType(Enum):
        WEB_UI = "WEB_UI"
        API = "API"
        TWILIO = "TWILIO"
        GOOGLE_TELEPHONY_PLATFORM = "GOOGLE_TELEPHONY_PLATFORM"
        CONTACT_CENTER_AS_A_SERVICE = "CONTACT_CENTER_AS_A_SERVICE"
        FIVE9 = "FIVE9"
        AUDIOCODES = "CONTACT_CENTER_INTEGRATION"

    class Modality(Enum):
        CHAT_AND_VOICE = "CHAT_AND_VOICE"
        VOICE_ONLY = "VOICE_ONLY"
        CHAT_ONLY = "CHAT_ONLY"
        CHAT_VOICE_AND_VIDEO = "CHAT_VOICE_AND_VIDEO"

    class Theme(Enum):
        LIGHT = "LIGHT"
        DARK = "DARK"

    class Persona(Enum):
        CONCISE = "CONCISE"
        CHATTY = "CHATTY"

    class PhoneNumberType(Enum):
        PSTN = "PSTN"
        VIRTUAL = "VIRTUAL"

    VALID_NOISE_SUPPRESSION_LEVELS = (
        "low",
        "moderate",
        "high",
        "very_high",
    )

    def __init__(
        self,
        app_name: str,
        creds_path: str | None = None,
        creds_dict: dict[str, str] | None = None,
        creds: Any = None,
        scope: list[str] | None = None,
        **kwargs: typing.Any,
    ) -> None:
        """Initializes the Deployments client."""
        project_id = Common._get_project_id(app_name)
        location = Common._get_location(app_name)
        if not project_id or not location:
            raise ValueError(
                f"Invalid app_name format: {app_name}. "
                "Expected format: "
                "projects/<project>/locations/<location>/apps/<app>"
            )

        super().__init__(
            project_id=project_id,
            location=location,
            creds_path=creds_path,
            creds_dict=creds_dict,
            creds=creds,
            scope=scope,
            **kwargs,
        )
        self.resource_type = "deployments"
        self.app_name = app_name

    @classmethod
    def _build_web_widget_config(
        cls, kwargs: dict[str, Any], mask_paths: list[str] | None = None
    ) -> types.ChannelProfile.WebWidgetConfig | None:
        """Helper to build WebWidgetConfig and update mask paths."""
        wwc_fields = ["modality", "theme", "web_widget_title"]
        has_wwc_update = any(k in kwargs for k in wwc_fields)

        if not has_wwc_update:
            return None

        wwc = types.ChannelProfile.WebWidgetConfig()

        if "modality" in kwargs:
            modality = kwargs.pop("modality")
            if isinstance(modality, str):
                modality = cls.Modality[modality.upper()]
            wwc.modality = getattr(
                types.ChannelProfile.WebWidgetConfig.Modality, modality.value
            )
            if mask_paths is not None:
                mask_paths.append("channel_profile.web_widget_config.modality")

        if "theme" in kwargs:
            theme = kwargs.pop("theme")
            if isinstance(theme, str):
                theme = cls.Theme[theme.upper()]
            wwc.theme = getattr(
                types.ChannelProfile.WebWidgetConfig.Theme, theme.value
            )
            if mask_paths is not None:
                mask_paths.append("channel_profile.web_widget_config.theme")

        if "web_widget_title" in kwargs:
            wwc.web_widget_title = kwargs.pop("web_widget_title")
            if mask_paths is not None:
                mask_paths.append(
                    "channel_profile.web_widget_config.web_widget_title"
                )

        return wwc

    @classmethod
    def _validate_noise_suppression_level(
        cls, noise_suppression_level: str | None
    ) -> str | None:
        """Validates and normalizes noise suppression level."""
        if not noise_suppression_level:
            return None
        level = noise_suppression_level.lower()
        if level not in cls.VALID_NOISE_SUPPRESSION_LEVELS:
            raise ValueError(
                f"Invalid noise_suppression_level: "
                f"{noise_suppression_level!r}. "
                f"Valid levels: {list(cls.VALID_NOISE_SUPPRESSION_LEVELS)}"
            )
        return level

    @classmethod
    def _build_persona_property(
        cls,
        persona_property: Persona
        | types.ChannelProfile.PersonaProperty
        | str
        | None,
    ) -> types.ChannelProfile.PersonaProperty | None:
        """Helper to build PersonaProperty protobuf message."""
        if not persona_property:
            return None

        if isinstance(persona_property, types.ChannelProfile.PersonaProperty):
            return persona_property

        if isinstance(persona_property, str):
            persona_property = cls.Persona[persona_property.upper()]

        return types.ChannelProfile.PersonaProperty(
            persona=persona_property.value
        )

    @classmethod
    def _normalize_google_telephony_config(
        cls,
        google_telephony_config: dict[str, Any] | Any | None = None,
        phone_number_type: PhoneNumberType | str | None = None,
        country_code: int | None = None,
        telephony_region: str | None = None,
    ) -> dict[str, Any] | None:
        """Validates and normalizes GoogleTelephonyConfig parameters."""
        has_flat = any(
            v is not None
            for v in (phone_number_type, country_code, telephony_region)
        )
        if google_telephony_config is not None and has_flat:
            raise ValueError(
                "Pass either google_telephony_config or individual telephony "
                "arguments (phone_number_type, country_code, "
                "telephony_region), not both."
            )

        if google_telephony_config is not None:
            if isinstance(google_telephony_config, dict):
                raw_type = google_telephony_config.get(
                    "phone_number_type",
                    google_telephony_config.get("phoneNumberType"),
                )
                raw_cc = google_telephony_config.get(
                    "country_code",
                    google_telephony_config.get("countryCode"),
                )
                raw_region = google_telephony_config.get("region")
            else:
                raw_type = getattr(
                    google_telephony_config, "phone_number_type", None
                )
                raw_cc = getattr(google_telephony_config, "country_code", None)
                raw_region = getattr(google_telephony_config, "region", None)
        elif has_flat:
            raw_type = phone_number_type
            raw_cc = country_code
            raw_region = telephony_region
        else:
            return None

        if raw_type is None or raw_type == "":
            raise ValueError(
                "phone_number_type (PSTN or VIRTUAL) is required when "
                "configuring google_telephony_config."
            )

        if isinstance(raw_type, cls.PhoneNumberType):
            norm_type = raw_type.value
        elif hasattr(raw_type, "name") and isinstance(raw_type.name, str):
            norm_type = raw_type.name.upper()
        elif isinstance(raw_type, str):
            norm_type = raw_type.strip().upper()
        else:
            norm_type = str(raw_type).upper()

        valid_types = [t.value for t in cls.PhoneNumberType]
        if norm_type not in valid_types:
            raise ValueError(
                f"Invalid phone_number_type: {raw_type!r}. "
                f"Valid types: {valid_types}"
            )

        normalized: dict[str, Any] = {"phone_number_type": norm_type}

        if raw_cc is not None:
            if isinstance(raw_cc, bool) or not isinstance(raw_cc, int):
                raise ValueError("country_code must be a non-negative integer.")
            if raw_cc < 0:
                raise ValueError("country_code must be a non-negative integer.")
            normalized["country_code"] = raw_cc

        if raw_region is not None:
            region_str = str(raw_region).strip()
            if region_str:
                normalized["region"] = region_str

        return normalized

    @staticmethod
    def extract_phone_number(deployment: Any) -> dict[str, str] | None:
        """Extracts provisioned phone number details from a deployment.

        Supports both native ``google-cloud-ces`` proto responses and
        REST-fallback responses created on older ``google-cloud-ces`` versions.
        """
        cp = getattr(deployment, "channel_profile", None)
        gtc = getattr(cp, "google_telephony_config", None) if cp else None
        pn = getattr(gtc, "phone_number", None) if gtc else None
        if pn is not None:
            name = getattr(pn, "name", "") or ""
            number = getattr(pn, "phone_number", "") or ""
            conv_profile = getattr(pn, "conversation_profile", "") or ""
            if any((name, number, conv_profile)):
                return {
                    "name": name,
                    "phone_number": number,
                    "conversation_profile": conv_profile,
                }

        raw_gtc = getattr(deployment, "_google_telephony_config", None)
        if isinstance(raw_gtc, dict):
            raw_pn = raw_gtc.get("phoneNumber") or raw_gtc.get("phone_number")
            if isinstance(raw_pn, dict):
                name = raw_pn.get("name", "") or ""
                number = (
                    raw_pn.get("phoneNumber")
                    or raw_pn.get("phone_number")
                    or ""
                )
                conv_profile = (
                    raw_pn.get("conversationProfile")
                    or raw_pn.get("conversation_profile")
                    or ""
                )
                if any((name, number, conv_profile)):
                    return {
                        "name": name,
                        "phone_number": number,
                        "conversation_profile": conv_profile,
                    }

        return None

    def _get_rest_session(self) -> AuthorizedSession:
        """Returns an authorized requests Session for REST calls."""
        session = AuthorizedSession(self.creds)
        if (
            os.environ.get("GOOGLE_API_USE_CLIENT_CERTIFICATE", "").lower()
            == "true"
        ):
            with contextlib.suppress(Exception):
                session.configure_mtls_channel()
        return session

    def _get_rest_base_url(self) -> str:
        """Returns base REST URL respecting client_options or default."""
        if isinstance(self.client_options, dict):
            endpoint = (
                self.client_options.get("api_endpoint") or DEFAULT_API_ENDPOINT
            )
        else:
            endpoint = (
                getattr(self.client_options, "api_endpoint", None)
                or DEFAULT_API_ENDPOINT
            )
        if (
            os.environ.get("GOOGLE_API_USE_CLIENT_CERTIFICATE", "").lower()
            == "true"
            and endpoint == "ces.googleapis.com"
        ):
            endpoint = "ces.mtls.googleapis.com"
        if not endpoint.startswith(("http://", "https://")):
            endpoint = f"https://{endpoint}"
        return endpoint.rstrip("/")

    def _get_rest_headers(self) -> dict[str, str]:
        """Standard headers for CES REST requests."""
        headers = {
            "Content-Type": "application/json",
            "User-Agent": getattr(self, "user_agent", "cxas-scrapi"),
        }
        if getattr(self, "project_id", None):
            headers["X-Goog-User-Project"] = self.project_id
        return headers

    def _create_deployment_with_telephony_rest(
        self,
        deployment_id: str,
        deployment: types.Deployment,
        gtc_dict: dict[str, Any],
    ) -> types.Deployment:
        """Creates a deployment via v1beta REST with googleTelephonyConfig.

        Used as a fallback when the installed ``google-cloud-ces`` package does
        not yet include ``ChannelProfile.GoogleTelephonyConfig``.
        """
        payload = json_format.MessageToDict(
            deployment._pb, preserving_proto_field_name=False
        )
        gtc_payload: dict[str, Any] = {
            "phoneNumberType": gtc_dict["phone_number_type"],
        }
        if "country_code" in gtc_dict:
            gtc_payload["countryCode"] = gtc_dict["country_code"]
        if "region" in gtc_dict:
            gtc_payload["region"] = gtc_dict["region"]

        channel_profile = payload.setdefault("channelProfile", {})
        channel_profile["googleTelephonyConfig"] = gtc_payload

        session = self._get_rest_session()
        base_url = self._get_rest_base_url()
        url = f"{base_url}/v1beta/{self.app_name}/deployments"
        response = session.post(
            url,
            params={"deploymentId": deployment_id},
            headers=self._get_rest_headers(),
            json=payload,
        )
        response.raise_for_status()
        resp_json = response.json()

        result = types.Deployment()
        json_format.ParseDict(resp_json, result._pb, ignore_unknown_fields=True)
        raw_gtc = resp_json.get("channelProfile", {}).get(
            "googleTelephonyConfig"
        )
        if isinstance(raw_gtc, dict):
            object.__setattr__(result, "_google_telephony_config", raw_gtc)
        return result

    def list_deployments(self) -> list[types.Deployment]:
        """Lists deployments within a specific app."""
        request = types.ListDeploymentsRequest(parent=self.app_name)
        response = self.client.list_deployments(request=request)
        return list(response)

    def get_deployments_map(self, reverse: bool = False) -> dict[str, str]:
        """Creates a map of Deployment full names to display names.

        Args:
            reverse: If True, map display_name -> name.
        """
        deployments = self.list_deployments()
        deployments_dict: dict[str, str] = {}

        for deployment in deployments:
            display_name = deployment.display_name
            name = deployment.name
            if display_name and name:
                if reverse:
                    deployments_dict[display_name] = name
                else:
                    deployments_dict[name] = display_name
        return deployments_dict

    def get_deployment(self, deployment_id: str) -> types.Deployment:
        """Gets a specific deployment."""
        request = types.GetDeploymentRequest(
            name=f"{self.app_name}/deployments/{deployment_id}"
        )
        return self.client.get_deployment(request=request)

    def create_deployment(
        self,
        deployment_id: str,
        display_name: str,
        app_version: str,
        channel_type: ChannelType | str = ChannelType.API,
        modality: Modality | str | None = None,
        theme: Theme | str | None = None,
        web_widget_title: str | None = None,
        disable_dtmf: bool = False,
        disable_barge_in_control: bool = False,
        persona_property: Persona
        | types.ChannelProfile.PersonaProperty
        | str
        | None = None,
        noise_suppression_level: str | None = None,
        traffic_split: dict[str, int] | None = None,
        google_telephony_config: dict[str, Any] | Any | None = None,
        phone_number_type: PhoneNumberType | str | None = None,
        country_code: int | None = None,
        telephony_region: str | None = None,
        model_settings: types.ModelSettings | dict[str, Any] | None = None,
    ) -> types.Deployment:
        """Creates a new deployment with specified configuration.

        Args:
            deployment_id: The ID to use for the deployment.
            display_name: The display name of the deployment.
            app_version: App version name or ID to deploy.
            channel_type: The channel type (e.g. ChannelType.API).
            modality: Web widget modality (WEB_UI only).
            theme: Web widget theme (WEB_UI only).
            web_widget_title: Web widget title (WEB_UI only).
            disable_dtmf: Whether DTMF is disabled.
            disable_barge_in_control: Whether barge-in control is disabled.
            persona_property: Persona property (CONCISE, CHATTY).
                Accepts Deployments.Persona, string, or
                types.ChannelProfile.PersonaProperty.
            noise_suppression_level: Noise suppression level (low, moderate,
                high, very_high).
            traffic_split: Traffic split configuration between versions.
            google_telephony_config: Optional dict or GoogleTelephonyConfig
                proto for GOOGLE_TELEPHONY_PLATFORM atomic PSTN/Virtual number
                provisioning. Mutually exclusive with ``phone_number_type``,
                ``country_code``, and ``telephony_region``.
            phone_number_type: Phone number type to provision (``PSTN`` or
                ``VIRTUAL``; ``GOOGLE_TELEPHONY_PLATFORM`` only).
            country_code: ITU country calling code for PSTN numbers (e.g.
                ``1`` for US; defaults to ``1`` on the backend).
            telephony_region: GCP region for telephony resources (e.g.
                ``europe-west1``; defaults to the deployment location).
            model_settings: Optional dict or ModelSettings proto (e.g.
                ``{"model": "gemini-2.5-flash", "temperature": 1.0}``)
                that overrides the app model settings for traffic served
                by this deployment. Requires a google-cloud-ces release
                whose ``Deployment`` defines ``model_settings``.
                The service may also require allowlisting for overrides.

        Note: `modality`, `theme`, and `web_widget_title` are only applicable
        when `channel_type` is `ChannelType.WEB_UI`. Telephony provisioning
        options are only applicable when `channel_type` is
        `ChannelType.GOOGLE_TELEPHONY_PLATFORM`.
        """

        if app_version and not app_version.startswith("projects/"):
            app_version = f"{self.app_name}/versions/{app_version}"

        deployment = types.Deployment(
            display_name=display_name, app_version=app_version
        )
        if model_settings is not None:
            deployment.model_settings = self._build_model_settings(
                model_settings
            )

        # Convert string to enum if needed
        if isinstance(channel_type, str):
            channel_type = self.ChannelType[channel_type.upper()]

        gtc_dict = self._normalize_google_telephony_config(
            google_telephony_config=google_telephony_config,
            phone_number_type=phone_number_type,
            country_code=country_code,
            telephony_region=telephony_region,
        )
        if (
            gtc_dict is not None
            and channel_type != self.ChannelType.GOOGLE_TELEPHONY_PLATFORM
        ):
            raise ValueError(
                "google_telephony_config is only supported when channel_type "
                "is GOOGLE_TELEPHONY_PLATFORM."
            )

        channel_profile = types.ChannelProfile()

        channel_profile.channel_type = getattr(
            types.common.ChannelProfile.ChannelType, channel_type.value
        )

        channel_profile.disable_dtmf = disable_dtmf
        channel_profile.disable_barge_in_control = disable_barge_in_control

        if persona_property:
            channel_profile.persona_property = self._build_persona_property(
                persona_property
            )

        if noise_suppression_level:
            channel_profile.noise_suppression_level = (
                self._validate_noise_suppression_level(noise_suppression_level)
            )

        if channel_type == self.ChannelType.WEB_UI:
            wwc_kwargs = {
                "modality": modality or self.Modality.CHAT_AND_VOICE,
                "theme": theme or self.Theme.LIGHT,
            }
            if web_widget_title:
                wwc_kwargs["web_widget_title"] = web_widget_title

            wwc = self._build_web_widget_config(wwc_kwargs)
            if wwc:
                channel_profile.web_widget_config = wwc

        use_telephony_rest_fallback = False
        if gtc_dict is not None:
            if hasattr(types.ChannelProfile, "GoogleTelephonyConfig"):
                gtc_cls = types.ChannelProfile.GoogleTelephonyConfig
                gtc_kwargs: dict[str, Any] = {
                    "phone_number_type": getattr(
                        gtc_cls.PhoneNumberType,
                        gtc_dict["phone_number_type"],
                    ),
                }
                if "country_code" in gtc_dict:
                    gtc_kwargs["country_code"] = gtc_dict["country_code"]
                if "region" in gtc_dict:
                    gtc_kwargs["region"] = gtc_dict["region"]
                channel_profile.google_telephony_config = gtc_cls(**gtc_kwargs)
            else:
                use_telephony_rest_fallback = True

        deployment.channel_profile = channel_profile

        if traffic_split is not None:
            if len(traffic_split) < 2:
                raise ValueError(
                    "Traffic split requires at least two versions."
                )
            if hasattr(types, "ExperimentConfig"):
                versions_client = Versions(
                    app_name=self.app_name, creds=self.creds
                )
                existing_versions = versions_client.list_versions()
                existing_version_names = [v.name for v in existing_versions]

                experiment_config = types.ExperimentConfig()
                version_release = types.ExperimentConfig.VersionRelease()
                version_release.state = types.ExperimentConfig.State.RUNNING
                for version, split in traffic_split.items():
                    v_name = version
                    if not v_name.startswith("projects/"):
                        v_name = f"{self.app_name}/versions/{version}"

                    if v_name not in existing_version_names:
                        raise ValueError(
                            f"Version {v_name} does not exist. Valid versions: "
                            f"{[v.split('/')[-1] for v in existing_version_names]}"  # noqa: E501
                        )

                    allocation = types.ExperimentConfig.VersionRelease.TrafficAllocation()  # noqa: E501
                    allocation.app_version = v_name
                    allocation.traffic_percentage = split
                    version_release.traffic_allocations.append(allocation)

                experiment_config.version_release = version_release
                deployment.experiment_config = experiment_config
            else:
                raise NotImplementedError(
                    "traffic_split requires ExperimentConfig which is "
                    "not available in the current API schema."
                )

        if use_telephony_rest_fallback and gtc_dict is not None:
            return self._create_deployment_with_telephony_rest(
                deployment_id=deployment_id,
                deployment=deployment,
                gtc_dict=gtc_dict,
            )

        request = types.CreateDeploymentRequest(
            parent=self.app_name,
            deployment_id=deployment_id,
            deployment=deployment,
        )
        return self.client.create_deployment(request=request)

    def update_deployment(
        self, deployment_id: str, **kwargs: typing.Any
    ) -> types.Deployment:
        """Updates specific fields of an existing Deployment.

        Args:
            deployment_id: The ID of the deployment to update.
            **kwargs: Fields to update. Supported fields include:
                - display_name: New display name.
                - app_version: New app version name or ID.
                - channel_type: New ChannelType or string.
                - modality: Web widget modality (WEB_UI only).
                - theme: Web widget theme (WEB_UI only).
                - web_widget_title: Web widget title (WEB_UI only).
                - disable_dtmf: Whether DTMF is disabled.
                - disable_barge_in_control: Whether barge-in control is
                    disabled.
                - persona_property: Persona property (CONCISE, CHATTY).
                    Accepts Deployments.Persona, string, or
                    types.ChannelProfile.PersonaProperty.
                - noise_suppression_level: Noise suppression level (low,
                    moderate, high, very_high).
                - traffic_split: Traffic split configuration between versions.
                - model_settings: Dict or ModelSettings proto. The service
                    may require allowlisting for deployment overrides.
                    ``{}`` sends a present, empty ``ModelSettings()`` with
                    ``model_settings`` in the update mask. This does not
                    guarantee that the service restores app defaults.
                    ``None`` omits the field and mask path. With no other
                    changes, the client still sends a name-only deployment
                    with an empty update mask.
        """
        immutable_telephony_fields = (
            "google_telephony_config",
            "phone_number_type",
            "country_code",
            "telephony_region",
        )
        for field in immutable_telephony_fields:
            if kwargs.pop(field, None) is not None:
                raise ValueError(
                    "channel_profile.google_telephony_config is immutable and "
                    "cannot be modified on an existing deployment."
                )

        deployment = types.Deployment(
            name=f"{self.app_name}/deployments/{deployment_id}"
        )
        mask_paths = []

        model_settings = kwargs.pop("model_settings", None)
        if model_settings is not None:
            deployment.model_settings = self._build_model_settings(
                model_settings
            )
            mask_paths.append("model_settings")

        channel_profile_fields = [
            "channel_type",
            "modality",
            "theme",
            "web_widget_title",
            "disable_dtmf",
            "disable_barge_in_control",
            "persona_property",
            "noise_suppression_level",
        ]

        has_channel_profile_update = any(
            k in kwargs for k in channel_profile_fields
        )

        if has_channel_profile_update:
            channel_profile = types.ChannelProfile()

            if "channel_type" in kwargs:
                channel_type = kwargs.pop("channel_type")
                if isinstance(channel_type, str):
                    channel_type = self.ChannelType[channel_type.upper()]
                channel_profile.channel_type = getattr(
                    types.common.ChannelProfile.ChannelType, channel_type.value
                )
                mask_paths.append("channel_profile.channel_type")

            if "disable_dtmf" in kwargs:
                channel_profile.disable_dtmf = kwargs.pop("disable_dtmf")
                mask_paths.append("channel_profile.disable_dtmf")

            if "disable_barge_in_control" in kwargs:
                channel_profile.disable_barge_in_control = kwargs.pop(
                    "disable_barge_in_control"
                )
                mask_paths.append("channel_profile.disable_barge_in_control")

            if "persona_property" in kwargs:
                persona_prop = kwargs.pop("persona_property")
                if persona_prop:
                    channel_profile.persona_property = (
                        self._build_persona_property(persona_prop)
                    )
                mask_paths.append("channel_profile.persona_property")

            if "noise_suppression_level" in kwargs:
                noise_level = kwargs.pop("noise_suppression_level")
                if noise_level:
                    channel_profile.noise_suppression_level = (
                        self._validate_noise_suppression_level(noise_level)
                    )
                mask_paths.append("channel_profile.noise_suppression_level")

            wwc = self._build_web_widget_config(kwargs, mask_paths)
            if wwc:
                channel_profile.web_widget_config = wwc

            deployment.channel_profile = channel_profile

        traffic_split = kwargs.pop("traffic_split", None)
        if traffic_split is not None:
            if len(traffic_split) < 2:
                raise ValueError(
                    "Traffic split requires at least two versions."
                )
            if hasattr(types, "ExperimentConfig"):
                versions_client = Versions(
                    app_name=self.app_name, creds=self.creds
                )
                existing_versions = versions_client.list_versions()
                existing_version_names = [v.name for v in existing_versions]

                experiment_config = types.ExperimentConfig()
                version_release = types.ExperimentConfig.VersionRelease()
                version_release.state = types.ExperimentConfig.State.RUNNING
                for version, split in traffic_split.items():
                    v_name = version
                    if not v_name.startswith("projects/"):
                        v_name = f"{self.app_name}/versions/{version}"

                    if v_name not in existing_version_names:
                        raise ValueError(
                            f"Version {v_name} does not exist. Valid versions: "
                            f"{[v.split('/')[-1] for v in existing_version_names]}"  # noqa: E501
                        )

                    allocation = types.ExperimentConfig.VersionRelease.TrafficAllocation()  # noqa: E501
                    allocation.app_version = v_name
                    allocation.traffic_percentage = split
                    version_release.traffic_allocations.append(allocation)

                experiment_config.version_release = version_release
                deployment.experiment_config = experiment_config
                mask_paths.append("experiment_config")
            else:
                raise NotImplementedError(
                    "traffic_split requires ExperimentConfig which is "
                    "not available in the current API schema."
                )
        elif "app_version" in kwargs:
            # If promoting a new version without a traffic split,
            # clear any existing experiment
            if hasattr(types, "ExperimentConfig"):
                deployment.experiment_config = types.ExperimentConfig()
                mask_paths.append("experiment_config")

        # Handle remaining kwargs as top-level fields
        for key, value in kwargs.items():
            val_to_set = value
            is_app_ver = key == "app_version"
            if is_app_ver and value and not value.startswith("projects/"):
                val_to_set = f"{self.app_name}/versions/{value}"
            setattr(deployment, key, val_to_set)
            mask_paths.append(key)

        request = types.UpdateDeploymentRequest(
            deployment=deployment,
            update_mask=field_mask_pb2.FieldMask(paths=mask_paths),
        )
        return self.client.update_deployment(request=request)

    @staticmethod
    def _build_model_settings(
        model_settings: types.ModelSettings | dict[str, Any],
    ) -> types.ModelSettings:
        """Validates library support and returns a ModelSettings proto."""
        fields = getattr(getattr(types.Deployment, "meta", None), "fields", {})
        if "model_settings" not in fields:
            raise NotImplementedError(
                "model_settings requires a google-cloud-ces release whose "
                "Deployment defines model_settings."
            )
        if isinstance(model_settings, types.ModelSettings):
            return model_settings
        return types.ModelSettings(**model_settings)

    def delete_deployment(self, deployment_id: str) -> None:
        """Deletes a specific deployment."""
        request = types.DeleteDeploymentRequest(
            name=f"{self.app_name}/deployments/{deployment_id}"
        )
        self.client.delete_deployment(request=request)
