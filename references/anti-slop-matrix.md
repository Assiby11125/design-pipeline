# Anti-Slop & Craftsmanship Matrix

Apply **Section 1 + Section 6** to every project, plus every **Domain Profile (Sections 2–5)** that matches the project. Reviewers treat violations of these rules as `blocking` or `major`.

---

## 1. Universal Code & Test Anti-Slop (All Projects)

- **Zero hollow implementations**: No `TODO`, `FIXME`, `pass # implement later`, hardcoded mock return data in production paths, or silent fallback shims that pretend a failed operation succeeded.
- **Zero swallowed errors**: Never write empty `catch {}`, bare `except: pass`, or `catch (e) { console.log(e); return []; }` that hides broken state from callers. Fail loudly at internal bugs; translate expected external/user errors into actionable messages at the boundary.
- **Zero speculative abstraction**: Do not create `Base*`, `Abstract*`, `*Factory`, `*Manager`, or single-implementation interfaces "for future extensibility." Prefer plain functions and concrete types until a second real implementation exists in V1.
- **Zero type escapes**: No `any`, `as unknown as X`, `@ts-ignore`, `# type: ignore`, or `unsafe` without a one-line comment proving why the type system cannot express it.
- **Zero AI comment litter**: Delete comments that restate the code (`// Initialize state`, `// Loop through items`) or narrate edit history (`// Added fix for...`). Comment **why** (invariants, non-obvious edge cases), never **what**.
- **Zero mock-theater tests**: A test that mocks its own module's internal helpers and asserts `expect(mock).toHaveBeenCalled()` proves nothing. Exercise real inputs through real code paths (temp directories, in-memory SQLite, local test server, real parser fixtures). Mock only external network APIs, clocks, or paid services.
- **Zero machine-locked paths**: Never hardcode personal user paths (`C:\Users\...`, `/Users/...`, `/home/...`) in source code, tests, scripts, or docs; resolve dynamically from repo root, CLI args, or OS environment variables (`%USERPROFILE%`, `LOCALAPPDATA`, `HOME`).

---

## 2. Web / Frontend / Desktop UI Profile

*(If `kill-ai-slop` or `distinctive-ai-design` is installed on the host, run its scanner/checks alongside this list.)*

- **Kill the default AI visual template**:
  - No default indigo->purple->violet SaaS gradients or gradient-clipped hero headlines.
  - No walls of identical glowing glassmorphic cards, pastel icon badges over every paragraph, `01 / 02 / 03` decorative kickers, or emoji-prefixed headings.
  - No invented marketing stat rows (`99.9% Faster`, `10k+ Users`) or AI copywriting clichés (`"Not just X — it's Y"`, `"Supercharge your workflow"`).
- **Intentional hierarchy**: Pick **one** clear accent color, neutral surfaces, and readable typographic scale; build hierarchy through spacing, alignment, and contrast rather than rainbow pills.
- **Complete interaction states**: Every data view and form must handle **empty state, loading state, error state, disabled/submitting state (no double-submit bugs), and narrow/mobile viewport** cleanly.
- **No dead controls**: Every visible button, link, search box, filter, or menu item must actually work in V1 — if a feature was cut in `spec.md` §2, remove its button from the UI completely.
- **Visual verification**: Start the real app and inspect it in a browser / screenshot tool (check console errors = 0 and network 4xx/5xx = 0 on normal flows).

---

## 3. CLI / Developer Tool / SDK Profile

- **Ergonomic CLI contract**:
  - `--help` / `-h` prints concise usage + real examples and exits `0`.
  - `--version` / `-V` prints version and exits `0` (for standalone CLIs).
  - Invalid flags or bad input print a clear human remedy to `stderr` and exit **non-zero** (never exit `0` on failure, never dump raw stack traces for bad user arguments).
  - Keep `stdout` clean for primary output/JSON so Unix pipes (`|`) work; send progress/warnings to `stderr`.
- **Cross-platform filesystem & encoding safety**:
  - Always use `path` / `pathlib` APIs — never string-concatenate `/` or `\`.
  - Pass explicit `encoding="utf-8"` on all text file reads/writes, and guard console output (`stdout`/`stderr`) so printing non-ASCII/Unicode paths never crashes under legacy code pages (e.g., Windows `gbk` / `-X utf8=0`).
  - Test paths containing **spaces and non-ASCII (e.g., Chinese) characters** on Windows/POSIX.
  - Handle Ctrl+C / `SIGINT` cleanly without leaving corrupt partial output files (write temp + atomic rename when mutating important files).

---

## 4. Backend / Service / Systems Profile

- **Validate at trust boundaries**: Parse and validate external payloads (HTTP body, query params, env vars, webhook payloads, disk configs) immediately at entry points with clear schema errors (`400`/`422`), keeping internal functions strongly typed.
- **Explicit timeouts & cleanup**: Every outbound network, subprocess, or DB call must have a finite timeout; close file handles, sockets, and DB connections deterministically on shutdown/error.
- **Safe failure & idempotency**: Retrying a failed request or restarting after crash must not silently corrupt state or leak secrets/SQL/internal paths in HTTP `500` responses.

---

## 5. AI / ML / Research / Experiment Profile

- **Deterministic & reproducible**: Fix and log random seeds; pin dependency versions (`pyproject.toml` / lockfile); separate configuration from logic.
- **No notebook/metric slop**: Core logic belongs in importable, tested `.py`/source modules — never trapped only inside out-of-order `.ipynb` cells. Include a tiny synthetic/fixture smoke test (`<15s`) proving training/inference/evaluation actually runs end-to-end without NaN or shape crashes. Never fabricate benchmark numbers or baseline comparisons.

---

## 6. GitHub Repository & `README.md` Craft (All Projects)

- **Spotless Git history & tree**:
  - Atomic, human-style commits (`feat: ...`, `fix: ...`, `test: ...`) written as slices complete — never a single `init` commit dumping 50+ files.
  - Zero tracked `.env`, credentials, `.DS_Store`, `Thumbs.db`, `node_modules/`, `dist/`, `__pycache__/`, coverage dumps, or debug scratch files.
  - Zero AI workflow fingerprints: `.pipeline/` stays in `.git/info/exclude` (never committed, never mentioned in `.gitignore`).
- **Engineer-grade `README.md` (No AI prose slop)**:
  - **Ban**: Emoji confetti (`🚀✨🔥💡`), hype adjectives (`revolutionary`, `blazingly`, `seamless`), defensive disclaimers, fake badges, and hallucinated CLI flags/env vars that do not exist in code.
  - **Include**:
    1. Clear title + 2–3 direct sentences on **what problem it solves and how**.
    2. Prerequisites (exact runtime/OS requirements).
    3. Verified Quickstart (clone -> install -> run in 3–5 copy-pasteable commands).
    4. Concrete usage examples showing real input and real output.
    5. Brief project layout (3–8 key directories/files) + how to run tests.
    6. Honest limitations / scope boundaries where relevant.
  - **Mandatory execution check**: Every command in `README.md` must be run verbatim in a shell before shipping.
