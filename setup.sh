#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# Resolve repo root (where this script lives)
# ---------------------------------------------------------------------------
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"

HOOK_PY="$REPO_DIR/haiku-safety-hook.py"
PLUGIN_TS="$REPO_DIR/safety-gate.ts"
POLICY_MD="$REPO_DIR/safety-policy.md"

# ---------------------------------------------------------------------------
# Colors (disabled if not a terminal)
# ---------------------------------------------------------------------------
if [ -t 1 ]; then
    BOLD='\033[1m'
    GREEN='\033[0;32m'
    YELLOW='\033[0;33m'
    RED='\033[0;31m'
    RESET='\033[0m'
else
    BOLD='' GREEN='' YELLOW='' RED='' RESET=''
fi

info()    { printf "${BOLD}%s${RESET}\n" "$*"; }
success() { printf "${GREEN}%s${RESET}\n" "$*"; }
warn()    { printf "${YELLOW}%s${RESET}\n" "$*"; }
error()   { printf "${RED}%s${RESET}\n" "$*" >&2; }

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------
CHOICE=0
prompt_choice() {
    local prompt="$1"; shift
    local options=("$@")

    printf "\n${BOLD}%s${RESET}\n" "$prompt"
    for i in "${!options[@]}"; do
        printf "  %d) %s\n" "$((i + 1))" "${options[$i]}"
    done

    while true; do
        printf "> "
        read -r CHOICE
        if [[ "$CHOICE" =~ ^[0-9]+$ ]] && [ "$CHOICE" -ge 1 ] && [ "$CHOICE" -le "${#options[@]}" ]; then
            return 0
        fi
        warn "Please enter a number between 1 and ${#options[@]}"
    done
}

confirm() {
    local prompt="$1"
    local answer
    printf "\n${BOLD}%s${RESET} [Y/n] " "$prompt"
    read -r answer
    case "$answer" in
        [nN]*) return 1 ;;
        *) return 0 ;;
    esac
}

# ---------------------------------------------------------------------------
# File operations
# ---------------------------------------------------------------------------
safe_copy() {
    local src="$1"
    local dst="$2"

    if [ ! -f "$src" ]; then
        error "Source file not found: $src"
        return 1
    fi

    mkdir -p "$(dirname "$dst")"

    if [ -f "$dst" ]; then
        if diff -q "$src" "$dst" &>/dev/null; then
            info "  $(basename "$dst") — already up to date"
            return 0
        fi
        warn "  $(basename "$dst") — already exists and differs"
        if ! confirm "  Overwrite?"; then
            warn "  Skipped"
            return 0
        fi
    fi

    cp "$src" "$dst"
    success "  $(basename "$dst") — copied"
}

# ---------------------------------------------------------------------------
# JSON merge for Claude Code settings
# ---------------------------------------------------------------------------
merge_settings() {
    local target="$1"    # path to settings.json
    local snippet="$2"   # JSON string to merge

    mkdir -p "$(dirname "$target")"

    # No existing file — just write it
    if [ ! -f "$target" ]; then
        printf '%s\n' "$snippet" > "$target"
        success "  settings.json — created"
        return
    fi

    # Already has our hook?
    if grep -q "haiku-safety-hook" "$target" 2>/dev/null; then
        info "  settings.json — hook already configured"
        return
    fi

    # Backup
    cp "$target" "${target}.bak"
    info "  settings.json — backed up to settings.json.bak"

    local existing
    existing=$(cat "$target")

    # Try jq
    if command -v jq &>/dev/null; then
        local merged
        merged=$(printf '%s\n%s\n' "$existing" "$snippet" | jq -s '
            .[0] as $base | .[1] as $new |
            reduce ($new.hooks | keys[]) as $event (
                $base;
                if .hooks[$event] then
                    .hooks[$event] += $new.hooks[$event]
                else
                    .hooks[$event] = $new.hooks[$event]
                end
            )
        ')
        printf '%s\n' "$merged" > "$target"
        success "  settings.json — merged (jq)"
        return
    fi

    # Try python3
    if command -v python3 &>/dev/null; then
        python3 -c "
import json, sys

existing = json.loads(sys.argv[1])
snippet = json.loads(sys.argv[2])

def deep_merge(base, overlay):
    for key, value in overlay.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            deep_merge(base[key], value)
        elif key in base and isinstance(base[key], list) and isinstance(value, list):
            base[key].extend(value)
        else:
            base[key] = value

deep_merge(existing, snippet)
print(json.dumps(existing, indent=2))
" "$existing" "$snippet" > "$target"
        success "  settings.json — merged (python3)"
        return
    fi

    error "Neither jq nor python3 found. Please add this to $target manually:"
    printf '%s\n' "$snippet"
    return 1
}

# ---------------------------------------------------------------------------
# JSON removal for Claude Code settings (uninstall)
# ---------------------------------------------------------------------------
remove_hook_from_settings() {
    local target="$1"

    if [ ! -f "$target" ]; then
        info "  settings.json — not found, nothing to do"
        return
    fi

    if ! grep -q "haiku-safety-hook" "$target" 2>/dev/null; then
        info "  settings.json — hook not present"
        return
    fi

    # Backup
    cp "$target" "${target}.bak"
    info "  settings.json — backed up to settings.json.bak"

    # Try jq
    if command -v jq &>/dev/null; then
        local result
        result=$(jq '
            reduce ["PreToolUse", "PostToolUse"] as $event (.;
                if .hooks[$event] then
                    .hooks[$event] |= map(select(.hooks | all(.command | test("haiku-safety-hook") | not)))
                    | if .hooks[$event] == [] then del(.hooks[$event]) else . end
                else . end
            )
            | if .hooks == {} then del(.hooks) else . end
        ' "$target")
        printf '%s\n' "$result" > "$target"
        success "  settings.json — hook removed (jq)"
        return
    fi

    # Try python3
    if command -v python3 &>/dev/null; then
        python3 -c "
import json, sys

with open(sys.argv[1]) as f:
    data = json.load(f)

for event in ['PreToolUse', 'PostToolUse']:
    if 'hooks' in data and event in data['hooks']:
        data['hooks'][event] = [
            entry for entry in data['hooks'][event]
            if not any('haiku-safety-hook' in h.get('command', '') for h in entry.get('hooks', []))
        ]
        if not data['hooks'][event]:
            del data['hooks'][event]

if 'hooks' in data and not data['hooks']:
    del data['hooks']

print(json.dumps(data, indent=2))
" "$target" > "${target}.tmp" && mv "${target}.tmp" "$target"
        success "  settings.json — hook removed (python3)"
        return
    fi

    error "Neither jq nor python3 found. Please remove the hook from $target manually."
    return 1
}

# ---------------------------------------------------------------------------
# Claude Code install
# ---------------------------------------------------------------------------
install_claude_code() {
    local level="$1"
    local hooks_dir settings_file hook_cmd

    if [ "$level" = "project" ]; then
        hooks_dir=".claude/hooks"
        settings_file=".claude/settings.json"
        hook_cmd='python3 $CLAUDE_PROJECT_DIR/.claude/hooks/haiku-safety-hook.py'
    else
        hooks_dir="$HOME/.claude/hooks"
        settings_file="$HOME/.claude/settings.json"
        hook_cmd='python3 $HOME/.claude/hooks/haiku-safety-hook.py'
    fi

    info ""
    info "Copying files..."
    safe_copy "$HOOK_PY" "$hooks_dir/haiku-safety-hook.py"
    safe_copy "$POLICY_MD" "$hooks_dir/safety-policy.md"
    chmod +x "$hooks_dir/haiku-safety-hook.py"

    info ""
    info "Configuring settings..."

    local snippet
    snippet=$(cat <<SNIPPET_EOF
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "$hook_cmd",
            "timeout": 15000
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "$hook_cmd",
            "timeout": 5000
          }
        ]
      }
    ]
  }
}
SNIPPET_EOF
)
    merge_settings "$settings_file" "$snippet"

    local display_hooks_dir display_settings
    if [ "$level" = "project" ]; then
        display_hooks_dir=".claude/hooks/"
        display_settings=".claude/settings.json"
    else
        display_hooks_dir="~/.claude/hooks/"
        display_settings="~/.claude/settings.json"
    fi

    printf "\n"
    success "=== Setup Complete ==="
    printf "\n"
    info "Installed: Claude Code safety hook ($level-level)"
    printf "  Hook:    %s\n" "${display_hooks_dir}haiku-safety-hook.py"
    printf "  Policy:  %s\n" "${display_hooks_dir}safety-policy.md"
    printf "  Config:  %s\n" "$display_settings"
    printf "\n"
    info "The hook uses 'claude --print' (CLI mode) by default — no API key needed."
    info "To use the Anthropic API directly instead: export HOOK_LLM_MODE=api"
    printf "\n"
    info "To disable temporarily:  export HAIKU_HOOK_DISABLED=1"
    info "To customize the policy: edit ${display_hooks_dir}safety-policy.md"
    info "To uninstall:            ./setup.sh uninstall"
}

# ---------------------------------------------------------------------------
# OpenCode install
# ---------------------------------------------------------------------------
install_opencode() {
    local level="$1"
    local plugins_dir policy_dir

    if [ "$level" = "project" ]; then
        plugins_dir=".opencode/plugins"
        policy_dir=".opencode"
    else
        plugins_dir="$HOME/.config/opencode/plugins"
        policy_dir="$HOME/.config/opencode"
    fi

    info ""
    info "Copying files..."
    safe_copy "$PLUGIN_TS" "$plugins_dir/safety-gate.ts"
    safe_copy "$POLICY_MD" "$policy_dir/safety-policy.md"

    local display_plugins display_policy
    if [ "$level" = "project" ]; then
        display_plugins=".opencode/plugins/"
        display_policy=".opencode/"
    else
        display_plugins="~/.config/opencode/plugins/"
        display_policy="~/.config/opencode/"
    fi

    printf "\n"
    success "=== Setup Complete ==="
    printf "\n"
    info "Installed: OpenCode safety gate plugin ($level-level)"
    printf "  Plugin:  %s\n" "${display_plugins}safety-gate.ts"
    printf "  Policy:  %s\n" "${display_policy}safety-policy.md"
    printf "\n"

    if [ "$level" = "user" ]; then
        warn "Note: User-level plugin loading depends on your OpenCode version."
        warn "You may also need to set this in your shell profile:"
        printf "  export SAFETY_GATE_POLICY=\"%s\"\n" "\$HOME/.config/opencode/safety-policy.md"
        printf "\n"
    fi

    info "Required:  export ANTHROPIC_API_KEY=your-key-here"
    printf "\n"
    info "To disable temporarily:  export SAFETY_GATE_DISABLED=1"
    info "For verbose logging:     export SAFETY_GATE_LOG=1"
    info "To customize the policy: edit ${display_policy}safety-policy.md"
    info "To uninstall:            ./setup.sh uninstall"
}

# ---------------------------------------------------------------------------
# Claude Code uninstall
# ---------------------------------------------------------------------------
uninstall_claude_code() {
    local level="$1"
    local hooks_dir settings_file

    if [ "$level" = "project" ]; then
        hooks_dir=".claude/hooks"
        settings_file=".claude/settings.json"
    else
        hooks_dir="$HOME/.claude/hooks"
        settings_file="$HOME/.claude/settings.json"
    fi

    info ""
    info "Removing files..."

    for f in "$hooks_dir/haiku-safety-hook.py" "$hooks_dir/safety-policy.md" "$hooks_dir/approvals.db" "$hooks_dir/approvals.db-wal" "$hooks_dir/approvals.db-shm"; do
        if [ -f "$f" ]; then
            rm "$f"
            success "  $(basename "$f") — removed"
        else
            info "  $(basename "$f") — not found"
        fi
    done

    # Remove hooks dir if empty
    if [ -d "$hooks_dir" ] && [ -z "$(ls -A "$hooks_dir" 2>/dev/null)" ]; then
        rmdir "$hooks_dir"
        info "  hooks/ — removed (empty)"
    fi

    info ""
    info "Updating settings..."
    remove_hook_from_settings "$settings_file"

    printf "\n"
    success "=== Uninstall Complete ==="
    printf "\n"
    info "Claude Code safety hook removed ($level-level)."
}

# ---------------------------------------------------------------------------
# OpenCode uninstall
# ---------------------------------------------------------------------------
uninstall_opencode() {
    local level="$1"
    local plugins_dir policy_dir

    if [ "$level" = "project" ]; then
        plugins_dir=".opencode/plugins"
        policy_dir=".opencode"
    else
        plugins_dir="$HOME/.config/opencode/plugins"
        policy_dir="$HOME/.config/opencode"
    fi

    info ""
    info "Removing files..."

    for f in "$plugins_dir/safety-gate.ts" "$policy_dir/safety-policy.md"; do
        if [ -f "$f" ]; then
            rm "$f"
            success "  $(basename "$f") — removed"
        else
            info "  $(basename "$f") — not found"
        fi
    done

    # Remove plugins dir if empty
    if [ -d "$plugins_dir" ] && [ -z "$(ls -A "$plugins_dir" 2>/dev/null)" ]; then
        rmdir "$plugins_dir"
        info "  plugins/ — removed (empty)"
    fi

    printf "\n"
    success "=== Uninstall Complete ==="
    printf "\n"
    info "OpenCode safety gate removed ($level-level)."
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
main() {
    local action="install"

    # Check for uninstall argument
    if [ "${1:-}" = "uninstall" ] || [ "${1:-}" = "--uninstall" ]; then
        action="uninstall"
    fi

    printf "\n"
    if [ "$action" = "uninstall" ]; then
        info "=== LLM Safety Gate Uninstall ==="
    else
        info "=== LLM Safety Gate Setup ==="

        # Validate source files exist (only needed for install)
        for f in "$HOOK_PY" "$PLUGIN_TS" "$POLICY_MD"; do
            if [ ! -f "$f" ]; then
                error "Missing source file: $f"
                error "Run this script from the repo root or via its full path."
                exit 1
            fi
        done
    fi

    # Choose tool
    prompt_choice "Which tool?" "Claude Code" "OpenCode"
    local tool=$CHOICE

    # Choose level
    prompt_choice "$(echo "$action" | cut -c1 | tr '[:lower:]' '[:upper:]')$(echo "$action" | cut -c2-) level?" "Project (current directory: $(pwd))" "User (~/ global)"
    local level
    if [ "$CHOICE" -eq 1 ]; then
        level="project"
    else
        level="user"
    fi

    # Confirm
    local tool_name
    if [ "$tool" -eq 1 ]; then
        tool_name="Claude Code"
    else
        tool_name="OpenCode"
    fi

    if ! confirm "$(echo "$action" | cut -c1 | tr '[:lower:]' '[:upper:]')$(echo "$action" | cut -c2-) $tool_name safety gate at $level level?"; then
        info "Aborted."
        exit 0
    fi

    # Execute
    if [ "$action" = "install" ]; then
        if [ "$tool" -eq 1 ]; then
            install_claude_code "$level"
        else
            install_opencode "$level"
        fi
    else
        if [ "$tool" -eq 1 ]; then
            uninstall_claude_code "$level"
        else
            uninstall_opencode "$level"
        fi
    fi
}

main "$@"
