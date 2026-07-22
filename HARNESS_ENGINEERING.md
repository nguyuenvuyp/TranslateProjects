# Harness Engineering with TranslatingProject

This repository is a teaching project for the engineering layer around AI models.
The model supplies probabilistic language capability; the harness supplies contracts,
state, budgets, retries, verification, review gates, and evidence about every run.

## Architecture

```text
PDF -> scene extraction -> specialized agents -> deterministic QA -> review gate
                              |                                               |
                              v                                               v
                       HarnessRuntime                               scene reconstruction
                       - hard budgets                               - remove source text
                       - retry policy                               - preserve image/vector
                       - JSONL trace                                - fixed typography
                       - prompt versions                            - geometry/pixel QA
                              |                                               |
                              v                                               v
                       atomic checkpoint                              final-ready gate
```

The pipeline is deliberately deterministic. The LLM does not choose arbitrary tools or
rewrite the workflow. It performs bounded language tasks inside typed Pydantic contracts.

## Reliability contract

Every agent invocation goes through `HarnessRuntime.invoke`:

1. Reserve call and input-character budget before execution.
2. Emit `agent_call_started` with run, call, agent, prompt, and segment identifiers.
3. Retry only errors classified as transient, with exponential backoff.
4. Never retry validation or business-logic errors blindly.
5. Emit success/failure with latency and attempt count.
6. Persist completed segment state with atomic file replacement.

Hard limits are configured with `MAX_MODEL_CALLS` and `MAX_INPUT_CHARS`. A retry is a
real provider call and consumes budget.

## Governance contract

QA has two independent layers:

- model review for meaning, tone, completeness, and terminology;
- deterministic rules for numeric tokens, URLs, and corrupt PDF text.

A segment with `qa_status=review` becomes `review_status=pending`. Pending or rejected
segments cannot pass the final-ready gate. A human must explicitly approve them.

```powershell
python -m book_translator status .\input\book.pdf
python -m book_translator review .\input\book.pdf p0001-b0003 approve
```

## Observability contract

Live runs append JSON events to `.work/harness-events.jsonl`. Each run also writes a
summary under `.work/<document>/run-<run_id>.summary.json`. The important dimensions are:

- `run_id`, `call_id`, `segment_id`;
- agent name and prompt version;
- input/output size and latency;
- attempts, retries, failures, and budget usage;
- translated and pending-review segment counts.

Never log API keys or full credentials. Production deployments should also configure
redaction or hashes for sensitive source text.

## Offline demo

The demo uses the same pipeline, contracts, renderer, checkpoint, trace, and budget
controller as a live run. Only the provider is replaced by `DemoLLMClient`. It injects a
transient timeout into the first translation so the retry path is visible and testable.

```powershell
.\.venv\Scripts\python.exe -m book_translator demo
```

Expected evidence:

- outputs in `outputs/harness-demo.bilingual.*`;
- trace in `.demo/harness-events.jsonl` containing one `agent_call_retry`;
- summary showing one retry and zero terminal failures.
- `outputs/harness-demo.render-report.json` showing `final_ready=true`.

## Reconstruction contract

For PDFs with a usable text layer, extraction and rendering are deliberately separate:

1. PyMuPDF reads text frames plus bounding boxes, font size, color, and style flags.
2. Translation and editing receive a line/character budget, but may never omit facts.
3. Redaction removes source text objects while preserving raster images and vector art.
4. The translated layer is measured with the same PDF text engine that writes it. Font
   size and bold/italic/underline are never silently changed.
5. The layout solver wraps and reflows frames sharing a lane without covering another
   text frame. Alpha masks prevent transparent image padding from becoming a false
   collision.
6. The render report blocks release for untranslated text, pending review, overflow,
   insertion failure, new visible-image collision, or a changed background.

This is a rebuild, not an overlay. The original page supplies the non-text scene; the
translated text layer is newly authored and independently verifiable.

For corrupt-font textbooks, `hybrid-ocr-math-latex-v7` adds a second reconstruction
contract:

1. Positioned OCR emits text, confidence, and a box for every detected line.
2. Corrupt embedded glyph geometry is still used to snap those boxes to the complete
   source line, even though its Unicode text is unusable.
3. Deterministic policy separates translatable prose from mathematical statements.
4. Every math candidate keeps an immutable source PNG with page, bounding box, and SHA-256
   as evidence, then enters a page-batched Formula Transcriber.
5. Pure formulas become validated LaTeX; mixed prose/math becomes translatable text with
   immutable `$...$` spans; false-positive prose returns to the translation queue.
6. Parse, confidence, number, hash, visual-similarity, inline-span, and layout gates decide
   whether LaTeX is rendered or source evidence is retained behind review.
7. Release fails for missing/tampered evidence, changed inline LaTeX, recognition review,
   uncovered source text, collision, overflow, or text insertion failure.

This illustrates a core harness principle: a model output is not the artifact contract.
The contract includes provenance, geometry, completeness, and independently checkable
release evidence.

## Regression evaluation

```powershell
.\.venv\Scripts\python.exe -m book_translator eval
```

The starter suite in `evals/fidelity.json` verifies number/URL preservation and detection
of corrupt PDF text. It is intentionally small. Grow it with reviewed examples before
using quality claims in production. A mature suite should measure:

- completeness and terminology compliance;
- human preference for natural language;
- formula/code preservation;
- layout overflow and visual similarity;
- latency, call count, and cost per page.

## Learning exercises

1. Change `MAX_MODEL_CALLS=1`, run a demo, and explain why it stops before overspend.
2. Change the injected failure from `TimeoutError` to `ValueError`; verify there is no retry.
3. Add a golden eval case that changes a citation or placeholder.
4. Make QA return `review`, inspect the held output, then approve it through the CLI.
5. Inject a provider timeout and explain why the next harness attempt uses the fallback model.
6. Configure provider prices, inspect token/cost evidence, then design a hard USD release budget.

If you can explain and implement those six exercises, you understand the core harness
skills: orchestration, contracts, reliability, observability, evaluation, governance,
and cost control.

## Long-running batch control plane

The 200-page OCR workflow adds a control plane beside the content checkpoint:

- `page-manifest.json`: per-page extraction source, progress, translation, and review counts;
- `dead-letters.json`: failed/fallback work with attempts, error provenance, and resolution state;
- `run.lock`: an OS-held document lock preventing two writers for one checkpoint;
- `<document>.release-report.json`: one publishability decision for OCR and layout documents.

The provider circuit opens after repeated terminal transient failures. Calls fail fast during
cooldown without consuming model-call budget; a later half-open probe closes the circuit on
success. OCR pages can degrade to local OCR only with a persistent review marker and DLQ item.

Operational commands:

```powershell
python -m book_translator status ".\input\book.pdf" --pages
python -m book_translator dead-letters ".\input\book.pdf"
python -m book_translator retry-page ".\input\book.pdf" 29
python -m book_translator review-page ".\input\book.pdf" 29 approve
```

Read [LONG_RUNNING_HARNESS.md](LONG_RUNNING_HARNESS.md) for the complete state machine,
page-29 incident analysis, release contract, and remaining production gaps.

## Platform boundary

The platform layer places the same harness behind FastAPI, durable SQL job state,
workers, Redis notification, final-ready-only vector indexing, chat, analytics, and MCP tools. Redis is not
the source of truth, and RAG is not allowed to index unreleased translations. Read
[PLATFORM_ENGINEERING.md](PLATFORM_ENGINEERING.md) for the architecture, commands, and
honest production boundary.
