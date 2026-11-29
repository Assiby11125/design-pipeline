# Slice Builder Brief: <Slice ID — Name>

Workspace / Branch: `<working branch, or .pipeline/worktrees/slice-<n>>`
Spec reference: `.pipeline/<slug>/spec.md`

## Files Owned
- `<explicit file/folder list>`
Do not edit files outside this boundary. If a shared contract in Milestone 0 is wrong or incomplete, stop and report the exact gap to the main session instead of hacking around it.

## Committed Contracts (Already on HEAD)
Import and use these directly — do not duplicate or stub them:

```text
<shared types, interfaces, error codes, config paths committed in Stage 2>
```

## Scope to Build
1. <Concrete behavior step 1>
2. <Concrete behavior step 2>
3. <Error handling rows from spec.md §5 covered by this slice>

## Anti-Slop Guardrails (Non-Negotiable)
- **No placeholders**: Zero `TODO`, `FIXME`, hardcoded dummy return values, or silent fallback shims.
- **No swallowed errors**: Never catch an error just to log-and-ignore or return fake empty data.
- **No unapproved packages**: Use only dependencies listed in `spec.md` §3.
- **No mock-theater tests**: Test real inputs -> real outputs and at least one failure path. Mock only external network/paid third-party boundaries, never your own internal logic.
- **Zero warnings**: Build, strict typecheck, and linter must exit `0` with zero warnings before you finish.

## Report Back
1. Commit SHA (if working in a slice branch) and exact files changed.
2. Verification commands executed, their exit codes, and key output lines.
3. Any edge case or contract friction discovered.
