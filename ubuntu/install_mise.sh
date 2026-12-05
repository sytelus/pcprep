#!/usr/bin/env bash
# Install mise (https://mise.jdx.dev), a per-project version manager for
# language runtimes and CLI tools, from its signed APT repository, and let
# unattended-upgrades keep it updated. Runs on every machine prepare_new_box.sh
# sets up. .bashrc activates mise in interactive shells when it is installed.
#
# Usage: bash install_mise.sh        (NO_NET=1 skips the network steps)
set -Eeuo pipefail
trap 'printf "mise setup failed at line %s (exit %s).\n" "$LINENO" "$?" >&2' ERR
die() { printf 'mise setup failed: %s\n' "$*" >&2; exit 1; }
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=ubuntu/apt_vendor_repo.sh
. "$script_dir/apt_vendor_repo.sh"

MISE_KEY_FINGERPRINT=24853EC9F655CE80B48E6C3A8B81C9D17413A06D

sudo -n true 2>/dev/null || sudo -v || die "Unable to acquire sudo."
install_app_update_policy "$script_dir"
arch=$(dpkg --print-architecture)
case $arch in
    amd64|arm64) ;;
    *) echo "mise publishes APT packages for amd64 and arm64 only; skipping it on $arch."; exit 0 ;;
esac
if [[ ${NO_NET:-0} != 0 ]]; then
    if command -v mise >/dev/null; then echo "Offline. Keeping the installed mise $(mise --version 2>/dev/null)."
    else echo "Offline. Skipping mise; rerun online to install it."; fi
    exit 0
fi

add_vendor_repo mise https://mise.jdx.dev/deb stable https://mise.jdx.dev/gpg-key.pub "$MISE_KEY_FINGERPRINT"
sudo apt-get --error-on=any update
read -r candidate source < <(apt_candidate_source mise)
[[ -n $candidate && $candidate != "(none)" ]] || die "APT has no mise package after adding its repository."
[[ $source == https://mise.jdx.dev/* ]] || die "APT would install mise $candidate from '${source:-unknown}', not mise.jdx.dev. Check APT pins."
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends mise
echo "Installed $(mise --version). Interactive shells activate it through ~/.bashrc."
