#!/usr/bin/env bash
# Install Node.js LTS and its bundled npm for all Ubuntu users.
set -Eeuo pipefail
trap 'printf "Node.js setup failed at line %s (exit %s).\n" "$LINENO" "$?" >&2' ERR
export LC_ALL=C
die() { printf 'Node.js setup failed: %s\n' "$*" >&2; exit 1; }
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=ubuntu/apt_vendor_repo.sh
. "$script_dir/apt_vendor_repo.sh"

system_bin=${PCPREP_APT_ROOT:-}/usr/bin
major=
if [[ ${NO_NET:-0} == 0 ]]; then
    echo "Checking nodejs.org for the latest Node.js LTS series."
    major=$(curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' https://nodejs.org/dist/index.json |
        /usr/bin/python3 -I -c 'import json, sys
releases = json.load(sys.stdin)
print(max(int(release["version"][1:].split(".", 1)[0]) for release in releases if release["lts"]))') ||
        die "Could not determine the latest LTS series from the Node.js release index."

    repo="https://deb.nodesource.com/node_${major}.x"
    sudo -n true 2>/dev/null || sudo -v || die "Unable to acquire sudo."
    add_vendor_repo pcprep-nodejs "$repo" nodistro https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
        6F71F525282841EEDAF851B42F59B5F99B1BE0B4
    sudo apt-get --error-on=any update
    info=$(apt_candidate_source nodejs) || die "Could not inspect the nodejs APT candidate."
    read -r candidate source <<< "$info"
    if [[ $candidate != "$major."* || ${source%/} != "$repo" ]]; then
        die "Expected Node.js $major.x from $repo. APT selected '${candidate:-none}' from '${source:-unknown}'. Check APT sources and pins."
    fi
    echo "Installing or upgrading system-wide Node.js $candidate and its bundled npm from $repo."
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove --no-install-recommends "nodejs=$candidate" ||
        die "APT could not install nodejs=$candidate with package removals disabled. To inspect the proposed changes, run: apt-get -s install nodejs=$candidate"
    install_app_update_policy "$script_dir"
else
    echo "Offline. Checking the existing system-wide Node.js and npm installation."
fi

# npm's launcher uses /usr/bin/env node. Give it the same system PATH a second
# account can use, even when the invoking shell still has NVM active.
node_version=$("$system_bin/node" --version) || die "Could not run $system_bin/node."
if [[ -n $major && $node_version != "v$major."* ]]; then
    die "$system_bin/node reports $node_version. Expected the $major.x LTS series."
fi
npm_version=$(PATH="$system_bin:/usr/bin:/bin" "$system_bin/npm" --version) || die "Could not run $system_bin/npm with system Node.js."
echo "Verified system-wide Node.js $node_version ($system_bin/node) and npm $npm_version ($system_bin/npm)."
selected=$(type -P node || :)
if [[ -n $selected && ! $selected -ef $system_bin/node ]]; then
    echo "Your current PATH selects $selected. The shared Node.js executable is $system_bin/node."
fi
