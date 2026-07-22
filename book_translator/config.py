from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    api_key: str
    model: str
    source_language: str
    target_language: str
    max_segment_chars: int
    max_model_calls: int = 10_000
    max_input_chars: int = 15_000_000
    max_retries: int = 2
    retry_base_seconds: float = 0.5
    request_timeout_ms: int = 120_000
    circuit_failure_threshold: int = 3
    circuit_cooldown_seconds: float = 60.0
    local_ocr_timeout_seconds: float = 90.0
    fallback_model: str | None = None
    input_cost_per_million_usd: float = 0.0
    output_cost_per_million_usd: float = 0.0
    llm_base_url: str | None = None

    @classmethod
    def load(cls, require_key: bool = True) -> "Settings":
        load_dotenv()
        api_key = os.getenv("VERTEX_EXPRESS_API_KEY", "").strip()
        llm_base_url = os.getenv("LLM_BASE_URL", "").strip() or None
        if require_key and not api_key and not llm_base_url:
            raise RuntimeError(
                "Missing VERTEX_EXPRESS_API_KEY. Copy .env.example to .env "
                "and add the key locally. Never paste the key into source code."
            )
        return cls(
            api_key=api_key,
            model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
            source_language=os.getenv("SOURCE_LANGUAGE", "English").strip(),
            target_language=os.getenv("TARGET_LANGUAGE", "Vietnamese").strip(),
            max_segment_chars=int(os.getenv("MAX_SEGMENT_CHARS", "4500")),
            max_model_calls=int(os.getenv("MAX_MODEL_CALLS", "10000")),
            max_input_chars=int(os.getenv("MAX_INPUT_CHARS", "15000000")),
            max_retries=int(os.getenv("MAX_RETRIES", "2")),
            retry_base_seconds=float(os.getenv("RETRY_BASE_SECONDS", "0.5")),
            request_timeout_ms=int(os.getenv("REQUEST_TIMEOUT_MS", "120000")),
            circuit_failure_threshold=int(os.getenv("CIRCUIT_FAILURE_THRESHOLD", "3")),
            circuit_cooldown_seconds=float(os.getenv("CIRCUIT_COOLDOWN_SECONDS", "60")),
            local_ocr_timeout_seconds=float(os.getenv("LOCAL_OCR_TIMEOUT_SECONDS", "90")),
            fallback_model=os.getenv("FALLBACK_GEMINI_MODEL", "").strip() or None,
            input_cost_per_million_usd=float(os.getenv("INPUT_COST_PER_MILLION_USD", "0")),
            output_cost_per_million_usd=float(os.getenv("OUTPUT_COST_PER_MILLION_USD", "0")),
            llm_base_url=llm_base_url,
        )
