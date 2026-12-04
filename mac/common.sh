#!/usr/bin/env bash
# Shared helper functions for the macOS bootstrap scripts.
#
# This file is sourced (never executed directly) by:
#   - prepare_new_box.sh
#   - setup_python_ai.sh
#   - apply_defaults.sh
#   - revert_defaults.sh
#   - verify_setup.sh
#
# Compatibility: kept Bash 3.2-safe because a fresh macOS install still ships
# Apple's ancient Bash 3.2 at /bin/bash, and that's the shell that runs the
# bootstrap until Homebrew and our newer Bash 5.x are installed.  Avoid
# Bash 4+ features like associative arrays, `${var,,}`, `readarray`.

set -u

PCPREP_PREFIX="[pcprep-mac]"

# Deferred user-message queue: populated by append_next_step from any sourcing
# script and printed at the end of the run by print_next_steps.  Initializing
# here lets scripts that source common.sh without first declaring the array
# still call append_next_step without tripping `set -u`.  The "+x" form leaves
# any pre-populated array from the caller intact.
if [ -z "${NEXT_STEPS+x}" ]; then
  NEXT_STEPS=()
fi

# PID of the background helper that periodically refreshes the cached sudo
# timestamp during a long-running bootstrap. Empty means no helper is active.
SUDO_KEEPALIVE_PID="${SUDO_KEEPALIVE_PID:-}"

# Print an informational message to stdout with the pcprep prefix.
log() {
  printf '%s[INFO] %s\n' "$PCPREP_PREFIX" "$*"
}

# Print a warning to stderr with the pcprep prefix.  Non-fatal.
warn() {
  printf '%s[WARN] %s\n' "$PCPREP_PREFIX" "$*" >&2
}

# Print an error to stderr and terminate the script with exit status 1.
die() {
  printf '%s[ERROR] %s\n' "$PCPREP_PREFIX" "$*" >&2
  if [ -n "${PCPREP_LOG_FILE:-}" ]; then
    printf '%s[ERROR] Review log: %s\n' "$PCPREP_PREFIX" "$PCPREP_LOG_FILE" >&2
  fi
  exit 1
}

# ERR-trap handler.  Installed by each top-level script AFTER it sources this
# file, so on_err is always defined when the trap fires.  Prints the failing
# command, the line number, and the captured exit code so post-mortem debug
# does not require re-running with xtrace.
on_err() {
  local failed_command="$1"
  local failed_line="$2"
  local failed_status="$3"

  printf '%s[ERROR] Command failed with exit code %s at line %s: %s\n' \
    "$PCPREP_PREFIX" "$failed_status" "$failed_line" "$failed_command" >&2
  if [ -n "${PCPREP_LOG_FILE:-}" ]; then
    printf '%s[ERROR] Review log: %s\n' "$PCPREP_PREFIX" "$PCPREP_LOG_FILE" >&2
  fi
  exit "$failed_status"
}

# Return 0 if a command is available on PATH, 1 otherwise.
command_exists() {
  command -v "$1" >/dev/null 2>&1
}

git_is_available() {
  command_exists git && { [ "$(command -v git)" != /usr/bin/git ] || xcode-select -p >/dev/null 2>&1; }
}

# Flexible boolean parser.  Treats 1/y/Y/yes/YES/true/TRUE/on/ON as truthy,
# anything else (including empty/unset via "${1:-0}") as falsy.  Returns 0
# for truthy, 1 for falsy so it composes naturally with `if bool_is_true …`.
bool_is_true() {
  case "${1:-0}" in
    1|y|Y|yes|YES|true|TRUE|on|ON)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# Return 0 when both stdin and stdout are attached to a terminal (i.e. the
# user can actually answer a `read` prompt).  Used to decide whether to fall
# back to interactive prompts versus silently skipping optional input.
is_interactive() {
  [ -t 0 ] && [ -t 1 ]
}

# Abort with a clear message unless running on macOS.  Called by every
# top-level script before it touches anything platform-specific.
require_macos() {
  if [ "$(uname -s)" != "Darwin" ]; then
    die "These scripts only support macOS. Detected: $(uname -s)"
  fi
}

# Idempotent `mkdir -p`.
ensure_dir() {
  mkdir -p "$1"
}

# Ensure a file exists, creating any missing parent directories along the way.
# Leaves the file contents unchanged when it already exists.
ensure_file() {
  local target_file="$1"
  ensure_dir "$(dirname "$target_file")"
  if [ ! -e "$target_file" ]; then touch "$target_file"; fi
}

# Append a line to a file only if no identical line is already present
# (fixed-string, whole-line match via `grep -Fqx`).  Safe to rerun.
ensure_line_in_file() {
  local target_file="$1"
  local expected_line="$2"

  ensure_file "$target_file"

  if ! grep -Fqx "$expected_line" "$target_file"; then
    printf '%s\n' "$expected_line" >> "$target_file"
  fi
}

# Replace one fenced block in place, or append it on the first run. The optional
# fifth argument is an old unfenced source line to migrate in the same write.
upsert_managed_block() (
  local target_file="$1"
  local block_start="$2"
  local block_end="$3"
  local temp_file link input=/dev/null

  while [ -L "$target_file" ]; do
    [ -e "$target_file" ] || die "Cannot resolve profile symlink $target_file."
    link="$(readlink "$target_file")" || exit 1
    case "$link" in
      /*) target_file="$link" ;;
      *)  target_file="$(dirname "$target_file")/$link" ;;
    esac
  done
  ensure_dir "$(dirname "$target_file")" || exit 1
  temp_file="$(mktemp "$(dirname "$target_file")/.pcprep-profile.XXXXXX")" || exit 1
  trap 'rm -f "$temp_file"' EXIT
  if [ -e "$target_file" ]; then
    [ -f "$target_file" ] || die "Expected a regular profile at $target_file."
    cp -p "$target_file" "$temp_file" || exit 1
    input="$target_file"
  fi

  if ! PCPREP_BODY="$4" PCPREP_LEGACY_LINE="${5:-}" awk -v start="$block_start" -v end="$block_end" '
    function write_block() { print start; print ENVIRON["PCPREP_BODY"]; print end }
    /^# >>> pcprep .* >>>$/ {
      if (closing != "") exit 1
      closing = $0; sub(/^# >>> /, "# <<< ", closing); sub(/ >>>$/, " <<<", closing)
    }
    /^# <<< pcprep .* <<<$/ { if ($0 != closing) exit 1; closing = "" }
    $0 == start { if (seen++) exit 1; inside = 1; write_block(); next }
    $0 == end   { if (!inside) exit 1; inside = 0; next }
    inside { next }
    length($0) && $0 == ENVIRON["PCPREP_LEGACY_LINE"] { next }
    { print; last = $0 }
    END {
      if (inside || closing != "") exit 1
      if (!seen) { if (length(last)) print ""; write_block() }
    }
  ' "$input" > "$temp_file"; then
    die "Could not update $target_file. Check the markers '$block_start' and '$block_end'. The original file was preserved."
  fi
  if [ -f "$target_file" ]; then
    if cmp -s "$temp_file" "$target_file"; then
      return 0
    elif [ "$?" -ne 1 ]; then
      die "Could not compare the proposed update with $target_file. The original file was preserved."
    fi
  fi
  mv -f "$temp_file" "$target_file"
)

# Return 0 if the machine can reach the public internet.  Prefers a lightweight
# HTTPS HEAD probe because many corporate/captive networks block ICMP; falls
# back to Apple's captive-portal detection endpoint (always reachable from a
# connected Mac).  Requires curl, which the CLT install on macOS provides.
has_internet() {
  if command_exists curl; then
    curl -fsSI --max-time 5 https://clients3.google.com/generate_204 >/dev/null 2>&1 && return 0
    curl -fsSI --max-time 5 https://www.apple.com                   >/dev/null 2>&1 && return 0
  fi
  return 1
}

# Run a command with elevated privileges.  Uses sudo only when not already
# root; preserves exit status transparently.  The command and its args are
# forwarded as separate arguments (no shell quoting surprises).
run_sudo() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    sudo "$@"
  fi
}

# Query the system instance. A transient 'services run' job can be running
# without being registered. Older Homebrew reports registration via file.
tailscale_service_state() {
  if ! run_sudo "$1" services info --json tailscale | jq -er '
    .[] | select(.name == "tailscale" and (.running | type) == "boolean" and (.loaded | type) == "boolean") |
    if .running and (if has("registered") then .registered else ((.file // "") | startswith("/Library/LaunchDaemons/")) end)
    then "ready" elif .loaded or .running then "loaded" else "stopped" end'; then
    warn "Could not read the system Tailscale service state. Check 'sudo brew services info tailscale'."
    return 1
  fi
  return 0
}

# Establish a cached sudo session at the start of a script so later privileged
# steps do not each prompt for a password.  Returns 0 if the session is good
# (or we are already root), 1 if sudo is missing or the user declined to
# authenticate.  Callers should treat a non-zero return as "skip privileged
# steps" rather than as a hard error.
ensure_sudo_session() {
  if [ "$(id -u)" -eq 0 ]; then
    return 0
  fi

  if ! command_exists sudo; then
    warn "sudo is not available. Privileged steps will be skipped."
    return 1
  fi

  if ! sudo -v; then
    warn "Unable to obtain sudo privileges. Privileged steps will be skipped."
    return 1
  fi

  return 0
}

# Keep the cached sudo timestamp alive during long-running setup so the user is
# not re-prompted midway through package installs or later privileged steps.
# Requires ensure_sudo_session to have succeeded first.
start_sudo_keepalive() {
  local keepalive_interval_seconds="${SUDO_KEEPALIVE_INTERVAL_SECONDS:-60}"

  if [ "$(id -u)" -eq 0 ]; then
    return 0
  fi

  if [ -n "${SUDO_KEEPALIVE_PID:-}" ] && kill -0 "$SUDO_KEEPALIVE_PID" >/dev/null 2>&1; then
    return 0
  fi

  if ! command_exists sudo; then
    return 1
  fi

  (
    while true; do
      # Refresh the sudo timestamp, not just check that it exists.  `sudo -v`
      # updates the cached credential timestamp, which avoids the default
      # 5-minute expiry from re-prompting during long Homebrew / package runs.
      sudo -n -v >/dev/null 2>&1 || exit 0
      sleep "$keepalive_interval_seconds"
    done
  ) &
  SUDO_KEEPALIVE_PID="$!"
  return 0
}

# Stop the background sudo keepalive helper if one is running.
stop_sudo_keepalive() {
  if [ -n "${SUDO_KEEPALIVE_PID:-}" ] && kill -0 "$SUDO_KEEPALIVE_PID" >/dev/null 2>&1; then
    kill "$SUDO_KEEPALIVE_PID" >/dev/null 2>&1 || true
    wait "$SUDO_KEEPALIVE_PID" 2>/dev/null || true
  fi
  SUDO_KEEPALIVE_PID=""
}

# Return the conventional Homebrew prefix for the current CPU architecture.
# Apple Silicon (arm64) uses /opt/homebrew; Intel (x86_64) uses /usr/local.
# Unknown architectures fall through to the Apple Silicon path because any
# future Mac hardware will almost certainly be ARM-based.
brew_prefix_guess() {
  case "$(uname -m)" in
    arm64)
      printf '%s\n' "/opt/homebrew"
      ;;
    x86_64)
      printf '%s\n' "/usr/local"
      ;;
    *)
      printf '%s\n' "/opt/homebrew"
      ;;
  esac
}

# Resolve a versioned Homebrew Python binary from a formula name such as
# "python@3.12".  Prints the full interpreter path on success, nothing on
# failure.
find_brew_python_bin() {
  local python_formula="$1"
  local python_minor="${python_formula#python@}"
  local prefix

  if ! command_exists brew; then
    return 1
  fi

  prefix="$(brew --prefix "$python_formula" 2>/dev/null || true)"
  if [ -n "$prefix" ] && [ -x "$prefix/bin/python${python_minor}" ]; then
    printf '%s\n' "$prefix/bin/python${python_minor}"
    return 0
  fi

  return 1
}

# Return the default path for pcprep's managed macOS "main" Python virtualenv.
# The default is intentionally short and stable (`~/.venvs/main`) so it feels
# like the user's day-to-day Python, not an experimental project-specific env.
# MAIN_VENV_DIR is the preferred override; AI_VENV_DIR remains accepted as a
# backward-compatible alias.
default_main_venv_dir() {
  printf '%s\n' "${MAIN_VENV_DIR:-${AI_VENV_DIR:-$HOME/.venvs/main}}"
}

# Resolve the Python binary inside pcprep's managed "main" Python virtualenv.
find_main_python_bin() {
  local main_venv_dir

  main_venv_dir="$(default_main_venv_dir)"
  if [ -x "$main_venv_dir/bin/python" ]; then
    printf '%s\n' "$main_venv_dir/bin/python"
    return 0
  fi

  return 1
}

# Backward-compatible aliases for older local references.
default_ai_venv_dir() {
  default_main_venv_dir "$@"
}

find_ai_python_bin() {
  find_main_python_bin "$@"
}

# Let Git resolve includes and quoting when available. The fallback reads simple
# identity keys without launching Apple's developer tools installer offline.
git_global_config_get() {
  local key="$1"
  local section="${key%%.*}"
  local field="${key#*.}"
  local config_file
  local value
  local status

  if git_is_available; then
    if value="$(git config --global --includes --get "$key")"; then
      printf '%s\n' "$value"
    else
      status=$?
      [ "$status" -eq 1 ] || return "$status"
    fi
    return 0
  fi

  for config_file in "$HOME/.gitconfig" "${XDG_CONFIG_HOME:-$HOME/.config}/git/config"; do
    if [ ! -f "$config_file" ]; then
      continue
    fi

    value="$(
      awk -v wanted_section="$section" -v wanted_key="$field" '
        function trim(s) {
          sub(/^[[:space:]]+/, "", s)
          sub(/[[:space:]]+$/, "", s)
          return s
        }

        BEGIN {
          current_section = ""
          found = ""
          wanted_header = "[" tolower(wanted_section) "]"
        }

        {
          line = $0
          sub(/[[:space:]]*[#;].*$/, "", line)
          line = trim(line)

          if (line == "") {
            next
          }

          if (line ~ /^\[/) {
            current_section = tolower(line)
            next
          }

          if (current_section != wanted_header) {
            next
          }

          split(line, parts, "=")
          if (length(parts) < 2) {
            next
          }

          key_name = trim(parts[1])
          value = trim(substr(line, index(line, "=") + 1))
          gsub(/^"/, "", value)
          gsub(/"$/, "", value)

          if (tolower(key_name) == tolower(wanted_key)) {
            found = value
          }
        }

        END {
          if (found != "") {
            print found
          }
        }
      ' "$config_file"
    )"

    if [ -n "$value" ]; then
      printf '%s\n' "$value"
      return 0
    fi
  done

  return 0
}

# Queue a user-visible reminder to be printed at the end of the run.  Used for
# actions that cannot be automated (GUI approvals, post-install sign-ins, etc).
append_next_step() {
  NEXT_STEPS+=("$1")
}

# Print the queued NEXT_STEPS messages as a numbered list.  No-op when the
# queue is empty.  Called once by prepare_new_box.sh at the end of main().
print_next_steps() {
  local step
  local index=1

  if [ "${#NEXT_STEPS[@]}" -eq 0 ]; then
    return 0
  fi

  printf '\n'
  log "Next steps:"
  for step in "${NEXT_STEPS[@]}"; do
    printf '  %s. %s\n' "$index" "$step"
    index=$((index + 1))
  done
}
