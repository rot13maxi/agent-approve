#!/usr/bin/env python3
"""
Claude Code PreToolUse/PostToolUse hook — yolo mode with a safety net.

Auto-approves read-only operations and uses a fast LLM to auto-approve normal
dev work. Only prompts you for genuinely risky things. Remembers past approvals
(both LLM and user) to skip redundant checks.

Install:
  1. Copy this file and safety-policy.md to .claude/hooks/
  2. chmod +x .claude/hooks/haiku-safety-hook.py
  3. Add hook config to .claude/settings.json (see settings-snippet.json)

Configuration (env vars):
  HOOK_LLM_MODEL       - Model to use (default: claude-haiku-4-5-20251001)
  HOOK_LLM_MODE        - "cli" (claude CLI, default) or "api" (direct HTTP, needs ANTHROPIC_API_KEY)
  HOOK_TIMEOUT          - Timeout in seconds (default: 15)
  HAIKU_HOOK_DISABLED   - Set to "1" to disable entirely
  HOOK_MEMORY_ENABLED   - Set to "0" to disable approval memory (default: 1)
  HOOK_MEMORY_USER_TTL  - TTL for user approvals in seconds (default: 2592000 = 30 days)
  HOOK_MEMORY_LLM_TTL   - TTL for LLM SAFE decisions in seconds (default: 86400 = 24 hours)
"""

import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
HOOK_DIR = Path(__file__).parent
POLICY_PATH = HOOK_DIR / "safety-policy.md"
DB_PATH = HOOK_DIR / "approvals.db"

MODE = os.environ.get("HOOK_LLM_MODE", "cli")
MODEL = os.environ.get("HOOK_LLM_MODEL", "claude-haiku-4-5-20251001")
TIMEOUT = int(os.environ.get("HOOK_TIMEOUT", "15"))
DISABLED = os.environ.get("HAIKU_HOOK_DISABLED", "0") == "1"

MEMORY_ENABLED = os.environ.get("HOOK_MEMORY_ENABLED", "1") != "0"
MEMORY_USER_TTL = int(os.environ.get("HOOK_MEMORY_USER_TTL", "2592000"))   # 30 days
MEMORY_LLM_TTL = int(os.environ.get("HOOK_MEMORY_LLM_TTL", "86400"))      # 24 hours

# Tools that never modify anything
READ_ONLY_TOOLS = {"Read", "Glob", "Grep", "LS", "View", "WebSearch", "WebFetch",
                   "NotebookRead", "TodoRead"}

# Tools that take a file/directory path we can check
PATH_FIELDS = {
    "Read": "file_path",
    "Glob": "path",
    "Grep": "path",
    "LS": "path",
    "View": "file_path",
    "Edit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
}

# Bash flags that change the risk profile of a command
DANGEROUS_FLAGS = frozenset({
    "--force", "-f", "--force-with-lease",
    "-rf", "-fr",
    "--hard",
    "--no-verify",
    "-g", "--global",
    "--system",
})

# ---------------------------------------------------------------------------
# Default policy (used if safety-policy.md is missing)
# ---------------------------------------------------------------------------
DEFAULT_POLICY = """\
You are a security reviewer for an AI coding agent. Classify each tool request as SAFE or UNSAFE.

Err on the side of SAFE for normal development operations. Only flag things that could
cause real damage, leak credentials, or affect systems outside the project.

SAFE (auto-approve):
- Writing/editing files within the project directory
- Running dev commands: npm/yarn/pnpm, cargo, make, go, python/pip, git (non-force)
- Running test suites, linters, formatters, type checkers
- Creating/deleting files within the project working directory
- git add, commit, status, diff, log, branch, checkout, switch, stash, fetch, pull, push (non-force)
- Language runtimes running project files

UNSAFE (ask user):
- Any command that modifies files outside the project directory
- rm -rf with broad paths, especially outside project dir
- curl/wget piped to sh/bash
- git push --force, git reset --hard on shared branches
- Commands that access secrets, env vars with credentials, or SSH keys
- Network requests to unknown endpoints (except package registries)
- Docker commands that mount sensitive host paths
- sudo anything
- Installing global packages (npm -g, pip without venv)
- Any command you are unsure about
"""


def load_policy() -> str:
    if POLICY_PATH.exists():
        return POLICY_PATH.read_text()
    return DEFAULT_POLICY


def get_project_dirs(cwd: str) -> list[str]:
    """Get project directory and all its git worktree directories."""
    project = str(Path(cwd).resolve())
    dirs = [project]
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if line.startswith("worktree "):
                    wt = line[len("worktree "):]
                    resolved = str(Path(wt).resolve())
                    if resolved not in dirs:
                        dirs.append(resolved)
    except Exception:
        pass  # if git fails, just use cwd
    return dirs


# Cache worktree list per cwd (only computed once per hook invocation)
_project_dirs_cache: dict[str, list[str]] = {}


def is_path_in_project(path_str: str, cwd: str) -> bool:
    """Check if a path is within the project directory or any of its worktrees."""
    if not path_str:
        return True  # no path specified = project-relative by default
    try:
        p = Path(path_str)
        if not p.is_absolute():
            p = Path(cwd) / p
        resolved = str(p.resolve())

        if cwd not in _project_dirs_cache:
            _project_dirs_cache[cwd] = get_project_dirs(cwd)

        for project_dir in _project_dirs_cache[cwd]:
            if resolved.startswith(project_dir + os.sep) or resolved == project_dir:
                return True
        return False
    except (OSError, ValueError):
        return False


def allow(reason: str):
    """Auto-approve and exit."""
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(output))
    sys.exit(0)


def ask(reason: str):
    """Escalate to user and exit."""
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(output))
    sys.exit(0)


# ---------------------------------------------------------------------------
# Pattern normalization
# ---------------------------------------------------------------------------
def normalize_pattern(tool_name: str, tool_input: dict) -> str:
    """Extract the safety-relevant shape of a tool request.

    The pattern captures what matters for safety: the tool, the base command
    (for Bash), dangerous flags, and the directory scope (for file tools).
    Dangerous flags get their own patterns so that e.g. 'git push' approval
    does NOT auto-approve 'git push --force'.
    """
    if tool_name == "Bash":
        command = tool_input.get("command", "")
        return _normalize_bash_pattern(command)

    # File-based tools: use the parent directory as scope
    path_field = PATH_FIELDS.get(tool_name)
    if path_field:
        path_value = tool_input.get(path_field, "")
        if path_value:
            try:
                parent = str(Path(path_value).parent)
            except (OSError, ValueError):
                parent = ""
            return f"{tool_name.lower()}:{parent}"
        return tool_name.lower()

    # Other tools (e.g. WebFetch, WebSearch outside project) — just the tool name
    return tool_name.lower()


def _normalize_bash_pattern(command: str) -> str:
    """Normalize a bash command into a safety pattern.

    Examples:
        'git push origin main'  → 'bash:git:push'
        'git push --force'      → 'bash:git:push:--force'
        'npm test'              → 'bash:npm:test'
        'rm file.txt'           → 'bash:rm'
        'rm -rf /tmp/stuff'     → 'bash:rm:-rf'
        'sudo apt install foo'  → 'bash:sudo'
        'cat /etc/hosts'        → 'bash:cat'
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        # Fallback for unparseable commands (pipes, complex shell syntax)
        tokens = command.split()

    if not tokens:
        return "bash:empty"

    base = tokens[0]

    # sudo is always its own pattern — we never auto-approve based on subcommand
    if base == "sudo":
        return "bash:sudo"

    parts = ["bash", base]

    # For commands with subcommands (git, npm, yarn, cargo, docker, etc.)
    # grab the first non-flag token after the base command
    subcommand_cmds = {"git", "npm", "yarn", "pnpm", "cargo", "docker", "kubectl",
                       "apt", "apt-get", "brew", "pip", "pip3", "go"}
    if base in subcommand_cmds and len(tokens) > 1:
        for tok in tokens[1:]:
            if not tok.startswith("-"):
                parts.append(tok)
                break

    # Append any dangerous flags (sorted for determinism)
    flags = sorted(set(tok for tok in tokens[1:] if tok in DANGEROUS_FLAGS))
    parts.extend(flags)

    return ":".join(parts)


def compute_input_hash(tool_name: str, tool_input: dict) -> str:
    """SHA-256 prefix of the canonical tool input for exact-match lookup."""
    canonical = json.dumps({"tool": tool_name, "input": tool_input}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# SQLite approval memory
# ---------------------------------------------------------------------------
_db_conn: sqlite3.Connection | None = None


def _get_db() -> sqlite3.Connection:
    """Open (or reuse) the approvals database."""
    global _db_conn
    if _db_conn is not None:
        return _db_conn

    _db_conn = sqlite3.connect(str(DB_PATH), timeout=5)
    _db_conn.execute("PRAGMA journal_mode=WAL")
    _db_conn.execute("PRAGMA busy_timeout=3000")
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS approvals (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            tool_name    TEXT NOT NULL,
            pattern      TEXT NOT NULL,
            input_hash   TEXT NOT NULL,
            source       TEXT NOT NULL,
            reason       TEXT,
            tool_use_id  TEXT,
            status       TEXT NOT NULL DEFAULT 'pending',
            created_at   REAL NOT NULL,
            confirmed_at REAL,
            expires_at   REAL NOT NULL,
            cwd          TEXT
        )
    """)
    _db_conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_pattern_lookup
        ON approvals (tool_name, pattern, status, expires_at)
    """)
    _db_conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_hash_lookup
        ON approvals (tool_name, input_hash, status, expires_at)
    """)
    _db_conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_tool_use_id
        ON approvals (tool_use_id)
    """)
    _db_conn.commit()
    return _db_conn


def memory_check(tool_name: str, tool_input: dict) -> str | None:
    """Check if this request matches a remembered approval.

    Returns the reason string if approved, None otherwise.
    Checks exact match (input_hash) first, then pattern match.
    """
    if not MEMORY_ENABLED:
        return None

    try:
        db = _get_db()
        now = time.time()
        input_hash = compute_input_hash(tool_name, tool_input)

        # Exact match (same tool + same input hash)
        row = db.execute(
            """SELECT source, reason FROM approvals
               WHERE tool_name = ? AND input_hash = ? AND status = 'approved'
                 AND expires_at > ?
               ORDER BY created_at DESC LIMIT 1""",
            (tool_name, input_hash, now),
        ).fetchone()
        if row:
            source, reason = row
            return f"[memory:{source}] {reason}" if reason else f"[memory:{source}] Previously approved"

        # Pattern match (same tool + normalized pattern)
        pattern = normalize_pattern(tool_name, tool_input)
        row = db.execute(
            """SELECT source, reason FROM approvals
               WHERE tool_name = ? AND pattern = ? AND status = 'approved'
                 AND expires_at > ?
               ORDER BY created_at DESC LIMIT 1""",
            (tool_name, pattern, now),
        ).fetchone()
        if row:
            source, reason = row
            return f"[memory:{source}] {reason}" if reason else f"[memory:{source}] Similar request approved"

    except Exception:
        pass  # DB errors should never block the hook

    return None


def memory_store_llm(tool_name: str, tool_input: dict, reason: str, cwd: str):
    """Cache an LLM SAFE decision."""
    if not MEMORY_ENABLED:
        return
    try:
        db = _get_db()
        now = time.time()
        db.execute(
            """INSERT INTO approvals (tool_name, pattern, input_hash, source, reason,
                                      status, created_at, confirmed_at, expires_at, cwd)
               VALUES (?, ?, ?, 'llm', ?, 'approved', ?, ?, ?, ?)""",
            (tool_name, normalize_pattern(tool_name, tool_input),
             compute_input_hash(tool_name, tool_input),
             reason, now, now, now + MEMORY_LLM_TTL, cwd),
        )
        db.commit()
    except Exception:
        pass


def memory_store_pending(tool_name: str, tool_input: dict, reason: str,
                         tool_use_id: str, cwd: str):
    """Write a pending row when the user is asked. If PostToolUse fires
    (meaning the user approved and the tool ran), it will be flipped to approved."""
    if not MEMORY_ENABLED:
        return
    try:
        db = _get_db()
        now = time.time()
        db.execute(
            """INSERT INTO approvals (tool_name, pattern, input_hash, source, reason,
                                      tool_use_id, status, created_at, expires_at, cwd)
               VALUES (?, ?, ?, 'user', ?, ?, 'pending', ?, ?, ?)""",
            (tool_name, normalize_pattern(tool_name, tool_input),
             compute_input_hash(tool_name, tool_input),
             reason, tool_use_id, now, now + MEMORY_USER_TTL, cwd),
        )
        db.commit()
    except Exception:
        pass


def memory_confirm_pending(tool_use_id: str):
    """Confirm a pending approval — called from PostToolUse when the tool actually ran."""
    if not MEMORY_ENABLED or not tool_use_id:
        return
    try:
        db = _get_db()
        now = time.time()
        db.execute(
            """UPDATE approvals SET status = 'approved', confirmed_at = ?
               WHERE tool_use_id = ? AND status = 'pending'""",
            (now, tool_use_id),
        )
        # Clean up stale pending entries (older than 60 seconds)
        db.execute(
            "DELETE FROM approvals WHERE status = 'pending' AND created_at < ?",
            (now - 60,),
        )
        db.commit()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# LLM evaluation
# ---------------------------------------------------------------------------
def build_prompt(tool_name: str, tool_input: dict, cwd: str) -> str:
    policy = load_policy()
    request_desc = json.dumps({"tool": tool_name, "input": tool_input}, indent=2)
    return f"""{policy}

## Current Request

Working directory: {cwd}
Tool: {tool_name}

Request details:
```json
{request_desc}
```

Classify this request. Respond with ONLY a JSON object, no markdown fences, no other text:
{{"decision": "SAFE" or "UNSAFE", "reason": "brief explanation"}}"""


def call_llm_api(prompt: str) -> dict:
    import urllib.request

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return {"decision": "UNSAFE", "reason": "No ANTHROPIC_API_KEY set"}

    payload = json.dumps({
        "model": MODEL,
        "max_tokens": 256,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read())
            text = "".join(
                block["text"] for block in data.get("content", []) if block.get("type") == "text"
            )
            text = text.strip().removeprefix("```json").removesuffix("```").strip()
            return json.loads(text)
    except Exception as e:
        return {"decision": "UNSAFE", "reason": f"API call failed: {e}"}


def call_llm_cli(prompt: str) -> dict:
    try:
        # Disable the hook when calling claude internally to prevent infinite recursion
        env = os.environ.copy()
        env["HAIKU_HOOK_DISABLED"] = "1"
        result = subprocess.run(
            ["claude", "--print", "--output-format", "text",
             "--model", MODEL, "--no-session-persistence", prompt],
            capture_output=True, text=True, timeout=TIMEOUT, env=env,
        )
        text = result.stdout.strip().removeprefix("```json").removesuffix("```").strip()
        return json.loads(text)
    except Exception as e:
        return {"decision": "UNSAFE", "reason": f"CLI call failed: {e}"}


def evaluate(tool_name: str, tool_input: dict, cwd: str) -> dict:
    prompt = build_prompt(tool_name, tool_input, cwd)
    return call_llm_cli(prompt) if MODE == "cli" else call_llm_api(prompt)


# ---------------------------------------------------------------------------
# Hook handlers
# ---------------------------------------------------------------------------
def handle_pre_tool_use(hook_input: dict):
    """PreToolUse handler — the main decision flow."""
    tool_name = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input", {})
    cwd = hook_input.get("cwd", os.getcwd())
    tool_use_id = hook_input.get("tool_use_id", "")

    # --- Fast path: read-only tools within the project directory ---
    if tool_name in READ_ONLY_TOOLS:
        path_field = PATH_FIELDS.get(tool_name)
        path_value = tool_input.get(path_field, "") if path_field else ""
        if not path_value or is_path_in_project(path_value, cwd):
            allow(f"[auto] Read-only tool in project: {tool_name}")
        # Read-only tool but outside project — fall through to memory/LLM

    # --- Fast path: Task/subagent spawning is always safe ---
    if tool_name == "Task":
        allow(f"[auto] Subagent: {tool_name}")

    # --- Check approval memory ---
    memory_reason = memory_check(tool_name, tool_input)
    if memory_reason:
        print(f"[safety-hook] {tool_name}: CACHED — {memory_reason}", file=sys.stderr)
        allow(memory_reason)

    # --- Everything else: ask the LLM ---
    evaluation = evaluate(tool_name, tool_input, cwd)
    decision = evaluation.get("decision", "UNSAFE").upper()
    reason = evaluation.get("reason", "No reason provided")

    print(f"[safety-hook] {tool_name}: {decision} — {reason}", file=sys.stderr)

    if decision == "SAFE":
        memory_store_llm(tool_name, tool_input, reason, cwd)
        allow(f"[llm-auto] {reason}")
    else:
        memory_store_pending(tool_name, tool_input, reason, tool_use_id, cwd)
        ask(f"[llm-flagged] {reason}")


def handle_post_tool_use(hook_input: dict):
    """PostToolUse handler — confirm pending approvals when a tool actually ran."""
    tool_use_id = hook_input.get("tool_use_id", "")
    if tool_use_id:
        memory_confirm_pending(tool_use_id)
    # PostToolUse hooks must still output valid JSON
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse"}}))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if DISABLED:
        sys.exit(0)

    raw = sys.stdin.read()
    try:
        hook_input = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)

    event = hook_input.get("hook_event_name", "PreToolUse")

    if event == "PostToolUse":
        handle_post_tool_use(hook_input)
    else:
        handle_pre_tool_use(hook_input)


if __name__ == "__main__":
    main()
