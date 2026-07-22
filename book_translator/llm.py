from __future__ import annotations

import base64
import json
from typing import TypeVar

from google import genai
from google.genai import types
import httpx
from pydantic import BaseModel

from .config import Settings

T = TypeVar("T", bound=BaseModel)


class VertexExpressClient:
    def __init__(self, settings: Settings):
        self._primary_model = settings.model
        self._fallback_model = settings.fallback_model
        self._model = settings.model
        self._failovers = 0
        self._base_url = settings.llm_base_url
        self._timeout_ms = settings.request_timeout_ms
        self._api_key = settings.api_key
        # The harness owns retries so every provider attempt is budgeted/traced.
        if self._base_url:
            self._client = None
        else:
            self._client = genai.Client(
                vertexai=True,
                api_key=settings.api_key,
                http_options=types.HttpOptions(
                    timeout=settings.request_timeout_ms,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        self._prompt_tokens = 0
        self._candidate_tokens = 0
        self._total_tokens = 0

    def _record_usage(self, response) -> None:
        usage = getattr(response, "usage_metadata", None)
        if usage is None:
            return
        self._prompt_tokens += int(getattr(usage, "prompt_token_count", 0) or 0)
        self._candidate_tokens += int(getattr(usage, "candidates_token_count", 0) or 0)
        self._total_tokens += int(getattr(usage, "total_token_count", 0) or 0)

    def usage_summary(self) -> dict[str, object]:
        return {
            "prompt_tokens": self._prompt_tokens,
            "candidate_tokens": self._candidate_tokens,
            "total_tokens": self._total_tokens,
            "active_model": self._model,
            "primary_model": self._primary_model,
            "fallback_model": self._fallback_model,
            "failovers": self._failovers,
        }

    def _record_failure_for_failover(self, error: Exception) -> None:
        if not self._fallback_model or self._model == self._fallback_model:
            return
        message = str(error).lower()
        transient = isinstance(error, (TimeoutError, ConnectionError)) or any(
            marker in message for marker in ("429", "500", "502", "503", "504", "timeout",
                                               "temporar", "unavailable", "rate limit",
                                               "empty response")
        )
        if transient:
            self._model = self._fallback_model
            self._failovers += 1

    def _record_usage_openai(self, usage_dict: dict | None) -> None:
        if usage_dict is None:
            return
        self._prompt_tokens += int(usage_dict.get("prompt_tokens", 0) or 0)
        self._candidate_tokens += int(usage_dict.get("completion_tokens", 0) or 0)
        self._total_tokens += int(usage_dict.get("total_tokens", 0) or 0)

    def generate_structured(
        self,
        *,
        system_instruction: str,
        prompt: str,
        schema: type[T],
        temperature: float = 0.2,
    ) -> T:
        if self._base_url:
            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
            system_with_schema = (
                f"{system_instruction}\n\n"
                f"You MUST return a JSON object that strictly conforms to the following JSON schema:\n"
                f"{schema_json}"
            )
            payload = {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": system_with_schema},
                    {"role": "user", "content": prompt}
                ],
                "temperature": temperature,
                "response_format": {
                    "type": "json_object",
                    "schema": schema.model_json_schema()
                },
                "format": schema.model_json_schema()  # Native Ollama formatting constraint fallback
            }
            try:
                response = httpx.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                    timeout=self._timeout_ms / 1000.0,
                )
                response.raise_for_status()
            except Exception as error:
                self._record_failure_for_failover(error)
                raise
            resp_json = response.json()
            content = resp_json["choices"][0]["message"]["content"]
            self._record_usage_openai(resp_json.get("usage"))
            if not content:
                error = RuntimeError("Model returned an empty response from the provider.")
                self._record_failure_for_failover(error)
                raise error
            return schema.model_validate_json(content)

        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=temperature,
                    max_output_tokens=8192,
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                ),
            )
        except Exception as error:
            self._record_failure_for_failover(error)
            raise
        self._record_usage(response)
        if not response.text:
            error = RuntimeError("Model returned an empty response from the provider.")
            self._record_failure_for_failover(error)
            raise error
        return schema.model_validate_json(response.text)

    def generate_image_structured(
        self,
        *,
        system_instruction: str,
        prompt: str,
        image_bytes: bytes,
        schema: type[T],
        temperature: float = 0.0,
    ) -> T:
        if self._base_url:
            base64_image = base64.b64encode(image_bytes).decode("utf-8")
            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
            system_with_schema = (
                f"{system_instruction}\n\n"
                f"You MUST return a JSON object that strictly conforms to the following JSON schema:\n"
                f"{schema_json}"
            )
            payload = {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": system_with_schema},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/png;base64,{base64_image}"
                                }
                            }
                        ]
                    }
                ],
                "temperature": temperature,
                "response_format": {
                    "type": "json_object",
                    "schema": schema.model_json_schema()
                },
                "format": schema.model_json_schema()
            }
            try:
                try:
                    response = httpx.post(
                        f"{self._base_url}/chat/completions",
                        json=payload,
                        headers=headers,
                        timeout=self._timeout_ms / 1000.0,
                    )
                    response.raise_for_status()
                except Exception:
                    # Fallback to text-only if vision request fails
                    fallback_payload = {
                        "model": self._model,
                        "messages": [
                            {"role": "system", "content": system_with_schema},
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": temperature,
                        "response_format": {
                            "type": "json_object",
                            "schema": schema.model_json_schema()
                        },
                        "format": schema.model_json_schema()
                    }
                    response = httpx.post(
                        f"{self._base_url}/chat/completions",
                        json=fallback_payload,
                        headers=headers,
                        timeout=self._timeout_ms / 1000.0,
                    )
                    response.raise_for_status()
            except Exception as error:
                self._record_failure_for_failover(error)
                raise
            resp_json = response.json()
            content = resp_json["choices"][0]["message"]["content"]
            self._record_usage_openai(resp_json.get("usage"))
            if not content:
                error = RuntimeError("Vision model returned an empty response from the provider.")
                self._record_failure_for_failover(error)
                raise error
            return schema.model_validate_json(content)

        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(text=prompt),
                        types.Part.from_bytes(data=image_bytes, mime_type="image/png"),
                    ],
                ),
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=temperature,
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                ),
            )
        except Exception as error:
            self._record_failure_for_failover(error)
            raise
        self._record_usage(response)
        if not response.text:
            error = RuntimeError("Vision model returned an empty response from the provider.")
            self._record_failure_for_failover(error)
            raise error
        return schema.model_validate_json(response.text)
