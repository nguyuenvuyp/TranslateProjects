from book_translator.agents import (
    FormulaTranscriberAgent,
    TranslatorAgent,
    VisionTranscriberAgent,
)
from book_translator.models import (
    FormulaRecognition,
    FormulaRecognitionBatch,
    PageTranscription,
)
from book_translator.prompt_registry import load_prompt


class FakeVisionClient:
    def __init__(self):
        self.kwargs = None

    def generate_image_structured(self, **kwargs):
        self.kwargs = kwargs
        return PageTranscription(page_number=1, full_text="Page five text")


def test_vision_printed_page_number_does_not_override_pdf_index():
    client = FakeVisionClient()
    agent = VisionTranscriberAgent(client)

    assert agent.run(5, b"image", "ocr hint") == "Page five text"
    artifact = load_prompt(agent.PROMPT_VERSION)
    assert client.kwargs["system_instruction"] == artifact.content
    assert agent.PROMPT_HASH == artifact.sha256


def test_translation_prompt_is_a_versioned_markdown_artifact():
    artifact = load_prompt(TranslatorAgent.PROMPT_VERSION)
    assert artifact.path.suffix == ".md"
    assert len(artifact.sha256) == 64
    assert "Never summarize" in artifact.content


class FakeFormulaClient:
    def generate_image_structured(self, **kwargs):
        return FormulaRecognitionBatch(
            page_number=6,
            items=[
                FormulaRecognition(
                    asset_id="p0006-m0004",
                    kind="formula",
                    latex=r"0 \leq a_j < m_j",
                    confidence=0.99,
                )
            ],
        )


def test_formula_transcriber_enforces_exact_asset_contract():
    agent = FormulaTranscriberAgent(FakeFormulaClient())

    result = agent.run(
        6,
        b"contact-sheet",
        [{"asset_id": "p0006-m0004", "ocr_hint": "0 <= aj < mj"}],
    )

    assert result.items[0].latex == r"0 \leq a_j < m_j"
    assert agent.PROMPT_HASH == load_prompt(agent.PROMPT_VERSION).sha256
