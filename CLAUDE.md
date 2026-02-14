# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

LLM Safety Gate — yolo mode with a safety net for AI coding agents. Auto-approves safe operations, uses a fast checker LLM (Haiku) to approve normal dev work, and only prompts the user for genuinely risky things. Two implementations targeting different tools:

- **`haiku-safety-hook.py`** — Claude Code `PreToolUse` hook (Python stdlib only)
- **`safety-gate.ts`** — OpenCode plugin (TypeScript, Node built-ins only)
- **`safety-policy.md`** — Shared policy document injected into the checker LLM prompt
- **`settings-snippet.json`** — Example Claude Code settings to wire up the hook
- **`setup.sh`** — Interactive installer/uninstaller (prompts for tool + level, copies files, merges settings)

## Setup

Run `./setup.sh` to install, `./setup.sh uninstall` to remove.

## Architecture

### Claude Code hook (`haiku-safety-hook.py`)

Decision flow:
1. **Instant allow** — read-only tools (`Read`, `Glob`, `Grep`, etc.) with paths inside the project directory, plus `Task` (subagent spawning). No LLM call.
2. **Approval memory** — SQLite-backed cache. Checks if the same request (exact match) or a similar one (pattern match) was previously approved. LLM SAFE decisions cached for 24h, user approvals for 30 days.
3. **LLM auto-approve** — remaining requests go to the checker LLM. Normal dev work gets approved and cached.
4. **Ask the user** — things the LLM flags as risky. If the user approves and the tool runs, the `PostToolUse` hook confirms the approval in the DB for future reuse.

Uses `cli` mode by default (`claude --print`), so it reuses the Claude Code session — no separate API key needed. Set `HOOK_LLM_MODE=api` for direct Anthropic API calls.

#### Approval memory

Pattern normalization extracts the safety-relevant shape: tool + base command + dangerous flags (for Bash), or tool + parent directory (for file tools). Dangerous flags (e.g. `--force`, `-rf`) get their own patterns, so approving `git push` does **not** auto-approve `git push --force`.

Pre/Post hook coordination uses `tool_use_id`: PreToolUse writes a pending row, PostToolUse (fires only if the tool ran, i.e. user approved) flips it to confirmed. Stale pending entries are cleaned up after 60s.

### OpenCode plugin (`safety-gate.ts`)

Same flow but only API mode (requires `ANTHROPIC_API_KEY`). Unsafe operations throw an error (blocks the tool) since OpenCode's plugin API doesn't support "ask the user" from `tool.execute.before`.

### Key differences

| Aspect | Claude Code (Python) | OpenCode (TypeScript) |
|---|---|---|
| Unsafe handling | Returns `permissionDecision: "ask"` | Throws (blocks tool) |
| LLM modes | CLI (`claude --print`, default) or API | API only |
| Env var prefix | `HOOK_*` / `HAIKU_HOOK_*` | `SAFETY_GATE_*` |
| Policy location | Same directory as hook script | `.opencode/safety-policy.md` or `SAFETY_GATE_POLICY` |

## Environment variables (Claude Code hook)

| Variable | Default | Description |
|---|---|---|
| `HOOK_LLM_MODEL` | `claude-haiku-4-5-20251001` | Model for the checker LLM |
| `HOOK_LLM_MODE` | `cli` | `cli` (claude --print) or `api` (direct HTTP) |
| `HOOK_TIMEOUT` | `15` | Timeout in seconds for LLM calls |
| `HAIKU_HOOK_DISABLED` | `0` | `1` to disable the hook entirely |
| `HOOK_MEMORY_ENABLED` | `1` | `0` to disable approval memory |
| `HOOK_MEMORY_USER_TTL` | `2592000` (30d) | TTL for user approvals |
| `HOOK_MEMORY_LLM_TTL` | `86400` (24h) | TTL for cached LLM SAFE decisions |

## No build/test/lint

Standalone scripts with no package manager, build system, or test suite.
