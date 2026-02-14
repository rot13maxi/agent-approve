#!/usr/bin/env python3
"""
Claude Code PreToolUse hook — yolo mode with a safety net.

Auto-approves read-only operations and uses a fast LLM to auto-approve normal
dev work. Only prompts you for genuinely risky things.

Install:
  1. Copy this file and safety-policy.md to .claude/hooks/
  2. chmod +x .claude/hooks/haiku-safety-hook.py
  3. Add hook config to .claude/settings.json (see settings-snippet.json)

Configuration (env vars):
  HOOK_LLM_MODEL     - Model to use (default: claude-haiku-4-5-20251001)
  HOOK_LLM_MODE      - "cli" (claude CLI, default) or "api" (direct HTTP, needs ANTHROPIC_API_KEY)
  HOOK_TIMEOUT        - Timeout in seconds (default: 15)
  HAIKU_HOOK_DISABLED - Set to "1" to disable entirely
"""

import json
import os
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
HOOK_DIR = Path(__file__).parent
POLICY_PATH = HOOK_DIR / "safety-policy.md"

MODE = os.environ.get("HOOK_LLM_MODE", "cli")
MODEL = os.environ.get("HOOK_LLM_MODEL", "claude-haiku-4-5-20251001")
TIMEOUT = int(os.environ.get("HOOK_TIMEOUT", "15"))
DISABLED = os.environ.get("HAIKU_HOOK_DISABLED", "0") == "1"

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
        result = subprocess.run(
            ["claude", "--print", "--output-format", "text",
             "--model", MODEL, "--no-session-persistence", prompt],
            capture_output=True, text=True, timeout=TIMEOUT,
        )
        text = result.stdout.strip().removeprefix("```json").removesuffix("```").strip()
        return json.loads(text)
    except Exception as e:
        return {"decision": "UNSAFE", "reason": f"CLI call failed: {e}"}


def evaluate(tool_name: str, tool_input: dict, cwd: str) -> dict:
    prompt = build_prompt(tool_name, tool_input, cwd)
    return call_llm_cli(prompt) if MODE == "cli" else call_llm_api(prompt)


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

    tool_name = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input", {})
    cwd = hook_input.get("cwd", os.getcwd())

    # --- Fast path: read-only tools within the project directory ---
    if tool_name in READ_ONLY_TOOLS:
        path_field = PATH_FIELDS.get(tool_name)
        path_value = tool_input.get(path_field, "") if path_field else ""
        if not path_value or is_path_in_project(path_value, cwd):
            allow(f"[auto] Read-only tool in project: {tool_name}")
        # Read-only tool but outside project — let the LLM decide

    # --- Fast path: Task/subagent spawning is always safe ---
    if tool_name == "Task":
        allow(f"[auto] Subagent: {tool_name}")

    # --- Everything else: ask the LLM ---
    evaluation = evaluate(tool_name, tool_input, cwd)
    decision = evaluation.get("decision", "UNSAFE").upper()
    reason = evaluation.get("reason", "No reason provided")

    print(f"[safety-hook] {tool_name}: {decision} — {reason}", file=sys.stderr)

    if decision == "SAFE":
        allow(f"[llm-auto] {reason}")
    else:
        ask(f"[llm-flagged] {reason}")


if __name__ == "__main__":
    main()
