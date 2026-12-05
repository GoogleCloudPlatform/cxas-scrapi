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

import asyncio
import hashlib
import logging
import math
import threading
import time
import typing
from typing import Any

from google import genai
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)

logger = logging.getLogger(__name__)

DEFAULT_DECISIONS_MODEL = "gemini-decision-exp"
DEFAULT_GEMINI_API_DECISIONS_MODEL = "gemini-decision-1"
_DEFAULT_VERTEX_DECISIONS_ENDPOINT = "https://aiplatform.googleapis.com"
_DEFAULT_GEMINI_API_DECISIONS_ENDPOINT = (
    "https://generativelanguage.googleapis.com"
)


def _is_retryable_decisions_error(exc: BaseException) -> bool:
    """Returns False for deterministic local errors and non-transient 4xx/501."""
    if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
        return False
    status_code = (
        getattr(exc, "status_code", None)
        or getattr(exc, "code", None)
        or getattr(getattr(exc, "response", None), "status_code", None)
    )
    if isinstance(status_code, int) and (
        (400 <= status_code < 500 and status_code not in (408, 409, 429))
        or status_code == 501
    ):
        return False
    msg = str(exc)
    if any(
        code in msg
        for code in (
            "PERMISSION_DENIED",
            "UNAUTHENTICATED",
            "NOT_FOUND",
            "INVALID_ARGUMENT",
            "UNIMPLEMENTED",
        )
    ):
        return False
    return True


def _redact_secret(text: str, secret: str | None) -> str:
    """Redacts `secret` (if non-empty) from `text` prior to logging."""
    if secret:
        return text.replace(secret, "[REDACTED]")
    return text


def _log_before_sleep(retry_state: RetryCallState) -> None:
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    is_quota = exc is not None and (
        "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc)
    )
    err_msg = (
        "Quota/Rate Limit Exhausted"
        if is_quota
        else f"{type(exc).__name__}: {exc}"
    )
    sleep_s = retry_state.next_action.sleep if retry_state.next_action else 0.0
    logger.warning(
        f"  Attempt {retry_state.attempt_number} failed: {err_msg} "
        f"(retrying in {sleep_s:.1f}s)..."
    )


class GeminiGenerate:
    """A wrapper for the Gemini client to generate content."""

    def __init__(
        self,
        project_id: str,
        location: str = "global",
        credentials: typing.Any = None,
        model_name: str = "gemini-3.1-pro-preview",
        max_concurrent_requests: int = 3,
    ) -> None:
        """Initializes the GeminiGenerate client.

        Args:
            project_id: Google Cloud project ID.
            location: Vertex AI location. Defaults to 'global'.
            credentials: Optional Google Cloud credentials.
            model_name: The Gemini model name to use. Defaults to
              'gemini-3.1-pro-preview'.
            max_concurrent_requests: Limits the maximum number of simultaneous
              API calls to avoid 429 Quota Exhaustion.
        """
        self.model_name = model_name
        logger.info(
            f"Initializing GeminiGenerate with model: {self.model_name} "
            f"(Max Concurrency: {max_concurrent_requests})"
        )
        self.project_id = project_id
        self.location = location
        self.credentials = credentials
        self._creds_lock = threading.Lock()
        self._adc_credentials: typing.Any = None
        self._thread_local = threading.local()
        self.semaphore = asyncio.Semaphore(max_concurrent_requests)

    @property
    def client(self) -> genai.Client:
        """Get or create a thread-local genai.Client instance."""
        if not hasattr(self._thread_local, "client"):
            self._thread_local.client = genai.Client(
                vertexai=True,
                project=self.project_id,
                location=self.location,
                credentials=self.credentials,
            )
        return self._thread_local.client

    @property
    def decisions_client(self) -> genai.Client:
        """Get or create a thread-local genai.Client pinned to location='global'.

        Vertex AI Decisions API is served exclusively at `locations/global`.
        """
        return self._get_decisions_client()

    def _get_decisions_client(
        self,
        project_id: str | None = None,
        endpoint: str | None = None,
        api_key: str | None = None,
    ) -> genai.Client:
        """Returns a thread-local genai.Client configured for Decisions API."""
        target_endpoint = endpoint.rstrip("/") if endpoint else None
        if api_key:
            cache: dict[tuple[Any, ...], genai.Client] = getattr(
                self._thread_local, "decisions_clients", {}
            )
            key_digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
            cache_key = ("gemini_api", target_endpoint, key_digest)
            if cache_key not in cache:
                http_options: dict[str, Any] = {"api_version": "v1beta"}
                if target_endpoint:
                    http_options["base_url"] = target_endpoint
                cache[cache_key] = genai.Client(
                    vertexai=False,
                    api_key=api_key,
                    http_options=http_options,
                )
                self._thread_local.decisions_clients = cache
            return cache[cache_key]

        target_project = project_id or self.project_id
        if (
            target_project == self.project_id
            and target_endpoint is None
            and self.location == "global"
        ):
            return self.client

        cache = getattr(self._thread_local, "decisions_clients", {})
        cache_key = ("vertex", target_project, target_endpoint)
        if cache_key not in cache:
            if self.location != "global":
                logger.info(
                    "Vertex Decisions API requires location='global'; "
                    "overriding configured vertex_location=%r for Decisions "
                    "calls.",
                    self.location,
                )
            client_kwargs: dict[str, Any] = {
                "vertexai": True,
                "project": target_project,
                "location": "global",
                "credentials": self.credentials,
            }
            if target_endpoint:
                client_kwargs["http_options"] = {"base_url": target_endpoint}
            cache[cache_key] = genai.Client(**client_kwargs)
            self._thread_local.decisions_clients = cache
        return cache[cache_key]

    def _build_contents(
        self,
        prompt: str | list[Any],
        audio_path: str | None = None,
        audio_bytes: bytes | None = None,
    ) -> list[Any]:
        """Helper to construct contents for the model including audio."""
        contents = []
        if isinstance(prompt, list):
            contents.extend(prompt)
        else:
            contents.append(prompt)

        if audio_bytes:
            contents.append(
                genai.types.Part.from_bytes(
                    data=audio_bytes, mime_type="audio/wav"
                )
            )
        elif audio_path:
            with open(audio_path, "rb") as f:
                contents.append(
                    genai.types.Part.from_bytes(
                        data=f.read(), mime_type="audio/wav"
                    )
                )
        return contents

    def _build_generation_config(
        self,
        system_prompt: str | None = None,
        response_mime_type: str | None = None,
        response_schema: Any | None = None,
        temperature: float | None = 1.0,
        thinking_level: str | None = None,
    ) -> genai.types.GenerateContentConfig | None:
        """Helper to construct GenerateContentConfig for the GenAI SDK."""
        config_args = {}
        if system_prompt:
            config_args["system_instruction"] = system_prompt
        if response_mime_type:
            config_args["response_mime_type"] = response_mime_type
        if response_schema:
            config_args["response_schema"] = response_schema
        if temperature is not None:
            config_args["temperature"] = temperature
        if thinking_level:
            config_args["thinking_config"] = genai.types.ThinkingConfig(
                thinking_level=thinking_level
            )

        if config_args:
            return genai.types.GenerateContentConfig(**config_args)
        return None

    def generate(
        self,
        prompt: str | list[Any],
        system_prompt: str | None = None,
        model_name: str | None = None,
        response_mime_type: str | None = None,
        response_schema: Any | None = None,
        temperature: float | None = 1.0,
        thinking_level: str | None = None,
        audio_path: str | None = None,
        audio_bytes: bytes | None = None,
    ) -> Any | None:
        """Generates content using the Gemini model.

        Args:
            prompt: The user prompt (can be a list for multi-part contents).
            system_prompt: Optional system prompt/instruction.
            model_name: Optional override for the model name.
            response_mime_type: Optional MIME type for the response (e.g.,
              'application/json').
            response_schema: Optional Pydantic model or schema for structured
              output.
            temperature: Optional temperature setting. Defaults to 1.0.
            thinking_level: Optional Vertex `ThinkingConfig` budget; one of
              "low" / "medium" / "high". `None` disables thinking entirely.
            audio_path: Optional path to an audio file.
            audio_bytes: Optional raw audio bytes.

        Returns:
            The generated text response or parsed object, or None on failure.
        """
        target_model = model_name or self.model_name

        config = self._build_generation_config(
            system_prompt=system_prompt,
            response_mime_type=response_mime_type,
            response_schema=response_schema,
            temperature=temperature,
            thinking_level=thinking_level,
        )

        contents = self._build_contents(prompt, audio_path, audio_bytes)

        try:
            for attempt in Retrying(
                stop=stop_after_attempt(5),
                wait=wait_exponential(multiplier=10, exp_base=1.5)
                + wait_random(0, 3),
                sleep=time.sleep,
                before_sleep=_log_before_sleep,
                reraise=True,
            ):
                with attempt:
                    response = self.client.models.generate_content(
                        model=target_model, contents=contents, config=config
                    )
                    if (
                        response_mime_type == "application/json"
                        and response_schema
                    ):
                        return response.parsed
                    return response.text
        except Exception:
            logger.exception("  Gemini generation failed after all retries.")
            return None

    def generate_with_parts(
        self,
        parts: list[Any],
        system_prompt: str | None = None,
        model_name: str | None = None,
        response_mime_type: str | None = None,
        response_schema: Any | None = None,
        temperature: float | None = 1.0,
        thinking_level: str | None = None,
    ) -> Any | None:
        """Generates content from a list of multimodal Parts.

        Useful for audio analysis where one part is a `genai.types.Part`
        constructed via `from_uri(gs://..., mime_type='audio/wav')` or
        `from_bytes(data=..., mime_type=...)`, and another part is a text
        prompt.

        Args:
            parts: List of `genai.types.Part` (or strings — converted to text
              parts automatically).
            system_prompt: Optional system instruction.
            model_name: Optional override for the model name.
            response_mime_type: Optional MIME type (e.g. 'application/json').
            response_schema: Optional schema for structured output.
            temperature: Sampling temperature.
            thinking_level: Optional Vertex `ThinkingConfig` budget; one of
              "low" / "medium" / "high". `None` disables thinking entirely.
        """
        target_model = model_name or self.model_name

        contents = []
        for part in parts:
            if isinstance(part, str):
                contents.append(genai.types.Part.from_text(text=part))
            else:
                contents.append(part)

        config = self._build_generation_config(
            system_prompt=system_prompt,
            response_mime_type=response_mime_type,
            response_schema=response_schema,
            temperature=temperature,
            thinking_level=thinking_level,
        )

        try:
            response = self.client.models.generate_content(
                model=target_model, contents=contents, config=config
            )
            if response_mime_type == "application/json" and response_schema:
                return response.parsed
            return response.text
        except Exception:
            logger.exception("Gemini multimodal generation failed")
            return None

    async def create_cache(
        self,
        system_prompt: str,
        shared_content: str,
        ttl_seconds: int = 300,
    ) -> str | None:
        """Creates a Gemini context cache for shared prompt content.

        Returns the cache resource name on success, or None if the API call
        fails (e.g. content below the minimum token threshold). Callers should
        treat None as a signal to fall back to uncached generation.
        """
        try:
            cache = await self.client.aio.caches.create(
                model=self.model_name,
                config={
                    "system_instruction": system_prompt,
                    "contents": [
                        genai.types.Content(
                            role="user",
                            parts=[
                                genai.types.Part.from_text(text=shared_content)
                            ],
                        )
                    ],
                    "ttl": f"{ttl_seconds}s",
                },
            )
            logger.info("Created Gemini context cache: %s", cache.name)
            return cache.name
        except Exception as exc:
            logger.warning(
                "Cache creation failed (will proceed uncached): %s", exc
            )
            return None

    async def delete_cache(self, cache_name: str) -> None:
        """Deletes a Gemini context cache by resource name."""
        try:
            await self.client.aio.caches.delete(name=cache_name)
            logger.info("Deleted Gemini context cache: %s", cache_name)
        except Exception as exc:
            logger.warning("Cache deletion failed for %s: %s", cache_name, exc)

    async def generate_async(
        self,
        prompt: str | list[Any],
        system_prompt: str | None = None,
        model_name: str | None = None,
        response_mime_type: str | None = None,
        response_schema: Any | None = None,
        max_retries: int = 5,
        base_delay_seconds: int = 10,
        temperature: float | None = 1.0,
        audio_path: str | None = None,
        audio_bytes: bytes | None = None,
        cached_content_name: str | None = None,
    ) -> Any | None:
        """Generates content asynchronously using the Gemini model.

        Args:
            prompt: The user prompt (per-call content only when using a cache).
            system_prompt: Optional system prompt/instruction. Ignored when
              cached_content_name is provided (system prompt lives in cache).
            model_name: Optional override for the model name.
            response_mime_type: Optional MIME type for the response (e.g.,
              'application/json').
            response_schema: Optional Pydantic model or schema for structured
              output.
            max_retries: Maximum number of retries for transient errors.
            base_delay_seconds: Base delay for exponential backoff.
            temperature: Optional temperature setting. Defaults to 1.0.
            audio_path: Optional path to an audio file.
            audio_bytes: Optional raw audio bytes.
            cached_content_name: Optional resource name returned by
              create_cache(). When provided, system_prompt is ignored and the
              generation config references the cache instead.

        Returns:
            The generated text response or parsed object, or None on failure.
        """
        target_model = model_name or self.model_name

        if cached_content_name:
            config_args: dict = {"cached_content": cached_content_name}
            if temperature is not None:
                config_args["temperature"] = temperature
            config = genai.types.GenerateContentConfig(**config_args)
        else:
            config = self._build_generation_config(
                system_prompt=system_prompt,
                response_mime_type=response_mime_type,
                response_schema=response_schema,
                temperature=temperature,
            )

        contents = self._build_contents(prompt, audio_path, audio_bytes)

        if max_retries <= 0:
            return None

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(max_retries),
                wait=wait_exponential(
                    multiplier=base_delay_seconds, exp_base=1.5
                )
                + wait_random(0, 3),
                sleep=asyncio.sleep,
                before_sleep=_log_before_sleep,
                reraise=True,
            ):
                with attempt:
                    async with self.semaphore:
                        response = (
                            await self.client.aio.models.generate_content(
                                model=target_model,
                                contents=contents,
                                config=config,
                            )
                        )
                    if (
                        response_mime_type == "application/json"
                        and response_schema
                    ):
                        return response.parsed
                    return response.text
        except Exception:
            logger.exception("  ❌ All retry attempts failed. Check GCP quota.")
            return None

    def generate_embeddings(
        self, contents: list[str], model_name: str = "gemini-embedding-001"
    ) -> list[list[float] | None]:
        """Generates embeddings using the Gemini model.

        Args:
            contents: The list of texts to be embedded.
            model_name: Optional override for the model name.

        Returns:
            List of the generated embeddings.
        """
        target_model = model_name

        try:
            response = self.client.models.embed_content(
                model=target_model, contents=contents
            )
            if response.embeddings is not None:
                return [embedding.values for embedding in response.embeddings]
            return []
        except Exception:
            logger.exception("Gemini embedding generation failed")
            return []

    def _create_decision_rest(
        self,
        input_text: str,
        questions: dict[str, dict[str, Any]],
        model_name: str,
        project_id: str | None = None,
        endpoint: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """Fallback REST call to Decisions API when SDK lacks `.decisions`."""
        import requests

        if api_key:
            base_url = (
                endpoint or _DEFAULT_GEMINI_API_DECISIONS_ENDPOINT
            ).rstrip("/")
            url = f"{base_url}/v1beta/decisions"
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
        else:
            import google.auth
            from google.auth.transport.requests import Request as AuthRequest

            with self._creds_lock:
                creds = self.credentials or self._adc_credentials
                if creds is None:
                    creds, _ = google.auth.default(
                        scopes=[
                            "https://www.googleapis.com/auth/cloud-platform"
                        ]
                    )
                    self._adc_credentials = creds
                if not getattr(creds, "valid", False) or getattr(
                    creds, "expired", False
                ):
                    creds.refresh(AuthRequest())
                token = creds.token
                quota_project = getattr(creds, "quota_project_id", None)

            target_project = project_id or self.project_id
            if not target_project:
                raise ValueError(
                    "Vertex AI Decisions API requires a non-empty project_id."
                )
            base_url = (endpoint or _DEFAULT_VERTEX_DECISIONS_ENDPOINT).rstrip(
                "/"
            )
            url = (
                f"{base_url}/v1beta1/"
                f"projects/{target_project}/locations/global/decisions"
            )
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            if quota_project:
                headers["x-goog-user-project"] = quota_project

        payload = {
            "model": model_name,
            "input": input_text,
            "questions": questions,
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=120)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _parse_decision_answers(
        raw_answers: dict[str, Any],
    ) -> dict[str, dict[str, float]]:
        """Extracts finite `(noul, confidence)` pairs from SDK or REST answers."""
        parsed: dict[str, dict[str, float]] = {}
        for qid, ans in raw_answers.items():
            if isinstance(ans, dict):
                noul = ans.get("noul")
                confidence = ans.get("confidence")
            else:
                noul = getattr(ans, "noul", None)
                confidence = getattr(ans, "confidence", None)
            if noul is None or confidence is None:
                continue
            noul_val = float(noul)
            conf_val = float(confidence)
            if math.isfinite(noul_val) and math.isfinite(conf_val):
                parsed[qid] = {
                    "noul": noul_val,
                    "confidence": conf_val,
                }
        return parsed

    def create_decision(
        self,
        input_text: str,
        questions: dict[str, dict[str, Any]],
        model_name: str | None = None,
        project_id: str | None = None,
        endpoint: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, dict[str, float]] | None:
        """Evaluates structured decision questions via the Decisions API.

        Uses `google-genai`'s `client.decisions.create(...)` when available,
        falling back to REST for older SDK releases. Targets Vertex AI by
        default, or the public Gemini Developer API when `api_key` is provided.

        Args:
            input_text: Shared context string evaluated across all questions.
            questions: Mapping of `{question_id: question_dict}` (e.g.
              `{"q0": {"type": "noul", "instructions": "Did the agent...?"}}`).
            model_name: Decisions model ID. Defaults to `gemini-decision-1`
              when `api_key` is set, or `gemini-decision-exp` on Vertex AI.
            project_id: Optional GCP project override for Vertex Decisions API
              calls (defaults to `self.project_id`).
            endpoint: Optional API base URL override (defaults to the standard
              Vertex AI or Gemini Developer API endpoint).
            api_key: Optional Gemini Developer API key. When set, calls
              `generativelanguage.googleapis.com/v1beta/decisions`.

        Returns:
            Mapping of `{question_id: {"noul": float, "confidence": float}}`,
            or `None` if blocked by prompt safety feedback or if the call fails.
        """
        if not questions:
            return {}

        target_model = model_name or (
            DEFAULT_GEMINI_API_DECISIONS_MODEL
            if api_key
            else DEFAULT_DECISIONS_MODEL
        )

        try:
            client = self._get_decisions_client(
                project_id=project_id,
                endpoint=endpoint,
                api_key=api_key,
            )
            if hasattr(client, "decisions"):
                # google-genai's Decisions.create already performs built-in
                # exponential-backoff retries on 408/409/429/5XX, so avoid
                # wrapping it in a second Tenacity retry loop.
                response = client.decisions.create(
                    model=target_model,
                    input=input_text,
                    questions=questions,
                )
                prompt_feedback = getattr(response, "prompt_feedback", None)
                block_reason = getattr(prompt_feedback, "block_reason", None)
                if block_reason:
                    logger.warning(
                        "Decisions API blocked input (%s); falling "
                        "back to generative judge.",
                        block_reason,
                    )
                    return None
                raw_answers = getattr(response, "answers", None) or {}
                return self._parse_decision_answers(raw_answers)

            def _log_rest_retry(retry_state: RetryCallState) -> None:
                exc = (
                    retry_state.outcome.exception()
                    if retry_state.outcome
                    else None
                )
                err_msg = _redact_secret(
                    f"{type(exc).__name__}: {exc}" if exc else "unknown error",
                    api_key,
                )
                sleep_s = (
                    retry_state.next_action.sleep
                    if retry_state.next_action
                    else 0.0
                )
                logger.warning(
                    "  Decisions REST attempt %d failed: %s "
                    "(retrying in %.1fs)...",
                    retry_state.attempt_number,
                    err_msg,
                    sleep_s,
                )

            for attempt in Retrying(
                stop=stop_after_attempt(5),
                wait=wait_exponential(multiplier=10, exp_base=1.5)
                + wait_random(0, 3),
                sleep=time.sleep,
                retry=retry_if_exception(_is_retryable_decisions_error),
                before_sleep=_log_rest_retry,
                reraise=True,
            ):
                with attempt:
                    data = self._create_decision_rest(
                        input_text=input_text,
                        questions=questions,
                        model_name=target_model,
                        project_id=project_id,
                        endpoint=endpoint,
                        api_key=api_key,
                    )
                    prompt_feedback = (
                        data.get("prompt_feedback")
                        or data.get("promptFeedback")
                        or {}
                    )
                    block_reason = prompt_feedback.get(
                        "block_reason"
                    ) or prompt_feedback.get("blockReason")
                    if block_reason:
                        logger.warning(
                            "Decisions API blocked input (%s); falling "
                            "back to generative judge.",
                            block_reason,
                        )
                        return None
                    raw_answers = data.get("answers") or {}
                    return self._parse_decision_answers(raw_answers)
        except Exception as exc:
            logger.warning(
                "Decisions API call failed (%s); falling back to generative "
                "judge.",
                _redact_secret(str(exc), api_key),
            )
            return None
