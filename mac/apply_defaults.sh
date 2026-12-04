#!/usr/bin/env bash
# Apply a conservative set of macOS developer defaults.
# Every setting here is intentionally reversible and chosen to solve a real,
# common annoyance for developers rather than express a personal aesthetic.

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=mac/common.sh
source "$SCRIPT_DIR/common.sh"

# Install the ERR trap *after* sourcing common.sh so on_err is always defined.
trap 'on_err "${BASH_COMMAND}" "${LINENO}" "$?"' ERR

require_macos

log "Applying developer-friendly macOS defaults."

changed=0
write_default() {
  local domain="$1" key="$2" kind="$3" value="$4" expected="$4" expected_type=string current
  case "$kind/$value" in
    -bool/true) expected=1; expected_type=boolean ;;
    -bool/false) expected=0; expected_type=boolean ;;
  esac
  if current="$(defaults read "$domain" "$key" 2>/dev/null)" && [ "$current" = "$expected" ] &&
     [ "$(LC_ALL=C defaults read-type "$domain" "$key")" = "Type is $expected_type" ]; then
    log "$domain $key already equals $expected."
    return 0
  fi
  log "Setting $domain $key to $value."
  defaults write "$domain" "$key" "$kind" "$value"
  current="$(defaults read "$domain" "$key")"
  [ "$current" = "$expected" ] || die "Could not verify $domain $key. Expected $expected, read $current."
  log "Verified $domain $key."
  changed=1
}

# Coding on macOS is painful if smart punctuation or auto-correction rewrites
# shell commands, JSON, or code literals. Disable the text substitutions that
# routinely break code across editors, terminals, and system text fields.
# defaults write NSGlobalDomain NSAutomaticQuoteSubstitutionEnabled -bool false
# defaults write NSGlobalDomain NSAutomaticDashSubstitutionEnabled -bool false
# defaults write NSGlobalDomain NSAutomaticSpellingCorrectionEnabled -bool false
# defaults write NSGlobalDomain NSAutomaticCapitalizationEnabled -bool false
# defaults write NSGlobalDomain NSAutomaticPeriodSubstitutionEnabled -bool false

# Developers typically prefer responsive key repeat and Vim-friendly behavior
# over the accent picker that macOS shows on long key presses.
# defaults write NSGlobalDomain ApplePressAndHoldEnabled -bool false
# defaults write NSGlobalDomain KeyRepeat -int 2
# defaults write NSGlobalDomain InitialKeyRepeat -int 15

# Finder is much more useful when it exposes file extensions, path context, and
# the current-folder search scope instead of hiding important filesystem details.
write_default NSGlobalDomain AppleShowAllExtensions -bool true
# Show the current folder path in the Finder path bar.
write_default com.apple.finder ShowPathbar -bool true
# Show item counts and disk space details in the Finder status bar.
write_default com.apple.finder ShowStatusBar -bool true
# Default Finder searches to the current folder instead of the whole Mac.
write_default com.apple.finder FXDefaultSearchScope -string "SCcf"
# Suppress the warning shown when changing a file extension.
write_default com.apple.finder FXEnableExtensionChangeWarning -bool false
# Open new Finder windows in Column view by default.
write_default com.apple.finder FXPreferredViewStyle -string "clmv"
# Keep folders listed before files when Finder sorts items.
write_default com.apple.finder _FXSortFoldersFirst -bool true

# Developers routinely need to see and edit dotfiles such as .gitignore, .env,
# and .DS_Store.  Toggling Cmd+Shift+. per window is tedious, so surface them
# by default.  (Revert with revert_defaults.sh if you prefer a tidier Finder.)
write_default com.apple.finder AppleShowAllFiles -bool true
# Show hidden items in native Open and Save dialogs, too.
write_default NSGlobalDomain AppleShowAllFiles -bool true

# Render the full POSIX path of the current directory in every Finder window's
# title bar.  Complements the already-enabled pathbar and removes ambiguity
# when several Finder windows are open at once.
write_default com.apple.finder _FXShowPosixPathInTitle -bool true

# Avoid polluting network and removable drives with Finder metadata files.
# defaults write com.apple.desktopservices DSDontWriteNetworkStores -bool true
# defaults write com.apple.desktopservices DSDontWriteUSBStores -bool true

# Save panels are easier to work with when expanded by default.
write_default NSGlobalDomain NSNavPanelExpandedStateForSaveMode -bool true
write_default NSGlobalDomain NSNavPanelExpandedStateForSaveMode2 -bool true

# Keep the Dock a little less noisy without changing major layout behavior.
# defaults write com.apple.dock show-recents -bool false

# A dedicated screenshots directory keeps the Desktop from turning into a dump.
mkdir -p "$HOME/Screenshots"
write_default com.apple.screencapture location -string "$HOME/Screenshots"
#defaults write com.apple.screencapture disable-shadow -bool true

# Restart the affected UI services so the settings take effect immediately.
if [ "$changed" -eq 1 ]; then
  for process in Finder Dock SystemUIServer; do
    if pgrep -x -u "$(id -u)" "$process" >/dev/null; then
      killall -u "$(id -un)" "$process" || warn "Could not refresh $process. Reopen it to see the changed settings."
    fi
  done
fi

log "macOS defaults applied."
