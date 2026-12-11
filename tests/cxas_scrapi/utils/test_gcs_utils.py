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
from unittest.mock import Mock, patch

import pytest

from cxas_scrapi.utils.gcs_utils import GCSUtils


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_upload_string_success(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_bucket = Mock()
    mock_blob = Mock()
    mock_client.get_bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob

    gcs = GCSUtils()
    gcs_uri = "gs://test-bucket/reports/report.html"
    content = "<html><body>Test</body></html>"

    res_url = gcs.upload_string(gcs_uri, content)

    mock_client.get_bucket.assert_called_once_with("test-bucket")
    mock_bucket.blob.assert_called_once_with("reports/report.html")
    mock_blob.upload_from_string.assert_called_once_with(
        content, content_type="text/html; charset=utf-8"
    )
    assert "test-bucket/reports/report.html" in res_url


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_upload_string_invalid_scheme(mock_client_cls: typing.Any) -> None:
    gcs = GCSUtils()
    with pytest.raises(ValueError, match="Invalid GCS URI"):
        gcs.upload_string("https://storage.com/file", "content")


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_upload_string_no_path(mock_client_cls: typing.Any) -> None:
    gcs = GCSUtils()
    with pytest.raises(ValueError, match="Invalid GCS URI"):
        gcs.upload_string("gs://bucket", "content")


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_upload_file_calls_upload_from_filename(
    mock_client_cls: typing.Any, tmp_path: typing.Any
) -> None:
    mock_client = mock_client_cls.return_value
    mock_bucket = Mock()
    mock_blob = Mock()
    mock_client.get_bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob

    gcs = GCSUtils()
    f = tmp_path / "x.bin"
    f.write_bytes(b"abc")
    url = gcs.upload_file(
        "gs://bucket/path/x.bin", str(f), content_type="application/octet"
    )
    mock_blob.upload_from_filename.assert_called_once_with(
        str(f), content_type="application/octet"
    )
    assert "bucket/path/x.bin" in url


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_download_blob_returns_bytes(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_bucket = Mock()
    mock_blob = Mock()
    mock_client.bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob
    mock_blob.download_as_bytes.return_value = b"hello"

    gcs = GCSUtils()
    assert gcs.download_blob("gs://b/p") == b"hello"


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_download_string_decodes(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_bucket = Mock()
    mock_blob = Mock()
    mock_client.bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob
    mock_blob.download_as_bytes.return_value = "héllo".encode()

    gcs = GCSUtils()
    assert gcs.download_string("gs://b/p") == "héllo"


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_download_to_file_creates_dirs(
    mock_client_cls: typing.Any, tmp_path: typing.Any
) -> None:
    mock_client = mock_client_cls.return_value
    mock_bucket = Mock()
    mock_blob = Mock()
    mock_client.bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob

    gcs = GCSUtils()
    dest = tmp_path / "nested" / "dir" / "audio.wav"
    out = gcs.download_to_file("gs://b/audio.wav", str(dest))
    mock_blob.download_to_filename.assert_called_once_with(str(dest))
    assert out == str(dest.absolute())


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_exists_returns_bool(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    mock_bucket = Mock()
    mock_blob = Mock()
    mock_client.bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob
    mock_blob.exists.return_value = True

    gcs = GCSUtils()
    assert gcs.exists("gs://b/p") is True
    mock_blob.exists.assert_called_once_with(mock_client)


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_parse_gcs_uri_validation_paths(mock_client_cls: typing.Any) -> None:
    gcs = GCSUtils()
    # Missing `gs://` prefix is always rejected.
    with pytest.raises(ValueError):  # noqa: PT011
        gcs._parse_gcs_uri("not-a-gs-uri")
    # Empty path is rejected by default (object operations need a path)...
    with pytest.raises(ValueError):  # noqa: PT011
        gcs._parse_gcs_uri("gs://bucket/")
    with pytest.raises(ValueError):  # noqa: PT011
        gcs._parse_gcs_uri("gs://bucket")
    # ...but allowed when the caller explicitly opts in (bucket listings).
    assert gcs._parse_gcs_uri("gs://bucket", require_path=False) == (
        "bucket",
        "",
    )
    assert gcs._parse_gcs_uri("gs://bucket/path/x", require_path=False) == (
        "bucket",
        "path/x",
    )
    # Empty input still raises.
    with pytest.raises(ValueError):  # noqa: PT011
        gcs._parse_gcs_uri("")


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_find_first_returns_match(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    blob_a = Mock(name="a")
    blob_a.name = "x/y/conv-1/full-session.wav"
    blob_b = Mock(name="b")
    blob_b.name = "x/y/conv-1/agent-turn-1.wav"
    mock_client.list_blobs.return_value = [blob_b, blob_a]

    gcs = GCSUtils()
    out = gcs.find_first("gs://my-bucket", suffix="/conv-1/full-session.wav")
    assert out == "gs://my-bucket/x/y/conv-1/full-session.wav"


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_find_first_returns_none(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    blob_a = Mock(name="a")
    blob_a.name = "other/file.wav"
    mock_client.list_blobs.return_value = [blob_a]

    gcs = GCSUtils()
    assert gcs.find_first("gs://my-bucket", suffix="/missing.wav") is None


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_list_with_prefix_returns_sorted(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    a, b, c = Mock(), Mock(), Mock()
    a.name = "p/c1/agent-turn-2.wav"
    b.name = "p/c1/agent-turn-1.wav"
    c.name = "p/c1/full-session.wav"
    mock_client.list_blobs.return_value = [a, b, c]

    gcs = GCSUtils()
    out = gcs.list_with_prefix("gs://my-bucket", prefix="p/c1/")
    assert out == [
        "gs://my-bucket/p/c1/agent-turn-1.wav",
        "gs://my-bucket/p/c1/agent-turn-2.wav",
        "gs://my-bucket/p/c1/full-session.wav",
    ]
    mock_client.list_blobs.assert_called_once_with(
        "my-bucket", prefix="p/c1/", max_results=5000
    )


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_list_with_prefix_and_sizes_returns_sorted_pairs(
    mock_client_cls: typing.Any,
) -> None:
    mock_client = mock_client_cls.return_value
    a, b, c = Mock(), Mock(), Mock()
    a.name = "p/c1/agent-turn-2.wav"
    a.size = 16044
    b.name = "p/c1/agent-turn-1.wav"
    b.size = 44
    c.name = "p/c1/METADATA.json"
    c.size = None
    mock_client.list_blobs.return_value = [a, b, c]

    gcs = GCSUtils()
    out = gcs.list_with_prefix_and_sizes("gs://my-bucket", prefix="p/c1/")
    assert out == [
        ("gs://my-bucket/p/c1/METADATA.json", None),
        ("gs://my-bucket/p/c1/agent-turn-1.wav", 44),
        ("gs://my-bucket/p/c1/agent-turn-2.wav", 16044),
    ]
    mock_client.list_blobs.assert_called_once_with(
        "my-bucket", prefix="p/c1/", max_results=5000
    )


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_find_dir_for_conversation(mock_client_cls: typing.Any) -> None:
    mock_client = mock_client_cls.return_value
    a, b = Mock(), Mock()
    a.name = "x/y/wrong/METADATA.json"
    b.name = "p/q/conv-42/METADATA.json"
    mock_client.list_blobs.return_value = [a, b]

    gcs = GCSUtils()
    out = gcs.find_dir_for_conversation(
        "gs://my-bucket", conversation_id="conv-42"
    )
    assert out == "p/q/conv-42/"


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_find_dir_for_conversation_not_found(
    mock_client_cls: typing.Any,
) -> None:
    mock_client = mock_client_cls.return_value
    a = Mock()
    a.name = "p/other/METADATA.json"
    mock_client.list_blobs.return_value = [a]

    gcs = GCSUtils()
    assert (
        gcs.find_dir_for_conversation("gs://b", conversation_id="missing")
        is None
    )


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_find_dir_for_conversation_uses_prefix_hint(
    mock_client_cls: typing.Any,
) -> None:
    """A matching hint short-circuits before any full-bucket scan."""
    mock_client = mock_client_cls.return_value
    hit = Mock()
    hit.name = "proj/us/app/2026-09-17/conv-42/METADATA.json"

    def list_blobs(_bucket: str, **kwargs: typing.Any) -> list[typing.Any]:
        if kwargs.get("prefix") == "proj/us/app/2026-09-17/conv-42/":
            return [hit]
        return []

    mock_client.list_blobs.side_effect = list_blobs

    gcs = GCSUtils()
    out = gcs.find_dir_for_conversation(
        "gs://my-bucket",
        conversation_id="conv-42",
        prefix_hints=["evaluations", "proj/us/app/2026-09-17"],
    )
    assert out == "proj/us/app/2026-09-17/conv-42/"
    # Hints are probed with scoped lists; the unscoped scan never runs.
    assert all(
        kwargs.get("prefix")
        for _, kwargs in mock_client.list_blobs.call_args_list
    )


@patch("cxas_scrapi.utils.gcs_utils.storage.Client")
def test_find_dir_for_conversation_falls_back_to_scan(
    mock_client_cls: typing.Any,
) -> None:
    """Hints that all miss must not suppress the scan."""
    mock_client = mock_client_cls.return_value
    found = Mock()
    found.name = "deep/nested/path/conv-42/METADATA.json"

    def list_blobs(_bucket: str, **kwargs: typing.Any) -> list[typing.Any]:
        return [] if kwargs.get("prefix") else [found]

    mock_client.list_blobs.side_effect = list_blobs

    gcs = GCSUtils()
    out = gcs.find_dir_for_conversation(
        "gs://my-bucket",
        conversation_id="conv-42",
        prefix_hints=["evaluations"],
    )
    assert out == "deep/nested/path/conv-42/"


@pytest.mark.parametrize(
    ("parent", "expected"),
    [
        ("evaluations", "evaluations/c1/"),
        ("/evaluations/", "evaluations/c1/"),
        ("", "c1/"),
    ],
)
def test_conversation_prefix(parent: str, expected: str) -> None:
    assert GCSUtils._conversation_prefix(parent, "c1") == expected
