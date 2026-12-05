#!/usr/bin/env bash
set -euo pipefail

ran=0
gate_home=""
group_id="quality:all-$$"
parent_id="$group_id"
previous_node=""
gate_index=0
harness_available=0
own_session=0
session_id="${CLAUDEX5_SESSION_ID:-}"

record_event() {
  claudex5 event --session-id "$session_id" "$@"
}

start_graph() {
  if [[ -z "$session_id" ]]; then
    session_id="$(claudex5 event --type session.started)" || return 1
    [[ -n "$session_id" ]] || return 1
    own_session=1
  fi
  record_event --type node.started --node-id "$parent_id" \
    --kind quality_gate --label "Deterministic quality gates"
}

finish_parent() {
  local status=$?
  local state="passed"
  if [[ "$status" -eq 130 || "$status" -eq 143 ]]; then
    state="interrupted"
  elif [[ "$status" -ne 0 ]]; then
    state="failed"
  fi
  if [[ "$harness_available" -eq 1 ]]; then
    record_event --type node.finished --node-id "$parent_id" \
      --kind quality_gate --label "Deterministic quality gates" --state "$state" || true
  fi
  if [[ "$own_session" -eq 1 ]]; then
    record_event --type session.ended --node-id "session:$session_id" --state "$state" || true
  fi
  if [[ -n "${gate_home:-}" ]] && ! rm -rf -- "$gate_home"; then
    printf '%s\n' "WARNING: gate_home_cleanup_failed" >&2
  fi
  return "$status"
}
trap finish_parent EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if command -v claudex5 >/dev/null 2>&1; then
  if start_graph; then
    harness_available=1
  else
    printf '%s\n' "WARNING: Claudex5 graph telemetry could not start; quality commands will run directly." >&2
  fi
else
  printf '%s\n' "WARNING: claudex5 is unavailable; quality commands will run without graph events." >&2
fi

# Keep the graph recorder's state while protecting project commands even
# when a copied template finds an older wrapper on PATH.
gate_home="$(mktemp -d)" || exit 1
clean_command=(/usr/bin/env -i "PATH=$PATH" "HOME=$gate_home" "TMPDIR=$gate_home" "RUSTUP_AUTO_INSTALL=0")
for variable in LANG LC_ALL LC_CTYPE TERM; do
  if [[ -n "${!variable:-}" ]]; then
    clean_command+=("$variable=${!variable}")
  fi
done

run_gate() {
  local name="$1"
  shift
  gate_index=$((gate_index + 1))
  local node_id="gate:${group_id#quality:}:$gate_index"
  if [[ "$harness_available" -eq 1 ]]; then
    local args=(gate-run --session-id "$session_id")
    args+=(--group-id "$group_id" --node-id "$node_id" --name "$name")
    if [[ -n "$previous_node" ]]; then
      args+=(--dependency "$previous_node")
    fi
    claudex5 "${args[@]}" -- "${clean_command[@]}" "$@"
    previous_node="$node_id"
  else
    "${clean_command[@]}" "$@"
  fi
}

if [[ -f package.json ]]; then
  for script_name in lint typecheck test build; do
    if "${clean_command[@]}" node -e 'const p=require("./package.json"); process.exit(p.scripts?.[process.argv[1]] ? 0 : 1)' "$script_name"; then
      run_gate "$script_name" npm run "$script_name"
      ran=1
    fi
  done
fi

if [[ -f pyproject.toml || -d tests ]]; then
  if command -v pytest >/dev/null 2>&1; then
    run_gate pytest pytest
  else
    run_gate unittest python3 -m unittest discover -s tests -v
  fi
  ran=1
fi

if [[ -f go.mod ]]; then
  run_gate go-test go test ./...
  ran=1
fi

if [[ -f Cargo.toml ]]; then
  run_gate cargo-test cargo test
  ran=1
fi

if [[ "$ran" -eq 0 ]]; then
  printf '%s\n' "No supported project manifest was detected; run this repository's documented checks manually." >&2
  exit 2
fi
