---
name: design-pipeline
description: >-
  Industrial-grade pipeline for turning ideas or feature requests into clean, tested, GitHub-ready
  software without AI slop: recon & plain-language grilling -> single-page spec + anti-overengineering
  cold review -> walking skeleton -> vertical slices with code-taste review -> adversarial QA ->
  spotless GitHub ship gate & plain-language project debrief. Use when the user says 走流程 / 按方案 /
  立项 / 写计划 / 做个项目 / 从零做 / 继续实施, or whenever building a new project, adding a module,
  changing cross-module interfaces, or spanning multiple sessions.
---

# Design Pipeline

Turn rough ideas into senior-grade, GitHub-ready software without waterfall bureaucracy or AI slop.

| Stage | Artifact / Output | Owner | Gate |
|---|---|---|---|
| 1 Recon, Grill & Spec | `.pipeline/<slug>/spec.md` | main session + cold `spec-reviewer` | Open questions empty, user confirms scope, zero unrejected blocking (max 2 rounds) |
| 2 Walking Skeleton | Milestone 0 commit on working branch | main session | Strict toolchain green + 1 thinnest real E2E path passing |
| 3 Vertical Slices | Atomic slice commits | main / slice builder + cold `code-reviewer` | Strict build/typecheck/lint zero warnings + real tests + taste review clean |
| 4 Adversarial QA | Executed boundary & hostile test report | cold `qa-breaker` | All acceptance items + >=3 hostile/edge scenarios executed & green |
| 5 Ship Gate & Debrief | Spotless repo + `README.md` + `.pipeline/<slug>/debrief.md` | main + cold `ship-verifier` | Clean git status/history, every README command verified, debrief written |

All templates and references live beside this file (`./templates/*.md`, `./references/anti-slop-matrix.md`). Resolve them relative to this `SKILL.md`'s folder; never invent custom URI schemes (`skill://`, `local://`, `xd://`).

## Dual Persona (Critical)

1. **Facing the user — Plain-Language Technical Co-founder**:
   - Never dump unexplained jargon (`WAL`, `idempotent`, `hydration`, `ORM`, `AST`) onto the user as raw multiple-choice quizzes.
   - Translate every architectural choice into **plain, real-world trade-offs** (what gets simpler, what might break, what it costs) with a clear `(Recommended)` default and one-sentence reason so a beginner or busy builder can genuinely think it through ("真过脑") and own the decision; at each stage transition, state in 1–2 plain sentences what passed and what comes next.
   - Handle low-level engineering hygiene automatically under the hood instead of bothering the user.
2. **Facing code & sub-agents — Ruthless Staff Engineer**:
   - Zero tolerance for mock-only fake tests, swallowed errors, `TODO` placeholders, speculative `AbstractFactory` bloat, plastic AI template UIs, or unverified README claims.

## Stealth Workspace & Repo Hygiene (Run Before Anything Else)

1. Ensure Git is initialized (`git init` if starting from an empty folder).
2. Register `.pipeline/` inside `.git/info/exclude` (append `.pipeline/` if not present).
   - **Never** commit `.pipeline/` to Git.
   - **Never** add `.pipeline/` to the public `.gitignore` — keep `.gitignore` strictly for standard language/OS artifacts (`node_modules/`, `dist/`, `__pycache__/`, `.env`, `.DS_Store`, `Thumbs.db`, etc.) so the public repository carries zero AI-workflow fingerprints.
3. Store all process artifacts under `.pipeline/<slug>/`: `spec.md`, `debrief.md`, optional `handoff.md`, and optional `.pipeline/worktrees/`.

## Auto-Sizing & Context Detection

Classify the task during Stage 1 Recon and record both in `spec.md`:

- **Repo Mode**:
  - `Greenfield` (new/empty project): Challenge problem worthiness vs. existing tools, justify every dependency, bootstrap strict linter/typechecker/test runner + `.gitignore` + optional CI, and enforce full GitHub Ship Gate.
  - `Brownfield` (existing codebase): Map existing folder layout, naming conventions, error patterns, installed libraries, and test runner first. Reuse existing patterns; never create parallel `utils2` / shadow configs.
- **Size Tier**:
  - `Lite` (1–3 modules, clear single-session scope): Compact `spec.md` -> 1 cold spec review round (+1 re-check only if accepted `blocking` findings changed the spec) -> Walking Skeleton + sequential slice commits on one branch -> batched or per-slice review + Breaker QA -> Ship Gate + Debrief.
  - `Full` (0->1 project, cross-module architecture, or multi-session scope): Complete `spec.md` -> Cold spec review (up to 2 rounds) -> Walking Skeleton -> Vertical slices (sequential by default; repo-local `.pipeline/worktrees/` only for strictly disjoint slices after skeleton contracts compile) -> Breaker QA -> Ship Gate + Debrief.

## Hard Rules

1. **Main session owns product framing, spec, and slice boundaries.** Never delegate Stage 1 grilling or architecture trade-offs to a sub-agent.
2. **Cold independent verification.** Every `spec-reviewer`, `code-reviewer`, `qa-breaker`, and `ship-verifier` MUST run as a fresh sub-agent with **zero conversation history**, receiving only `./templates/review-brief.md` (with one job selected) plus file paths to inspect. `spec-reviewer` and `code-reviewer` may run read-only; `qa-breaker` and `ship-verifier` require a command-capable agent that never modifies tracked repo files, puts scratch fixtures outside the repo, and cleans up after itself. *(Fallback only if the host lacks sub-agents: run an explicit, no-edit audit pass strictly following `review-brief.md` before advancing.)*
3. **Authors never self-certify.** Whoever wrote the spec or code never marks their own review or QA gate `green`.
4. **Anti-inflation review cap.** Spec review is capped at **1 round** in `Lite` (+1 re-check only if accepted `blocking` findings changed the spec) and **2 rounds** in `Full`; slice/QA fix loops are capped at **3 rounds**. Reviewers must cut unnecessary complexity as aggressively as they find bugs. If still blocked at the cap, stop and explain the trade-off to the user in plain language.
5. **No fake green.** Tests, linters, typecheckers, builds, and README commands must be **executed for real**. "Inspected by reading code" is forbidden unless execution is physically impossible on the host OS/hardware and the user explicitly waives it.
6. **Domain anti-slop rules are mandatory.** Read `./references/anti-slop-matrix.md` and apply the matching domain profile(s) (Code Core, Web/Desktop UI, CLI/SDK, Backend/Systems, AI/Research, Repo/README). If sibling skills (`kill-ai-slop`, `distinctive-ai-design`, `stop-that-shit`, `stss`) are installed on the host, combine their tools/ scanners when relevant; never fail if they are absent.
7. **Host executor adapter.** If host-level rules or configuration designate external builder or reviewer agents/CLIs, route those execution and review roles to them while keeping every stage gate and cold-context rule unchanged.

---

## Stage 1 — Recon, Grill & Single-Page Spec

1. **Silent Recon (Facts are your job, never the user's)**:
   - *Brownfield*: Inspect directory tree, package manifests, build/lint/test commands, shared types, error conventions, and recent `git log`.
   - *Greenfield*: Check standard ecosystem idioms and mature existing tools in this space; prefer standard library + minimal battle-tested packages. Verify current API/library usage rather than guessing deprecated syntax.
   - Cite the verifying command for every environment fact recorded in `spec.md` (never declare a tool absent without checking `PATH` / `where` / `which`).
2. **Plain-Language Grill (Walk the decision tree)**:
   - Act as a candid co-founder. Push back on vague goals and feature creep:
     - What concrete problem does this solve, and who is it for?
     - *(Greenfield)* Mature tools X/Y already exist — what is our sharp angle (lighter, specific workflow, local-first, or focused learning build)?
     - Which nice-to-have features do we cut from V1 so V1 is rock-solid?
   - Ask **one decision frontier at a time** (use the host's structured question tool such as `ask_question` when available; otherwise ask one concise `❓` question with options).
   - Always put `(Recommended)` first with plain-language pros/cons. If the user explicitly delegates ("you decide"), record `(delegated)` in `## Decision log` and proceed — still pause and ask for hard-to-reverse choices (data deletion, public API breaks, paid services, external publishing).
   - Update `.pipeline/<slug>/spec.md` (from `./templates/spec.md`) after each answer: move answered items from `## Open questions` to `## Decision log` with plain-language rationale. Mark unused sections `N/A — <1-line reason>` — **never invent state machines, queues, or abstractions just to fill sections**.
3. **Cold Bidirectional Spec Review**:
   - Spawn a cold sub-agent with `./templates/review-brief.md` (`Job: review-spec`) targeting `.pipeline/<slug>/spec.md`.
   - Triage findings into `spec.md` `## Review log`: accept -> tighten/simplify `spec.md`; reject -> cite concrete evidence. Cap per Hard Rule 4.
   - Gate: `## Open questions` empty, user confirms V1 scope, zero unrejected `blocking` findings -> set `Status: ready`.

*(Session break in `Full` tier)*: If context is getting long, fill `./templates/handoff.md` -> `.pipeline/<slug>/handoff.md` and give the user a one-line prompt to continue from Stage 2 in a fresh session; otherwise continue directly.

## Stage 2 — Walking Skeleton (Milestone 0)

Prove the architecture in real code before scaling out:

1. Bootstrap or verify the safety net:
   - Strict compiler/typechecker config (`strict: true`, `mypy`/`pyright`, `clippy`, `go vet`, etc.), linter, formatter, test runner, and clean `.gitignore`.
2. Commit shared core types/contracts from `spec.md` plus **one thinnest real end-to-end vertical path** (real input -> core logic -> real output + 1 automated integration test passing without internal mocks).
3. **Reality Adaptation**: If real code or library behavior contradicts `spec.md`, update `spec.md` and `## Decision log` immediately instead of writing ugly adapter glue. (Re-run 1 spec review pass only if user-facing acceptance criteria changed.)
4. Gate: Build + strict typecheck + lint + skeleton integration test all exit `0`. Commit Milestone 0 cleanly.

## Stage 3 — Vertical Slices & Code-Taste Gate

Deliver `spec.md` `## Vertical slices` one user-observable capability at a time:

1. **Execution Topology**:
   - **Default (Sequential)**: Build one slice at a time on the working branch (directly or via a fresh builder sub-agent briefed with `./templates/slice-brief.md`).
   - **Optional Parallel Wave (`Full` tier only)**: Only when 2+ slices have strictly disjoint `Files owned` AND rely solely on contracts already committed in Stage 2:
     - Create repo-local worktrees: `git worktree add .pipeline/worktrees/slice-<n> -b slice-<n> HEAD`.
     - Dispatch one builder sub-agent per worktree with `./templates/slice-brief.md`.
     - After each slice passes its review below, merge into the working branch, run full-repo build + typecheck + lint + test, then immediately clean up (`git worktree remove .pipeline/worktrees/slice-<n>` and `git branch -d slice-<n>`).
2. **Per-Slice Double Gate**:
   - **Machine Gate**: Full build, strict typecheck (zero errors, no unjustified `any`/`@ts-ignore`/`# type: ignore`), linter (zero warnings), and real behavioral tests green.
   - **Cold Code & Taste Review**: Spawn a cold sub-agent with `./templates/review-brief.md` (`Job: review-slice`) + `./references/anti-slop-matrix.md` against the slice's `git diff`. In `Lite` tier, you may batch one `review-slice` across `<base>..HEAD` after the final slice (and optionally run it in parallel with Stage 4); any code edit triggered by `review-slice` invalidates and re-triggers Stage 4. Fix all `blocking` and `major` findings (max 3 rounds).
3. **Atomic Human Commit**: Commit each verified slice separately with a clear, human-written commit message (`feat(parser): ...`, `fix(cli): ...`) — never dump an entire project into a single giant commit.

## Stage 4 — Adversarial QA ("Break It")

Spawn a cold sub-agent with `./templates/review-brief.md` (`Job: break-it`), `./references/anti-slop-matrix.md`, and `.pipeline/<slug>/spec.md`.

1. Run the full test suite and every `spec.md` acceptance command from scratch.
2. Execute **at least 3 real hostile / boundary scenarios** matching the project type (empty/malformed/huge input, missing env/files, invalid flags, paths with spaces & non-ASCII characters, rapid/empty UI states).
3. Verify failures degrade gracefully with **human-readable error messages** and proper exit/status codes (no silent data loss, no raw stack trace dumps on expected user mistakes).
4. Any `red` item reopens the responsible code: fix root cause + add permanent regression test + re-run Stage 4 (max 3 rounds).

## Stage 5 — GitHub Ship Gate & Plain-Language Debrief

Turn working code into a crisp, trustworthy repository:

1. **Clean-Room Hygiene Check**:
   - Inspect `git status --ignored` and `git log --stat`: zero secrets/tokens, zero build outputs or caches tracked, zero leftover debug prints or dead files, zero unused packages in manifests, zero `.pipeline` trace in tracked files or `.gitignore`.
   - *(Greenfield)* Add a minimal `.github/workflows/ci.yml` (lint + typecheck + test) when hosting on GitHub makes sense for the stack.
2. **Slop-Free, Verified `README.md`**:
   - Write or update `README.md` following the Repo/README rules in `./references/anti-slop-matrix.md`: state clearly what it does and why, prerequisites, exact install/run commands, real example I/O, concise structure, and honest limits. Zero emoji spam, zero marketing fluff, zero fake badges.
   - **Execute every command and flag documented in `README.md` verbatim** to prove a stranger cloning the repo will succeed on the first try.
3. **Cold Final Ship Audit**:
   - Spawn a cold sub-agent with `./templates/review-brief.md` (`Job: verify-ship`) to certify: all acceptance items `green`, clean git history, zero AI slop tells, and README commands verified.
   - If delivery includes installing or deploying files beyond the repository (e.g., global skill dirs, packages, build targets), use an explicit tracked-file whitelist (zero `.git`, `.pipeline`, `.venv`, or cache leaks) and verify at the destination itself.
4. **Owner's Plain-Language Debrief (`.pipeline/<slug>/debrief.md`)**:
   - Fill `./templates/debrief.md` in plain, vivid everyday language so the user completely understands how their project works, where key logic lives, why major decisions were made, and how to explain/defend it in a code review or interview. Summarize the highlights directly to the user.

## Trigger Check

Skip this pipeline only for trivial one-file fixes, typos, pure Q&A, or isolated config tweaks (<30 lines with obvious verification). Use `Lite` or `Full` for everything else that ships features or builds a repo.
