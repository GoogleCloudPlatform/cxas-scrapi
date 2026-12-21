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

import typing
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.cloud.ces_v1beta import types

from cxas_scrapi.core.deployments import Deployments


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_list_deployments(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_dep = MagicMock()
    mock_dep.name = "dep1"
    mock_client.list_deployments.return_value = [mock_dep]

    deps = Deployments("projects/p/locations/l/apps/A")
    res = deps.list_deployments()
    assert len(res) == 1
    assert res[0].name == "dep1"


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_get_deployments_map(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_dep1 = MagicMock()
    mock_dep1.name = "d1"
    mock_dep1.display_name = "n1"
    mock_dep2 = MagicMock()
    mock_dep2.name = "d2"
    mock_dep2.display_name = "n2"
    mock_client.list_deployments.return_value = [mock_dep1, mock_dep2]

    deps = Deployments("projects/p/locations/l/apps/A")
    res = deps.get_deployments_map()
    assert res["d1"] == "n1"
    assert res["d2"] == "n2"

    res_rev = deps.get_deployments_map(reverse=True)
    assert res_rev["n1"] == "d1"
    assert res_rev["n2"] == "d2"


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_get_deployment(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_dep = MagicMock()
    mock_dep.name = "projects/p/locations/l/apps/A/deployments/dep_id"
    mock_client.get_deployment.return_value = mock_dep

    deps = Deployments("projects/p/locations/l/apps/A")
    res = deps.get_deployment("dep_id")
    assert res.name == "projects/p/locations/l/apps/A/deployments/dep_id"
    mock_client.get_deployment.assert_called_once()


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.create_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment("dep_id", "my_dep", "v1")
    mock_client.create_deployment.assert_called_once()
    args = mock_client.create_deployment.call_args[1]["request"]
    assert args.parent == "projects/p/locations/l/apps/A"
    assert args.deployment_id == "dep_id"


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_with_options(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.create_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment(
        "dep_id",
        "my_dep",
        "v1",
        channel_type=Deployments.ChannelType.WEB_UI,
        modality=Deployments.Modality.CHAT_ONLY,
        theme=Deployments.Theme.DARK,
        web_widget_title="My Title",
        disable_dtmf=True,
        disable_barge_in_control=True,
        persona_property=Deployments.Persona.CONCISE,
        noise_suppression_level="low",
    )

    mock_client.create_deployment.assert_called_once()

    args = mock_client.create_deployment.call_args[1]["request"]

    assert args.parent == "projects/p/locations/l/apps/A"
    assert args.deployment_id == "dep_id"

    dep = args.deployment
    assert dep.display_name == "my_dep"
    assert dep.app_version == "projects/p/locations/l/apps/A/versions/v1"

    cp = dep.channel_profile
    assert cp.disable_dtmf is True
    assert cp.disable_barge_in_control is True
    assert cp.persona_property.persona == (
        types.ChannelProfile.PersonaProperty.Persona.CONCISE
    )
    assert cp.noise_suppression_level == "low"

    wwc = cp.web_widget_config
    assert wwc.web_widget_title == "My Title"
    assert wwc.modality == (
        types.ChannelProfile.WebWidgetConfig.Modality.CHAT_ONLY
    )
    assert wwc.theme == types.ChannelProfile.WebWidgetConfig.Theme.DARK


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", display_name="new_name")
    mock_client.update_deployment.assert_called_once()
    args = mock_client.update_deployment.call_args[1]["request"]
    assert (
        args.deployment.name
        == "projects/p/locations/l/apps/A/deployments/dep_id"
    )
    assert args.deployment.display_name == "new_name"


@patch("cxas_scrapi.core.deployments.types.Deployment")
@patch("cxas_scrapi.core.deployments.types.UpdateDeploymentRequest")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_with_options(
    mock_client_cls: typing.Any,
    mock_req_cls: typing.Any,
    mock_dep_cls: typing.Any,
) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    def side_effect(**kwargs: typing.Any) -> typing.Any:
        m = MagicMock()
        for k, v in kwargs.items():
            setattr(m, k, v)
        return m

    mock_req_cls.side_effect = side_effect

    mock_dep = MagicMock()
    mock_dep_cls.return_value = mock_dep

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment(
        "dep_id",
        modality=Deployments.Modality.CHAT_ONLY,
        theme=Deployments.Theme.DARK,
    )
    mock_client.update_deployment.assert_called_once()

    mock_dep_cls.assert_called_once_with(
        name="projects/p/locations/l/apps/A/deployments/dep_id"
    )

    assert mock_dep.channel_profile is not None
    cp = mock_dep.channel_profile

    wwc = cp.web_widget_config
    assert wwc.modality == (
        types.ChannelProfile.WebWidgetConfig.Modality.CHAT_ONLY
    )
    assert wwc.theme == types.ChannelProfile.WebWidgetConfig.Theme.DARK

    args = mock_client.update_deployment.call_args[1]["request"]
    mask = args.update_mask
    assert "channel_profile.web_widget_config.modality" in mask.paths
    assert "channel_profile.web_widget_config.theme" in mask.paths


def test_build_web_widget_config() -> None:
    kwargs = {
        "modality": "CHAT_ONLY",
        "theme": "DARK",
        "web_widget_title": "New Title",
        "other_arg": "value",
    }
    mask_paths = []

    wwc = Deployments._build_web_widget_config(kwargs, mask_paths)

    assert wwc is not None
    assert wwc.web_widget_title == "New Title"
    assert wwc.modality == (
        types.ChannelProfile.WebWidgetConfig.Modality.CHAT_ONLY
    )
    assert wwc.theme == types.ChannelProfile.WebWidgetConfig.Theme.DARK

    assert "channel_profile.web_widget_config.modality" in mask_paths
    assert "channel_profile.web_widget_config.theme" in mask_paths
    assert "channel_profile.web_widget_config.web_widget_title" in mask_paths

    assert "modality" not in kwargs
    assert "theme" not in kwargs
    assert "web_widget_title" not in kwargs
    assert kwargs["other_arg"] == "value"


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_with_strings(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.create_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment(
        "dep_id",
        "my_dep",
        "v1",
        channel_type="WEB_UI",
        modality="CHAT_ONLY",
        theme="DARK",
        persona_property="CONCISE",
        noise_suppression_level="low",
    )
    mock_client.create_deployment.assert_called_once()

    args = mock_client.create_deployment.call_args[1]["request"]
    dep = args.deployment

    cp = dep.channel_profile
    wwc = cp.web_widget_config
    assert wwc.modality == (
        types.ChannelProfile.WebWidgetConfig.Modality.CHAT_ONLY
    )
    assert wwc.theme == types.ChannelProfile.WebWidgetConfig.Theme.DARK
    assert cp.persona_property.persona == (
        types.ChannelProfile.PersonaProperty.Persona.CONCISE
    )
    assert cp.noise_suppression_level == "low"


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_all_options(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment(
        "dep_id",
        channel_type=Deployments.ChannelType.API,
        disable_dtmf=True,
        disable_barge_in_control=True,
        persona_property="CONCISE",
        noise_suppression_level="low",
    )
    mock_client.update_deployment.assert_called_once()

    args = mock_client.update_deployment.call_args[1]["request"]
    dep = args.deployment

    cp = dep.channel_profile
    assert cp.channel_type == types.common.ChannelProfile.ChannelType.API
    assert cp.disable_dtmf is True
    assert cp.disable_barge_in_control is True
    assert cp.persona_property.persona == (
        types.ChannelProfile.PersonaProperty.Persona.CONCISE
    )
    assert cp.noise_suppression_level == "low"

    mask = args.update_mask
    assert "channel_profile.channel_type" in mask.paths
    assert "channel_profile.disable_dtmf" in mask.paths
    assert "channel_profile.disable_barge_in_control" in mask.paths
    assert "channel_profile.persona_property" in mask.paths
    assert "channel_profile.noise_suppression_level" in mask.paths


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_delete_deployment(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.delete_deployment("dep_id")
    mock_client.delete_deployment.assert_called_once()
    args = mock_client.delete_deployment.call_args[1]["request"]
    assert args.name == "projects/p/locations/l/apps/A/deployments/dep_id"


@pytest.mark.parametrize(
    ("channel_type_enum", "expected_proto_value"),
    [
        (
            Deployments.ChannelType.GOOGLE_TELEPHONY_PLATFORM,
            types.common.ChannelProfile.ChannelType.GOOGLE_TELEPHONY_PLATFORM,
        ),
        (
            Deployments.ChannelType.CONTACT_CENTER_AS_A_SERVICE,
            types.common.ChannelProfile.ChannelType.CONTACT_CENTER_AS_A_SERVICE,
        ),
        (
            Deployments.ChannelType.AUDIOCODES,
            types.common.ChannelProfile.ChannelType.CONTACT_CENTER_INTEGRATION,
        ),
        (
            Deployments.ChannelType.API,
            types.common.ChannelProfile.ChannelType.API,
        ),
        (
            Deployments.ChannelType.FIVE9,
            types.common.ChannelProfile.ChannelType.FIVE9,
        ),
        (
            Deployments.ChannelType.TWILIO,
            types.common.ChannelProfile.ChannelType.TWILIO,
        ),
    ],
)
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_different_channels(
    mock_client_cls: typing.Any,
    channel_type_enum: typing.Any,
    expected_proto_value: typing.Any,
) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.create_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment(
        "dep_id",
        "my_dep",
        "v1",
        channel_type=channel_type_enum,
    )
    mock_client.create_deployment.assert_called_once()
    args = mock_client.create_deployment.call_args[1]["request"]
    assert args.deployment.channel_profile.channel_type == expected_proto_value


@pytest.mark.skipif(
    not hasattr(types, "ExperimentConfig"),
    reason="ExperimentConfig requires newer google-cloud-ces",
)
@patch("cxas_scrapi.core.deployments.Versions")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_traffic_split_valid(
    mock_client_cls: typing.Any, mock_versions_cls: typing.Any
) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.create_deployment.return_value = MagicMock()

    mock_versions = mock_versions_cls.return_value
    v1 = MagicMock()
    v1.name = "projects/p/locations/l/apps/A/versions/v1"
    v2 = MagicMock()
    v2.name = "projects/p/locations/l/apps/A/versions/v2"
    mock_versions.list_versions.return_value = [v1, v2]

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment(
        "dep_id", "my_dep", "v1", traffic_split={"v1": 90, "v2": 10}
    )

    args = mock_client.create_deployment.call_args[1]["request"]
    dep = args.deployment
    assert dep.experiment_config is not None
    expected_state = types.ExperimentConfig.State.RUNNING
    assert dep.experiment_config.version_release.state == expected_state
    allocations = dep.experiment_config.version_release.traffic_allocations
    assert len(allocations) == 2
    assert allocations[0].app_version == (
        "projects/p/locations/l/apps/A/versions/v1"
    )
    assert allocations[0].traffic_percentage == 90
    assert allocations[1].app_version == (
        "projects/p/locations/l/apps/A/versions/v2"
    )
    assert allocations[1].traffic_percentage == 10


@patch("cxas_scrapi.core.deployments.Versions")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_traffic_split_invalid_len(
    mock_client_cls: typing.Any, mock_versions_cls: typing.Any
) -> None:
    deps = Deployments("projects/p/locations/l/apps/A")
    with pytest.raises(
        ValueError, match="Traffic split requires at least two versions"
    ):
        deps.create_deployment(
            "dep_id", "my_dep", "v1", traffic_split={"v1": 100}
        )


@pytest.mark.skipif(
    not hasattr(types, "ExperimentConfig"),
    reason="ExperimentConfig requires newer google-cloud-ces",
)
@patch("cxas_scrapi.core.deployments.Versions")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_traffic_split_invalid_version(
    mock_client_cls: typing.Any, mock_versions_cls: typing.Any
) -> None:
    mock_versions = mock_versions_cls.return_value
    v1 = MagicMock()
    v1.name = "projects/p/locations/l/apps/A/versions/v1"
    mock_versions.list_versions.return_value = [v1]

    deps = Deployments("projects/p/locations/l/apps/A")
    expected_msg = (
        "Version projects/p/locations/l/apps/A/versions/v2 does not exist"
    )
    with pytest.raises(ValueError, match=expected_msg):
        deps.create_deployment(
            "dep_id", "my_dep", "v1", traffic_split={"v1": 90, "v2": 10}
        )


@pytest.mark.skipif(
    not hasattr(types, "ExperimentConfig"),
    reason="ExperimentConfig requires newer google-cloud-ces",
)
@patch("cxas_scrapi.core.deployments.Versions")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_traffic_split_valid(
    mock_client_cls: typing.Any, mock_versions_cls: typing.Any
) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    mock_versions = mock_versions_cls.return_value
    v1 = MagicMock()
    v1.name = "projects/p/locations/l/apps/A/versions/v1"
    v2 = MagicMock()
    v2.name = "projects/p/locations/l/apps/A/versions/v2"
    mock_versions.list_versions.return_value = [v1, v2]

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", traffic_split={"v1": 50, "v2": 50})

    args = mock_client.update_deployment.call_args[1]["request"]
    dep = args.deployment
    assert "experiment_config" in args.update_mask.paths
    expected_state = types.ExperimentConfig.State.RUNNING
    assert dep.experiment_config.version_release.state == expected_state
    allocations = dep.experiment_config.version_release.traffic_allocations
    assert len(allocations) == 2
    assert allocations[0].traffic_percentage == 50
    assert allocations[1].traffic_percentage == 50


@pytest.mark.skipif(
    not hasattr(types, "ExperimentConfig"),
    reason="ExperimentConfig requires newer google-cloud-ces",
)
@patch("cxas_scrapi.core.deployments.Versions")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_traffic_split_clear(
    mock_client_cls: typing.Any, mock_versions_cls: typing.Any
) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", app_version="v2")

    args = mock_client.update_deployment.call_args[1]["request"]
    dep = args.deployment
    assert "experiment_config" in args.update_mask.paths
    assert "app_version" in args.update_mask.paths
    assert dep.app_version == "projects/p/locations/l/apps/A/versions/v2"
    # The experiment_config should be empty
    assert len(dep.experiment_config.version_release.traffic_allocations) == 0


def test_build_persona_property() -> None:
    assert Deployments._build_persona_property(None) is None

    p_concise = Deployments._build_persona_property("CONCISE")
    assert (
        p_concise.persona
        == types.ChannelProfile.PersonaProperty.Persona.CONCISE
    )

    p_chatty = Deployments._build_persona_property("chatty")
    assert (
        p_chatty.persona == types.ChannelProfile.PersonaProperty.Persona.CHATTY
    )

    p_enum = Deployments._build_persona_property(Deployments.Persona.CONCISE)
    assert (
        p_enum.persona == types.ChannelProfile.PersonaProperty.Persona.CONCISE
    )

    msg = types.ChannelProfile.PersonaProperty(
        persona=types.ChannelProfile.PersonaProperty.Persona.CONCISE
    )
    assert Deployments._build_persona_property(msg) is msg

    with pytest.raises(KeyError):
        Deployments._build_persona_property("INVALID")


def test_validate_noise_suppression_level() -> None:
    assert Deployments._validate_noise_suppression_level(None) is None
    assert Deployments._validate_noise_suppression_level("low") == "low"
    assert Deployments._validate_noise_suppression_level("LOW") == "low"
    assert (
        Deployments._validate_noise_suppression_level("moderate") == "moderate"
    )
    assert Deployments._validate_noise_suppression_level("High") == "high"
    assert (
        Deployments._validate_noise_suppression_level("very_high")
        == "very_high"
    )

    with pytest.raises(ValueError, match="Invalid noise_suppression_level"):
        Deployments._validate_noise_suppression_level("invalid_level")


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_invalid_noise_level(
    mock_client_cls: typing.Any,
) -> None:
    deps = Deployments("projects/p/locations/l/apps/a")
    with pytest.raises(ValueError, match="Invalid noise_suppression_level"):
        deps.create_deployment(
            deployment_id="dep_1",
            display_name="Dep 1",
            app_version="v1",
            noise_suppression_level="extreme",
        )


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_isolated_channel_settings(
    mock_client_cls: typing.Any,
) -> None:
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/a")

    # Update only persona_property
    deps.update_deployment("dep_1", persona_property="CHATTY")
    args = mock_client.update_deployment.call_args[1]["request"]
    assert "channel_profile.persona_property" in args.update_mask.paths
    assert len(args.update_mask.paths) == 1
    assert (
        args.deployment.channel_profile.persona_property.persona
        == types.ChannelProfile.PersonaProperty.Persona.CHATTY
    )

    # Update only noise_suppression_level (case-insensitive)
    deps.update_deployment("dep_1", noise_suppression_level="MODERATE")
    args = mock_client.update_deployment.call_args[1]["request"]
    assert "channel_profile.noise_suppression_level" in args.update_mask.paths
    assert len(args.update_mask.paths) == 1
    assert args.deployment.channel_profile.noise_suppression_level == "moderate"


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_app_version_without_experiment_config(
    mock_client_cls: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(types, "ExperimentConfig", raising=False)
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", app_version="v2")

    args = mock_client.update_deployment.call_args[1]["request"]
    assert args.deployment.app_version == (
        "projects/p/locations/l/apps/A/versions/v2"
    )
    assert "app_version" in args.update_mask.paths
    assert "experiment_config" not in args.update_mask.paths


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_traffic_split_without_experiment_config(
    mock_client_cls: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(types, "ExperimentConfig", raising=False)
    deps = Deployments("projects/p/locations/l/apps/A")

    with pytest.raises(
        ValueError, match="Traffic split requires at least two versions"
    ):
        deps.create_deployment(
            "dep_id", "my_dep", "v1", traffic_split={"v1": 100}
        )

    with pytest.raises(
        NotImplementedError, match="traffic_split requires ExperimentConfig"
    ):
        deps.create_deployment(
            "dep_id", "my_dep", "v1", traffic_split={"v1": 90, "v2": 10}
        )

    with pytest.raises(
        NotImplementedError, match="traffic_split requires ExperimentConfig"
    ):
        deps.update_deployment("dep_id", traffic_split={"v1": 50, "v2": 50})


# QA-004: Reproduction test for traffic_split=None in update_deployment
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_qa_004_update_deployment_traffic_split_none_treated_as_unset(
    mock_client_cls: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(types, "ExperimentConfig", raising=False)
    mock_client = mock_client_cls.return_value
    mock_client.update_deployment.return_value = MagicMock()

    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", app_version="v2", traffic_split=None)

    args = mock_client.update_deployment.call_args[1]["request"]
    assert args.deployment.app_version == (
        "projects/p/locations/l/apps/A/versions/v2"
    )
    assert "app_version" in args.update_mask.paths


# QA-004: Reproduction test for empty dict traffic_split={} in create_deployment
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_qa_004_create_deployment_empty_traffic_split_raises_value_error(
    mock_client_cls: typing.Any,
) -> None:
    deps = Deployments("projects/p/locations/l/apps/A")
    with pytest.raises(
        ValueError, match="Traffic split requires at least two versions"
    ):
        deps.create_deployment(
            "dep_id", "my_dep", app_version="v1", traffic_split={}
        )


def test_normalize_google_telephony_config_valid() -> None:
    assert Deployments._normalize_google_telephony_config() is None

    assert Deployments._normalize_google_telephony_config(
        phone_number_type="pstn",
        country_code=1,
        telephony_region=" us-central1 ",
    ) == {
        "phone_number_type": "PSTN",
        "country_code": 1,
        "region": "us-central1",
    }

    assert Deployments._normalize_google_telephony_config(
        phone_number_type=Deployments.PhoneNumberType.VIRTUAL,
    ) == {"phone_number_type": "VIRTUAL"}

    assert Deployments._normalize_google_telephony_config(
        google_telephony_config={
            "phoneNumberType": "PSTN",
            "countryCode": 44,
            "region": "europe-west1",
        }
    ) == {
        "phone_number_type": "PSTN",
        "country_code": 44,
        "region": "europe-west1",
    }

    assert Deployments._normalize_google_telephony_config(
        google_telephony_config={
            "phone_number_type": "VIRTUAL",
            "country_code": 0,
            "region": "   ",
        }
    ) == {
        "phone_number_type": "VIRTUAL",
        "country_code": 0,
    }


def test_normalize_google_telephony_config_errors() -> None:
    with pytest.raises(ValueError, match="not both"):
        Deployments._normalize_google_telephony_config(
            google_telephony_config={"phone_number_type": "PSTN"},
            phone_number_type="PSTN",
        )

    with pytest.raises(ValueError, match=r"phone_number_type .* is required"):
        Deployments._normalize_google_telephony_config(country_code=1)

    with pytest.raises(ValueError, match="Invalid phone_number_type"):
        Deployments._normalize_google_telephony_config(
            phone_number_type="MOBILE"
        )

    with pytest.raises(ValueError, match="non-negative integer"):
        Deployments._normalize_google_telephony_config(
            phone_number_type="PSTN", country_code=-1
        )

    with pytest.raises(ValueError, match="non-negative integer"):
        Deployments._normalize_google_telephony_config(
            phone_number_type="PSTN", country_code=True
        )


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_telephony_requires_gtp_channel(
    mock_client_cls: typing.Any,
) -> None:
    deps = Deployments("projects/p/locations/l/apps/A")
    with pytest.raises(
        ValueError,
        match="only supported when channel_type is GOOGLE_TELEPHONY_PLATFORM",
    ):
        deps.create_deployment(
            "dep_id",
            "my_dep",
            "v1",
            channel_type="API",
            phone_number_type="PSTN",
        )


@patch("cxas_scrapi.core.deployments.AuthorizedSession")
@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_telephony_rest_fallback(
    mock_client_cls: typing.Any,
    mock_session_cls: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(
        types.ChannelProfile, "GoogleTelephonyConfig", raising=False
    )
    mock_client = mock_client_cls.return_value
    mock_session = mock_session_cls.return_value
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "name": "projects/p/locations/us-central1/apps/A/deployments/dep_gtp",
        "displayName": "GTP Dep",
        "appVersion": "projects/p/locations/us-central1/apps/A/versions/v1",
        "channelProfile": {
            "channelType": "GOOGLE_TELEPHONY_PLATFORM",
            "googleTelephonyConfig": {
                "phoneNumberType": "PSTN",
                "countryCode": 1,
                "region": "us-central1",
                "phoneNumber": {
                    "name": "projects/p/locations/us-central1/phoneNumbers/pn1",
                    "phoneNumber": "+15551234567",
                    "conversationProfile": (
                        "projects/p/locations/us-central1/"
                        "conversationProfiles/cp1"
                    ),
                },
            },
        },
    }
    mock_session.post.return_value = mock_resp

    deps = Deployments("projects/p/locations/us-central1/apps/A")
    result = deps.create_deployment(
        "dep_gtp",
        "GTP Dep",
        "v1",
        channel_type=Deployments.ChannelType.GOOGLE_TELEPHONY_PLATFORM,
        phone_number_type="PSTN",
        country_code=1,
        telephony_region="us-central1",
    )

    mock_client.create_deployment.assert_not_called()
    mock_session.post.assert_called_once()
    call_args, call_kwargs = mock_session.post.call_args
    assert call_args[0].endswith(
        "/v1beta/projects/p/locations/us-central1/apps/A/deployments"
    )
    assert call_kwargs["params"] == {"deploymentId": "dep_gtp"}
    assert call_kwargs["headers"]["X-Goog-User-Project"] == "p"
    sent_gtc = call_kwargs["json"]["channelProfile"]["googleTelephonyConfig"]
    assert sent_gtc == {
        "phoneNumberType": "PSTN",
        "countryCode": 1,
        "region": "us-central1",
    }
    assert result.name == (
        "projects/p/locations/us-central1/apps/A/deployments/dep_gtp"
    )
    assert Deployments.extract_phone_number(result) == {
        "name": "projects/p/locations/us-central1/phoneNumbers/pn1",
        "phone_number": "+15551234567",
        "conversation_profile": (
            "projects/p/locations/us-central1/conversationProfiles/cp1"
        ),
    }


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_telephony_typed_proto_path(
    mock_client_cls: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakePhoneNumberType:
        PSTN = 1
        VIRTUAL = 2

    class _FakeGoogleTelephonyConfig:
        PhoneNumberType = _FakePhoneNumberType

        def __init__(self, **kwargs: typing.Any) -> None:
            self.kwargs = kwargs

    mock_cp = MagicMock()
    monkeypatch.setattr(
        types.ChannelProfile,
        "GoogleTelephonyConfig",
        _FakeGoogleTelephonyConfig,
        raising=False,
    )
    mock_client = mock_client_cls.return_value
    mock_client.create_deployment.return_value = MagicMock()

    with (
        patch.object(types, "ChannelProfile", return_value=mock_cp),
        patch.object(types, "Deployment", return_value=MagicMock()),
        patch.object(
            types, "CreateDeploymentRequest", return_value=MagicMock()
        ),
    ):
        monkeypatch.setattr(
            types.ChannelProfile,
            "GoogleTelephonyConfig",
            _FakeGoogleTelephonyConfig,
            raising=False,
        )
        deps = Deployments("projects/p/locations/l/apps/A")
        deps.create_deployment(
            "dep_gtp",
            "GTP Dep",
            "v1",
            channel_type="GOOGLE_TELEPHONY_PLATFORM",
            phone_number_type="VIRTUAL",
            telephony_region="europe-west1",
        )

    mock_client.create_deployment.assert_called_once()
    assert isinstance(
        mock_cp.google_telephony_config, _FakeGoogleTelephonyConfig
    )
    assert mock_cp.google_telephony_config.kwargs == {
        "phone_number_type": 2,
        "region": "europe-west1",
    }


def test_extract_phone_number_native_proto() -> None:
    pn = MagicMock(
        name="projects/p/locations/l/phoneNumbers/pn1",
        phone_number="+15550001111",
        conversation_profile="projects/p/locations/l/conversationProfiles/cp1",
    )
    pn.name = "projects/p/locations/l/phoneNumbers/pn1"
    dep = MagicMock()
    dep.channel_profile.google_telephony_config.phone_number = pn
    assert Deployments.extract_phone_number(dep) == {
        "name": "projects/p/locations/l/phoneNumbers/pn1",
        "phone_number": "+15550001111",
        "conversation_profile": (
            "projects/p/locations/l/conversationProfiles/cp1"
        ),
    }


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_rejects_immutable_telephony_fields(
    mock_client_cls: typing.Any,
) -> None:
    deps = Deployments("projects/p/locations/l/apps/A")
    for field, val in (
        ("google_telephony_config", {"phone_number_type": "PSTN"}),
        ("phone_number_type", "PSTN"),
        ("country_code", 1),
        ("telephony_region", "us-central1"),
    ):
        with pytest.raises(ValueError, match="immutable"):
            deps.update_deployment("dep_id", **{field: val})


# model_settings support. Deployment.model_settings first ships in
# google-cloud-ces 0.7.3. The fixtures below run the same assertions on a
# library that has the field (real types) and on older libraries (a small
# fake Deployment with a closed field set, like proto-plus).

_DEPLOYMENT_FIELDS = (
    "name",
    "display_name",
    "app_version",
    "channel_profile",
    "experiment_config",
)


def _fake_deployment_cls(fields: tuple[str, ...]) -> typing.Any:
    class _FakeDeployment:
        meta = SimpleNamespace(fields=dict.fromkeys(fields))

        def __init__(self, **kwargs: typing.Any) -> None:
            object.__setattr__(self, "_values", {})
            for key, value in kwargs.items():
                setattr(self, key, value)

        def __setattr__(self, key: str, value: typing.Any) -> None:
            if key not in self.meta.fields:
                raise AttributeError(f"Unknown field for Deployment: {key}")
            self._values[key] = value

        def __getattr__(self, key: str) -> typing.Any:
            if key in self.meta.fields:
                return self._values.get(key)
            raise AttributeError(key)

        def __contains__(self, key: str) -> bool:
            return key in self._values

    return _FakeDeployment


def _install_fake_deployment(
    monkeypatch: pytest.MonkeyPatch, fields: tuple[str, ...]
) -> None:
    monkeypatch.setattr(types, "Deployment", _fake_deployment_cls(fields))
    monkeypatch.setattr(types, "CreateDeploymentRequest", SimpleNamespace)
    monkeypatch.setattr(types, "UpdateDeploymentRequest", SimpleNamespace)


@pytest.fixture
def model_settings_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes Deployment.model_settings available on any library version."""
    if "model_settings" not in types.Deployment.meta.fields:
        _install_fake_deployment(
            monkeypatch, (*_DEPLOYMENT_FIELDS, "model_settings")
        )


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_with_model_settings_dict(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment(
        "dep_id",
        "my_dep",
        "-",
        model_settings={"model": "gemini-2.5-flash", "temperature": 1.0},
    )
    req = mock_client.create_deployment.call_args[1]["request"]
    assert req.deployment.app_version == (
        "projects/p/locations/l/apps/A/versions/-"
    )
    assert req.deployment.model_settings.model == "gemini-2.5-flash"
    assert req.deployment.model_settings.temperature == 1.0


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_with_model_settings_proto(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    ms = types.ModelSettings(model="gemini-2.5-pro")
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment("dep_id", "my_dep", "v1", model_settings=ms)
    req = mock_client.create_deployment.call_args[1]["request"]
    assert req.deployment.model_settings == ms


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_create_deployment_without_model_settings_leaves_field_unset(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.create_deployment("dep_id", "my_dep", "v1")
    req = mock_client.create_deployment.call_args[1]["request"]
    assert "model_settings" not in req.deployment


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_model_settings_only(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment(
        "dep_id", model_settings={"model": "gemini-2.5-flash"}
    )
    req = mock_client.update_deployment.call_args[1]["request"]
    assert list(req.update_mask.paths) == ["model_settings"]
    assert req.deployment.model_settings.model == "gemini-2.5-flash"
    assert req.deployment.name == (
        "projects/p/locations/l/apps/A/deployments/dep_id"
    )


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_model_settings_with_app_version(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment(
        "dep_id", app_version="v2", model_settings={"temperature": 0.0}
    )
    req = mock_client.update_deployment.call_args[1]["request"]
    paths = list(req.update_mask.paths)
    assert paths.count("model_settings") == 1
    assert "app_version" in paths
    assert req.deployment.app_version == (
        "projects/p/locations/l/apps/A/versions/v2"
    )


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_model_settings_none_is_unset(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", display_name="n", model_settings=None)
    req = mock_client.update_deployment.call_args[1]["request"]
    assert list(req.update_mask.paths) == ["display_name"]
    assert "model_settings" not in req.deployment


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_none_only_sends_name_and_empty_mask(
    mock_client_cls: typing.Any,
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", model_settings=None)
    mock_client.update_deployment.assert_called_once()
    req = mock_client.update_deployment.call_args[1]["request"]
    assert req.deployment == types.Deployment(
        name="projects/p/locations/l/apps/A/deployments/dep_id"
    )
    assert list(req.update_mask.paths) == []


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_update_deployment_empty_dict_sends_present_empty_model_settings(
    mock_client_cls: typing.Any, model_settings_types: None
) -> None:
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    deps.update_deployment("dep_id", model_settings={})
    req = mock_client.update_deployment.call_args[1]["request"]
    assert list(req.update_mask.paths) == ["model_settings"]
    assert "model_settings" in req.deployment
    assert req.deployment.model_settings == types.ModelSettings()


@patch("cxas_scrapi.core.apps.AgentServiceClient")
def test_model_settings_unsupported_by_client_library(
    mock_client_cls: typing.Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_deployment(monkeypatch, _DEPLOYMENT_FIELDS)
    mock_client = mock_client_cls.return_value
    deps = Deployments("projects/p/locations/l/apps/A")
    with pytest.raises(NotImplementedError, match="model_settings"):
        deps.create_deployment(
            "dep_id", "my_dep", "v1", model_settings={"model": "m"}
        )
    with pytest.raises(NotImplementedError, match="model_settings"):
        deps.update_deployment("dep_id", model_settings={"model": "m"})
    mock_client.create_deployment.assert_not_called()
    mock_client.update_deployment.assert_not_called()
