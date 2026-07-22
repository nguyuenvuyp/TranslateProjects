from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from google import genai
from google.genai import types

from .config import Settings
from .platform_config import PlatformSettings


def normalize(vector: list[float]) -> list[float]:
    length = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / length for value in vector]


class EmbeddingProvider(Protocol):
    provider_id: str
    model_id: str
    version: str
    dimension: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


class FeatureHashEmbeddingProvider:
    provider_id = "local"
    model_id = "feature-hash-v1"
    version = "1"

    def __init__(self, dimension: int = 256):
        self.dimension = dimension

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        normalized = " ".join(re.findall(r"\w+", text.casefold(), flags=re.UNICODE))
        features = normalized.split()
        features.extend(
            normalized[index:index + 3] for index in range(max(0, len(normalized) - 2))
        )
        for feature in features:
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            number = int.from_bytes(digest, "big")
            vector[number % self.dimension] += -1.0 if number & 1 else 1.0
        return normalize(vector)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class GeminiEmbeddingProvider:
    provider_id = "gemini"
    version = "1"

    def __init__(self, settings: Settings, model_id: str, dimension: int = 256):
        if not settings.api_key:
            raise RuntimeError("Gemini semantic embeddings require VERTEX_EXPRESS_API_KEY.")
        self.model_id = model_id
        self.dimension = dimension
        self._client = genai.Client(
            vertexai=True,
            api_key=settings.api_key,
            http_options=types.HttpOptions(
                timeout=settings.request_timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def _embed(self, texts: list[str], task_type: str) -> list[list[float]]:
        response = self._client.models.embed_content(
            model=self.model_id,
            contents=texts,
            config=types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=self.dimension,
            ),
        )
        embeddings = getattr(response, "embeddings", None) or []
        if len(embeddings) != len(texts):
            raise RuntimeError(
                f"Embedding provider returned {len(embeddings)} vectors for {len(texts)} texts."
            )
        vectors = [normalize([float(value) for value in item.values]) for item in embeddings]
        if any(len(vector) != self.dimension for vector in vectors):
            raise RuntimeError("Embedding provider returned an unexpected vector dimension.")
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for index in range(0, len(texts), 64):
            vectors.extend(self._embed(texts[index:index + 64], "RETRIEVAL_DOCUMENT"))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], "RETRIEVAL_QUERY")[0]


def build_embedding_provider(settings: PlatformSettings) -> EmbeddingProvider:
    if settings.rag_embedding_provider == "local":
        return FeatureHashEmbeddingProvider(settings.rag_embedding_dim)
    if settings.rag_embedding_provider == "gemini":
        if settings.rag_embedding_model == "feature-hash-v1":
            raise ValueError("Set RAG_EMBEDDING_MODEL for the Gemini embedding provider.")
        return GeminiEmbeddingProvider(
            Settings.load(require_key=True),
            settings.rag_embedding_model,
            settings.rag_embedding_dim,
        )
    raise ValueError(f"Unknown RAG_EMBEDDING_PROVIDER: {settings.rag_embedding_provider}")
