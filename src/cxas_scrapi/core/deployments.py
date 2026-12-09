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

import typing
from enum import Enum
from typing import Any

from google.cloud.ces_v1beta import types
from google.protobuf import field_mask_pb2

from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.common import Common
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
        wwc_fields = [
            "modality",
            "theme",
            "web_widget_title",
            "security_settings",
        ]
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

        if "security_settings" in kwargs:
            wwc.security_settings = (
                types.ChannelProfile.WebWidgetConfig.SecuritySettings(
                    **kwargs.pop("security_settings")
                )
            )
            if mask_paths is not None:
                mask_paths.append(
                    "channel_profile.web_widget_config.security_settings"
                )

        return wwc

    @classmethod
    def validate_noise_suppression_level(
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
        profile_id: str | None = None,
        security_settings: dict[str, Any] | None = None,
        release_state: str = "RUNNING",
        allocation_ids: dict[str, str] | None = None,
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

        Note: `modality`, `theme`, and `web_widget_title` are only applicable
        when `channel_type` is `ChannelType.WEB_UI`.
        """

        if app_version and not app_version.startswith("projects/"):
            app_version = f"{self.app_name}/versions/{app_version}"

        deployment = types.Deployment(
            display_name=display_name, app_version=app_version
        )

        # Convert string to enum if needed
        if isinstance(channel_type, str):
            channel_type = self.ChannelType[channel_type.upper()]

        channel_profile = types.ChannelProfile()

        channel_profile.channel_type = getattr(
            types.common.ChannelProfile.ChannelType, channel_type.value
        )

        if profile_id is not None:
            channel_profile.profile_id = profile_id
        channel_profile.disable_dtmf = disable_dtmf
        channel_profile.disable_barge_in_control = disable_barge_in_control

        if persona_property:
            channel_profile.persona_property = self._build_persona_property(
                persona_property
            )

        if noise_suppression_level:
            channel_profile.noise_suppression_level = (
                self.validate_noise_suppression_level(noise_suppression_level)
            )

        if channel_type == self.ChannelType.WEB_UI:
            wwc_kwargs = {
                "modality": modality or self.Modality.CHAT_AND_VOICE,
                "theme": theme or self.Theme.LIGHT,
            }
            if security_settings is not None:
                wwc_kwargs["security_settings"] = security_settings
            if web_widget_title:
                wwc_kwargs["web_widget_title"] = web_widget_title

            wwc = self._build_web_widget_config(wwc_kwargs)
            if wwc:
                channel_profile.web_widget_config = wwc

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
                version_release.state = types.ExperimentConfig.State[
                    release_state
                ]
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
                    if allocation_ids and v_name in allocation_ids:
                        allocation.id = allocation_ids[v_name]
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
        """
        deployment = types.Deployment(
            name=f"{self.app_name}/deployments/{deployment_id}"
        )
        mask_paths = []

        channel_profile_fields = [
            "profile_id",
            "security_settings",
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

            if "profile_id" in kwargs:
                channel_profile.profile_id = kwargs.pop("profile_id")
                mask_paths.append("channel_profile.profile_id")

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
                        self.validate_noise_suppression_level(noise_level)
                    )
                mask_paths.append("channel_profile.noise_suppression_level")

            wwc = self._build_web_widget_config(kwargs, mask_paths)
            if wwc:
                channel_profile.web_widget_config = wwc

            deployment.channel_profile = channel_profile

        release_state = kwargs.pop("release_state", "RUNNING")
        allocation_ids = kwargs.pop("allocation_ids", None)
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
                version_release.state = types.ExperimentConfig.State[
                    release_state
                ]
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
                    if allocation_ids and v_name in allocation_ids:
                        allocation.id = allocation_ids[v_name]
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

    def delete_deployment(self, deployment_id: str) -> None:
        """Deletes a specific deployment."""
        request = types.DeleteDeploymentRequest(
            name=f"{self.app_name}/deployments/{deployment_id}"
        )
        self.client.delete_deployment(request=request)
