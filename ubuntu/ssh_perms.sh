#!/bin/bash

set -Eeuo pipefail

# Re-run this file any time to normalize ~/.ssh permissions.  By default it
# does not modify private-key passphrases; set
# REMOVE_SSH_KEY_PASSPHRASES=1 to opt into stripping them.
REMOVE_SSH_KEY_PASSPHRASES="${REMOVE_SSH_KEY_PASSPHRASES:-0}"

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

set_mode() {
    local mode=$1 path=$2 current
    current=$(stat -c %a -- "$path")
    if [[ $current != "$mode" ]]; then
        chmod "$mode" -- "$path"
        printf 'Set %s on %s\n' "$mode" "$path"
    fi
}

ssh_dir=$HOME/.ssh
printf 'Checking SSH permissions in %s\n' "$ssh_dir"
[[ ! -L $ssh_dir ]] || { echo "ERROR: Review symlink $ssh_dir before changing its permissions." >&2; exit 1; }
mkdir -p -- "$ssh_dir"
set_mode 700 "$ssh_dir"
shopt -s nullglob
for file in "$ssh_dir"/*; do
    if [[ -L $file ]]; then
        printf 'SKIP symlink %s. Check its target permissions separately.\n' "$file"
        continue
    fi
    [[ -f $file ]] || continue
    case ${file##*/} in
        config|authorized_keys|authorized_keys2) set_mode 600 "$file"; continue ;;
    esac
    # Check the contents before granting public-key permissions, even for a
    # misnamed .pub file. A read error must fail visibly.
    header=$(head -c 100 -- "$file" | LC_ALL=C tr -d '\000')
    if [[ ${header%%$'\n'*} == '-----BEGIN '*PRIVATE\ KEY----- ]]; then
        set_mode 600 "$file"
        if bool_is_true "$REMOVE_SSH_KEY_PASSPHRASES"; then
            ssh-keygen -p -f "$file" -N ""
        fi
    elif [[ $file == *.pub ]]; then
        set_mode 644 "$file"
    fi
done
printf 'SSH permission check complete for %s.\n' "$ssh_dir"
