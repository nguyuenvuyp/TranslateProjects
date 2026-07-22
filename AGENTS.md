# TranslatingProject agent contract

## Objective

Maintain a reliable, resumable Document AI platform. A change is complete only when the
relevant behavior is verified by tests, evals, and the offline end-to-end demo when applicable.

## Safety and scope

- Preserve the existing CLI and public API unless the task explicitly changes their contract.
- Preserve user inputs, checkpoints, outputs, and unrelated local changes.
- Never read aloud, print, commit, or copy credentials from `.env`.
- Do not call paid model APIs, deploy, push, publish, or mutate external systems unless the
  user explicitly authorizes that action.
- Use the offline demo for routine verification.
- Treat `final_ready=true` as the only publishability decision.
- Index only final-ready translations into RAG.

## Translation artifact contract

- Translate every ordinary prose segment; do not silently omit content.
- Reconstruct standalone formulas from validated LaTeX when the formula gate passes.
- Preserve every inline `$...$` span byte-for-byte while translating surrounding prose.
- Retain the hashed source crop as evidence and fallback; never release uncertain LaTeX silently.
- Do not silently change font size, bold, italic, or underline.
- Preserve numbers, URLs, citations, names, and placeholders.
- Do not weaken a verifier or delete a failing test to make a gate pass.

## Repair loop

1. Reproduce the failure with the smallest relevant command.
2. Record the exact failing test, page, segment, stage, and error class.
3. Classify the root cause as code, contract/eval, document extraction, environment,
   transient provider, or missing authority/credential.
4. Inspect only the smallest relevant code path and preserve unrelated changes.
5. Implement the smallest safe correction.
6. Run a targeted test or direct reproduction first.
7. Run `scripts/verify.ps1` before declaring the work complete.
8. Repeat while new evidence points to an in-scope code defect.
9. Stop and report evidence when progress requires a paid API call, destructive migration,
   external deployment, unavailable dependency, or new product decision.

## Definition of done

- The original failure is resolved by a reproducible check.
- Targeted and full tests pass.
- Deterministic translation and RAG evals pass.
- The offline platform demo passes for pipeline/platform changes.
- No secret or user artifact was exposed or destroyed.
- Unverified external-runtime claims are clearly reported.

## Commands

```powershell
.\scripts\verify.cmd
```

Docker-related changes additionally require `docker compose config --quiet` and a build when
Docker is available. Database model changes require an Alembic migration and migration tests.

## Final report

State the root cause or objective, files changed, verification evidence, remaining limitations,
and any external action still required from the user.
