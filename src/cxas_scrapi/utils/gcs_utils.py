"""Utility class for interacting with Google Cloud Storage."""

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

import contextlib
import os
from typing import Any

from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage

from cxas_scrapi.core.common import Common


class GCSUtils(Common):
    """Utility class for Google Cloud Storage integrations."""

    def __init__(
        self,
        creds_path: str | None = None,
        creds_dict: dict[str, str] | None = None,
        creds: Any = None,
        scope: list[str] | None = None,
    ) -> None:
        """Initializes GCSUtils with common auth logic.

        Args:
            creds_path: Path to service account JSON file.
            creds_dict: Service account credentials as a dictionary.
            creds: Service account credentials object.
            scope: List of scopes for the credentials.
        """
        super().__init__(
            creds_path=creds_path,
            creds_dict=creds_dict,
            creds=creds,
            scope=scope,
        )
        authed_session = None
        if self.creds:
            with contextlib.suppress(Exception):
                authed_session = AuthorizedSession(self.creds)

        client_kwargs: dict[str, Any] = {
            "credentials": self.creds,
            "project": self.project_id,
            "client_info": self.client_info,
        }
        if authed_session is not None:
            client_kwargs["_http"] = authed_session

        self.client = storage.Client(**client_kwargs)

    def upload_string(
        self,
        gcs_uri: str,
        content: str,
        content_type: str = "text/html; charset=utf-8",
        cache_control: str | None = None,
    ) -> str:
        """Uploads a string to a GCS URI and returns the mtls URL.

        Args:
            gcs_uri: The full GCS URI (e.g., gs://bucket/path/to/file).
            content: The string content to upload.
            content_type: The MIME type of the content.
            cache_control: Optional Cache-Control header value for the blob.

        Returns:
            The authenticated URL for the uploaded file.

        Raises:
            ValueError: If the GCS URI is invalid.
        """
        bucket_name, blob_path = self._parse_gcs_uri(gcs_uri)
        bucket = self.client.get_bucket(bucket_name)
        blob = bucket.blob(blob_path)
        if cache_control is not None:
            blob.cache_control = cache_control
        blob.upload_from_string(content, content_type=content_type)

        return (
            f"https://storage.mtls.cloud.google.com/{bucket_name}/{blob_path}"
        )

    def upload_file(
        self,
        gcs_uri: str,
        local_path: str,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> str:
        """Uploads a local file to a GCS URI and returns the mtls URL."""
        bucket_name, blob_path = self._parse_gcs_uri(gcs_uri)
        bucket = self.client.get_bucket(bucket_name)
        blob = bucket.blob(blob_path)
        if cache_control is not None:
            blob.cache_control = cache_control
        blob.upload_from_filename(local_path, content_type=content_type)
        return (
            f"https://storage.mtls.cloud.google.com/{bucket_name}/{blob_path}"
        )

    def download_blob(self, gcs_uri: str) -> bytes:
        """Downloads a blob from GCS and returns its raw bytes."""
        bucket_name, blob_path = self._parse_gcs_uri(gcs_uri)
        bucket = self.client.bucket(bucket_name)
        blob = bucket.blob(blob_path)
        return blob.download_as_bytes()

    def download_string(self, gcs_uri: str, encoding: str = "utf-8") -> str:
        """Downloads a blob from GCS and decodes it as text."""
        return self.download_blob(gcs_uri).decode(encoding)

    def download_to_file(self, gcs_uri: str, dest_path: str) -> str:
        """Downloads a blob from GCS to a local file path.

        Creates parent directories as needed. Returns the absolute dest path.
        """
        bucket_name, blob_path = self._parse_gcs_uri(gcs_uri)
        bucket = self.client.bucket(bucket_name)
        blob = bucket.blob(blob_path)
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        blob.download_to_filename(dest_path)
        return os.path.abspath(dest_path)

    def exists(self, gcs_uri: str) -> bool:
        """Returns True if the GCS object exists."""
        bucket_name, blob_path = self._parse_gcs_uri(gcs_uri)
        bucket = self.client.bucket(bucket_name)
        return bucket.blob(blob_path).exists(self.client)

    def find_first(
        self,
        gcs_bucket_uri: str,
        suffix: str,
        max_results: int = 5000,
    ) -> str | None:
        """Lists the bucket and returns the first object whose name ends with
        `suffix` (a fragment like `{conversation_id}/full-session.wav`).
        Returns the full `gs://...` URI or None.
        """
        bucket_name, _ = self._parse_gcs_uri(gcs_bucket_uri, require_path=False)
        for blob in self.client.list_blobs(
            bucket_name, max_results=max_results
        ):
            if blob.name.endswith(suffix):
                return f"gs://{bucket_name}/{blob.name}"
        return None

    def list_with_prefix_and_sizes(
        self,
        gcs_bucket_uri: str,
        prefix: str,
        max_results: int = 5000,
    ) -> list[tuple[str, int | None]]:
        """Lists objects under `prefix` as sorted `(gs://uri, size)` pairs."""
        bucket_name, _ = self._parse_gcs_uri(gcs_bucket_uri, require_path=False)
        blobs = self.client.list_blobs(
            bucket_name, prefix=prefix, max_results=max_results
        )
        entries: list[tuple[str, int | None]] = []
        for blob in blobs:
            raw_size = getattr(blob, "size", None)
            size = (
                raw_size
                if isinstance(raw_size, int) and not isinstance(raw_size, bool)
                else None
            )
            entries.append((f"gs://{bucket_name}/{blob.name}", size))
        entries.sort(key=lambda item: item[0])
        return entries

    def list_with_prefix(
        self,
        gcs_bucket_uri: str,
        prefix: str,
        max_results: int = 5000,
    ) -> list[str]:
        """Lists all objects in a bucket whose name starts with `prefix`.

        Returns a sorted list of full `gs://bucket/path` URIs.
        """
        return [
            uri
            for uri, _ in self.list_with_prefix_and_sizes(
                gcs_bucket_uri, prefix=prefix, max_results=max_results
            )
        ]

    def find_dir_for_conversation(
        self,
        gcs_bucket_uri: str,
        conversation_id: str,
        marker_filename: str = "METADATA.json",
        max_results: int = 5000,
        prefix_hints: list[str] | None = None,
    ) -> str | None:
        """Locates the GCS "directory" prefix that holds a conversation's
        recordings. Returns the prefix (everything up to and including
        `{conversation_id}/`) or None.

        When `prefix_hints` is supplied, each hint is treated as the *parent*
        of the conversation directory and probed directly with a scoped list
        (e.g. hint `"evaluations"` probes `evaluations/{conversation_id}/`).
        This is the fast path and should be preferred.

        Without hints, the bucket is scanned for an object whose path matches
        `*/{conversation_id}/{marker_filename}`. That scan stops after
        `max_results` objects, so on a large bucket it can return None for a
        conversation that does exist — pass `prefix_hints` to avoid it.
        """
        bucket_name, _ = self._parse_gcs_uri(gcs_bucket_uri, require_path=False)

        for hint in prefix_hints or []:
            prefix = self._conversation_prefix(hint, conversation_id)
            found = next(
                iter(
                    self.client.list_blobs(
                        bucket_name, prefix=prefix, max_results=1
                    )
                ),
                None,
            )
            if found is not None:
                return prefix

        suffix = f"/{conversation_id}/{marker_filename}"
        for blob in self.client.list_blobs(
            bucket_name, max_results=max_results
        ):
            if blob.name.endswith(suffix):
                # Trim off the marker filename, keep the trailing slash.
                return blob.name[: -len(marker_filename)]
        return None

    @staticmethod
    def _conversation_prefix(parent: str, conversation_id: str) -> str:
        """Joins a parent prefix and a conversation id into a directory
        prefix, tolerating leading/trailing slashes on the parent.
        """
        parent = (parent or "").strip("/")
        if not parent:
            return f"{conversation_id}/"
        return f"{parent}/{conversation_id}/"

    @staticmethod
    def _parse_gcs_uri(
        gcs_uri: str, *, require_path: bool = True
    ) -> tuple[str, str]:
        """Splits a `gs://bucket[/path...]` URI into `(bucket, blob_path)`.

        Always requires the `gs://` prefix and a non-empty bucket. By
        default also requires a non-empty object path (for upload/download).
        Pass `require_path=False` for bucket-level operations (listing).
        """
        if not gcs_uri or not gcs_uri.startswith("gs://"):
            raise ValueError(f"Invalid GCS URI: {gcs_uri!r}")
        parts = gcs_uri[5:].split("/", 1)
        bucket = parts[0]
        if not bucket:
            raise ValueError(f"Invalid GCS URI: {gcs_uri!r}")
        path = parts[1] if len(parts) == 2 else ""
        if require_path and not path:
            raise ValueError(f"Invalid GCS URI: {gcs_uri!r}")
        return bucket, path
