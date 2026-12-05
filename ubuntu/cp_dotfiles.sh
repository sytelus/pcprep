#!/bin/bash
#fail if any errors
set -e
. "$(dirname -- "${BASH_SOURCE[0]}")/bootstrap_options.sh"
set -o xtrace

USER_BASHRC="$HOME/.bashrc"
DEFAULT_BASHRC="/etc/skel/.bashrc"

# GNU coreutils 9.7 warns that `cp -n` is deprecated, while the 8.32 version
# in Ubuntu 22.04 does not support `--update=none`. Select the equivalent
# no-clobber spelling supported by the running WSL/Ubuntu release.
CP_NO_CLOBBER=(-n)
if cp --update=none --version >/dev/null 2>&1; then
    CP_NO_CLOBBER=(--update=none)
fi

check_bashrc_modification() {
    # Check if user's .bashrc exists
    if [ ! -f "$USER_BASHRC" ]; then
        echo "Error: .bashrc doesn't exist in the user's home directory." >&2
        return 1
    fi

    # Check if default .bashrc exists
    if [ ! -f "$DEFAULT_BASHRC" ]; then
        echo "Error: Default .bashrc not found. Unable to compare." >&2
        return 1
    fi

    # Compare the files
    if diff -q "$USER_BASHRC" "$DEFAULT_BASHRC" >/dev/null; then
        # Files are identical
        return 1
    else
        # Files are different
        return 0
    fi
}

# Example usage in an if statement:
if check_bashrc_modification; then
    echo ".bashrc has been modified from the default version and will not be replaced."
else
    cp -f .bashrc ~/.bashrc
fi

# Older pcprep revisions accidentally put Readline settings through Bash's
# `set` builtin. Remove only those exact legacy lines; .inputrc owns the valid
# settings, and all other user customizations remain untouched.
sed -i \
  -e '/^set show-all-if-ambiguous on$/d' \
  -e '/^set menu-complete-display-prefix on$/d' \
  "$USER_BASHRC"

cp -v "${CP_NO_CLOBBER[@]}" .bash_aliases ~/.bash_aliases
cp -v "${CP_NO_CLOBBER[@]}" .inputrc ~/.inputrc
cp -v "${CP_NO_CLOBBER[@]}" .tmux.conf ~/.tmux.conf
mkdir -p ~/.codex
cp -v "${CP_NO_CLOBBER[@]}" .codex/config.toml ~/.codex/config.toml
mkdir -p ~/.claude
cp -v "${CP_NO_CLOBBER[@]}" .claude/settings.json ~/.claude/settings.json

# Skip files that already exist.
cp -vr "${CP_NO_CLOBBER[@]}" .config/ ~/
cp -vr "${CP_NO_CLOBBER[@]}" .ssh/ ~/
cp -vr "${CP_NO_CLOBBER[@]}" .local/ ~/


# create local bin where we can store our apps as sudo is not supported
mkdir -p ~/.local/bin
statement='export PATH="$HOME/.local/bin:$PATH"'
bashrc="$HOME/.bashrc"
if ! grep -qF "$statement" "$bashrc"; then
    echo "" >> "$bashrc"
    echo "$statement" >> "$bashrc"
    . "$bashrc"
fi

# These are pcprep-managed commands rather than user-owned configuration.
# Refresh them on every run so fixes reach machines that were bootstrapped by
# an older revision, while the dotfiles above retain no-clobber semantics.
helpers=(
  install_codex.sh rundocker.sh azmount.sh azunmount.sh start_tmux.sh sysinfo.sh
  treesize.sh measure_flops.py kill_vscode_srv.sh vps_sec_check.sh unban.sh
)
if bool_is_true "$INSTALL_CUDA"; then
  helpers+=(mount_cifs.sh)
fi
for helper in "${helpers[@]}"; do
  install -v -m 0755 -- "$helper" "$HOME/.local/bin/$helper"
done
# Helpers that were removed from the repository; vps_sec_check.sh replaced security_status.sh.
for retired in security_status.sh; do
  rm -fv -- "$HOME/.local/bin/$retired"
done

# Older copies would reinstall npm Codex on the next update. Match only the
# original three-line function, after the native update helper is in place.
if [[ -f ~/.bash_aliases && ! -L ~/.bash_aliases ]] &&
    grep -Fxq '  npm install -g @openai/codex@latest' ~/.bash_aliases; then
    sed -i '/^codexupdate() {$/ {
        N
        N
        /\n  npm install -g @openai\/codex@latest\n}$/s|npm install -g @openai/codex@latest|"$HOME/.local/bin/install_codex.sh"|
    }' ~/.bash_aliases
fi

AZ_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/pcprep"
mkdir -p "$AZ_CONFIG_DIR"
if [ ! -e "$AZ_CONFIG_DIR/azmount.yaml" ]; then
    sed "s|YOUR_HOME|$HOME|g" azmount.yaml > "$AZ_CONFIG_DIR/azmount.yaml"
    chmod 0600 "$AZ_CONFIG_DIR/azmount.yaml"
fi
