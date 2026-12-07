#!/usr/bin/env bash
# The first thing new_vps.py runs on a brand-new server, as root through the provider's
# login: make the account you will use from now on, with passwordless sudo and your key.
# It can run again: an account that exists only gets what it lacks.
#
#   sudo bash vps_first_login.sh USERNAME 'ssh-ed25519 AAAA... comment'
set -euo pipefail
umask 077
export LC_ALL=C

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
(( EUID == 0 )) || die "Run with sudo."
(( $# == 2 )) || die "Usage: sudo bash $0 USERNAME 'SSH PUBLIC KEY'"
username=$1
key=$2
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

# shellcheck source=/dev/null
. /etc/os-release
[[ $ID == ubuntu && ($VERSION_ID == 24.04 || $VERSION_ID == 26.04) ]] ||
    die "This server runs ${PRETTY_NAME:-an unknown system}. Reinstall it with Ubuntu 24.04 or 26.04."

if ! id -- "$username" >/dev/null 2>&1; then
    bash -- "$script_dir/add_user.sh" "$username" yes "$key"
else
    uid=$(id -u -- "$username")
    (( uid >= 1000 )) || die "$username is a system account. Choose another name for your account."
    echo "User $username already exists."
    home=$(getent passwd -- "$username" | cut -d: -f6)
    read -r type data _ <<< "$key"
    if ! grep -qsF -- "$type $data" "$home/.ssh/authorized_keys"; then
        # Write as the account owner, who may have replaced .ssh with a link.
        runuser -u "$username" -- sh -ec 'umask 077; cd; mkdir -p .ssh; printf "\n%s\n" "$1" >> .ssh/authorized_keys' sh "$key"
        echo "Added your SSH key to $username."
    fi
    if ! runuser -u "$username" -- sudo -k -n /usr/bin/true 2>/dev/null; then
        rule=$(mktemp)
        printf '%s ALL=(ALL:ALL) NOPASSWD: ALL\n' "$username" > "$rule"
        visudo -cf "$rule" >/dev/null || die "Could not write a sudo rule for $username."
        install -m 0440 -o root -g root "$rule" "/etc/sudoers.d/90-pcprep-$username"
        rm -f -- "$rule"
        echo "Gave $username passwordless sudo."
    fi
fi
runuser -u "$username" -- sudo -k -n /usr/bin/true || die "$username still cannot use sudo without a password."
