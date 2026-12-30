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

"""Public `Traces` API for the `cxas trace` CLI surface.

Composes existing pieces (`ConversationHistory`, `Sessions`, `LatencyParser`,
`GeminiGenerate`, `GCSUtils`) with new helpers (`AppConfig`, `TraceConfig`,
`CloudLogsClient`, `trace_report` formatters) into one orchestration class
analogous to `ConversationHistory` and `Sessions`.

Methods are intentionally small and composable so they can also be called from
notebooks / SDK consumers, not only from the CLI.
"""

# `Traces.list` shadows the built-in `list` inside the class body, so we defer
# all annotation evaluation to keep `list[...]` parsing as a generic.
from __future__ import annotations

import datetime
import difflib
import json
import logging
import os
import re
import subprocess
import threading
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

from google import genai
from google.cloud import bigquery

from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.common import Common
from cxas_scrapi.core.conversation_history import ConversationHistory
from cxas_scrapi.core.sessions import Modality, Sessions
from cxas_scrapi.utils.gcs_utils import GCSUtils
from cxas_scrapi.utils.gemini import GeminiGenerate
from cxas_scrapi.utils.tracing import trace_report
from cxas_scrapi.utils.tracing.app_config import AppConfig
from cxas_scrapi.utils.tracing.audio_analysis import (
    ANALYSIS_REGISTRY,
    AudioAnalysis,
    ScorecardAudioAnalysis,
    filter_nonempty_wav_entries,
    load_audio_questions,
)
from cxas_scrapi.utils.tracing.audio_drift import (
    describe as _drift_describe,
)
from cxas_scrapi.utils.tracing.audio_drift import (
    fetch_tts_spans,
    flag_drift,
    join_spans,
)
from cxas_scrapi.utils.tracing.audio_metrics import (
    measure_call,
    require_audio_metrics_deps,
    try_render_join_steps,
)
from cxas_scrapi.utils.tracing.audio_transcription import (
    DEFAULT_TRANSCRIPTION_MODEL,
    AudioTranscriber,
    calculate_wer,
    contains_non_english,
    normalize_text,
)
from cxas_scrapi.utils.tracing.cloud_logging import CloudLogsClient
from cxas_scrapi.utils.tracing.trace_config import TraceConfig

logger = logging.getLogger(__name__)
_GCS_UTILS_CLS = GCSUtils
_LAZY_INIT_LOCK = threading.Lock()


def _is_permanent_remote_bucket_error(exc: Exception) -> bool:
    return isinstance(exc, PermissionError) or type(exc).__name__ in {
        "PermissionDenied",
        "Unauthenticated",
        "NotFound",
        "Forbidden",
    }


REPROCESSED_TRANSCRIPTS_SCHEMA = [
    bigquery.SchemaField("conversation_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("turn_index", "INT64", mode="REQUIRED"),
    bigquery.SchemaField("audio_uri", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("original_transcript", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("updated_transcript", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("wer", "FLOAT64", mode="NULLABLE"),
    bigquery.SchemaField("substitutions", "INT64", mode="NULLABLE"),
    bigquery.SchemaField("deletions", "INT64", mode="NULLABLE"),
    bigquery.SchemaField("insertions", "INT64", mode="NULLABLE"),
    bigquery.SchemaField("hits", "INT64", mode="NULLABLE"),
    bigquery.SchemaField("is_non_english", "BOOL", mode="NULLABLE"),
    bigquery.SchemaField("model", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("reprocessed_at", "TIMESTAMP", mode="NULLABLE"),
]


def resolve_audio_analyses(
    trace_config: TraceConfig,
    *,
    trace_config_path: str | None = None,
    questions_path: str | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> dict[str, AudioAnalysis]:
    """Merges built-in analyses, custom files, and config metrics."""
    registry: dict[str, AudioAnalysis] = dict(ANALYSIS_REGISTRY)

    cfg_questions_file: str | None = None
    if questions_path:
        cfg_questions_file = questions_path
    elif trace_config.audio.questions_file:
        cleaned = trace_config.audio.questions_file.strip()
        if cleaned:
            if trace_config_path:
                sibling = Path(trace_config_path).parent / cleaned
                cfg_questions_file = (
                    str(sibling) if sibling.is_file() else cleaned
                )
            else:
                cfg_questions_file = cleaned
    if cfg_questions_file:
        registry.update(load_audio_questions(cfg_questions_file))

    if questions:
        for q in questions:
            analysis = ScorecardAudioAnalysis.from_question(q)
            registry[str(analysis.name)] = analysis

    for name, override in trace_config.gemini.audio_metrics.items():
        override_dict = override.to_question_dict(name)
        if name in registry:
            existing = registry[name]
            if isinstance(existing, ScorecardAudioAnalysis):
                merged_q = {**existing.to_question_dict(), **override_dict}
                registry[name] = ScorecardAudioAnalysis.from_question(merged_q)
            else:
                merged_q = {
                    "abbreviation": str(existing.name),
                    "prompt": existing.prompt,
                    **override_dict,
                }
                registry[name] = ScorecardAudioAnalysis(
                    question=merged_q,
                    fallback_filter=existing.filter_files,
                )
        else:
            registry[name] = ScorecardAudioAnalysis.from_question(override_dict)

    return registry


class Traces(Common):
    """Orchestrates listing, fetching, enriching and analyzing conversations.

    Construction is cheap: it loads the trace config and (optionally) the
    pulled-app config, and instantiates a `ConversationHistory` client. The
    heavier clients (Cloud Logging, Gemini, GCS) are lazily created on first
    use so a `cxas trace list` call does not require any of those packages
    to be reachable.
    """

    def __init__(
        self,
        app_name: str,
        app_dir: str = ".",
        env_file: str | None = None,
        environment: str | None = None,
        trace_config_path: str | None = None,
        creds_path: str | None = None,
        creds_dict: dict[str, str] | None = None,
        creds: Any = None,
        scope: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            creds_path=creds_path,
            creds_dict=creds_dict,
            creds=creds,
            scope=scope,
            app_name=app_name,
            **kwargs,
        )
        self._remote_audio_buckets_cache: (
            tuple[str | None, str | None] | None
        ) = None
        self._cache_lock = threading.Lock()
        self._gcs_local = threading.local()
        self._gemini_cache: dict[
            tuple[Any, str | None, str], tuple[Any, GeminiGenerate]
        ] = {}
        self._audio_executor: ThreadPoolExecutor | None = None
        self._last_listed_audio_files: dict[str, list[str]] = {}
        self.history = ConversationHistory(
            app_name=app_name,
            creds_path=creds_path,
            creds_dict=creds_dict,
            creds=creds,
            scope=scope,
            **kwargs,
        )
        self.trace_config = TraceConfig.load(trace_config_path)
        self._trace_config_path: str | None = (
            trace_config_path or TraceConfig._pick_path(None)
        )
        # AppConfig is optional — `cxas trace list` works without a pulled app.
        self.app_config: AppConfig | None
        try:
            self.app_config = AppConfig.load(
                app_dir=app_dir,
                env_file=env_file,
                environment=environment,
            )
        except FileNotFoundError as e:
            logger.info(
                f"No local app.json found ({e}); audio/log discovery will "
                f"depend on `--bucket-override` / `trace.yaml` settings only."
            )
            self.app_config = None

    # -------------------------- listing & fetching --------------------------

    def list(
        self,
        time_filter: str | None = "7d",
        source_filter: str | None = None,
        channel_filter: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Lists conversations as summary dicts ready for rendering."""
        convs = self.history.list_conversations(
            time_filter=time_filter,
            source_filter=source_filter,
        )
        return self._rows_from_convs(
            convs, channel_filter=channel_filter, limit=limit
        )

    def _rows_from_convs(
        self,
        convs: list[Any],
        channel_filter: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Shapes raw conversation protos into summary dicts.

        Applies the client-side `channel_filter` (over `input_types`) and
        `limit` shared by `list()` and `search()`.
        """
        rows: list[dict[str, Any]] = []
        for c in convs:
            normalized_channel = trace_report._channel_label(
                getattr(c, "input_types", []) or []
            )
            if channel_filter and normalized_channel != channel_filter.upper():
                continue
            source_str = _enum_name(getattr(c, "source", None))
            rows.append(
                {
                    "id": c.name.split("/")[-1],
                    "name": c.name,
                    "source": source_str,
                    "channel": normalized_channel,
                    "start_time": _ts_iso(getattr(c, "start_time", None)),
                    "end_time": _ts_iso(getattr(c, "end_time", None)),
                    "ces_url": self.console_url(
                        c.name.split("/")[-1], source=source_str
                    ),
                }
            )
            if limit and len(rows) >= limit:
                break
        return rows

    def search(
        self,
        query: str,
        match: str = "phrase",
        time_filter: str | None = None,
        sources: list[str] | None = None,
        source_filter: str | None = None,
        channel_filter: str | None = None,
        limit: int | None = None,
        page_size: int | None = None,
        id_match: bool = True,
        with_snippets: bool = False,
        max_workers: int = 8,
    ) -> list[dict[str, Any]]:
        """Searches conversations by transcript content, like the console UI.

        Builds an AIP-160 filter using the server-side
        `ces_transcript.search("...")` function (matching the CES console
        search box) and lists the conversations that match.

        Args:
            query: The text to search for.
            match: How a multi-word query is matched: 'phrase' (one
                contiguous `search()` call, the UI default), 'all' (every
                word must appear, ANDed) or 'any' (any word, ORed).
            time_filter: Optional relative time filter (e.g. '7d'). Defaults
                to None (all time), like the UI.
            sources: Optional list of sources (repeated field). Defaults to
                None (all sources).
            source_filter: Optional single source (used only if `sources` is
                not set).
            channel_filter: Optional client-side channel filter.
            limit: Optional client-side cap on returned rows.
            page_size: Optional server-side page size hint.
            id_match: When True (default), also matches on an exact
                `customer_conversation_id` equal to `query`, like the UI.
            with_snippets: When True, fetches each matched conversation and
                attaches a `snippets` list showing where the terms matched.
            max_workers: Thread pool size used when fetching snippets.

        Returns:
            A list of conversation summary dicts (as in `list()`), optionally
            with an added `snippets` key per row.
        """
        search_filter = _build_search_filter(
            query, match=match, id_match=id_match
        )
        convs = self.history.list_conversations(
            time_filter=time_filter,
            source_filter=source_filter,
            extra_filter=search_filter,
            sources=sources,
            page_size=page_size,
        )
        rows = self._rows_from_convs(
            convs, channel_filter=channel_filter, limit=limit
        )

        if with_snippets and rows:
            terms = _query_terms(query, match)
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futures = {
                    ex.submit(self.get_normalized, r["id"]): r for r in rows
                }
                for fut in as_completed(futures):
                    row = futures[fut]
                    try:
                        normalized = fut.result()
                        row["snippets"] = _extract_snippets(normalized, terms)
                    except Exception as e:
                        logger.warning(
                            f"Failed to fetch snippets for {row['id']}: {e}"
                        )
                        row["snippets"] = []
        return rows

    def get_normalized(self, conversation_id: str) -> dict[str, Any]:
        """Fetches and normalizes a single conversation."""
        conv = self.history.get_conversation(conversation_id)
        return trace_report.normalize(conv)

    # ----------------------------- reporting --------------------------------

    def get_report(
        self,
        conversation_id: str,
        fmt: str = "json",
        with_logs: bool = False,
        log_level: str | None = None,
        with_audio: bool = False,
        with_analysis: bool = False,
        with_triage: bool = False,
        include_raw: bool = False,
    ) -> str:
        """Builds a single trace report in the requested format."""
        normalized = self.get_normalized(conversation_id)
        extras: dict[str, Any] = {}
        audio_local_path: str | None = None

        if with_logs:
            cloud_default = self.trace_config.cloud_logging.default_level
            extras["Cloud Logs"] = self.get_logs(
                conversation_id,
                level=log_level or cloud_default,
                normalized=normalized,
            )
        if with_audio:
            try:
                audio_local_path = self.download_audio(
                    conversation_id, normalized=normalized
                )
                extras["Audio"] = (
                    f"Saved to: {audio_local_path}"
                    if audio_local_path
                    else "No audio available."
                )
            except Exception as e:
                extras["Audio"] = f"Download failed: {e}"
        if with_analysis:
            extras["Audio Analysis"] = self.analyze_audio(
                conversation_id,
                normalized=normalized,
                audio_local_path=audio_local_path,
            )
        if with_triage:
            extras["Transcript Triage"] = self.triage(
                conversation_id, normalized=normalized
            )

        source_str = normalized.get("source")
        url = self.console_url(conversation_id, source=source_str)
        if fmt == "json":
            return trace_report.to_json(
                normalized, include_raw=include_raw, extras=extras
            )
        if fmt in ("md", "markdown"):
            return trace_report.to_markdown(
                normalized,
                console_url=url,
                extras=extras,
                include_raw=include_raw,
            )
        if fmt == "text":
            return trace_report.to_text(normalized, extras=extras)
        if fmt == "html":
            return trace_report.to_html(
                normalized,
                console_url=url,
                extras=extras,
                audio_path=audio_local_path,
                include_raw=include_raw,
            )
        raise ValueError(f"Unknown format: {fmt}")

    # ----------------------------- cloud logs -------------------------------

    def get_logs(
        self,
        conversation_id: str,
        level: str = "WARNING",
        normalized: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | str:
        """Fetches Cloud Logging entries for a conversation."""
        if self.app_config and not self.app_config.cloud_logging_enabled():
            msg = (
                "Cloud Logging is not enabled in app.json "
                "(loggingSettings.cloudLoggingSettings.enableCloudLogging=false)."
            )
            logger.warning(msg)
            return msg

        if not self.project_id:
            return "Cannot fetch logs: project ID is unknown."

        client = CloudLogsClient(
            project_id=self.project_id,
            filter_template=self.trace_config.cloud_logging.filter_template,
            time_padding_seconds=(
                self.trace_config.cloud_logging.time_padding_seconds
            ),
            credentials=self.creds,
        )
        normalized = normalized or self.get_normalized(conversation_id)
        start = _parse_iso(normalized.get("start_time"))
        end = _parse_iso(normalized.get("end_time"))
        return client.fetch(
            conversation_id=conversation_id,
            start_time=start,
            end_time=end,
            level=level,
        )

    # ------------------------------- audio ----------------------------------

    def _get_gcs_utils(self) -> GCSUtils:
        local = self.__dict__.get("_gcs_local")
        if local is None:
            with _LAZY_INIT_LOCK:
                local = self.__dict__.setdefault(
                    "_gcs_local", threading.local()
                )
        cached = getattr(local, "gcs_cache", None)
        if (
            cached is not None
            and cached[0] is GCSUtils
            and cached[1] is self.creds
        ):
            return cached[2]
        gcs = GCSUtils(creds=self.creds)
        local.gcs_cache = (GCSUtils, self.creds, gcs)
        return gcs

    def _get_gemini_client(self, effective_model: str) -> GeminiGenerate:
        cache = self.__dict__.get("_gemini_cache")
        lock = self.__dict__.get("_cache_lock")
        if cache is None or lock is None:
            with _LAZY_INIT_LOCK:
                cache = self.__dict__.setdefault("_gemini_cache", {})
                lock = self.__dict__.setdefault("_cache_lock", threading.Lock())
        key = (GeminiGenerate, self.project_id, effective_model)
        cached = cache.get(key)
        if cached is not None and cached[0] is self.creds:
            return cached[1]
        with lock:
            cached = cache.get(key)
            if cached is not None and cached[0] is self.creds:
                return cached[1]
            gem = GeminiGenerate(
                project_id=self.project_id,
                credentials=self.creds,
                model_name=effective_model,
            )
            cache[key] = (self.creds, gem)
            return gem

    def _get_remote_audio_buckets(self) -> tuple[str | None, str | None]:
        """Resolves (live_bucket, eval_bucket) from remote logging settings."""
        cached = self.__dict__.get("_remote_audio_buckets_cache")
        if cached is not None:
            return cached
        lock = self.__dict__.get("_cache_lock")
        if lock is None:
            with _LAZY_INIT_LOCK:
                lock = self.__dict__.setdefault("_cache_lock", threading.Lock())
        with lock:
            cached = self.__dict__.get("_remote_audio_buckets_cache")
            if cached is not None:
                return cached
            if not self.app_name or not self.project_id or not self.location:
                self._remote_audio_buckets_cache = (None, None)
                return self._remote_audio_buckets_cache
            live_bucket: str | None = None
            eval_bucket: str | None = None
            try:
                apps = Apps(
                    project_id=self.project_id,
                    location=self.location,
                    creds=self.creds,
                )
                app = apps.get_app(self.app_name)
                logging_settings = getattr(app, "logging_settings", None)
                if logging_settings:
                    audio_config = getattr(
                        logging_settings, "audio_recording_config", None
                    )
                    if audio_config:
                        bucket = getattr(audio_config, "gcs_bucket", None)
                        if isinstance(bucket, str) and bucket.startswith(
                            "gs://"
                        ):
                            live_bucket = bucket
                    eval_audio_config = getattr(
                        logging_settings,
                        "evaluation_audio_recording_config",
                        None,
                    )
                    if eval_audio_config:
                        eb = getattr(eval_audio_config, "gcs_bucket", None)
                        if isinstance(eb, str) and eb.startswith("gs://"):
                            eval_bucket = eb
            except Exception as e:
                logger.debug("Failed to fetch remote app audio bucket: %s", e)
                if _is_permanent_remote_bucket_error(e):
                    self._remote_audio_buckets_cache = (None, None)
                return (None, None)
            self._remote_audio_buckets_cache = (live_bucket, eval_bucket)
            return self._remote_audio_buckets_cache

    def _get_remote_audio_bucket(self) -> str | None:
        """Resolves audio bucket from remote App logging settings if needed."""
        live_bucket, eval_bucket = self._get_remote_audio_buckets()
        return live_bucket or eval_bucket

    def _iter_candidate_audio_buckets(
        self,
        *,
        prefer_eval: bool = False,
    ) -> Iterator[str]:
        """Yields ordered, deduplicated candidate GCS audio buckets lazily."""
        if self.trace_config.audio.bucket_override:
            yield self.trace_config.audio.bucket_override
            return

        local_live = self.app_config.audio_bucket() if self.app_config else None
        local_eval = (
            self.app_config.evaluation_audio_bucket()
            if self.app_config
            else None
        )

        seen: set[str] = set()
        if (local_live or local_eval) and not (prefer_eval and not local_eval):
            local_order = (
                (local_eval, local_live)
                if prefer_eval
                else (local_live, local_eval)
            )
            for bucket in local_order:
                if bucket and bucket not in seen:
                    seen.add(bucket)
                    yield bucket

        if local_live and local_eval:
            return

        remote_live, remote_eval = self._get_remote_audio_buckets()
        fallback_order = (
            (remote_eval, local_eval, local_live, remote_live)
            if prefer_eval
            else (local_live, remote_live, local_eval, remote_eval)
        )
        for bucket in fallback_order:
            if bucket and bucket not in seen:
                seen.add(bucket)
                yield bucket

    def _get_audio_bucket(
        self,
        *,
        prefer_eval: bool = False,
    ) -> str | None:
        """Resolves the primary audio recording GCS bucket.

        Order of precedence:
          1. `audio.bucket_override` (from `trace.yaml`)
          2. Local `app.json` (`audioRecordingConfig.gcsBucket` and
             `evaluationAudioRecordingConfig.gcsBucket`, ordered by
             `prefer_eval`)
          3. Remote app `loggingSettings` (`audio_recording_config.gcs_bucket`
             and `evaluation_audio_recording_config.gcs_bucket`, ordered by
             `prefer_eval`)

        Args:
            prefer_eval: When True, prefer `evaluationAudioRecordingConfig`
                before `audioRecordingConfig` if both buckets are configured.

        Returns:
            The resolved `gs://...` bucket URI, or `None` when neither
            `audio.bucket_override`, local `app.json`, nor remote
            `loggingSettings` defines a recording bucket.
        """
        return next(
            self._iter_candidate_audio_buckets(prefer_eval=prefer_eval), None
        )

    def _get_remote_bigquery_export_settings(self) -> dict[str, Any] | None:
        """Resolves BigQuery export settings from remote App logging
        settings.
        """
        if not self.app_name or not self.project_id or not self.location:
            return None
        try:
            apps = Apps(
                project_id=self.project_id,
                location=self.location,
                creds=self.creds,
            )
            app = apps.get_app(self.app_name)
            logging_settings = getattr(app, "logging_settings", None)
            if logging_settings:
                bq_settings = getattr(
                    logging_settings, "bigquery_export_settings", None
                )
                if bq_settings:
                    dataset = getattr(bq_settings, "dataset", None)
                    if isinstance(dataset, str) and dataset:
                        proj = getattr(bq_settings, "project", None)
                        return {
                            "enabled": bool(
                                getattr(bq_settings, "enabled", False)
                            ),
                            "project": (
                                proj
                                if isinstance(proj, str) and proj
                                else self.project_id
                            ),
                            "dataset": dataset,
                            "table": (self.app_name or "").split("/")[-1],
                        }
        except Exception as e:
            logger.debug(f"Failed to fetch remote app BQ settings: {e}")
        return None

    def _format_audio_uri(self, bucket: str, conversation_id: str) -> str:
        """Formats a candidate recording URI from `audio.uri_pattern`."""
        return self.trace_config.audio.uri_pattern.format(
            bucket=bucket.rstrip("/"),
            project=self.project_id or "",
            location=self.location or "",
            app=(self.app_name or "").split("/")[-1],
            conversation_id=conversation_id,
        )

    def resolve_audio_uri(
        self,
        conversation_id: str,
        normalized: dict[str, Any] | None = None,
    ) -> str | None:
        """Resolves the GCS URI for a conversation's audio recording.

        Order:
          1. Read directly from a chunk on the conversation proto if any
             carries an `audioUri` (per-turn audio playback URIs sometimes
             appear in `payload` chunks).
          2. `audio.bucket_override` (from `trace.yaml`) or
             `app.loggingSettings.audioRecordingConfig.gcsBucket`
             (from `app.json` or remote App) formatted via `audio.uri_pattern`.
          3. If `audio.search_bucket` is enabled and the simple URI does
             not exist, list the bucket and return the first object whose
             name ends with `/{conversation_id}/{search_filename}`.
        """
        normalized = normalized or self.get_normalized(conversation_id)
        for entry in normalized.get("entries", []):
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if isinstance(payload, dict) and payload.get("audioUri"):
                return payload["audioUri"]

        prefer_eval = normalized.get("source") == "EVAL"
        if not self.trace_config.audio.search_bucket:
            bucket = self._get_audio_bucket(prefer_eval=prefer_eval)
            if not bucket:
                return None
            return self._format_audio_uri(bucket, conversation_id)

        gcs: GCSUtils | None = None
        suffix = f"/{conversation_id}/{self.trace_config.audio.search_filename}"
        for bucket in self._iter_candidate_audio_buckets(
            prefer_eval=prefer_eval
        ):
            if gcs is None:
                gcs = self._get_gcs_utils()
            candidate = self._format_audio_uri(bucket, conversation_id)
            try:
                if gcs.exists(candidate):
                    return candidate
            except Exception as exc:
                logger.debug(
                    "GCS exists check failed for %s: %s", candidate, exc
                )
            try:
                found = gcs.find_first(bucket, suffix=suffix)
            except Exception as exc:
                logger.debug("GCS bucket search failed for %s: %s", bucket, exc)
                continue
            if found:
                logger.info("Resolved audio via bucket search: %s", found)
                return found
        return None

    def download_audio(
        self,
        conversation_id: str,
        dest_dir: str | None = None,
        normalized: dict[str, Any] | None = None,
    ) -> str | None:
        """Downloads audio to disk and returns the local path."""
        gcs_uri = self.resolve_audio_uri(conversation_id, normalized=normalized)
        if not gcs_uri:
            logger.warning(
                "No audio URI could be resolved. Set "
                "`loggingSettings.audioRecordingConfig.gcsBucket` or "
                "`loggingSettings.evaluationAudioRecordingConfig.gcsBucket` "
                "in app.json, or `audio.bucket_override` in .cxas/trace.yaml."
            )
            return None

        gcs = self._get_gcs_utils()
        dest_dir = dest_dir or self.trace_config.audio.download_dir
        os.makedirs(dest_dir, exist_ok=True)
        ext = os.path.splitext(gcs_uri)[1] or ".wav"
        dest_path = os.path.join(dest_dir, f"{conversation_id}{ext}")
        return gcs.download_to_file(gcs_uri, dest_path)

    def _recording_prefix_hints(
        self, when: datetime.datetime | str | None = None
    ) -> list[str]:
        """Candidate *parent* prefixes for a conversation's recording dir.

        Two layouts coexist in the same bucket:

            evaluations/<conversation_id>/...
            <project>/<location>/<app>/<YYYY-MM-DD>/<conversation_id>/...

        The date segment is the recorder's local date rather than UTC, so a
        conversation recorded just after midnight UTC lands under the previous
        day. Candidates therefore bracket `when` by a day on either side.
        """
        hints = ["evaluations"]
        app_id = (self.app_name or "").split("/")[-1]
        if not (self.project_id and self.location and app_id):
            return hints

        if isinstance(when, str):
            try:
                when = datetime.datetime.fromisoformat(
                    when.replace("Z", "+00:00")
                )
            except ValueError:
                when = None
        base = (when or datetime.datetime.now(datetime.timezone.utc)).date()

        for delta in (0, -1, 1):
            day = base + datetime.timedelta(days=delta)
            hints.append(
                f"{self.project_id}/{self.location}/{app_id}/{day.isoformat()}"
            )
        return hints

    def list_audio_files(
        self,
        conversation_id: str,
        start_time: datetime.datetime | str | None = None,
        *,
        prefer_eval: bool = False,
        infer_context: bool = False,
    ) -> list[str]:
        """Returns GCS URIs for all audio files recorded for a conversation.

        Conversations are stored as a directory of files
        (`METADATA.json`, `full-session.wav`, `agent-turn-N.wav`,
        `user-turn-N.wav`); this method discovers the directory in the
        configured audio buckets, then lists everything under that prefix.

        Args:
            conversation_id: The conversation ID.
            start_time: When the conversation started, if known. Recording
                directories are partitioned by date, so supplying this makes
                discovery a direct lookup instead of a guess around today.
            prefer_eval: When True, probe `evaluationAudioRecordingConfig`
                before `audioRecordingConfig` if both buckets are set.
            infer_context: When True, best-effort fetches the conversation
                metadata so `start_time` and `prefer_eval` reflect the stored
                conversation record.
        """
        if infer_context:
            try:
                norm = self.get_normalized(conversation_id)
                if start_time is None:
                    start_time = norm.get("start_time")
                if not prefer_eval and norm.get("source") == "EVAL":
                    prefer_eval = True
            except Exception as exc:
                logger.debug(
                    "Could not infer conversation metadata for %s: %s",
                    conversation_id,
                    exc,
                )

        gcs: GCSUtils | None = None
        hints: list[str] | None = None
        for bucket in self._iter_candidate_audio_buckets(
            prefer_eval=prefer_eval
        ):
            if gcs is None:
                gcs = self._get_gcs_utils()
            if hints is None:
                hints = self._recording_prefix_hints(start_time)
            try:
                prefix = gcs.find_dir_for_conversation(
                    bucket,
                    conversation_id=conversation_id,
                    prefix_hints=hints,
                )
                if prefix:
                    if (
                        isinstance(gcs, _GCS_UTILS_CLS)
                        and getattr(type(gcs), "list_with_prefix", None)
                        is _GCS_UTILS_CLS.list_with_prefix
                        and "list_with_prefix" not in vars(gcs)
                    ):
                        entries = gcs.list_with_prefix_and_sizes(
                            bucket, prefix=prefix
                        )
                        files = filter_nonempty_wav_entries(entries)
                    else:
                        files = gcs.list_with_prefix(bucket, prefix=prefix)
                    if files:
                        self._last_listed_audio_files[conversation_id] = list(
                            files
                        )
                        return files
            except Exception as exc:
                logger.debug("GCS audio listing failed for %s: %s", bucket, exc)
        return []

    def _turn_audio_uris(
        self,
        conversation_id: str,
        role: str,
        start_time: datetime.datetime | str | None = None,
        *,
        prefer_eval: bool = False,
    ) -> dict[int, str]:
        """Maps `{turn_number: gcs_uri}` for one role's per-turn recordings.

        Turn numbers come from the `<role>-turn-<N>.wav` filenames and are
        **1-based**, matching the platform's own numbering: `<role>-turn-N`
        corresponds to conversation turn `N - 1`.
        """
        files = self.list_audio_files(
            conversation_id,
            start_time=start_time,
            prefer_eval=prefer_eval,
        )
        pattern = re.compile(rf"{re.escape(role)}-turn-(\d+)\.wav$")
        audio_map: dict[int, str] = {}
        for f in files:
            match = pattern.search(f.split("/")[-1])
            if match:
                audio_map[int(match.group(1))] = f
        return dict(sorted(audio_map.items()))

    def get_user_audio_uris(
        self,
        conversation_id: str,
        start_time: datetime.datetime | str | None = None,
        *,
        prefer_eval: bool = False,
    ) -> dict[int, str]:
        """Returns a mapping of {turn_index: gcs_uri} for user turn recordings.

        Discovers audio files for the given conversation and extracts the
        turn number from filenames matching `user-turn-<N>.wav`.

        Args:
            conversation_id: The conversation ID.
            start_time: When the conversation started, if known; speeds up
                recording-directory discovery.
            prefer_eval: When True, probe `evaluationAudioRecordingConfig`
                before `audioRecordingConfig`.

        Returns:
            Dict mapping integer turn_index to GCS URI.
        """
        return self._turn_audio_uris(
            conversation_id,
            "user",
            start_time=start_time,
            prefer_eval=prefer_eval,
        )

    def get_agent_audio_uris(
        self,
        conversation_id: str,
        start_time: datetime.datetime | str | None = None,
        *,
        prefer_eval: bool = False,
    ) -> dict[int, str]:
        """Returns a mapping of {turn_index: gcs_uri} for agent turn
        recordings.

        The counterpart to :meth:`get_user_audio_uris`, matching
        `agent-turn-<N>.wav`. Numbering is per conversation turn, not per
        spoken utterance: a turn the agent did not speak in still gets a
        (near-empty) file, so `agent-turn-N` reliably lines up with
        conversation turn `N - 1`.

        Args:
            conversation_id: The conversation ID.
            start_time: When the conversation started, if known; speeds up
                recording-directory discovery.
            prefer_eval: When True, probe `evaluationAudioRecordingConfig`
                before `audioRecordingConfig`.

        Returns:
            Dict mapping integer turn_index to GCS URI.
        """
        return self._turn_audio_uris(
            conversation_id,
            "agent",
            start_time=start_time,
            prefer_eval=prefer_eval,
        )

    def transcribe_user_turns(
        self,
        conversation_id: str,
        model_name: str = DEFAULT_TRANSCRIPTION_MODEL,
        only_non_english: bool = False,
        prompt: str | None = None,
        max_workers: int = 8,
    ) -> list[dict[str, Any]]:
        """Transcribes user audio recordings for a trace and evaluates WER.

        Args:
            conversation_id: Conversation ID of the trace.
            model_name: Gemini model name for transcription (default:
                gemini-2.5-flash).
            only_non_english: If True, only reprocesses turns that contain
                non-English characters.
            prompt: Optional custom prompt instruction for transcription.
            max_workers: Maximum worker threads for parallel transcription.

        Returns:
            List of dictionaries for each user turn containing transcription
            and WER metrics.
        """
        normalized = self.get_normalized(conversation_id)
        user_audio_map = self.get_user_audio_uris(
            conversation_id,
            start_time=normalized.get("start_time"),
            prefer_eval=normalized.get("source") == "EVAL",
        )

        transcriber = AudioTranscriber(
            project_id=self.project_id or "",
            credentials=self.creds,
            model_name=model_name,
            prompt=prompt,
        )

        user_entries = [
            e
            for e in normalized.get("entries", [])
            if e.get("kind") == "user"
            and not (e.get("text") or "")
            .lstrip()
            .startswith(("<context", "<event", "<must_reply"))
        ]

        def _eval_user_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
            turn_idx = entry.get("turn", 0)
            ces_text = entry.get("text") or ""
            has_non_english = contains_non_english(ces_text)

            audio_uri = user_audio_map.get(turn_idx)
            if not audio_uri:
                return None

            if only_non_english and not has_non_english:
                return {
                    "conversation_id": conversation_id,
                    "turn_index": turn_idx,
                    "audio_uri": audio_uri,
                    "ces_transcript": ces_text,
                    "gemini_transcript": None,
                    "contains_non_english": False,
                    "reprocessed": False,
                    "wer": None,
                    "substitutions": 0,
                    "deletions": 0,
                    "insertions": 0,
                    "hits": 0,
                    "reference_words": len(normalize_text(ces_text)),
                    "hypothesis_words": 0,
                }

            eval_res = transcriber.evaluate_turn(
                reference_transcript=ces_text,
                audio_source=audio_uri,
                turn_index=turn_idx,
                conversation_id=conversation_id,
                prompt=prompt,
            )
            eval_res["audio_uri"] = audio_uri
            eval_res["reprocessed"] = True
            return eval_res

        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = [ex.submit(_eval_user_entry, e) for e in user_entries]
            for fut in as_completed(futures):
                res = fut.result()
                if res is not None:
                    results.append(res)

        results.sort(key=lambda x: int(x.get("turn_index") or 0))
        return results

    def reprocess_transcriptions(
        self,
        conversation_id: str | None = None,
        output_table: str | None = None,
        source_table: str | None = None,
        bq_dataset: str | None = None,
        bq_project: str | None = None,
        model_name: str = DEFAULT_TRANSCRIPTION_MODEL,
        only_non_english: bool = False,
        dry_run: bool = False,
        limit: int | None = None,
        prompt: str | None = None,
        max_workers: int = 8,
    ) -> dict[str, Any]:
        """Reprocesses user speech transcriptions from GCS audio, computes WER,
        and appends updated turn records to a BigQuery destination table.

        Args:
            conversation_id: Optional specific conversation ID. If omitted,
                reprocesses conversations found in the BigQuery source table.
            output_table: Target BigQuery table name or qualified reference
                (e.g. `dataset.reprocessed_transcripts`). Defaults to
                `{dataset}.reprocessed_transcripts`.
            source_table: Source BigQuery table name containing conversations.
                Defaults to the app's CES BigQuery export table.
            bq_dataset: Optional BigQuery dataset override.
            bq_project: Optional BigQuery project override.
            model_name: Gemini Flash / Flash-Lite model name (default:
                gemini-2.5-flash).
            only_non_english: If True, only reprocesses turns that contain
                non-English characters.
            dry_run: If True, calculates transcriptions and WER without
                mutating BigQuery.
            limit: Maximum number of conversations to process.
            prompt: Optional transcription prompt override.
            max_workers: Maximum worker threads for concurrent processing.

        Returns:
            Summary dictionary with aggregate metrics and per-turn details.
        """
        bq_settings = self._get_remote_bigquery_export_settings()
        proj = (
            bq_project
            or (bq_settings.get("project") if bq_settings else None)
            or self.project_id
        )
        dataset = bq_dataset or (
            bq_settings.get("dataset") if bq_settings else None
        )
        src_table_name = source_table or (self.app_name or "").split("/")[-1]

        if not proj or not dataset:
            raise ValueError(
                "BigQuery project and dataset could not be determined. "
                "Ensure BigQuery export is enabled on the app or pass "
                "`bq_dataset` / `bq_project`."
            )

        if "." in src_table_name:
            src_table_ref = src_table_name
        else:
            src_table_ref = f"{proj}.{dataset}.{src_table_name}"

        # Resolve output destination table
        if output_table:
            if "." in output_table:
                parts = output_table.split(".")
                if len(parts) == 2:
                    dst_table_ref = f"{proj}.{parts[0]}.{parts[1]}"
                else:
                    dst_table_ref = output_table
            else:
                dst_table_ref = f"{proj}.{dataset}.{output_table}"
        else:
            dst_table_ref = f"{proj}.{dataset}.reprocessed_transcripts"

        bq_client = self.get_bigquery_client(project_id=proj)

        # Ensure output table exists if not dry_run
        if not dry_run:
            try:
                bq_client.get_table(dst_table_ref)
            except Exception:
                try:
                    table_obj = bigquery.Table(
                        dst_table_ref, schema=REPROCESSED_TRANSCRIPTS_SCHEMA
                    )
                    bq_client.create_table(table_obj, exists_ok=True)
                    logger.info(
                        f"Created BigQuery destination table {dst_table_ref}"
                    )
                except Exception as ex:
                    logger.warning(
                        "Could not auto-create destination table %s: %s",
                        dst_table_ref,
                        ex,
                    )

        # Query rows from BigQuery source table
        if conversation_id:
            query = (
                f"SELECT * FROM `{src_table_ref}` "
                f"WHERE conversation_id = @conv_id ORDER BY turn_index"
            )
            job_config = bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter(
                        "conv_id", "STRING", conversation_id
                    )
                ]
            )
        else:
            query = (
                f"SELECT * FROM `{src_table_ref}` "
                f"ORDER BY create_time DESC, turn_index ASC"
            )
            job_config = None

        rows = list(bq_client.query(query, job_config=job_config).result())

        # Group rows by conversation_id
        conv_rows_map: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            r_dict = dict(r.items())
            cid = r_dict.get("conversation_id", "")
            conv_rows_map.setdefault(cid, []).append(r_dict)

        selected_cids = list(conv_rows_map.keys())
        if limit and not conversation_id:
            selected_cids = selected_cids[:limit]

        transcriber = AudioTranscriber(
            project_id=proj,
            credentials=self.creds,
            model_name=model_name,
        )

        turn_results: list[dict[str, Any]] = []
        total_user_turns_inspected = 0
        total_turns_reprocessed = 0
        total_substitutions = 0
        total_deletions = 0
        total_insertions = 0
        total_hits = 0
        total_ref_words = 0
        total_hyp_words = 0
        turn_wers: list[float] = []

        # Discover audio files in parallel for all selected conversations
        cid_audio_map: dict[str, dict[int, str]] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            fut_to_cid = {
                ex.submit(self.get_user_audio_uris, cid): cid
                for cid in selected_cids
            }
            for fut in as_completed(fut_to_cid):
                c_id = fut_to_cid[fut]
                try:
                    cid_audio_map[c_id] = fut.result()
                except Exception as e:
                    logger.warning(
                        f"Failed to fetch audio files for {c_id}: {e}"
                    )
                    cid_audio_map[c_id] = {}

        def _process_turn(
            cid: str, row_dict: dict[str, Any]
        ) -> dict[str, Any] | None:
            t_idx = row_dict.get("turn_index", 0)
            messages = row_dict.get("messages", [])

            # Find user messages
            user_msgs = [m for m in messages if m.get("role") == "user"]
            if not user_msgs:
                return None

            # Extract CES transcript chunk
            ces_transcript = ""
            has_transcript_chunk = False
            for um in user_msgs:
                for c in um.get("chunks", []):
                    if "transcript" in c:
                        ces_transcript = c.get("transcript") or ""
                        has_transcript_chunk = True
                        break
                if has_transcript_chunk:
                    break

            user_audio_map = cid_audio_map.get(cid, {})
            has_non_english = contains_non_english(ces_transcript)

            if only_non_english and not has_non_english:
                return {
                    "conversation_id": cid,
                    "turn_index": t_idx,
                    "audio_uri": user_audio_map.get(t_idx),
                    "ces_transcript": ces_transcript,
                    "gemini_transcript": None,
                    "contains_non_english": False,
                    "reprocessed": False,
                    "appended_to_bq": False,
                    "wer": None,
                }

            audio_uri = user_audio_map.get(t_idx)
            if not audio_uri:
                return {
                    "conversation_id": cid,
                    "turn_index": t_idx,
                    "audio_uri": None,
                    "ces_transcript": ces_transcript,
                    "gemini_transcript": None,
                    "contains_non_english": has_non_english,
                    "reprocessed": False,
                    "appended_to_bq": False,
                    "wer": None,
                    "error": "Audio file not found in GCS",
                }

            # Transcribe with Gemini
            try:
                gemini_transcript = transcriber.transcribe(
                    audio_uri, prompt=prompt
                )
                wer_metrics = calculate_wer(
                    reference=ces_transcript,
                    hypothesis=gemini_transcript,
                    normalize=True,
                )
            except Exception as ex:
                logger.warning(
                    f"Transcription failed for {cid} turn {t_idx}: {ex}"
                )
                return {
                    "conversation_id": cid,
                    "turn_index": t_idx,
                    "audio_uri": audio_uri,
                    "ces_transcript": ces_transcript,
                    "gemini_transcript": None,
                    "contains_non_english": has_non_english,
                    "reprocessed": False,
                    "appended_to_bq": False,
                    "wer": None,
                    "error": str(ex),
                }

            return {
                "conversation_id": cid,
                "turn_index": t_idx,
                "audio_uri": audio_uri,
                "ces_transcript": ces_transcript,
                "gemini_transcript": gemini_transcript,
                "contains_non_english": has_non_english,
                "reprocessed": True,
                "appended_to_bq": False,
                **wer_metrics,
            }

        # Submit turn processing jobs in parallel
        tasks: list[tuple[str, dict[str, Any]]] = []
        for cid in selected_cids:
            for row_dict in conv_rows_map[cid]:
                tasks.append((cid, row_dict))

        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = [ex.submit(_process_turn, cid, r) for cid, r in tasks]
            for fut in as_completed(futures):
                res = fut.result()
                if res is not None:
                    turn_results.append(res)

        # Sort results deterministically by conversation_id and turn_index
        turn_results.sort(
            key=lambda t: (
                str(t.get("conversation_id", "")),
                int(t.get("turn_index") or 0),
            )
        )

        # Append reprocessed turns to BigQuery destination table
        rows_to_insert = []
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for t in turn_results:
            if t.get("reprocessed") and t.get("gemini_transcript") is not None:
                rows_to_insert.append(
                    {
                        "conversation_id": t["conversation_id"],
                        "turn_index": int(t["turn_index"]),
                        "audio_uri": t.get("audio_uri"),
                        "original_transcript": t.get("ces_transcript"),
                        "updated_transcript": t.get("gemini_transcript"),
                        "wer": t.get("wer"),
                        "substitutions": t.get("substitutions"),
                        "deletions": t.get("deletions"),
                        "insertions": t.get("insertions"),
                        "hits": t.get("hits"),
                        "is_non_english": t.get("contains_non_english"),
                        "model": model_name,
                        "reprocessed_at": now_iso,
                    }
                )

        if not dry_run and rows_to_insert:
            try:
                errors = bq_client.insert_rows_json(
                    dst_table_ref, rows_to_insert
                )
                if errors:
                    logger.error(
                        f"Failed to append rows to {dst_table_ref}: {errors}"
                    )
                else:
                    logger.info(
                        "Appended %s updated turns to %s",
                        len(rows_to_insert),
                        dst_table_ref,
                    )
                    for t in turn_results:
                        if (
                            t.get("reprocessed")
                            and t.get("gemini_transcript") is not None
                        ):
                            t["appended_to_bq"] = True
            except Exception as bq_ex:
                logger.error(
                    "Failed to insert rows into BigQuery destination table"
                    " %s: %s",
                    dst_table_ref,
                    bq_ex,
                )

        for t in turn_results:
            total_user_turns_inspected += 1
            if t.get("reprocessed"):
                total_turns_reprocessed += 1
                total_substitutions += t.get("substitutions", 0)
                total_deletions += t.get("deletions", 0)
                total_insertions += t.get("insertions", 0)
                total_hits += t.get("hits", 0)
                total_ref_words += t.get("reference_words", 0)
                total_hyp_words += t.get("hypothesis_words", 0)
                if t.get("wer") is not None:
                    turn_wers.append(t["wer"])

        overall_errors = (
            total_substitutions + total_deletions + total_insertions
        )
        overall_wer = (
            round(overall_errors / total_ref_words, 4)
            if total_ref_words > 0
            else 0.0
        )
        average_turn_wer = (
            round(sum(turn_wers) / len(turn_wers), 4) if turn_wers else 0.0
        )

        return {
            "source_table": src_table_ref,
            "output_table": dst_table_ref,
            "dry_run": dry_run,
            "model_used": model_name,
            "only_non_english": only_non_english,
            "total_user_turns_inspected": total_user_turns_inspected,
            "total_turns_reprocessed": total_turns_reprocessed,
            "overall_wer": overall_wer,
            "average_turn_wer": average_turn_wer,
            "total_substitutions": total_substitutions,
            "total_deletions": total_deletions,
            "total_insertions": total_insertions,
            "total_hits": total_hits,
            "total_reference_words": total_ref_words,
            "total_hypothesis_words": total_hyp_words,
            "turns": turn_results,
        }

    # ----------------------------- analysis ---------------------------------

    def _resolve_audio_analyses(
        self,
        questions_path: str | None = None,
        questions: list[dict[str, Any]] | None = None,
    ) -> dict[str, AudioAnalysis]:
        """Merges built-in analyses, custom files, and config metrics."""
        return resolve_audio_analyses(
            self.trace_config,
            trace_config_path=self._trace_config_path,
            questions_path=questions_path,
            questions=questions,
        )

    def analyze_audio(
        self,
        conversation_id: str,
        metrics: list[str] | None = None,
        normalized: dict[str, Any] | None = None,
        audio_local_path: str | None = None,
        questions_path: str | None = None,
        questions: list[dict[str, Any]] | None = None,
        *,
        model_name: str | None = None,
        audio_files: Sequence[str] | None = None,
        max_workers: int = 5,
    ) -> dict[str, Any]:
        """Runs configured audio analyses over the conversation recording.

        Uses the built-in scorecard questions in `utils.tracing.audio_analysis`
        plus any custom questions from `questions_path`, `questions`, or
        `trace.yaml` (`audio.questions_file` and `gemini.audio_metrics`).

        Returns `{analysis_name: {result: PASS|FAIL|SKIP|ERROR, justification,
        files_analyzed}}`.
        """
        if audio_files is not None:
            files = list(audio_files)
        elif normalized is not None:
            files = self.list_audio_files(
                conversation_id,
                start_time=normalized.get("start_time"),
                prefer_eval=normalized.get("source") == "EVAL",
            )
        else:
            files = self.list_audio_files(conversation_id, infer_context=True)
        if not files:
            return {"error": "No audio files found for this conversation."}

        registry = self._resolve_audio_analyses(
            questions_path=questions_path,
            questions=questions,
        )

        if metrics:
            selected: list[AudioAnalysis] = [
                registry[m] for m in metrics if m in registry
            ]
            unknown = [m for m in metrics if m not in registry]
            if unknown:
                logger.warning(
                    f"Skipping unknown audio analyses: {unknown}. "
                    f"Available: {sorted(registry)}"
                )
        else:
            selected = list(registry.values())

        effective_model = model_name or self.trace_config.gemini.model
        gem = self._get_gemini_client(effective_model)
        mime_type = self.trace_config.audio.mime_type
        thinking_level = self.trace_config.gemini.thinking_level
        if (
            model_name
            and "thinking_level"
            not in self.trace_config.gemini.model_fields_set
            and effective_model.removeprefix("models/").startswith("gemini-2")
        ):
            thinking_level = None

        per_name: dict[str, dict[str, Any]] = {}
        runnable: list[tuple[str, AudioAnalysis, list[str]]] = []
        for analysis in selected:
            name = str(analysis.name)
            analysis_files = analysis.filter_files(files)
            if not analysis_files:
                per_name[name] = {
                    "result": "SKIP",
                    "justification": (
                        "No audio files matched this analysis filter."
                    ),
                    "files_analyzed": [],
                }
                continue
            runnable.append((name, analysis, analysis_files))

        def _run_one(
            name: str, analysis: AudioAnalysis, analysis_files: list[str]
        ) -> tuple[str, dict[str, Any]]:
            parts = [
                genai.types.Part.from_uri(file_uri=f, mime_type=mime_type)
                for f in analysis_files
            ]
            parts.append(analysis.prompt)
            try:
                response = gem.generate_with_parts(
                    parts=parts,
                    thinking_level=thinking_level,
                )
                return name, {
                    **_parse_pass_fail(response),
                    "files_analyzed": analysis_files,
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("Audio check %s failed: %s", name, exc)
                return name, {
                    "result": "ERROR",
                    "justification": str(exc),
                    "files_analyzed": [],
                }

        worker_count = min(max(1, max_workers), len(runnable))
        shared_pool = self.__dict__.get("_audio_executor")
        if shared_pool is not None and getattr(shared_pool, "_shutdown", False):
            shared_pool = None
        if worker_count <= 1:
            for name, analysis, analysis_files in runnable:
                done_name, entry = _run_one(name, analysis, analysis_files)
                per_name[done_name] = entry
        elif shared_pool is not None:
            futures = [
                shared_pool.submit(_run_one, name, analysis, analysis_files)
                for name, analysis, analysis_files in runnable
            ]
            for fut in as_completed(futures):
                done_name, entry = fut.result()
                per_name[done_name] = entry
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [
                    pool.submit(_run_one, name, analysis, analysis_files)
                    for name, analysis, analysis_files in runnable
                ]
                for fut in as_completed(futures):
                    done_name, entry = fut.result()
                    per_name[done_name] = entry

        return {
            str(analysis.name): per_name[str(analysis.name)]
            for analysis in selected
        }

    def measure_audio(
        self,
        conversation_id: str,
        dest_dir: str | None = None,
        start_time: datetime.datetime | str | None = None,
        *,
        prefer_eval: bool = False,
        audio_files: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Numeric voice-consistency metrics over the agent's turn audio.

        The signal-measurement counterpart to :meth:`analyze_audio`: no
        model involved. Downloads every `agent-turn-N.wav` of the
        conversation and reports per-turn loudness (LUFS), articulation
        rate, median pitch, within-turn loudness range and within-turn
        voice seams (pitch shifts across a pause), plus per-call
        consistency scores with threshold flags (see
        `utils.tracing.audio_metrics.DEFAULT_THRESHOLDS`).

        Needs the optional dependencies:
        `pip install "cxas-scrapi[audio-metrics]"`.

        Returns `{"call": {...}, "turns": [...]}`, or `{"error": ...}`
        when the conversation has no agent turn recordings.
        """
        require_audio_metrics_deps()
        if audio_files is not None:
            files = list(audio_files)
        else:
            files = self.list_audio_files(
                conversation_id,
                start_time=start_time,
                prefer_eval=prefer_eval,
                infer_context=(start_time is None and not prefer_eval),
            )
        agent_files = [f for f in files if "agent-turn" in os.path.basename(f)]
        if not agent_files:
            return {
                "error": (
                    "No agent-turn audio found for this conversation. "
                    "Per-turn recordings require the app's audio "
                    "recording bucket to be configured."
                )
            }
        dest = dest_dir or os.path.join(".cxas", "audio", conversation_id)
        os.makedirs(dest, exist_ok=True)
        gcs = self._get_gcs_utils()
        local_paths = []
        for uri in agent_files:
            path = os.path.join(dest, os.path.basename(uri))
            if not os.path.exists(path):
                gcs.download_to_file(uri, path)
            local_paths.append(path)
        call, turns = measure_call(local_paths)
        call["conversation_id"] = conversation_id
        return {"call": call, "turns": turns}

    def audio_drift(
        self,
        conversation_id: str,
        dest_dir: str | None = None,
        loud_db: float = 3.0,
    ) -> dict[str, Any]:
        """Per-turn voice-drift flags for one conversation.

        Combines five signal families (see `utils.tracing.audio_drift`):
        the platform's own TTS spans (cached vs fresh clips -> vintage
        SEAMs), the numeric loudness track (adjacent-turn steps -> LOUD),
        the transcript's syllable budget vs the audio (TRUNC), pitch
        seams inside a turn (MIDTURN for an apparent speaker change,
        MIDDRIFT for audible drift), and the voice stepping up louder and
        higher where a turn's next rendered part starts (JUMP).

        Needs the optional dependencies:
        `pip install "cxas-scrapi[audio-metrics]"`, plus
        google-cloud-logging for the span fetch.

        Returns `{"conversation_id", "rows", "drift_turns"}` where every
        row carries turn number, tts source, flags, metrics and the
        agent/user transcript — or `{"error": ...}` when the conversation
        has no agent-turn recordings (text sessions have nothing to
        measure).
        """
        normalized = self.get_normalized(conversation_id)

        def _ts(key: str) -> datetime.datetime | None:
            raw = normalized.get(key) or ""
            try:
                return datetime.datetime.fromisoformat(
                    str(raw).replace("Z", "+00:00")
                )
            except ValueError:
                return None

        # The start time makes recording-folder discovery a direct lookup;
        # without it, a call from a previous (UTC) day is simply not found.
        measured = self.measure_audio(
            conversation_id,
            dest_dir=dest_dir,
            start_time=_ts("start_time"),
            prefer_eval=normalized.get("source") == "EVAL",
        )
        if "error" in measured:
            return measured
        agent_text: dict[int, list[str]] = {}
        user_text: dict[int, list[str]] = {}
        for e in normalized.get("entries", []):
            if not e.get("text"):
                continue
            turn = int(e.get("turn", 0) or 0)
            if e.get("kind") == "agent":
                agent_text.setdefault(turn, []).append(e["text"])
            elif e.get("kind") == "user":
                user_text.setdefault(turn, []).append(e["text"])

        rows = []
        for t in measured["turns"]:
            if t.get("skipped"):
                continue
            # `agent-turn-N.wav` is 1-based; conversation turns are 0-based.
            conv_turn = int(t.get("turn", 0)) - 1
            rows.append(
                {
                    "turn": t.get("turn"),
                    "dur_s": t.get("dur_s"),
                    "lufs": t.get("lufs"),
                    "f0_median_hz": t.get("f0_median_hz"),
                    "artic_rate": t.get("artic_rate"),
                    "n_syl": t.get("n_syl"),
                    "seams": t.get("seams", []),
                    "agent_text": " | ".join(agent_text.get(conv_turn, [])),
                    "agent_parts": agent_text.get(conv_turn, []),
                    "joins": try_render_join_steps(
                        t.get("path"), agent_text.get(conv_turn, [])
                    ),
                    "user_text": " | ".join(user_text.get(conv_turn, [])),
                }
            )
        rows.sort(key=lambda r: r["turn"])

        try:
            spans = fetch_tts_spans(
                self.project_id,
                conversation_id,
                start_time=_ts("start_time"),
                end_time=_ts("end_time"),
                credentials=self.creds,
            )
            join_spans(rows, spans)
        except Exception as e:  # span fetch is best-effort; flags degrade
            logger.warning(f"TTS span fetch failed ({e}); SEAM unavailable.")
            for r in rows:
                r.setdefault("tts", "")
        flagged = flag_drift(rows, loud_db=loud_db)
        return {
            "conversation_id": conversation_id,
            "rows": rows,
            "drift_turns": [
                {"turn": r["turn"], "why": _drift_describe(r)} for r in flagged
            ],
        }

    def triage(
        self,
        conversation_id: str,
        metrics: list[str] | None = None,
        normalized: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Runs configured Gemini text-only triage over the transcript."""
        normalized = normalized or self.get_normalized(conversation_id)
        transcript = trace_report.to_text(normalized)

        gem = GeminiGenerate(
            project_id=self.project_id,
            credentials=self.creds,
            model_name=self.trace_config.gemini.model,
        )
        all_metrics = self.trace_config.gemini.triage_metrics
        if metrics:
            selected = {k: v for k, v in all_metrics.items() if k in metrics}
        else:
            selected = all_metrics

        results: dict[str, Any] = {}
        for metric_name, metric in selected.items():
            prompt = (
                f"{metric.prompt}\n\nConversation transcript:\n{transcript}\n"
            )
            results[metric_name] = gem.generate(
                prompt=prompt,
                thinking_level=self.trace_config.gemini.thinking_level,
            )
        return results

    # ------------------------------- replay ---------------------------------

    def replay(
        self,
        conversation_id: str,
        diff: bool = True,
    ) -> dict[str, Any]:
        """Re-runs original user inputs against the current agent.

        Returns `{"original": [...], "replay": [...], "diff": "..."}`. The
        diff is a unified diff of the agent text per turn.
        """
        normalized = self.get_normalized(conversation_id)
        user_turns = [
            e
            for e in normalized["entries"]
            if e["kind"] == "user" and e.get("text")
        ]

        sess = Sessions(app_name=self.app_name, creds=self.creds)
        session_id = sess.create_session_id()

        original_agents = _agent_text_per_turn(normalized)
        replay_agents: list[str] = []
        for ut in user_turns:
            try:
                response = sess.run(
                    session_id=session_id,
                    text=ut["text"],
                    modality=Modality.TEXT,
                )
                structured = sess.get_structured_response(response)
                replay_agents.append(structured.get("agent_text", ""))
            except Exception as e:
                replay_agents.append(f"<replay error: {e}>")

        result: dict[str, Any] = {
            "conversation_id": conversation_id,
            "original": original_agents,
            "replay": replay_agents,
        }
        if diff:
            result["diff"] = "\n".join(
                difflib.unified_diff(
                    original_agents,
                    replay_agents,
                    fromfile="original",
                    tofile="replay",
                    lineterm="",
                )
            )
        return result

    # ------------------------------ stats -----------------------------------

    def aggregate_stats(
        self,
        time_filter: str = "7d",
        source_filter: str | None = None,
        channel_filter: str | None = None,
        limit: int = 200,
        max_workers: int = 8,
    ) -> dict[str, Any]:
        """Aggregates counts/latencies/top-N across recent conversations."""
        rows = self.list(
            time_filter=time_filter,
            source_filter=source_filter,
            channel_filter=channel_filter,
            limit=limit,
        )
        normalized_list: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = {
                ex.submit(self.get_normalized, r["id"]): r["id"] for r in rows
            }
            for fut in as_completed(futures):
                try:
                    normalized_list.append(fut.result())
                except Exception as e:
                    logger.warning(f"Failed to fetch {futures[fut]}: {e}")

        per_source: dict[str, int] = {}
        per_channel: dict[str, int] = {}
        per_tool: dict[str, int] = {}
        per_transfer: dict[str, int] = {}
        durations: list[float] = []
        success_total = 0

        for n in normalized_list:
            per_source[n.get("source") or "?"] = (
                per_source.get(n.get("source") or "?", 0) + 1
            )
            per_channel[n.get("channel") or "?"] = (
                per_channel.get(n.get("channel") or "?", 0) + 1
            )
            transferred = False
            for e in n.get("entries", []):
                if e["kind"] == "tool_call":
                    per_tool[e.get("tool") or "?"] = (
                        per_tool.get(e.get("tool") or "?", 0) + 1
                    )
                if e["kind"] == "agent_transfer":
                    transferred = True
                    per_transfer[str(e.get("target") or "?")] = (
                        per_transfer.get(str(e.get("target") or "?"), 0) + 1
                    )
            if not transferred:
                success_total += 1
            d = _duration_seconds(n.get("start_time"), n.get("end_time"))
            if d is not None:
                durations.append(d)

        return {
            "time_filter": time_filter,
            "total": len(normalized_list),
            "per_source": per_source,
            "per_channel": per_channel,
            "success_rate_no_transfer": (
                success_total / len(normalized_list)
                if normalized_list
                else None
            ),
            "duration_seconds": {
                "p50": _percentile(durations, 50),
                "p95": _percentile(durations, 95),
                "median": median(durations) if durations else None,
            },
            "top_tools": _top_n(per_tool, 10),
            "top_transfer_targets": _top_n(per_transfer, 10),
        }

    def estimate_quota(
        self,
        peak_text_cpm: int = 0,
        peak_audio_cpm: int = 0,
        start_time: str | None = None,
        end_time: str | None = None,
        time_filter: str = "7d",
        source_filter: str | None = None,
        limit: int = 200,
        max_workers: int = 8,
    ) -> dict[str, Any]:
        """Estimates production quotas based on sampled traces separately for text and audio.

        Args:
            peak_text_cpm: Estimated peak text conversations per minute.
            peak_audio_cpm: Estimated peak audio conversations per minute.
            start_time: ISO string for the start of the trace inclusion window.
            end_time: ISO string for the end of the trace inclusion window.
            time_filter: Time window for sampling traces.
            source_filter: Optional source filter.
            limit: Max number of traces to sample for the average.
            max_workers: Concurrency for fetching traces.

        Returns:
            A dictionary containing quota estimations split by channel.
        """
        rows = self.list(
            time_filter=time_filter,
            source_filter=source_filter,
            limit=limit,
        )
        if not rows:
            return {
                "error": "No conversations found to estimate quotas.",
                "traffic_assumptions": {
                    "peak_text_cpm": peak_text_cpm,
                    "peak_audio_cpm": peak_audio_cpm
                }
            }

        fetched_items = []
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = {ex.submit(self.get_normalized, r["id"]): r for r in rows}
            for fut in as_completed(futures):
                try:
                    fetched_items.append({
                        "normalized": fut.result(),
                        "channel": futures[fut].get("channel", "TEXT")
                    })
                except Exception as e:
                    logger.warning(f"Failed to fetch {futures[fut]['id']}: {e}")

        def _init_stats():
            return {
                "total_tokens_input": 0, "total_tokens_output": 0, 
                "total_tool_calls": 0, "total_turns": 0, 
                "total_duration_ms": 0, "sample_size": 0
            }

        stats_by_channel = {}

        for item in fetched_items:
            n = item["normalized"]
            conv_dict = n.get("raw", {})
            start_iso = n.get("start_time")
            
            if start_time and start_iso and start_iso < start_time:
                continue
            if end_time and start_iso and start_iso > end_time:
                continue
            
            turn_modalities = {"VOICE": 0, "CHAT": 0, "UNSPECIFIED": 0}
            
            for turn in conv_dict.get("turns", []):
                rs = turn.get("root_span") or {}
                attrs = rs.get("attributes") or {}
                
                input_types = attrs.get("input types", attrs.get("input_types", []))
                input_str = str(input_types).lower()
                
                if "audio" in input_str:
                    turn_modalities["VOICE"] += 1
                elif "text" in input_str:
                    turn_modalities["CHAT"] += 1
                else:
                    turn_modalities["UNSPECIFIED"] += 1

            ch = "UNSPECIFIED"
            if conv_dict.get("turns", []):
                # Select the highest count. In case of ties, max() favors the keys that appear first in the dict.
                # So if TEXT and AUDIO tie, VOICE wins (which is usually safe for capacity).
                ch = max(turn_modalities, key=turn_modalities.get)

            if ch not in stats_by_channel:
                stats_by_channel[ch] = _init_stats()
            
            b = stats_by_channel[ch]
            b["total_turns"] += n.get("num_turns", 0)
            
            totals = n.get("totals") or {}
            
            t = totals.get("tokens") or {}
            b["total_tokens_input"] += t.get("input", 0)
            b["total_tokens_output"] += t.get("output", 0)

            sc = totals.get("span_counts") or {}
            b["total_tool_calls"] += (sc.get("Tool", 0) + sc.get("ToolUse", 0))
            b["total_duration_ms"] += totals.get("duration_ms", 0)
            b["sample_size"] += 1

        def _compute_averages(b):
            s = b["sample_size"]
            if s == 0:
                return {}
            avg_duration_sec = (b["total_duration_ms"] / 1000.0) / s
            return {
                "tokens_input": b["total_tokens_input"] / s,
                "tokens_output": b["total_tokens_output"] / s,
                "tokens_total": (b["total_tokens_input"] + b["total_tokens_output"]) / s,
                "tool_calls": b["total_tool_calls"] / s,
                "turns": b["total_turns"] / s,
                "duration_seconds": avg_duration_sec
            }

        def _compute_quotas(avgs, peak_cpm):
            q = {
                "chat_token_quota": avgs.get("tokens_total", 0) * peak_cpm,
                "execute_tool_quota": avgs.get("tool_calls", 0) * peak_cpm,
                "streaming_analyze_content_quota": avgs.get("turns", 0) * peak_cpm,
            }
            if "duration_seconds" in avgs:
                q["audio_seconds_per_minute"] = avgs["duration_seconds"] * peak_cpm
                q["concurrent_bidi_sessions"] = (peak_cpm / 60.0) * avgs["duration_seconds"]
            return q

        ret_avgs = {}
        ret_quotas = {}
        
        # Determine the peak cpm dynamically per channel based on inputs (fallback to text cpm for unknown)
        for ch, stats in stats_by_channel.items():
            avgs = _compute_averages(stats)
            ret_avgs[ch.lower()] = avgs
            
            cpm = peak_text_cpm
            if ch == "VOICE":
                cpm = peak_audio_cpm
            
            ret_quotas[ch.lower()] = _compute_quotas(avgs, cpm)
            
        return {
            "traffic_assumptions": {
                "peak_text_cpm": peak_text_cpm,
                "peak_audio_cpm": peak_audio_cpm,
                "sample_size": len([f for f in futures if "error" not in futures[f]]),
                "samples_per_channel": {ch: stats["sample_size"] for ch, stats in stats_by_channel.items()}
            },
            "averages_per_conversation": ret_avgs,
            "estimated_quotas_per_minute": ret_quotas
        }
        
        if peak_audio_cpm > 0 and audio_avgs:
            audio_sec_per_min = audio_avgs["duration_seconds"] * peak_audio_cpm
            concurrent_bidi = (peak_audio_cpm / 60.0) * audio_avgs["duration_seconds"]
            estimates["audio"] = {
                "chat_token_quota": audio_avgs["tokens_total"] * peak_audio_cpm,
                "execute_tool_quota": audio_avgs["tool_calls"] * peak_audio_cpm,
                "streaming_analyze_content_quota": audio_avgs["turns"] * peak_audio_cpm,
                "audio_seconds_per_minute": audio_sec_per_min,
                "concurrent_bidi_sessions": concurrent_bidi
            }

        return {
            "traffic_assumptions": {
                "peak_text_cpm": peak_text_cpm,
                "peak_audio_cpm": peak_audio_cpm,
                "sample_size": len(fetched_items),
                "audio_samples": stats_by_channel["AUDIO"]["sample_size"],
                "text_samples": stats_by_channel["TEXT"]["sample_size"]
            },
            "averages_per_conversation": {
                "text": text_avgs,
                "audio": audio_avgs
            },
            "estimated_quotas_per_minute": estimates
        }

    def bundle(
        self,
        conversation_id: str,
        out_path: str,
        with_logs: bool = True,
        with_audio: bool = True,
        with_analysis: bool = False,
        with_triage: bool = False,
    ) -> str:
        """Creates a zip with transcript, logs, audio, and report."""
        normalized = self.get_normalized(conversation_id)
        out_path = os.path.abspath(out_path)
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

        audio_path: str | None = None
        if with_audio:
            try:
                audio_path = self.download_audio(
                    conversation_id, normalized=normalized
                )
            except Exception as e:
                logger.warning(f"Audio download failed: {e}")

        logs: list[dict[str, Any]] | str | None = None
        if with_logs:
            logs = self.get_logs(conversation_id, normalized=normalized)

        analysis = (
            self.analyze_audio(conversation_id, normalized=normalized)
            if with_analysis
            else None
        )
        triage_result = (
            self.triage(conversation_id, normalized=normalized)
            if with_triage
            else None
        )

        source_str = normalized.get("source")
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(
                "transcript.json",
                trace_report.to_json(normalized, include_raw=True),
            )
            z.writestr(
                "transcript.md",
                trace_report.to_markdown(
                    normalized,
                    console_url=self.console_url(
                        conversation_id, source=source_str
                    ),
                ),
            )
            z.writestr(
                "report.html",
                trace_report.to_html(
                    normalized,
                    console_url=self.console_url(
                        conversation_id, source=source_str
                    ),
                    audio_path=(
                        os.path.basename(audio_path) if audio_path else None
                    ),
                ),
            )
            if logs is not None:
                z.writestr("logs.json", json.dumps(logs, indent=2, default=str))
            if analysis is not None:
                z.writestr(
                    "gemini_analysis.json",
                    json.dumps(analysis, indent=2, default=str),
                )
            if triage_result is not None:
                z.writestr(
                    "triage.json",
                    json.dumps(triage_result, indent=2, default=str),
                )
            if audio_path and os.path.exists(audio_path):
                z.write(audio_path, arcname=os.path.basename(audio_path))
            z.writestr(
                "metadata.json",
                json.dumps(self._metadata(), indent=2, default=str),
            )
        return out_path

    def report_bug(
        self,
        conversation_id: str,
        reason: str,
        severity: str = "medium",
    ) -> dict[str, Any]:
        """Bundles the conversation and uploads it to the bug-report bucket."""
        bug_cfg = self.trace_config.bug_report
        if not bug_cfg.bucket:
            raise ValueError(
                "trace.yaml: bug_report.bucket is not set; cannot upload."
            )

        # Build a temp bundle in memory and upload artifacts individually.
        normalized = self.get_normalized(conversation_id)
        path = bug_cfg.path_template.format(
            model_version=(
                self.app_config.model_version() if self.app_config else None
            )
            or "unknown_model",
            date=datetime.date.today().isoformat(),
            user=_gcloud_account() or os.environ.get("USER") or "unknown_user",
            severity=severity,
            conversation_id=conversation_id,
        )
        base_uri = f"{bug_cfg.bucket.rstrip('/')}/{path.lstrip('/')}"

        gcs = GCSUtils(creds=self.creds)

        uploaded: dict[str, str] = {}
        if "transcript" in bug_cfg.include:
            uploaded["transcript.json"] = gcs.upload_string(
                f"{base_uri}transcript.json",
                trace_report.to_json(normalized, include_raw=True),
                content_type="application/json",
            )
            uploaded["transcript.md"] = gcs.upload_string(
                f"{base_uri}transcript.md",
                trace_report.to_markdown(
                    normalized,
                    console_url=self.console_url(
                        conversation_id, source=normalized.get("source")
                    ),
                ),
                content_type="text/markdown",
            )
        if "logs" in bug_cfg.include:
            try:
                logs = self.get_logs(conversation_id, normalized=normalized)
                uploaded["logs.json"] = gcs.upload_string(
                    f"{base_uri}logs.json",
                    json.dumps(logs, indent=2, default=str),
                    content_type="application/json",
                )
            except Exception as e:
                logger.warning(f"Skipping logs in bug report: {e}")
        if "audio" in bug_cfg.include:
            try:
                local = self.download_audio(
                    conversation_id, normalized=normalized
                )
                if local and os.path.exists(local):
                    uploaded["audio"] = gcs.upload_file(
                        f"{base_uri}{os.path.basename(local)}",
                        local,
                        content_type="audio/wav",
                    )
            except Exception as e:
                logger.warning(f"Skipping audio in bug report: {e}")
        if "gemini_analysis" in bug_cfg.include:
            try:
                analysis = self.analyze_audio(
                    conversation_id, normalized=normalized
                )
                uploaded["gemini_analysis.json"] = gcs.upload_string(
                    f"{base_uri}gemini_analysis.json",
                    json.dumps(analysis, indent=2, default=str),
                    content_type="application/json",
                )
            except Exception as e:
                logger.warning(f"Skipping Gemini analysis in bug report: {e}")
        if "environment" in bug_cfg.include:
            uploaded["environment.json"] = gcs.upload_string(
                f"{base_uri}environment.json",
                json.dumps(self._metadata(), indent=2, default=str),
                content_type="application/json",
            )

        bug_meta = {
            "conversation_id": conversation_id,
            "reason": reason,
            "severity": severity,
            "model_version": (
                self.app_config.model_version() if self.app_config else None
            ),
            "reporter": _gcloud_account() or os.environ.get("USER"),
            "reported_at": (
                datetime.datetime.now(datetime.timezone.utc).isoformat() + "Z"
            ),
            "app_name": self.app_name,
        }
        uploaded["bug_report.json"] = gcs.upload_string(
            f"{base_uri}bug_report.json",
            json.dumps(bug_meta, indent=2, default=str),
            content_type="application/json",
        )
        return {"gcs_uri": base_uri, "uploaded": uploaded, **bug_meta}

    # ---------------------------- ui / helpers ------------------------------

    def console_url(
        self, conversation_id: str, source: str | None = None
    ) -> str:
        """Builds the GECX/CES Console URL for a conversation."""
        base = self.trace_config.ui.ces_console_base.rstrip("/")
        app_id = (self.app_name or "").split("/")[-1]
        params = {
            "panel": "conversation_list",
            "id": conversation_id,
        }
        if source:
            params["source"] = source
        qs = urllib.parse.urlencode(params)
        return (
            f"{base}/projects/{self.project_id}/locations/{self.location}"
            f"/apps/{app_id}?{qs}"
        )

    def _metadata(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "project_id": self.project_id,
            "location": self.location,
            "model_version": (
                self.app_config.model_version() if self.app_config else None
            ),
            "display_name": (
                self.app_config.display_name() if self.app_config else None
            ),
            "git_sha": _git_sha(),
            "gcloud_account": _gcloud_account(),
            "captured_at": (
                datetime.datetime.now(datetime.timezone.utc).isoformat() + "Z"
            ),
        }


# ----------------------------- module helpers -------------------------------


def _escape_filter_literal(s: str) -> str:
    """Escapes a string for safe use inside an AIP-160 double-quoted literal."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _query_terms(query: str, match: str) -> list[str]:
    """Splits a query into the terms used for matching.

    'phrase' keeps the whole query as a single term; 'all'/'any' split on
    whitespace.
    """
    q = query.strip()
    if match == "phrase":
        return [q] if q else []
    return q.split()


def _build_search_filter(
    query: str,
    match: str = "phrase",
    id_match: bool = True,
) -> str:
    """Builds the AIP-160 filter used by the console conversation search.

    Mirrors the UI, which sends
    `(customer_conversation_id="<q>" OR ces_transcript.search("<q>"))`.

    Args:
        query: The raw search text.
        match: 'phrase' (single `search()` call), 'all' (words ANDed) or
            'any' (words ORed).
        id_match: When True, OR an exact `customer_conversation_id` match with
            the transcript search (matching the UI).
    """
    if match not in ("phrase", "all", "any"):
        raise ValueError(f"Unknown match mode: {match}")

    terms = _query_terms(query, match)
    if not terms:
        raise ValueError("Search query must not be empty.")

    joiner = " OR " if match == "any" else " AND "
    search_expr = joiner.join(
        f'ces_transcript.search("{_escape_filter_literal(t)}")' for t in terms
    )
    if len(terms) > 1:
        search_expr = f"({search_expr})"

    if id_match:
        cid = _escape_filter_literal(query.strip())
        return f'(customer_conversation_id="{cid}" OR {search_expr})'
    return search_expr


def _extract_snippets(
    normalized: dict[str, Any],
    terms: list[str],
    max_snippets: int = 3,
    window: int = 60,
) -> list[dict[str, Any]]:
    """Pulls short transcript excerpts around term matches.

    Searches the same scope as the server (`user`/`agent` entry text), with a
    case-insensitive substring match, and returns up to `max_snippets`
    `{turn, role, kind, text}` excerpts with a `window`-char context on each
    side of the first hit.
    """
    lowered = [t.lower() for t in terms if t]
    if not lowered:
        return []
    snippets: list[dict[str, Any]] = []
    for entry in normalized.get("entries", []):
        if entry.get("kind") not in ("user", "agent"):
            continue
        text = entry.get("text") or ""
        haystack = text.lower()
        hit = next(
            (i for i in (haystack.find(t) for t in lowered) if i != -1),
            None,
        )
        if hit is None:
            continue
        start = max(0, hit - window)
        end = min(len(text), hit + window)
        excerpt = text[start:end].strip()
        if start > 0:
            excerpt = "…" + excerpt
        if end < len(text):
            excerpt = excerpt + "…"
        snippets.append(
            {
                "turn": entry.get("turn"),
                "role": entry.get("role"),
                "kind": entry.get("kind"),
                "text": excerpt,
            }
        )
        if len(snippets) >= max_snippets:
            break
    return snippets


def _enum_name(v: Any) -> str | None:
    if v is None:
        return None
    return getattr(v, "name", str(v))


def _ts_iso(ts: Any) -> str | None:
    if ts is None:
        return None
    if hasattr(ts, "isoformat"):
        return ts.isoformat()
    return str(ts)


def _parse_iso(s: str | None) -> datetime.datetime | None:
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _duration_seconds(start: str | None, end: str | None) -> float | None:
    s = _parse_iso(start)
    e = _parse_iso(end)
    if s and e:
        return (e - s).total_seconds()
    return None


def _percentile(values: list[float], p: int) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round((p / 100) * (len(s) - 1))))
    return s[k]


def _top_n(counts: dict[str, int], n: int) -> list[tuple[str, int]]:
    return sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:n]


def _agent_text_per_turn(normalized: dict[str, Any]) -> list[str]:
    by_turn: dict[int, list[str]] = {}
    for e in normalized.get("entries", []):
        if e["kind"] == "agent" and e.get("text"):
            by_turn.setdefault(e.get("turn", 0), []).append(e["text"])
    return [" ".join(by_turn[k]) for k in sorted(by_turn.keys())]


def _git_sha() -> str | None:
    try:
        return (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL
            )
            .decode()
            .strip()
        )
    except Exception:
        return None


def _parse_pass_fail(response: Any) -> dict[str, str]:
    """Best-effort parser for the `PASS / FAIL + justification` Gemini reply.

    Falls back to `{result: ERROR, ...}` if Gemini returned None, and to
    `{result: UNKNOWN, justification: <full text>}` if neither PASS nor FAIL
    appears in the response.
    """
    if response is None:
        return {
            "result": "ERROR",
            "justification": "Gemini returned no response.",
        }
    text = response if isinstance(response, str) else str(response)
    upper = text.upper()
    if "PASS" in upper.split():
        result = "PASS"
    elif "FAIL" in upper.split():
        result = "FAIL"
    elif text.lstrip().upper().startswith("PASS"):
        result = "PASS"
    elif text.lstrip().upper().startswith("FAIL"):
        result = "FAIL"
    else:
        return {"result": "UNKNOWN", "justification": text.strip()}
    return {"result": result, "justification": text.strip()}


def _gcloud_account() -> str | None:
    try:
        out = subprocess.check_output(
            ["gcloud", "config", "get-value", "account"],
            stderr=subprocess.DEVNULL,
        )
        return out.decode().strip() or None
    except Exception:
        return None
