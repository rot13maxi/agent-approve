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

Three-tier decision flow:
1. **Instant allow** — read-only tools (`Read`, `Glob`, `Grep`, etc.) with paths inside the project directory, plus `Task` (subagent spawning). No LLM call.
2. **LLM auto-approve** — everything else goes to the checker LLM. Normal dev work (writes in project, test runs, git commits) gets approved.
3. **Ask the user** — only things the LLM flags as genuinely risky (force pushes, credential access, operations outside project, `sudo`).

Uses `cli` mode by default (`claude --print`), so it reuses the Claude Code session — no separate API key needed. Set `HOOK_LLM_MODE=api` for direct Anthropic API calls.

### OpenCode plugin (`safety-gate.ts`)

Same flow but only API mode (requires `ANTHROPIC_API_KEY`). Unsafe operations throw an error (blocks the tool) since OpenCode's plugin API doesn't support "ask the user" from `tool.execute.before`.

### Key differences

| Aspect | Claude Code (Python) | OpenCode (TypeScript) |
|---|---|---|
| Unsafe handling | Returns `permissionDecision: "ask"` | Throws (blocks tool) |
| LLM modes | CLI (`claude --print`, default) or API | API only |
| Env var prefix | `HOOK_*` / `HAIKU_HOOK_*` | `SAFETY_GATE_*` |
| Policy location | Same directory as hook script | `.opencode/safety-policy.md` or `SAFETY_GATE_POLICY` |

## No build/test/lint

Standalone scripts with no package manager, build system, or test suite.
