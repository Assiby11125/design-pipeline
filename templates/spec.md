# Spec: <slug>

Mode: Greenfield | Brownfield
Tier: Lite | Full
Domain: Web/UI | CLI/SDK | Backend/Systems | AI/Research
Status: draft | grilled | ready | shipped

## 1. Problem & Value
- **Target user & concrete pain**: One plain sentence on who uses this and what annoying problem disappears.
- **Why this should exist** *(Greenfield required; N/A for Brownfield)*: Mature alternatives checked, and our specific angle (simpler, local-first, focused workflow, or deliberate learning build).

## 2. Explicit Non-Goals (V1 Cut List)
- Features deliberately excluded from V1 so scope stays sharp and shippable.

## 3. Recon & Constraints
- **Existing patterns to reuse** *(Brownfield)* / **Chosen stack** *(Greenfield)*:
- **Verified environment facts**: Tool versions/paths with the exact verifying command used (`where`/`which`/`--version`).
- **Runtime & OS targets**: (e.g., Windows + macOS/Linux, Node >=22, Python >=3.12, modern browsers)
- **External dependency budget**: Standard library first. List every new third-party package and the concrete gap it solves:
  | Package | Why stdlib / existing deps are insufficient |
  |---|---|

## 4. Architecture & Module Map
Plain-language data/execution flow (5–10 lines or simple Mermaid diagram) plus directory ownership:
- `path/to/module` — single clear responsibility.

## 5. Core Contracts & Error Paths
Exact public entry points (functions, CLI flags, HTTP routes, or UI actions):

```text
signature / command / route
Entry point: yes | no
Input invariants: ...
Output: ...
```

| Failure trigger | What the user sees (plain human message) | Exit code / state recovery |
|---|---|---|

## 6. Conditional Mechanics
*(Keep what applies; mark unused items `N/A — <1-line reason>`. Never invent complexity just to fill a heading.)*
- **Data & Storage**: `N/A — ...`
- **State & Concurrency**: `N/A — ...`
- **UI / Visual Direction**: `N/A — ...` *(If UI: layout focus, single accent palette, typography, empty/loading/error states)*
- **Experiment Reproducibility**: `N/A — ...` *(If AI/Research: random seed, config path, fixture data, baseline check)*

## 7. Verification & Acceptance
- **Static gates**:
  - Build: `<command>`
  - Typecheck: `<command>`
  - Lint: `<command>`
  - Test suite: `<command>`
- **Walking Skeleton (Milestone 0)**: `<thinnest real input -> output path + test command>`
- **Observable Acceptance Criteria**:
  - [ ] `A1`: <observable behavior> — verified by `<exact command or real browser check>`
  - [ ] `A2`: <observable behavior> — verified by `<exact command or real browser check>`

## 8. Vertical Slices
Ordered user-observable increments built on top of Milestone 0:
| # | Capability delivered | Files owned | Verification command | Parallel-safe? |
|---|---|---|---|---|
| M0 | Walking skeleton + strict toolchain | ... | ... | no (foundation) |
| S1 | ... | ... | ... | yes / no |

## Open questions
*(Grill queue. Empty before `Status: ready`.)*
- Q1: ...

## Decision log
| Question / Trade-off | Chosen option | Plain-language reason & trade-off |
|---|---|---|

## Review log
| Round | Reviewer | Severity | Finding | Verdict | Action or Refutation |
|---|---|---|---|---|---|
