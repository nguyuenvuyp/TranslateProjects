from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class PromptArtifact:
    version: str
    content: str
    sha256: str
    path: Path


@lru_cache(maxsize=64)
def load_prompt(version: str) -> PromptArtifact:
    root = Path(__file__).resolve().parent.parent
    path = root / "prompts" / f"{version}.md"
    if not path.is_file():
        raise RuntimeError(f"Prompt artifact does not exist: {path}")
    content = path.read_text(encoding="utf-8").strip()
    if not content:
        raise RuntimeError(f"Prompt artifact is empty: {path}")
    return PromptArtifact(
        version=version,
        content=content,
        sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        path=path,
    )
