# shellcheck shell=bash
# Sourced by installers that add a vendor's signed APT repository.
#
# add_vendor_repo NAME URI SUITE KEY_URL FINGERPRINT
#   Adds "deb [signed-by=/usr/share/keyrings/NAME-archive-keyring.gpg] URI SUITE main"
#   as /etc/apt/sources.list.d/NAME.list unless APT already has URI SUITE main from any
#   file: two entries for one repository with different keyrings make APT fail.
#   The downloaded key must have the pinned FINGERPRINT, so a swapped key fails
#   loudly. Sets VENDOR_REPO_ADDED=1 when it wrote a file (run apt-get update).
#
# install_app_update_policy SCRIPT_DIR
#   Installs 53pcprep-app-updates, which lets unattended-upgrades update packages
#   from the vendor repositories pcprep adds (NodeSource, mise, cloudflared, Caddy).
#
# Callers define die() and run with set -e. Tests point PCPREP_APT_ROOT at a
# fixture instead of / (keyrings, sources and apt.conf.d live under it).

VENDOR_REPO_ADDED=0

add_vendor_repo() {
    local name=$1 uri=$2 suite=$3 key_url=$4 fingerprint=$5
    local root=${PCPREP_APT_ROOT:-}
    local keyring=$root/usr/share/keyrings/$name-archive-keyring.gpg
    local list=$root/etc/apt/sources.list.d/$name.list
    local targets
    # shellcheck disable=SC2016 # APT expands these field references.
    targets=$(apt-get indextargets --no-release-info --format '$(REPO_URI) $(RELEASE) $(COMPONENT) $(IDENTIFIER)') ||
        die "Could not read APT's configured repositories."
    if grep -Fxq "${uri%/}/ $suite main Packages" <<< "$targets"; then
        echo "The $name APT repository is already configured."
        return 0
    fi
    echo "Adding the $name APT repository ($uri $suite), signed by key $fingerprint."
    local tmp
    tmp=$(mktemp -d)
    # shellcheck disable=SC2064 # Expand now: tmp is local.
    trap "rm -rf -- '$tmp'" RETURN
    curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' "$key_url" -o "$tmp/key" ||
        die "Could not download the $name signing key from $key_url."
    # Vendors publish either an ASCII-armored or a binary key. APT wants binary in a .gpg file.
    if grep -q -- '-----BEGIN PGP PUBLIC KEY BLOCK-----' "$tmp/key"; then
        gpg --batch --yes --dearmor -o "$tmp/key.gpg" "$tmp/key" || die "The $name signing key is not a valid OpenPGP key."
    else
        mv -- "$tmp/key" "$tmp/key.gpg"
    fi
    local found
    found=$(gpg --batch --with-colons --show-keys "$tmp/key.gpg" 2>/dev/null | awk -F: '$1 == "fpr" { print $10; exit }')
    [[ $found == "$fingerprint" ]] ||
        die "The $name signing key has fingerprint '${found:-none}', expected $fingerprint. If $name rotated its key, check the new fingerprint on its website and update this script."
    printf 'deb [signed-by=%s] %s %s main\n' "${keyring#"$root"}" "$uri" "$suite" > "$tmp/list"
    sudo install -D -m 0644 -- "$tmp/key.gpg" "$keyring"
    sudo install -D -m 0644 -- "$tmp/list" "$list"
    VENDOR_REPO_ADDED=1
    echo "Installed $list and its signing key."
}

install_app_update_policy() {
    local root=${PCPREP_APT_ROOT:-}
    sudo install -D -m 0644 -- "$1/53pcprep-app-updates" "$root/etc/apt/apt.conf.d/53pcprep-app-updates"
    echo "Installed the unattended-upgrades rule for Node.js, mise, cloudflared and Caddy."
}

# "VERSION URL" for the version APT would install and the first repository offering it.
apt_candidate_source() {
    apt-cache policy -- "$1" | awk '
        /^  Candidate:/ { cand = $2; next }
        /^ (\*\*\*|   ) [^ ]/ { ver = ($1 == "***") ? $2 : $1; next }   # a version line
        ver == cand && $2 ~ /^https?:/ && src == "" { src = $2 }        # a source line under it
        END { print cand, src }'
}
