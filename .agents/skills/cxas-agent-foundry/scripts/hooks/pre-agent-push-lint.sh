#!/bin/bash
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Runs cxas lint before pushing to CXAS.
# Blocks the push if any lint errors are found.
# Works with both Claude Code and Gemini CLI.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../resolve-project.sh"

input=$(cat)

agent=$(echo "$input" | jq -r 'if .tool_input then "claude" else "gemini" end')
cmd=$(echo "$input" | jq -r '.tool_input.command // .arguments.command // ""')

# Only act if pushing to CXAS
if echo "$cmd" | grep -qE 'cxas(-eval)? push'; then
  project_dir=$(resolve_project_dir || true)
  # Prefer workspace venv cxas so bare PATH binaries don't shadow the project SDK.
  cxas_bin="cxas"
  if [ -n "$project_dir" ] && [ -x "${project_dir}/../.venv/bin/cxas" ]; then
    cxas_bin="${project_dir}/../.venv/bin/cxas"
  elif command -v uv >/dev/null 2>&1; then
    cxas_bin="uv run cxas"
  fi

  # Point --app-dir at the inner directory holding app.json + cxaslint.yaml.
  lint_app_dir=$(echo "$cmd" | grep -oP '(?<=--app-dir\s)\S+' || echo "")
  lint_app_arg=""
  if [ -n "$lint_app_dir" ] && [ -d "$lint_app_dir" ]; then
    if [ ! -f "${lint_app_dir}/app.json" ]; then
      inner=$(find "$lint_app_dir" -mindepth 2 -maxdepth 2 -name app.json 2>/dev/null | LC_ALL=C sort | head -n 1 || true)
      if [ -n "$inner" ]; then
        lint_app_dir="$(dirname "$inner")"
      fi
    fi
    lint_app_arg="--app-dir $lint_app_dir"
  elif [ -n "$project_dir" ]; then
    if [ -f "${project_dir}/cxas_app/app.json" ]; then
      lint_app_arg="--app-dir ${project_dir}/cxas_app"
    else
      inner=$(find "${project_dir}/cxas_app" -mindepth 2 -maxdepth 2 -name app.json 2>/dev/null | LC_ALL=C sort | head -n 1 || true)
      if [ -n "$inner" ]; then
        lint_app_arg="--app-dir $(dirname "$inner")"
      else
        lint_app_arg="--app-dir $project_dir"
      fi
    fi
  fi

  lint_output=$($cxas_bin lint --json $lint_app_arg 2>/dev/null || true)
  if [ -z "$lint_output" ]; then
    lint_output="[]"
  fi
  error_count=$(echo "$lint_output" | python3 -c "
import json, sys
data = json.load(sys.stdin)
print(sum(1 for r in data if r.get('severity') == 'error'))
" 2>/dev/null || echo "0")

  if [ "$error_count" -gt 0 ]; then
    error_summary=$(echo "$lint_output" | python3 -c "
import json, sys
data = json.load(sys.stdin)
errors = [r for r in data if r.get('severity') == 'error']
lines = []
for e in errors[:10]:
    loc = e['file']
    if e.get('line'):
        loc += f\":{e['line']}\"
    lines.append(f\"  [E] {loc} [{e['rule_id']}] {e['message']}\")
if len(errors) > 10:
    lines.append(f'  ... and {len(errors) - 10} more errors')
print('\n'.join(lines))
" 2>/dev/null || echo "  Lint errors found")

    msg="LINT BLOCKED: ${error_count} error(s) found. Fix before pushing.
${error_summary}
Run 'cxas lint --fix $lint_app_arg' for suggestions."
    # Build the JSON with jq: lint messages contain newlines and quotes.
    # Claude Code only blocks a PreToolUse call on permissionDecision "deny".
    if [ "$agent" = "claude" ]; then
      jq -cn --arg msg "$msg" '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: $msg}}'
    else
      jq -cn --arg msg "$msg" '{decision: "block", context_update: $msg}'
    fi
  else
    if [ "$agent" = "claude" ]; then
      echo '{}'
    else
      echo '{"decision":"allow"}'
    fi
  fi
else
  if [ "$agent" = "claude" ]; then
    echo '{}'
  else
    echo '{"decision":"allow"}'
  fi
fi
