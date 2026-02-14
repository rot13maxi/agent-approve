# agent-approve

Yolo mode with a safety net for AI coding agents.

Auto-approve safe tool calls, flag risky ones — using a fast checker LLM.

Works with **Claude Code** and **OpenCode**. Both use the same `safety-policy.md`
and the same idea: a cheap/fast model classifies every tool invocation before it runs.

## How it works

```
Agent wants to run a tool
        │
        ▼
  ┌─────────────────────┐
  │ Read-only + in       │
  │ project directory?   │── yes ──→ Allow (instant, no LLM call)
  └──────┬──────────────┘
         no
         ▼
  ┌──────────────────┐
  │ Previously        │
  │ approved?         │── yes ──→ Allow (from memory, no LLM call)
  │ (approval memory) │
  └──────┬───────────┘
         no
         ▼
  ┌──────────────┐
  │ Call checker  │──→ tool name + input + safety-policy.md
  │ LLM (~1-2s)  │
  └──────┬───────┘
         │
    ┌────┴────┐
    ▼         ▼
  SAFE      UNSAFE
    │         │
    ▼         ▼
  Allow +   Claude Code: "ask" → user approves → remembered
  cache     OpenCode:    throw (tool blocked, agent told why)
```

## Quick Start

```bash
./setup.sh
```

The setup script prompts you for:
1. **Which tool** — Claude Code or OpenCode
2. **Install level** — Project (current directory) or User (`~/` global)

Then it copies the right files, sets permissions, and configures settings.

To uninstall:
```bash
./setup.sh uninstall
```

## Configuration

### Claude Code

| Variable | Default | Description |
|---|---|---|
| `HOOK_LLM_MODEL` | `claude-haiku-4-5-20251001` | Checker model |
| `HOOK_LLM_MODE` | `cli` (`cli` or `api`) | How to call the checker |
| `HOOK_TIMEOUT` | `15` (seconds) | How long to wait |
| `HAIKU_HOOK_DISABLED` | `0` | Set to `1` to bypass entirely |
| `HOOK_MEMORY_ENABLED` | `1` | Set to `0` to disable approval memory |
| `HOOK_MEMORY_USER_TTL` | `2592000` (30 days) | How long user approvals are remembered |
| `HOOK_MEMORY_LLM_TTL` | `86400` (24 hours) | How long LLM SAFE decisions are cached |

The default `cli` mode shells out to `claude --print` — no separate API key needed,
it reuses your logged-in session. Set `HOOK_LLM_MODE=api` to call the Anthropic API
directly (requires `ANTHROPIC_API_KEY`), which is faster but needs its own credentials.

#### Approval memory

The hook remembers past decisions in a SQLite database (`approvals.db`, next to the hook script). When the same or similar request comes in again, it's auto-approved without an LLM call.

- **LLM SAFE decisions** are cached for 24 hours (configurable via `HOOK_MEMORY_LLM_TTL`)
- **User approvals** are remembered for 30 days (configurable via `HOOK_MEMORY_USER_TTL`)
- Pattern matching ensures `git push` approval does **not** auto-approve `git push --force` — dangerous flags produce distinct patterns
- The `PostToolUse` hook confirms user approvals: PreToolUse writes a pending entry, PostToolUse (fires only after the tool runs) confirms it

To inspect the database:
```bash
sqlite3 .claude/hooks/approvals.db "SELECT tool_name, pattern, source, status, datetime(created_at, 'unixepoch') FROM approvals"
```

### OpenCode

| Variable | Default | Description |
|---|---|---|
| `SAFETY_GATE_MODEL` | `claude-haiku-4-5-20251001` | Checker model |
| `SAFETY_GATE_TIMEOUT` | `15000` (ms) | How long to wait |
| `SAFETY_GATE_DISABLED` | `0` | Set to `1` to bypass entirely |
| `SAFETY_GATE_POLICY` | `.opencode/safety-policy.md` | Path to policy file |
| `SAFETY_GATE_LOG` | `0` | Set to `1` for verbose stderr |

OpenCode uses the Anthropic API directly — requires `ANTHROPIC_API_KEY`.

## Customizing the policy

Edit `safety-policy.md` to match your workflow. The file is plain markdown that gets
injected into the checker LLM's prompt. Write it like you're explaining the rules to
a junior developer doing a security review.

The default policy is tuned for solo dev work — permissive on normal development,
flags credential access, destructive ops, and anything outside the project.

### Examples of things to customize

**More permissive** (you trust the agent more):
```markdown
SAFE:
- git push --force (I'm the only one on this repo)
- Docker build and run commands
- npm install of any package
```

**More restrictive** (CI/CD or shared environments):
```markdown
UNSAFE:
- Any git push (require manual push)
- Any file write outside src/ and test/
- npm install (pre-approve packages in an allowlist)
```

## Failure modes

Both versions fail safe — if anything goes wrong, the request is treated as UNSAFE:

| Failure | Claude Code | OpenCode |
|---|---|---|
| No API key (api mode) | Falls back to "ask" | Blocks tool |
| LLM timeout | Falls back to "ask" | Blocks tool |
| Unparseable response | Falls back to "ask" | Blocks tool |
| Hook/plugin crash | Passthrough (Claude Code default) | Tool proceeds (no hook) |

## Cost

Haiku is extremely cheap. Each evaluation sends ~500-1500 tokens in and gets ~50 tokens
back. At Haiku pricing that's roughly **$0.0001-0.0003 per tool call** — so even a
heavy session with 500 tool calls costs well under a dime on the checker alone.

In CLI mode (default for Claude Code), checker calls use your existing Claude Code
subscription rather than API credits.
