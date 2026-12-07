#!/usr/bin/env bash
# Set up Git on an Ubuntu VPS using your existing GitHub account.
# Run in an SSH terminal as the Linux user who will run Git:
#     ./ubuntu/vps_setup_git.sh
# Optionally supply a selected private repo for a read test before saving:
#     ./ubuntu/vps_setup_git.sh OWNER/REPO
# To run it without questions, put the token in the VPS_GITHUB_TOKEN environment
# variable. It then uses your existing global Git name and email.
#
# The script first walks you through creating a token and waits for you.
# It then verifies the token with GitHub, prompts for your commit identity,
# and configures HTTPS credentials for the current Linux user. Public repos
# can be cloned anonymously. GitHub enforces the token's private-repo and push
# permissions. The token's prefix and account identity cannot prove its scope.
#
# Persistent storage: ~/.config/git-vps/github-credentials is plaintext, mode
# 0600, inside a 0700 directory. Your Linux user and root can read the token.
# To rotate it, run the script again with a new token, then revoke the old one
# on GitHub. Replacing the local copy does not revoke the old token on GitHub.

# Disable tracing and automatic exporting before reading any secret.
set +x
set +a
set -Eeuo pipefail
umask 077
unset -v vps_pat
vps_pat=${VPS_GITHUB_TOKEN:-}
unset -v VPS_GITHUB_TOKEN
unattended=0
if [[ -n $vps_pat ]]; then unattended=1; fi

stage='Starting Git setup'
staged=''
tty_state=''
failure=''
error_line=''
begin() { stage=$1; printf '\n==> %s\n' "$stage"; }
fail() { failure=$1; exit "${2:-1}"; }

# Let the EXIT trap report both command failures and exits that bypass ERR.
# Printing the failed command or its arguments could repeat the token.
on_error() {
    error_line=$2
    exit "$1"
}
cleanup() {
    local status=$?
    unset -v vps_pat
    if (( status != 0 )); then
        printf 'ERROR: %s failed (exit %d%s).%s\n' "$stage" "$status" \
            "${error_line:+, line $error_line}" "${failure:+ $failure}" >&2
    fi
    if [[ -n $tty_state ]] && ! stty "$tty_state"; then
        printf 'ERROR: Could not restore the original terminal settings.\n' >&2
        if (( status == 0 )); then status=1; fi
    fi
    if [[ -n $staged ]] && ! rm -f -- "$staged" "$staged.lock"; then
        printf 'ERROR: Could not remove temporary credentials. Check %s and %s.lock.\n' "$staged" "$staged" >&2
        if (( status == 0 )); then status=1; fi
    fi
    exit "$status"
}
trap 'on_error "$?" "$LINENO"' ERR
trap cleanup EXIT
trap 'fail "Interrupted." 130' INT
trap 'fail "Terminated." 143' TERM
trap 'fail "Terminal disconnected." 129' HUP

# Read directly into the variable named by $2 so the terminal echoes the input once.
read_visible() {
    local prompt=$1
    tty_state=$(stty -g)
    stty echo
    IFS= read -r -p "$prompt: " "$2" || fail "Input ended at the \"$prompt\" prompt."
    stty "$tty_state"
    tty_state=''
}

# A repo argument is optional. Accept a GitHub owner/repo slug so the test
# always targets github.com, even if a full URL is mistakenly pasted.
check_repo=${1:-}
(( $# <= 1 )) || fail "Usage: $0 [OWNER/REPO]"
if [[ -n $check_repo ]]; then
    [[ $check_repo =~ ^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$ && $check_repo != */. && $check_repo != */.. ]] ||
        fail 'Use OWNER/REPO for the optional read test.'
fi

# The interactive prompts need a terminal. Running the script with sudo would put
# the Git settings and credential in the wrong user's home directory.
(( unattended )) || [[ -t 0 ]] || fail 'Run this in an interactive SSH terminal, or set VPS_GITHUB_TOKEN.'
(( EUID != 0 )) || fail 'Log in as your usual Linux user and run this without sudo.'

if (( ! unattended )); then
begin 'Create a fine-grained GitHub personal access token for this VPS'
cat <<'TOKEN_GUIDE'
1. Open https://github.com/settings/personal-access-tokens/new in your browser.
2. Name the token for this VPS, choose an expiration, and select the Resource
   owner (your account or the organization that owns the repositories).
3. Under Repository access, choose "Only select repositories" and select the
   repositories this VPS should access.
4. Under Permissions, add the repository permission "Contents". Choose
   "Read-only" to clone and pull, or "Read and write" if this VPS also needs to push.
5. Select "Generate token" and copy the token for the separate paste prompt.
TOKEN_GUIDE
IFS= read -r -p 'Press Enter when your token is ready, or Ctrl-C to cancel: ' ||
    fail 'Input ended before Git setup started.'
unset -v REPLY
fi

linux_user=$(id -un)
cred_dir="$HOME/.config/git-vps"
cred_file="$cred_dir/github-credentials"
printf 'Setting up Git for Linux user %s.\n' "$linux_user"
if (( ! unattended )); then
    printf '%s\n' 'Setup will ask for your token, commit name and email. They will be visible as you enter them.'
fi
printf '%s\n' 'Setup will check Ubuntu packages and verify your GitHub token.' \
    'Setup will remove legacy GitHub HTTPS-to-SSH rewrites and save your global Git identity and GitHub credential helper.'
printf 'The token will be saved in %s, replacing any credential already there.\n' "$cred_file"
printf 'This file stores the token in plaintext and is readable by you and root.\n'
if [[ -n $check_repo ]]; then
    printf 'Setup will test read access to %s before saving the credential.\n' "$check_repo"
fi

# A minimal Ubuntu image may lack Git or one of the verification tools. Use
# sudo only for missing packages and run all Git commands as the current user.
begin 'Checking Ubuntu prerequisites'
find_missing_packages() {
    local program
    missing=()
    for program in git curl python3; do
        command -v "$program" >/dev/null || missing+=("$program")
    done
    command -v flock >/dev/null || missing+=(util-linux)
    [[ -s /etc/ssl/certs/ca-certificates.crt ]] || missing+=(ca-certificates)
}
find_missing_packages
if (( ${#missing[@]} )); then
    printf 'Missing packages: %s. Setup will use sudo to install them.\n' "${missing[*]}"
    command -v sudo >/dev/null || fail "Ask an administrator to install ${missing[*]}, then rerun setup."
    begin 'Refreshing Ubuntu package lists'
    sudo apt-get -o APT::Update::Error-Mode=any update
    printf 'OK: Package lists refreshed.\n'
    begin "Installing Ubuntu packages (${missing[*]})"
    sudo apt-get install -y --no-install-recommends "${missing[@]}"
    find_missing_packages
    (( ${#missing[@]} == 0 )) || fail "Still missing after package installation: ${missing[*]}."
fi
printf 'OK: Git, curl, Python, flock and CA certificates are available.\n'

begin 'Reading the GitHub token'
(( unattended )) || read_visible 'Paste GitHub token (visible in this terminal)' vps_pat
# Reject classic tokens and accidental whitespace before making any request.
# Avoid assuming a fixed token length, which GitHub may change.
[[ $vps_pat == github_pat_?* && $vps_pat != *[[:space:][:cntrl:]]* ]] ||
    fail 'Expected a fine-grained personal access token beginning with github_pat_.'
printf 'OK: Token format accepted.\n'

# Ask GitHub which account owns the token. Bash sends it to curl over stdin,
# so it stays out of the request URL, process arguments, and shell history. Disable
# curl's user configuration and use the fixed GitHub HTTPS endpoint directly.
# GET /user requires no extra token permissions. A rejected token or failed
# network request stops setup before an existing Git credential is replaced.
begin 'Verifying the token with GitHub'
profile=$(printf 'Authorization: Bearer %s\n' "$vps_pat" |
    curl --disable --silent --show-error --fail --proto '=https' \
        --connect-timeout 10 --max-time 30 --header @- \
        --header 'Accept: application/vnd.github+json' https://api.github.com/user) ||
    fail 'GitHub could not verify the token. Check its expiry and the VPS network connection.' "$?"

# Take the login and suggested display name from the authenticated response.
# Only these public identity fields are displayed. A private email stays private.
identity=$(python3 -c '
import json, re, sys
user = json.load(sys.stdin)
login = user["login"]
if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", login):
    sys.exit("Invalid GitHub login in response")
print(login)
print(" ".join((user.get("name") or login).split()) or login)
' <<< "$profile") || fail 'Could not read the GitHub account identity.' "$?"
mapfile -t account <<< "$identity"
github_login=${account[0]}
printf 'OK: GitHub authenticated the token as %s.\n' "$github_login"

# Git authenticates a push with the token. It puts user.name and user.email
# into each commit. Prefer your existing global identity and confirm it here.
begin 'Reading the Git commit identity'
# An unset key is a normal first run. A malformed or unreadable config is an error.
default_name=$(git config --global --includes --default '' --get user.name)
default_name=${default_name:-${account[1]}}
default_email=$(git config --global --includes --default '' --get user.email)
author_name=''
author_email=''
if (( ! unattended )); then
    printf 'Press Enter to accept a suggested value in brackets.\n'
    read_visible "Commit author name [$default_name]" author_name
    printf '%s\n' 'Use a verified email or your exact noreply address from https://github.com/settings/emails.'
    read_visible "Commit email${default_email:+ [$default_email]}" author_email
fi
author_name=${author_name:-$default_name}
author_email=${author_email:-$default_email}
[[ $author_name =~ [^[:space:]] ]] || fail 'Please enter a commit author name.'
[[ $author_email =~ ^[^[:space:]@]+@[^[:space:]@]+$ ]] || fail 'Please enter a valid commit email.'
printf 'OK: Selected commit identity %s <%s>.\n' "$author_name" "$author_email"

# Stage one credential in the same directory as its final destination so that
# the replacement is atomic. Serialize concurrent setup runs for this user.
begin "Preparing the private credential directory $cred_dir"
install -d -m 700 -- "$cred_dir"
exec 9<"$cred_dir"
printf 'Waiting for exclusive access to the credential directory...\n'
flock -x 9
printf 'OK: Acquired the setup lock.\n'
begin 'Staging the GitHub credential'
staged=$(mktemp -- "$cred_dir/.github-credentials.XXXXXXXX")

# Use only the dedicated file when saving the token. An existing system or
# desktop credential helper should never receive the token during this step.
printf 'protocol=https\nhost=github.com\nusername=%s\npassword=%s\n\n' "$github_login" "$vps_pat" |
    git credential-store --file "$staged" store
[[ -s $staged ]] || fail 'Git returned without writing the temporary credential file.'
chmod 600 -- "$staged"
printf 'OK: Staged the credential in a temporary file with mode 0600.\n'

# Use real Git to test the staged credential, before modifying the global
# config or replacing the active token. Isolate the test from older helpers,
# URL rewrites and HTTP auth headers. Only the temporary file path is exported.
# A private repo exercises read permission. A public repo can allow anonymous
# reads, and branch rules are evaluated separately when you actually push.
if [[ -n $check_repo ]]; then
    begin "Testing Git read access to $check_repo"
    check_url="https://github.com/${check_repo%.git}.git"
    # Git's helper shell expands VPS_GIT_CHECK_FILE when it opens the staged file.
    # shellcheck disable=SC2016
    VPS_GIT_CHECK_FILE="$staged" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
        GIT_ASKPASS=/bin/false GIT_TERMINAL_PROMPT=0 GIT_TRACE_REDACT=1 \
        git -C / -c 'credential.helper=store --file "$VPS_GIT_CHECK_FILE"' \
            ls-remote "$check_url" HEAD >/dev/null ||
        fail 'Check the repo name, token repository selection and any required organization approval.' "$?"
    printf 'OK: Git read test passed for %s.\n' "$check_repo"
else
    printf 'SKIPPED: Repository read test. To include it, run %q OWNER/REPO.\n' "$0"
fi

# Older setups sometimes rewrite every GitHub HTTPS URL to SSH. Remove only
# the exact legacy GitHub rules from this user's global Git config. Rewrites
# for other hosts and repository-specific settings are outside this setup.
begin 'Checking global GitHub HTTPS-to-SSH rewrites'
for ssh_base in 'git@github.com:' 'ssh://git@github.com/'; do
    rewrite_key="url.$ssh_base.insteadOf"
    rewrite=$(git config --global --fixed-value --default '' --get "$rewrite_key" 'https://github.com/')
    if [[ -n $rewrite ]]; then
        printf 'Removing the global rewrite from https://github.com/ to %s...\n' "$ssh_base"
        git config --global --fixed-value --unset-all "$rewrite_key" 'https://github.com/'
        printf 'OK: Removed the old global GitHub HTTPS-to-SSH rewrite for %s.\n' "$ssh_base"
    else
        printf 'OK: No global GitHub HTTPS rewrite to %s was present.\n' "$ssh_base"
    fi
done

# Confirm that an ordinary HTTPS clone will actually contact GitHub over
# HTTPS. --get-url only expands the URL locally; it makes no network request.
sample_url='https://github.com/octocat/Hello-World.git'
expanded_url=$(git -C / ls-remote --get-url "$sample_url")
if [[ $expanded_url != "$sample_url" ]]; then
    fail 'Another Git URL rewrite is active. Check your system or included Git configs for a github.com insteadOf rule, then rerun.'
fi
printf 'OK: Git resolves the sample GitHub URL over HTTPS.\n'

# Configure only HTTPS requests to github.com. An empty helper resets
# inherited helpers; the following entry selects this dedicated file.
# useHttpPath=false lets one credential serve multiple repo paths. GitHub
# still checks the selected repositories and permissions for every operation.
write_global_setting() {
    local operation=$1 key=$2 value=$3
    git config --global "$operation" "$key" "$value" || fail "Could not write global Git setting $key." "$?"
}
begin 'Configuring the global GitHub HTTPS credential helper'
write_global_setting --replace-all 'credential.https://github.com.helper' ''
write_global_setting --add 'credential.https://github.com.helper' 'store --file ~/.config/git-vps/github-credentials'
write_global_setting --replace-all 'credential.https://github.com.useHttpPath' false
write_global_setting --replace-all 'credential.https://github.com.username' "$github_login"
printf 'OK: Configured the GitHub credential helper for %s.\n' "$github_login"
begin 'Saving the global Git commit identity'
write_global_setting --replace-all user.name "$author_name"
write_global_setting --replace-all user.email "$author_email"
saved_name=$(git -C / config --get user.name)
saved_email=$(git -C / config --get user.email)
[[ $saved_name == "$author_name" && $saved_email == "$author_email" ]] ||
    fail 'Git is reading a different commit identity. Check your Git config includes, then rerun.'
printf 'OK: Saved commit identity %s <%s>.\n' "$author_name" "$author_email"
begin "Activating the credential at $cred_file"
mv -fT -- "$staged" "$cred_file"
staged=''
printf 'OK: Saved the credential at %s.\n' "$cred_file"

# Git returns the password on stdout. Consume it inside Bash so the final
# check exercises the configured helper without logging a second copy.
matches_token() {
    local field login='' password=''
    while IFS= read -r field; do
        case $field in
            username=*) login=${field#username=} ;;
            password=*) password=${field#password=} ;;
        esac
    done
    [[ $login == "$github_login" && $password == "$vps_pat" ]]
}
begin 'Checking that Git can retrieve the saved token without prompting'
if ! GIT_ASKPASS=/bin/false GIT_TERMINAL_PROMPT=0 git -C / credential fill <<< "url=$sample_url" | matches_token; then
    fill_status=${PIPESTATUS[0]}
    if (( fill_status != 0 )); then
        fail "Git could not retrieve the credential saved at $cred_file. Check your Git credential helper settings." "$fill_status"
    fi
    fail "Git returned a different credential from the one saved at $cred_file. Check your Git credential helper settings."
fi
unset -v vps_pat
printf 'OK: Git retrieved the saved credential for %s.\n' "$github_login"
printf '\nGit setup complete for %s. Commit identity: %s <%s>\n' "$github_login" "$author_name" "$author_email"
cat <<'USAGE'

Use GitHub's HTTPS clone URL for private and public repos:
  git clone https://github.com/OWNER/REPO.git
  git clone https://github.com/octocat/Hello-World.git

Test read access to a selected private repo without cloning it:
  git ls-remote https://github.com/OWNER/PRIVATE-REPO.git HEAD

In a checkout with a commit, check push authentication without creating a branch:
  git push --dry-run origin HEAD:refs/heads/vps-auth-check

For an older checkout with an SSH origin, change it once inside that checkout:
  git remote set-url origin https://github.com/OWNER/REPO.git

If you previously disabled credential helpers in that checkout, remove only
its empty helper entry so it inherits the VPS configuration:
  git config --local --unset-all credential.helper '^$'
USAGE
