#!/usr/bin/env bash
# Run under Bash on macOS or Linux with jq. All state and Homebrew commands use fixtures.
set -Eeuo pipefail
MAC_DIR="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export HOME="$work/home" PCPREP_LOG_DIR="$work/logs"
export MINICONDA_DIR="$HOME/miniconda3" MAIN_VENV_DIR="$HOME/.venvs/main"
unset PCPREP_LOG_FILE PCPREP_LOGGING_INITIALIZED PCPREP_MACOS_SHELLENV_LOADED FAIL_PACKAGE FAIL_SERVICE FAIL_REGISTER
mkdir -p "$HOME/bin" "$work/real"
export PATH="$HOME/bin:$PATH"
source "$MAC_DIR/prepare_new_box.sh"

# Replace a managed block in place, preserve the symlink and permissions, and
# migrate a legacy source line only after validating the entire file.
profile="$work/real/profile"
ln -s ../real/profile "$HOME/.zprofile"
printf '%s\n' before legacy START old END after > "$profile"
chmod 640 "$profile"
# The managed block must preserve backslashes and dollar signs literally.
# shellcheck disable=SC2016
block_text='new \n $HOME'
write_block() { upsert_managed_block "$HOME/.zprofile" START END "$block_text" legacy; }
write_block
printf '%s\n' before START "$block_text" END after > "$work/expected"
cmp "$work/expected" "$profile"
[ -L "$HOME/.zprofile" ]
[ -n "$(find "$profile" -perm 0640 -print)" ]
write_block
cmp "$work/expected" "$profile"
for markers in START END $'START\nSTART\nEND' $'START\nEND\nSTART\nEND' '# >>> pcprep other >>>'; do
  printf 'before\nlegacy\n%s\nmy unmanaged tail\n' "$markers" > "$profile"
  cp "$profile" "$work/original"
  if write_block > "$work/error" 2>&1; then echo "Accepted malformed markers: $markers" >&2; exit 1; fi
  cmp "$work/original" "$profile"
  grep -q 'original file was preserved' "$work/error"
done
rm "$HOME/.zprofile"
echo "PASS profile preservation, migration and repeat writes"

cat > "$HOME/bin/brew" <<'BREW'
#!/usr/bin/env bash
set -eu
printf '%s\n' "$*" >> "$HOME/brew.calls"
case "$*" in
  shellenv) ;;
  'list --formula --versions tailscale')
    [ -f "$HOME/version" ] && printf 'tailscale %s\n' "$(cat "$HOME/version")" ;;
  'outdated --formula --quiet tailscale'|'outdated --formula --verbose tailscale')
    if [ "$(cat "$HOME/version")" != new ]; then echo tailscale; exit 1; fi ;;
  'install --formula tailscale'|'upgrade --formula tailscale')
    [ -z "${FAIL_PACKAGE:-}" ] || exit 21
    echo new > "$HOME/version" ;;
  'services info --json tailscale')
    case "$(cat "$HOME/service")" in
      ready) echo '[{"name":"tailscale","running":true,"loaded":true,"registered":true}]' ;;
      transient) echo '[{"name":"tailscale","running":true,"loaded":true,"registered":false}]' ;;
      stopped) echo '[{"name":"tailscale","running":false,"loaded":false,"registered":false}]' ;;
      invalid) echo '[]' ;;
    esac ;;
  'services start tailscale'|'services restart tailscale')
    [ -z "${FAIL_SERVICE:-}" ] || exit 22
    if [ -z "${FAIL_REGISTER:-}" ]; then echo ready > "$HOME/service"; fi ;;
  *) echo "Unexpected brew command $*" >&2; exit 80 ;;
esac
BREW
chmod +x "$HOME/bin/brew"
command -v jq >/dev/null
HAVE_SUDO=1
run_sudo() { "$@"; }
NO_NET=0
INSTALL_TAILSCALE=1
echo stopped > "$HOME/service"
maybe_install_tailscale
grep -Fx 'install --formula tailscale' "$HOME/brew.calls"
grep -Fx 'services start tailscale' "$HOME/brew.calls"
: > "$HOME/brew.calls"
maybe_install_tailscale
if grep -Eq '^(install|upgrade|services (start|restart)) ' "$HOME/brew.calls"; then exit 1; fi
echo old > "$HOME/version"
maybe_install_tailscale
grep -Fx 'upgrade --formula tailscale' "$HOME/brew.calls"
grep -Fx 'services restart tailscale' "$HOME/brew.calls"
: > "$HOME/brew.calls"
echo transient > "$HOME/service"
NO_NET=1
maybe_install_tailscale
grep -Fx 'services restart tailscale' "$HOME/brew.calls"
if grep -Eq '^(install|upgrade|outdated) ' "$HOME/brew.calls"; then exit 1; fi
: > "$HOME/brew.calls"
INSTALL_TAILSCALE=0
maybe_install_tailscale
[ ! -s "$HOME/brew.calls" ]
echo "PASS fresh install, upgrade, persistent boot, rerun and opt-outs"

INSTALL_TAILSCALE=1
echo invalid > "$HOME/service"
# Run failure cases in a new shell with errexit active, just like the bootstrap.
test_failure() {
  local admin="$1"
  shift
  # Positional parameters belong to the new shell running the error case.
  # shellcheck disable=SC2016
  if env NO_NET=0 INSTALL_TAILSCALE=1 "$@" "$BASH" -ec \
      '. "$1/prepare_new_box.sh"; run_sudo() { "$@"; }; sleep() { :; }; HAVE_SUDO="$2"; maybe_install_tailscale' \
      _ "$MAC_DIR" "$admin" > "$work/error" 2>&1; then
    echo "Expected a Tailscale setup failure" >&2
    exit 1
  fi
}
test_failure 1
grep -q 'Could not read the system Tailscale service state' "$work/error"
echo stopped > "$HOME/service"
test_failure 1 FAIL_SERVICE=1
test_failure 1 FAIL_REGISTER=1
grep -q 'did not reach the running, boot-registered state' "$work/error"
test_failure 0
grep -q 'requires administrator access' "$work/error"
rm "$HOME/version"
test_failure 1 FAIL_PACKAGE=1
echo "PASS service, admin and package failures"

mkdir -p "$MINICONDA_DIR/etc/profile.d"
touch "$MINICONDA_DIR/etc/profile.d/conda.sh"
unset CONDA_SHLVL
ensure_homebrew
# shellcheck source=/dev/null
. "$HOME/.config/pcprep/macos-shellenv.sh"
conda() { [ "$1" = deactivate ] && CONDA_SHLVL=$((CONDA_SHLVL-1)); }
CONDA_SHLVL=2
condaoff
[ "$CONDA_SHLVL" -eq 0 ]
echo "PASS generated condaoff unwinds nested environments"
