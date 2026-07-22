# Long-running Harness Engineering: the 200-page case

This chapter explains the engineering added after a real pathological page blocked a
200-page OCR translation. It is deliberately about system behavior, not prompt tricks.

## 1. Data plane and control plane

The data plane produces content:

```text
PDF -> local OCR -> Vision verification -> translation -> edit -> QA -> render
```

The control plane decides whether that work is healthy and publishable:

```text
manifest -> budgets/retry -> circuit breaker -> DLQ/review -> release gate
```

A checkpoint answers "what result do we have?" A manifest answers "where is every unit
of work?" A trace answers "what happened?" A release report answers "may we ship it?"
These are separate contracts and should not be collapsed into one JSON blob.

## 2. Page state machine

Each OCR page moves through explicit states:

```text
pending
  -> ocr_started
  -> local_ocr_ready
  -> vision_verified -----------------------> translatable
                    \
                     -> ocr_fallback -> pending_review -> approved/rejected

Any unrecovered exception -> failed -> dead-letter queue
```

Durable truth lives under `.work/<document>/`:

- `pages-layout-ocr-v1/page-NNNN.txt`: transcription checkpoint;
- `page-NNNN.review.json`: degraded-source marker;
- `page-manifest.json`: per-page operational state;
- `dead-letters.json`: exceptional items and their lifecycle;
- `state.json`: translation checkpoint;
- `harness-events.jsonl`: append-only execution evidence.

## 3. Failure taxonomy and policy

| Failure | Retry? | Fallback? | Release effect |
|---|---:|---:|---|
| timeout / connection / 429 / 5xx | yes, bounded | local OCR for Vision | review required |
| empty response | yes, bounded | local OCR for Vision | review required |
| truncated JSON / runaway output | yes, bounded | local OCR for Vision | review required |
| schema/business contract violation | no blind retry | no | blocked |
| budget exceeded | no | no | blocked |
| circuit open | no provider call | review-gated OCR | review required |

Retries are real provider calls. They consume call/input budgets and appear in the trace.
Vision has a stricter retry limit because one pathological page can otherwise consume many
minutes. The HTTP client has a 120-second request deadline, and SDK-internal retries are
disabled so the harness remains the single observable retry owner.

## 4. Page 29 incident

Page 29 contains long digit sequences, mathematical notation, and Greek symbols. Gemini
repeatedly produced an abnormally large or truncated structured response. The evolution was:

```text
old behavior:
page 29 -> wait ~4 minutes -> invalid JSON -> whole run stops

bounded retry behavior:
page 29 -> three long attempts -> all fail -> whole run still stops

current behavior:
page 29 -> 120s deadline -> one retry -> 504
        -> save local OCR + review marker + DLQ item
        -> continue page 30
```

This preserves two independent properties:

- liveness: one bad page cannot kill 200 pages;
- correctness: degraded OCR cannot silently pass the release gate.

## 5. Circuit breaker

Retry handles an individual call. A circuit breaker handles a failing dependency.

After a configured number of consecutive terminal transient failures:

1. the circuit opens;
2. later provider calls fail fast without spending model-call budget;
3. after cooldown, one half-open probe is allowed;
4. success closes the circuit; failure opens it again.

Important trace events are `circuit_opened`, `circuit_rejected`, `circuit_half_open`, and
`circuit_closed`. The breaker is process-local; a distributed deployment would store this
state in shared infrastructure.

## 6. Dead-letter lifecycle

A DLQ is not just an error log. Each key is idempotent, for example:

```text
vision_transcription:page-29
```

Its lifecycle is:

```text
pending -> retrying -> resolved
```

Repeated failures increment the same item's failure count instead of creating duplicates.
Use:

```powershell
python -m book_translator dead-letters ".\input\book.pdf"
python -m book_translator retry-page ".\input\book.pdf" 29
```

Retrying a page deletes only that page's positioned-OCR JSON and math evidence, reruns the
killable local OCR worker, reclassifies formula/prose/mixed candidates, and replaces only
that page's prose segments/math assets. Run
`translate` again afterward to translate the replaced prose segments. Low-confidence OCR
segments remain behind the human review gate:

```powershell
python -m book_translator review-page ".\input\book.pdf" 29 approve
```

## 7. Release gate

Rendering a file is not permission to ship it. Every run writes:

```text
outputs/<document>.release-report.json
```

`final_ready` is false when any of these holds:

- not all pages were extracted;
- any non-math segment is untranslated;
- review is pending or rejected;
- layout render QA has a violation.
- source math evidence is missing/tampered, verified LaTeX cannot be rendered, inline
  `$...$` spans changed, or translated text covers a formula;
- corrupt source text geometry is not covered by either a prose frame or math asset.

The POC may intentionally produce useful draft files while the release report remains false.
Only `final_ready=true` is a release decision.

## 8. Operational commands

```powershell
# Live progress plus exceptional pages
python -m book_translator status ".\input\book.pdf" --pages

# Pending exceptional work
python -m book_translator dead-letters ".\input\book.pdf"

# Re-run one positioned-OCR/math-asset page (only when the main run is stopped)
python -m book_translator retry-page ".\input\book.pdf" 29

# Explicit human decision after inspection
python -m book_translator review-page ".\input\book.pdf" 29 approve
```

`run.lock` rejects a second mutating process for the same document. Read-only status commands
remain safe while a run is active.

## 9. The eight output questions

For every AI output, ask:

1. What is its contract?
2. Which source/context produced it?
3. Which model, prompt, and version produced it?
4. Did schema validation pass?
5. Was fidelity/completeness independently verified?
6. What retry, timeout, and fallback policy applied?
7. Can it resume without duplicate work?
8. Has a release or human-review gate authorized publication?

## 10. Honest maturity boundary

This repository is now both a strong harness reference and a platform implementation. It has
SQL/Redis coordination, worker leases, metrics/tracing, optional encrypted object storage,
provider failover, currency estimates, and a layout-aware OCR renderer. Container E2E and
controlled dependency-failure recovery have been verified. What remains is organization-specific
load/SLO, backup/restore, key rotation, enterprise IdP, and cloud security work. RAG remains a separate downstream
capability and is not required for the translation orchestration contract.
