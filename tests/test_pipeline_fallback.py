import json

from book_translator.config import Settings
from book_translator.harness import HarnessPolicy, HarnessRuntime, JsonlTracer
from book_translator.pipeline import TranslationPipeline


class BrokenVisionClient:
    def generate_image_structured(self, **kwargs):
        raise RuntimeError("Vision model returned an empty response.")


def test_vision_failure_falls_back_to_review_gated_local_ocr(tmp_path):
    runtime = HarnessRuntime(
        JsonlTracer(tmp_path / "events.jsonl"),
        HarnessPolicy(max_retries=3, retry_base_seconds=0),
    )
    settings = Settings(
        api_key="", model="test", source_language="English",
        target_language="Vietnamese", max_segment_chars=4500,
    )
    pipeline = TranslationPipeline(
        settings, tmp_path, llm=BrokenVisionClient(), runtime=runtime
    )
    pipeline._active_job_dir = tmp_path / ".work" / "book"

    result = pipeline._transcribe_page(29, b"fake-image", "usable local OCR")

    marker = pipeline._active_job_dir / "pages-layout-ocr-v1" / "page-0029.review.json"
    assert result == "usable local OCR"
    assert marker.exists()
    assert json.loads(marker.read_text(encoding="utf-8"))["page"] == 29
    assert runtime.retries == 1
    assert "vision_fallback_used" in (tmp_path / "events.jsonl").read_text(encoding="utf-8")
