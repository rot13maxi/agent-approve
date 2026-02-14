/**
 * OpenCode Safety Gate Plugin
 *
 * Calls a configurable LLM (default: Haiku) to evaluate tool requests before execution.
 * Safe operations proceed silently; unsafe operations are blocked with an explanation.
 *
 * Install:
 *   1. Copy this file to .opencode/plugins/safety-gate.ts
 *   2. Copy safety-policy.md to .opencode/safety-policy.md
 *   3. Set ANTHROPIC_API_KEY in your environment
 *
 * Configuration (env vars):
 *   SAFETY_GATE_MODEL    - Model to use (default: claude-haiku-4-5-20251001)
 *   SAFETY_GATE_TIMEOUT  - Timeout in ms (default: 15000)
 *   SAFETY_GATE_DISABLED - Set to "1" to disable entirely
 *   SAFETY_GATE_POLICY   - Path to policy file (default: .opencode/safety-policy.md)
 *   SAFETY_GATE_LOG      - Set to "1" for verbose stderr logging
 *
 * Behavior:
 *   - Read-only tools (read, glob, grep, ls, diagnostics) → always allowed, no LLM call
 *   - Everything else → evaluated by checker LLM
 *   - SAFE → tool proceeds normally
 *   - UNSAFE → tool is blocked (throws), agent sees denial message
 *
 * Note: OpenCode's plugin API doesn't support "ask the user" from tool.execute.before.
 * Unsafe requests are denied outright. If you'd prefer a softer approach, set your
 * OpenCode permissions to "ask" for sensitive tools and use this plugin as a pre-filter
 * that only blocks clearly dangerous operations.
 */

import { readFileSync, existsSync } from "fs"
import { join } from "path"

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------
const MODEL = process.env.SAFETY_GATE_MODEL ?? "claude-haiku-4-5-20251001"
const TIMEOUT = parseInt(process.env.SAFETY_GATE_TIMEOUT ?? "15000", 10)
const DISABLED = process.env.SAFETY_GATE_DISABLED === "1"
const VERBOSE = process.env.SAFETY_GATE_LOG === "1"
const API_KEY = process.env.ANTHROPIC_API_KEY ?? ""

// Tools that are inherently read-only — skip LLM evaluation
const READ_ONLY_TOOLS = new Set([
  "read", "glob", "grep", "ls", "diagnostics", "todoread", "webfetch", "websearch",
])

// ---------------------------------------------------------------------------
// Default policy (used if safety-policy.md is missing)
// ---------------------------------------------------------------------------
const DEFAULT_POLICY = `
You are a security reviewer for an AI coding agent. Classify each tool request as SAFE or UNSAFE.

SAFE (auto-approve):
- Reading files, listing directories, grep/search operations
- Writing/editing files within the project directory
- Running dev commands: npm/yarn/pnpm, cargo, make, go, python/pip, git (non-force)
- Running test suites, linters, formatters, type checkers
- Creating/deleting files within the project working directory

UNSAFE (block):
- Any command that modifies files outside the project directory
- rm -rf with broad paths, especially outside project dir
- curl/wget piped to sh/bash
- git push --force, git reset --hard on shared branches
- Commands that access secrets, env vars with credentials, or SSH keys
- Network requests to unknown endpoints (except package registries)
- Docker commands that mount sensitive host paths
- Any command you are unsure about
`.trim()

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function log(msg: string) {
  if (VERBOSE) {
    process.stderr.write(`[safety-gate] ${msg}\n`)
  }
}

function loadPolicy(directory: string): string {
  const customPath = process.env.SAFETY_GATE_POLICY
  const candidates = customPath
    ? [customPath]
    : [
        join(directory, ".opencode", "safety-policy.md"),
        join(directory, "safety-policy.md"),
      ]

  for (const p of candidates) {
    if (existsSync(p)) {
      log(`Loaded policy from ${p}`)
      return readFileSync(p, "utf-8")
    }
  }
  log("No policy file found, using default")
  return DEFAULT_POLICY
}

function buildPrompt(
  tool: string,
  args: Record<string, unknown>,
  cwd: string,
  policy: string,
): string {
  const requestDesc = JSON.stringify({ tool, args }, null, 2)
  return `${policy}

## Current Request

Working directory: ${cwd}
Tool: ${tool}

Request details:
\`\`\`json
${requestDesc}
\`\`\`

Classify this request. Respond with ONLY a JSON object, no markdown fences, no other text:
{"decision": "SAFE" or "UNSAFE", "reason": "brief explanation"}`
}

interface LLMResult {
  decision: "SAFE" | "UNSAFE"
  reason: string
}

async function callChecker(prompt: string): Promise<LLMResult> {
  if (!API_KEY) {
    return { decision: "UNSAFE", reason: "No ANTHROPIC_API_KEY set" }
  }

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), TIMEOUT)

  try {
    const resp = await fetch("https://api.anthropic.com/v1/messages", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "x-api-key": API_KEY,
        "anthropic-version": "2023-06-01",
      },
      body: JSON.stringify({
        model: MODEL,
        max_tokens: 256,
        messages: [{ role: "user", content: prompt }],
      }),
      signal: controller.signal,
    })

    const data = (await resp.json()) as {
      content?: Array<{ type: string; text?: string }>
    }

    const text = (data.content ?? [])
      .filter((b) => b.type === "text" && b.text)
      .map((b) => b.text!)
      .join("")
      .trim()
      .replace(/^```json\s*/, "")
      .replace(/\s*```$/, "")
      .trim()

    return JSON.parse(text) as LLMResult
  } catch (e) {
    return { decision: "UNSAFE", reason: `Checker call failed: ${e}` }
  } finally {
    clearTimeout(timer)
  }
}

// ---------------------------------------------------------------------------
// Plugin export
// ---------------------------------------------------------------------------
export const SafetyGatePlugin = async ({
  directory,
}: {
  directory: string
  [key: string]: unknown
}) => {
  if (DISABLED) {
    log("Plugin disabled via SAFETY_GATE_DISABLED=1")
    return {}
  }

  if (!API_KEY) {
    log("WARNING: No ANTHROPIC_API_KEY set — all non-read-only tools will be blocked")
  }

  const policy = loadPolicy(directory)
  log(`Checker model: ${MODEL}, timeout: ${TIMEOUT}ms`)

  return {
    "tool.execute.before": async (
      input: { tool: string; [key: string]: unknown },
      output: { args: Record<string, unknown> },
    ) => {
      const toolName = input.tool

      // Fast-path: read-only tools
      if (READ_ONLY_TOOLS.has(toolName)) {
        log(`${toolName}: ALLOW (read-only)`)
        return
      }

      // Call checker LLM
      const prompt = buildPrompt(toolName, output.args, directory, policy)
      const result = await callChecker(prompt)
      const decision = (result.decision ?? "UNSAFE").toUpperCase()
      const reason = result.reason ?? "No reason provided"

      log(`${toolName}: ${decision} — ${reason}`)

      if (decision === "SAFE") {
        // Return normally → tool proceeds
        return
      }

      // Throw → tool is blocked, agent sees the error message
      throw new Error(
        `[safety-gate] BLOCKED: ${reason}. ` +
        `If you believe this is safe, ask the user for confirmation before retrying.`,
      )
    },
  }
}
