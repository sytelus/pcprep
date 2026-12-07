# Ubuntu and WSL

`ubuntu/` has two setup flows, one for a workstation or WSL and one for a VPS,
plus many standalone helpers. They support Ubuntu 24.04 and 26.04 on amd64 and
arm64. Package names are checked against 26.04's archives, but native desktop
and GPU installs still need testing on real machines.

The standalone helpers are not one tested batch. Read a helper before running
it, since some change system settings or delete data. Everything under
`archived/ubuntu/` is old and kept for reference only.

## Set up a workstation or WSL

From the repository root, as your regular user (not with `sudo`):

```bash
bash ubuntu/prepare_new_box.sh
```

On a new machine, `setupbox.sh` clones this repository into `~/GitHubSrc/pcprep`
and then runs the same script.

It asks everything up front: your Git name and email, and on WSL whether you
followed [wsl_prep.md](../ubuntu/wsl_prep.md). After the sudo password it runs
without questions. To skip the questions too, set `user_name`, `user_email` and
`NO_NET` beforehand.

It then runs, in order:

```text
cp_dotfiles.sh      shell, SSH, editor and agent settings
gitconfig.sh        Git identity and defaults
min_system.sh       core packages, build tools, and system-wide Node.js LTS with npm
install_tailscale.sh  Tailscale update policy and boot startup
install_mise.sh     mise from its signed APT repository
install_server_tools.sh  cloudflared, Caddy, Cockpit, sysstat and etckeeper (servers only)
(CUDA or WSL extras, when they apply)
extra_install.sh    everyday command-line tools
                    a check that automatic security updates work
install_miniconda.sh, then Python packages, Claude Code and Codex
```

### Switches

| Variable | Default | Effect |
|---|---|---|
| `INSTALL_CUDA` | `0` | `1` installs the NVIDIA CUDA toolkit (never drivers), plus Jupyter, TensorBoard, Transformers, Accelerate, laptop power tools, `nvtop`, and the NFS and CIFS clients |
| `INSTALL_PYTORCH` | `1` | PyTorch, TorchVision, Keras and Lightning. Without an NVIDIA driver you get the CPU build. |
| `INSTALL_AZURE_CLI` | `0` | `1` installs Azure CLI and AzCopy |
| `INSTALL_WORKSTATION_PACKAGES` | `1` | Desktop, media and hardware packages a server doesn't need, such as X11 libraries, `ffmpeg`, `nmap`, FUSE filesystems, sensors and fonts |
| `START_TAILSCALE_AT_BOOT` | `0` (VPS `1`) | `1` installs the stable APT package if needed and enables and starts `tailscaled`. `0` skips a fresh install and disables boot startup for an installed APT client. A running connection stays up. |
| `INSTALL_SERVER_PACKAGES` | `0` (VPS `1`) | `1` installs cloudflared, Caddy, Cockpit, sysstat history collection and etckeeper. See [Server tools](#server-tools). |
| `INSTALL_FUN_PACKAGES` | `0` | Novelties such as `cowsay` and `cmatrix` |
| `NO_NET` | detected | `1` takes the offline path |

These switches affect what gets installed. They don't remove anything an earlier
run installed.

**Node.js and npm** are available to every account at `/usr/bin/node` and
`/usr/bin/npm`, including noninteractive SSH sessions. Both the workstation
and VPS setups use `install_node.sh`. To install just Node.js on an existing
machine, run `bash ubuntu/install_node.sh` from the repository root.
Each online run selects the latest LTS major from the Node.js release index
and installs the available package from NodeSource's signed APT repository.
If APT would remove other packages, setup stops and prints a command to inspect
the proposed changes. Unattended upgrades can apply updates within that major.
A shell with NVM active may still select its per-user version. Use
`command -v node` to see which one your shell uses and `/usr/bin/node --version`
to check the shared installation. [Node.js releases](https://nodejs.org/en/about/previous-releases)

**Versions** have reviewed defaults that you can override: `CUDA_VERSION` (13.2
on 24.04, 13.3 on 26.04), `PYTHON_VERSION` (3.14), `PYTORCH_VERSION` and
`TORCHVISION_VERSION` (2.13.0 and 0.28.0),
`MINICONDA_VERSION` (26.5.3-1) and `ZELLIJ_VERSION` (0.46.0). Downloads are
checked against a SHA-256, so a different Miniconda or Zellij version also needs
`MINICONDA_SHA256`, or `ZELLIJ_SHA256_X86_64` or `ZELLIJ_SHA256_AARCH64`.

**Rarely needed:**
- `PYTORCH_ACCELERATOR` overrides the detected wheel (`cpu`, `cu126`, `cu130` or
  `cu132`).
- `MINICONDA_FILE` uses a local installer, and `MINICONDA_PYTHON_SERIES` picks
  the installer's Python series.
- `ALLOW_UNSUPPORTED_AZURE_CLI=1` with `AZURE_CLI_FALLBACK_SUITE` borrows an
  older Ubuntu's Azure CLI repository.
- `INSTALL_TOOLCHAIN_TEST_PPA=1` adds the Ubuntu Toolchain test-build PPA, and
  `REMOVE_LEGACY_TOOLCHAIN_TEST_PPA=1` removes one left by an old run.
- `RUSAGE_URL` and `RUSAGE_SHA256` replace the optional `rusage` download.
- `PCPREP_WIN_GCM_PATH` points to a Windows Git Credential Manager in an unusual
  place.
- `PCPREP_AUDIT_DIR` moves the run logs.

### Good to know

- **Every run is logged** to a private file in `~/.pcprep/`, and
  `prepare_new_box.latest.log` points to the newest. The log holds the settings,
  the repository commit, all output and the result. It never records environment
  variables, so secrets stay out of it.
- **Automatic security updates are checked** on an online machine with systemd:
  setup confirms that they are on and simulates one, and stops if that fails. To
  run only the check, which installs nothing: `/usr/bin/python3 -I
  ubuntu/verify_security_updates.py`
- **Tailscale gets automatic APT updates with either boot setting.** Both setup
  scripts allow updates from Tailscale's package repository and check eligibility
  for an installed native package. In WSL, Windows manages its own Tailscale
  installation. Offline setup reports which checks need an online rerun.
- **Anaconda's Terms of Service** for its default channels are accepted for you,
  so review [Anaconda's terms](https://www.anaconda.com/legal) first. A working
  Miniconda from an earlier run is kept.
- **CUDA and PyTorch are separate.** PyTorch brings its own CUDA runtime and
  picks the wheel that matches your driver. Set `CUDA_VERSION` only when you
  compile against an exact version. TensorFlow is not installed, because it has
  no Python 3.14 build yet.
- **On WSL,** sudo stops asking for your password until the next reboot (still
  per terminal). To undo that, delete
  `/etc/sudoers.d/99-pcprep-wsl-timestamp-timeout` and run `sudo -k`. Your
  Windows SSH files and Git Credential Manager are reused, and are skipped if
  Windows interop is off.

## Set up a VPS

On **your own computer** (Windows, macOS or Linux, with Python 3.9 or newer and ssh):

```bash
python3 ubuntu/new_vps.py ADDRESS
```

On Windows, type `python` instead of `python3`.

`ADDRESS` is the new server's address, from your provider. The script asks its
questions at the start, then takes the server from the provider's password to
finished in 30 to 45 minutes:

| Step | What happens |
|---|---|
| 1. Make your account | Logs in with the provider's login, changes its password if it has expired, and creates your account with your SSH key and passwordless sudo |
| 2. Download pcprep | Clones it to `~/GitHubSrc/pcprep` on the server |
| 3. Join Tailscale | Puts the server on your private network. Every later step uses it. |
| 4. Set up the server | Runs `prepare_new_vps.sh`: [accounts](#extra-accounts), [swap and logs](#how-much-disk-space-does-vps-preparation-use-for-swap-and-logs), tools, upgrades, [hardening](#what-hardening-does), and GitHub access if you gave a token. It runs as a service, so a lost connection does not stop it. |
| 5. Keep the new settings | Logs in again. Without that, the server restores its old SSH and firewall settings in 10 minutes. |
| 6. Close the old doors | Disables the provider's login, and closes SSH to the internet |
| 7. Restart | Checks that you can still get in. If Tailscale does not come back, the server opens SSH to the internet again after 10 minutes, for keys only. |
| 8. Check security | Runs the [security report](#check-for-break-ins-and-vulnerabilities), and adds the server to your `~/.ssh/config` |

**If it stops, fix what it says and run it again.** Repeating the finished steps
takes a few minutes. It remembers your answers in `~/.pcprep/vps/ADDRESS/`, next to
its logs. It saves no secrets there, except the provider's password if it had to
change that, until the provider's login is disabled.

To answer without being asked, use the options that `--help` lists, with `--yes`.
Secrets come from environment variables, which keeps them out of your shell history:

| Variable | What for | Without it |
|---|---|---|
| `VPS_LOGIN_PASSWORD` | The provider's password | It asks, unless your SSH key already works |
| `VPS_TAILSCALE_KEY` | A [Tailscale API token or auth key](https://login.tailscale.com/admin/settings/keys). An API token also turns off key expiry for the server. | You approve the server in the browser |
| `VPS_GITHUB_TOKEN` | A [GitHub token](https://github.com/settings/personal-access-tokens/new) that can read or write Contents, to work on private repositories on the server | Skipped. Add one later on the server: `bash ubuntu/vps_setup_git.sh` |
| `VPS_CONSOLE_PASSWORD` | A password for your account, for the provider's console and Cockpit. It never works over SSH. | Skipped. Add one later on the server: `sudo passwd <you>` |

**To repeat only the server's part,** for example on a server that is already set
up, run `bash ubuntu/prepare_new_vps.sh` there, as your regular user. It prints the
steps that need a second login. Offline, it does what it can, and the rest when you
rerun it with `NO_NET=0`.

Optional afterwards: `sudo pro attach <token>` for Ubuntu Pro security fixes to
universe packages such as Cockpit (free for personal use).

### How much disk space does VPS preparation use for swap and logs?

Both online and offline preparation run `ubuntu/vps_storage.py` before package
installation. The helper prints total and currently available RAM, the capacity
and available space on each relevant filesystem, and the swap and journal
settings and usage before and after the change. All sizes use binary units
(1 GiB = 1,024 MiB).

| Resource | Calculation for a new allocation | Reason |
|---|---|---|
| Swap file | Take the smallest of total physical RAM, 2 GiB, and 10% of the space currently available on the filesystem holding `/var/lib/pcprep/swapfile`. Round down to a whole MiB. | Swap provides a cushion during memory spikes. The disk limit preserves space for updates and application data, even on a nearly full VPS. Available RAM is reported for context because it fluctuates with the current workload. |
| Persistent system journal | Set `SystemMaxUse` to the smaller of 2% of the **total capacity** of the filesystem holding `/var/log/journal` and 1 GiB, rounded down to a byte. The 2% limit wins even below the preferred 256 MiB. | Total capacity gives logs a stable budget. Journald grows into that budget and also respects its existing `SystemKeepFree` setting. |

For example, on an 8 GiB VPS with both paths on a 25 GiB filesystem and 6 GiB
free, swap gets **614 MiB** and the journal cap is **512 MiB**. A separate
`/var/log` mount uses its own capacity for the journal calculation.

Preparation preserves existing active swaps and swap entries in `/etc/fstab`
or systemd, including intentionally inactive ones. An unconfigured `/swapfile`
or `/swap.img` triggers a message to review it before allocating more disk space.
When creating swap, preparation writes a private file, activates it, enables
`var-lib-pcprep-swapfile.swap` at boot,
and verifies kernel activation and boot enablement. Reruns keep the file's size
as free disk space changes. The kernel uses a page of the file for its swap header.
On Btrfs, preparation uses a dedicated swap subvolume so parent snapshots continue
to work. [Btrfs swap file requirements](https://btrfs.readthedocs.io/en/latest/Swapfile.html)

The helper writes `Storage=persistent` and the cap to
`/etc/systemd/journald.conf.d/99-pcprep-vps-storage.conf`, checks the merged
configuration, and flushes the journal to persistent storage. Reruns recalculate
the cap if the filesystem has grown or shrunk. The printed journal footprint
can temporarily exceed the cap while active journal files await rotation.
The cap applies to journald's own files. Application log files have their own
retention settings. [systemd journal limits](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html#SystemMaxUse=)

### Server tools

With `INSTALL_SERVER_PACKAGES=1` (the VPS default), `install_server_tools.sh` installs:

| Tool | Source | Updates | Notes |
|---|---|---|---|
| `cloudflared` | Cloudflare's APT repository | unattended-upgrades | Installed only. To connect a tunnel, use vpsman, or run `sudo bash ubuntu/vps_tunnel.sh`. Don't run Cloudflare's own `cloudflared service install <token>`, which leaves the token in the server's logs and runs as root. |
| `caddy` | Caddy's APT repository (Ubuntu's package is years old) | unattended-upgrades | Always running, and listens on nothing until you add a site: put a file in `/etc/caddy/sites` and run `sudo systemctl reload caddy`. Sites listen on `127.0.0.1` only, for cloudflared to reach. A Caddyfile you edited is left alone. |
| `cockpit` | Ubuntu archive, no recommended extras | Ubuntu security updates | Browser admin console at `https://<server>:9090` from a tailnet device. It needs an account password. NetworkManager and udisks2 are left out because they conflict with the VPS's networking and hardening. |
| `sysstat` | Ubuntu archive | Ubuntu security updates | History collection is turned on. View it with `sar`. |
| `etckeeper` | Ubuntu archive | Ubuntu security updates | `/etc` becomes a root-only Git repository, committed around every APT run and daily. Use `sudo git -C /etc log -p`. |

`install_mise.sh` installs [mise](https://mise.jdx.dev) on every machine, and
`.bashrc` activates it. Vendor repositories are added only after the downloaded
signing key matches a pinned fingerprint. An existing entry for the same
repository is left alone. Before installing, each package's candidate must come
from the repository that later updates it. `53pcprep-app-updates` lets
unattended-upgrades update Node.js, mise, cloudflared and Caddy. The setup's
update check confirms each one is eligible.

UFW blocks Cockpit from the internet. Tailscale accepts tailnet traffic
before UFW, so every device on your tailnet can reach it. `vps_sec_check.sh`
reports such listeners as information. It warns only when the firewall lets the
internet in.

### Join the VPS to Tailscale

`new_vps.py` does this. To do it by hand, or to rename the VPS, run
`bash ubuntu/vps_tailscale_join.sh` there as your regular user. Press Enter to use
the machine's short hostname, or enter a different name. On first login, open the
URL that Tailscale prints. On reruns, the script keeps the profile's other settings.

`vps_harden.sh` exempts Tailscale addresses from fail2ban by default. On other
machines with fail2ban, `install_tailscale.sh` recommends exempting them, so a
few failed logins from your own device can't ban it. The file sorts after
`90-pcprep.local`, so it overrides that file's `ignoreip` and survives hardening
reruns:

```bash
printf '[sshd]\nignoreip = 127.0.0.1/8 ::1 100.64.0.0/10 fd7a:115c:a1e0::/48\n' | sudo tee /etc/fail2ban/jail.d/91-tailscale.local && sudo systemctl try-reload-or-restart fail2ban
```

To let the script finish both admin settings, supply an existing Tailscale API
access token in the `TS_API_TOKEN` environment variable for the join command.
The token needs permission to change DNS for this tailnet and key expiry for
this device (OAuth scopes `dns` and `devices:core`). The script enables MagicDNS
for the whole tailnet and disables key expiry only for the VPS. It verifies each
change. Without sufficient access, it prints the exact console steps. Exit `0`
means verified, `1` means the join or connection check failed, and `2` means
the VPS is connected with admin steps remaining. [Tailscale API](https://tailscale.com/api)

### Extra accounts

Setup can add accounts for agents and deployments: `sy_agent`, `sy_dev` and
`sy_deploy`, or the names you give, or none.
[add_vps_users.sh](../ubuntu/add_vps_users.sh) gives each one passwordless sudo and
your public keys. Key lines with options such as `from=` are skipped
and reported, because copying them without their limits would be unsafe.
Accounts that already exist are left alone.

The accounts start without the toolchain. To give one the toolchain, log in as
that account, clone this repository and run `bash ubuntu/prepare_new_box.sh`
with the same switches. Include `START_TAILSCALE_AT_BOOT=1` if the VPS should
continue starting Tailscale at boot. The service setting applies to the whole VPS.

### What hardening does

The [script](../ubuntu/vps_harden.sh) prints its plan, reports each phase and
lists completed phases, findings, the private log and backups at exit.

- **SSH** uses a key-only global policy and verifies the admin's effective
  settings. It disables root and empty-password logins, X11 and agent forwarding,
  SSH tunnel devices and public binds for reverse forwards. `MaxStartups 10:30:60`
  limits unauthenticated connections. Each connection gets three key attempts and
  30 seconds to log in. An unresponsive client is disconnected after about 15
  minutes. SSH logs the key fingerprint and keeps the current port by default.
- **Who keeps SSH access:** a new allowlist includes your admin, the review-only
  cloud-init logins described below and accounts with their own `Match User` block.
  `add_user.sh` writes one for each
  account it creates, so the extra accounts keep access. Give any other account
  such a block, or an `AllowUsers` entry, before you run the script. If an
  `AllowUsers` list already exists, the script only adds your admin account to
  it.
- **Provider accounts.** Only the local `ubuntu` account with UID 1000 or higher
  is eligible for automatic disabling. The selected admin, the user who invoked
  sudo and accounts with their own simple `Match User name` SSH block are protected.
  The script lists other eligible names from `/etc/sudoers.d/90-cloud-init-users`
  for you to review. It retains those accounts when creating a first SSH allowlist.
  For `ubuntu` it preserves the home, records the original shell, expiry and lock
  settings, and prints the exact command to undo a change. An already-disabled
  `ubuntu` login needs no change.
- **Firewall.** Automatic detection checks the current login, Tailscale, UFW,
  listening TCP/UDP sockets and local Docker publications before choosing access policy.
  Hosting-provider firewalls and Tailscale access policies are managed separately.
- **Fail2ban** bans an address for an hour after 10 failed SSH logins within 10
  minutes. It never bans loopback or Tailscale addresses (`100.64.0.0/10`,
  `fd7a:115c:a1e0::/48`), so your own tailnet devices can't lock themselves out.
  Override with `FAIL2BAN_IGNOREIP` and `FAIL2BAN_MAXRETRY`.
- **Updates** install daily. Unattended upgrades remove unused kernels and
  dependencies. By default a required reboot happens at 03:30 server time, even
  with users logged in. Cloudflared, Caddy and GitHub CLI also update once their
  repositories are configured. The script checks effective APT settings and
  simulates an upgrade after refreshing the package indexes.
- **VM services** are stopped and masked on recognized virtual machines.
  Candidates are ModemManager, udisks2, fwupd and its refresh units, and
  multipathd with its activation socket. The script checks the visible disks
  and multipath maps first. It retains multipath on ambiguous or multipath
  storage. Use `VPS_KEEP_UNITS` for services the VM uses.
- **Kernel settings** restrict kernel pointers, kernel logs, privileged core dumps
  and unsafe file creation in sticky directories. An active Apport crash handler
  retains its privileged core-dump policy. Network settings enable SYN
  cookies and restrict source routing and broadcast pings. The script enables
  martian-packet logging where UFW permits it.
  Redirect controls cover current and future interfaces on ordinary hosts. A
  forwarding or Docker host keeps its redirect policy. The script persists its
  settings in `/etc/sysctl.d/99-zz-pcprep-vps.conf` and checks live values
  again after UFW activation. [Linux kernel IP settings](https://docs.kernel.org/networking/ip-sysctl.html)
- **SSH file modes** are checked as each account owner, including the admin and
  existing login accounts with a `.ssh` directory. The directory gets 700,
  config, authorized keys and private keys get 600, and public keys get 644.
- **Audit and integrity** use `auditd`, `audispd-plugins`, and `debsums`.
  File watches cover identity, sudo, SSH configuration and keys, cron, systemd,
  PAM, and the dynamic-loader preload file when present. Audit also records
  module load/unload syscalls. The script verifies persistent and live rules.
  If audit is immutable and missing rules, it reports the pending reboot and exits
  with an error. Reboot in your maintenance window and rerun. Package checksums
  run immediately and then via the packaged weekly job (daily if already set).
  Inspect changes with `sudo ausearch -k sudoers -i` and scheduled checksum
  findings with `journalctl -t debsums`.
- **Exposure report:** any public TCP port other than SSH, and any
  Docker port published past the firewall, is shown as `CRITICAL` in red. Public
  UDP ports appear as yellow warnings. Set `NO_COLOR=1` for plain text.
- **Recovery** starts with private copies of `/etc/ssh` and `/etc/sudoers.d`
  under `/root/vps_setup_backup_*`. This directory also contains previous
  managed config files and inspected systemd unit states. The access timer
  covers SSH/firewall changes. Earlier host phases persist if a later phase
  fails. Fix the reported error and rerun. Exit 1 indicates an incomplete
  operation. Exit 2 reports critical exposure or failed systemd units after
  the host phases finish. Follow any pending SSH confirmation instructions
  even when exit 2 is reported.

#### Choose how you reach OpenSSH

| `SSH_ACCESS_MODE` | What a hardening run does |
|---|---|
| `auto` (default) | Selects Tailscale when the local checks find a usable tailnet SSH route and no public service ports. Otherwise selects direct SSH. Reports its evidence before hardening and again in the end summary. A failed inspection stops access changes. |
| `preserve` | Keeps the current OpenSSH port and UFW configuration, including inactive UFW. Use this override when an upstream firewall controls reachability. |
| `tailscale` | Checks that Tailscale is online, UFW has a deny or reject incoming default, and a `tailscale0` SSH rule and listener cover a tailnet address. Checks live IPv6 filtering when IPv6 is active. Stops on possible SSH allows outside the tailnet. Keeps UFW exactly as configured. Any staged change must be confirmed through the tailnet. |
| `direct` | Configures UFW for OpenSSH. On an inactive firewall with no saved rules, it allows the SSH port from any source and enables UFW. Keeps existing source/interface restrictions and outbound policy. Supports explicit port migration. Selecting this mode on an already restricted host does not add a public exception for an existing scoped rule. |

Keep the working login open and run `sudo bash ubuntu/vps_harden.sh`. The script
can recover the original SSH endpoint from the login's process ancestry when
sudo strips `SSH_CONNECTION`. To preview just
the decision, run `sudo --preserve-env=SSH_CONNECTION python3 ubuntu/vps_access.py select-mode 22`
using your current OpenSSH port. A connected Tailscale daemon alone does not
establish private access. The check considers both IP families, UFW's incoming
and routed policies, public allowances, container ports and incoming nftables
port translations. A UDP allowance
owned exclusively by `tailscaled` is printed separately as encrypted transport.
A wildcard listener can be filtered by UFW. An inactive UFW can also be safe
when services bind exclusively to loopback or the tailnet. These are host-local
observations. Provider firewalls and end-to-end reachability require independent verification.

If a public service exists alongside tailnet SSH, automatic direct mode retains
existing SSH restrictions. A fresh firewall rule for a verified tailnet login is
scoped to `tailscale0`. If Tailscale is online and a fresh unrestricted rule
would depend on an unknown login route, the script stops before applying it.
It checks the selection again before staging access changes.

For ordinary OpenSSH over Tailscale, the script checks the effective SSH policy
and fixes outstanding gaps. When it detects Tailscale's built-in SSH server on
tailnet TCP/22, it continues host hardening and leaves access to `tailscaled`.
It skips OpenSSH changes, the OpenSSH Fail2ban jail and provider-account locks.
If that native login coexists with a public service, the summary reports the
exposure for review and the run returns a finding.
The explicit `tailscale` override verifies ordinary OpenSSH. On TCP/22,
`sudo bash ubuntu/enable_ssh.sh --status` shows the
current configuration. The separate `--disable` action can switch an existing
public TCP/22 allowance to `tailscale0` and allows UDP/41641 for direct Tailscale
connections. Use it only for an intentional switch. Invoking that helper
without arguments requests a **public** TCP/22 allow rule. A new login from
inside and an independent connection test from outside the tailnet establish
actual reachability. All modes stop if the pcprep SSH policy file contains a
local setting the helper would overwrite, such as a custom `ListenAddress` or
a tighter `MaxAuthTries`.

#### What vps_access.py does

`vps_harden.sh` calls `vps_access.py select-mode` and `preflight` before changing host policy and
`stage` in its final access phase. Preflight checks the admin's authorized public
key and the selected route. To preview the exact provider accounts on this VPS,
run `sudo python3 ubuntu/vps_access.py list-provider-users "$(id -un)"` from the
same admin account. `python3 ubuntu/vps_access.py --help` lists all commands.

When SSH or UFW needs to change, the helper snapshots the affected files under
`/root/vps_setup_backup_*` and arms a ten-minute systemd timer. Leave the original
login open, start a fresh OpenSSH connection as the selected admin and run the
**exact confirmation command printed by the hardener** in that new session.
It uses the helper and backup directory from this particular run. On confirmation,
the helper completes any port migration, cancels the timer and disables the
eligible `ubuntu` login. On an already-configured OpenSSH run it verifies the
listener first. If the timer expires, the recovery copy
restores the staged access configuration. Global `AllowAgentForwarding no`
prevents forwarding your workstation agent into the session. Your local
`ssh-agent` can still supply the key used to log in.

#### Recover settings from a hardening run

The script prints the backup directory and log as soon as it creates them,
then reports which files it copies. While access confirmation is pending, the
end summary prints the exact `sudo /usr/bin/python3 .../vps_access.py rollback ...`
command for that run. After confirmation, `access-recovery.txt` contains per-file
manual restore and validation steps for use from a working console.

`host-recovery.txt` lists the previous managed configurations and how to restore
individual files. It also references saved live sysctl values when changed.
`unit-states.txt` records the previous states of inspected VM units. If `ubuntu`
was changed, `ubuntu-restore.txt` records the command to restore its original
login settings. Review the pertinent entries before restoring a file and
reloading its service. A provider VM snapshot serves a whole-server rollback,
including package installations and changes to file permissions.

#### Scheduled work and backups

The hardener enables Ubuntu's `apt-daily.timer` and `apt-daily-upgrade.timer` for
package maintenance and unattended updates. The packaged `debsums` job checks
installed files weekly (daily if already configured). The ten-minute access
rollback runs once for a pending change. To see this machine's timers, run
`systemctl list-timers --all --no-pager`. `LEFT` is time until the next run.
`systemctl cat NAME.timer NAME.service` shows the schedule and command using
the names from the `UNIT` and `ACTIVATES` columns.

The backups in `/root/vps_setup_backup_*` are local configuration snapshots
created by hardening runs. Periodic off-server application backups, restore
tests and uptime checks require separate configuration. Cloudflare Tunnel,
Caddy and any hosted application are deployment-specific. The hardener installs
no web stack or application recovery job.

#### Choices retained from the existing VPS setup

The [hardening checklist](../ubuntu/vps_secure.md) includes manual alternatives.
Sections 1–7 are applied with the following exceptions.

| Guide recommendation | Existing behavior retained and reason |
|---|---|
| Replace SSH drop-ins, delete cloud-init and per-user config, standardize key paths and usernames | The existing pcprep policy and allowlist are reused. Provider files, `Match User` overrides, actual `AuthorizedKeysFile` paths and source-restricted grants remain available to the accounts created by `add_user.sh`. A conflicting effective admin setting fails validation. |
| Disable or narrow TCP and Unix-socket forwarding | Existing forwarding policy supports VS Code Remote-SSH and `ssh -L`, including socket-based Remote-SSH setups. |
| Use a separate APT policy and a fixed 10:00 reboot | The existing `92pcprep-updates` policy owns the configurable reboot window and opt-out. |
| Disable `atd` | The base setup explicitly installs `at` for scheduled jobs. |
| Force martian-packet logging | Ubuntu's stock UFW sysctl file sets `all/log_martians` and `default/log_martians` to 0 on firewall reload. The script reports that conflict and retains UFW's choice. It also reuses matching UFW settings, including broadcast-ping protection. |
| Force `fs.suid_dumpable=0` with Apport active | Apport sets this control when its crash handler starts. The hardener preserves that setting on Apport hosts and applies 0 elsewhere. |

The separate read-only security report compares the host to the checklist and
can flag these retained settings. The hardening log records which exceptions
applied on this host.

If login fails with "Too many authentication failures", your SSH agent is
offering too many keys. Name the right key for this server in `~/.ssh/config`
with `IdentityFile` and `IdentitiesOnly yes`.

| Option | Effect |
|---|---|
| `SSH_ALLOWED_USER=<admin>` | Names the admin when you run the script from another account. By default the admin is the account that ran `sudo`. |
| `SSH_PORT=2222` | In `SSH_ACCESS_MODE=direct`, moves OpenSSH to this port once a fresh login confirms it. Allow the intended traffic at your provider first. |
| `AUTO_REBOOT=0` | Never reboots automatically. |
| `AUTO_REBOOT_TIME=04:00` | Reboots at this server time instead of 03:30. |
| `RECIDIVE=1` | Bans repeat offenders from every port for a week. |
| `VPS_KEEP_UNITS="udisks2.service fwupd.service"` | Keeps the named VM services, including any associated refresh units or activation socket. |
| `AGENT_USERS="sy_agent sy_dev"` | Reports these accounts' sudo rights and Docker access. |
| `TUNNEL_HOSTNAME=www.example.com` | Checks the site over HTTPS through Cloudflare. |

For the full setup, use `AUTO_REBOOT=0 bash ubuntu/prepare_new_vps.sh` to
disable automatic reboots. For standalone hardening, use
`sudo env AUTO_REBOOT=0 bash ubuntu/vps_harden.sh`.

### Check from outside

Run this from a computer outside the VPS's network, with your server's public
addresses and the ports that should be closed. Leave out the SSH port.

```bash
python ubuntu/vps_audit.py external www.example.com --origin 192.0.2.10 --origin 2001:db8::10 --port 80 --port 443 --port 3000
```

It tests the site through Cloudflare and checks that the listed ports on the
server itself are closed. A site behind a login may answer with a redirect to
its sign-in page.

### Check for break-ins and vulnerabilities

Run this on the VPS as your regular user. It asks for sudo, changes nothing,
and takes about half a minute:

```bash
ubuntu/vps_sec_check.sh --since 2026-11-24
```

`cp_dotfiles.sh` also installs it as `~/.local/bin/vps_sec_check.sh`, so it
runs from any directory, and the pcprep `.bashrc` then reminds you to run it
each time you log in over SSH.

**Part A** looks for signs of a break-in: logins and failed attempts, new
accounts and sudo rights, SSH keys, cron/systemd/PAM persistence, odd
processes and connections, unknown SUID programs, package files that no longer
match their checksums, and the auditd trail. **Part B** lists what needs fixing.
It starts with whether you can still get in after a reboot: when SSH is closed to
the internet, Tailscale must be installed, start at boot, stay logged in (no
expiring key, no in-memory state, no "shields up") and be allowed through the
firewall, and at least one account must be able to log in with a key and use
sudo. Anything missing is a CRITICAL lockout risk. Then it covers pending
security updates, reboots, automatic updates, the SSH config, firewall
and Tailscale, sysctls, `~/.ssh` folders and key files (owners, modes, broken
or weak authorized keys, unprotected private keys), file permissions and
passwordless sudo.

A summary at the end lists every CRITICAL item, every check that could not
run, and the warnings. The exit code is 0 when clean, 1 for warnings, 2 for
anything critical and 3 when a check could not finish.

- Without `--since` it looks back 30 days.
- Logins from a network it doesn't know are flagged, so mark the networks you
  log in from as yours. The summary prints the line to add to
  `~/.config/vps_sec_check/trusted_networks`; `--trust <CIDR>` works for one
  run. Tailscale addresses and the network of your current session are always
  trusted.
- **Service files that no package installed are flagged,** except those of vpsman and
  pcprep. Once you have checked that the rest are yours, run
  `sudo bash ubuntu/vps_sec_check.sh --trust-units`, and only new or changed ones are
  flagged after that.
- `--quick` skips the package checksum scan, `--only logins,keys` runs some
  checks (`--list` names them), and `--verbose` shows every detail line.

## Dotfiles and shell helpers

`cp_dotfiles.sh` copies shell, SSH, editor, terminal, Codex and Claude settings,
and helper commands into `~/.local/bin`. Your own settings files are copied only
when they don't exist yet; the helper commands are refreshed on every run, so
fixes reach existing machines.

Worth knowing about the defaults:
- Git's editor is `git_editor.sh`: VS Code in a VS Code terminal, on WSL or in a
  desktop session, and otherwise `$VISUAL`, `$EDITOR`, `micro`, `vim` or `nano`,
  so commits also work over plain SSH.
- SSH checks host keys as usual. `.bashrc` keeps Git's ownership checks and
  reuses one SSH agent.
- Codex asks for approval and runs in a sandbox. Claude doesn't turn on a
  project's MCP servers by itself.
- `claudeyolo` and `codexyolo` skip the agents' safety prompts. Use them on
  purpose only.
- Some Git aliases force a cleanup or revert. Read them before you use them.

### `ask` and `act`

Two Codex shortcuts in `.bash_aliases`. `ask` answers a question with read-only
access, and `act` makes the change you ask for, with full access and no approval
prompts. `ask --host` gives `ask` full access as well.

```bash
ask show the top 3 processes by CPU usage
ask what is using disk space in "~/my folder"
act rename "old report.txt" to "new report.txt"
```

Sign in to Codex with ChatGPT first. Quote paths that contain spaces, or type
`ask` or `act` alone and enter the request on the next line. In a terminal that
was already open, run `source ~/.bash_aliases` first.

## Other scripts

- **Tools:** `install_rust.sh`, `install_fzf.sh`, `brew.sh`, `dotnet.sh`,
  `python.sh`, `install_dl_frameworks.sh`.
- **Personal preferences:** `gitclones.sh`, `create_data_dirs.sh`,
  `gsettings.sh`, `codefonts.sh`.
- **NVIDIA:** `install_nvidia_drivers.sh`, `nv_container_tk.sh`,
  `install_cudnn.sh`, `install_nccl.sh`, `install_flash_attn.sh` and
  `install_transformerengine.sh` each install one piece on their own.
  `cuda_diag.sh`, `verify_cuda.sh`, `cuda_test.py`, `cudnn_ver.sh`,
  `measure_flops.py` and `torch_info.py` check the stack. `uninstall_cuda.sh`
  removes a lot, so read it first.
- **System and storage:** `add_user.sh`, `azmount.sh`, `azunmount.sh`,
  `mount_cifs.sh`, `wsl_vpn.py`, `killer_wifi.sh`, `cpu_cap.sh`,
  `update_dsvm.sh`, `unban.sh`, `system.sh`, `sysinfo.sh`,
  `treesize.sh`, `kill_vscode_srv.sh`. Some need root, change persistent
  settings or stop services.
- **Kubernetes:** `kubectl.sh` adds the signed Kubernetes repository, and
  `install_minikube.sh` installs a pinned, checksum-verified minikube.
- **Containers:** see [Tools and containers](TOOLS_AND_CONTAINERS.md).

Every test suite is listed under [Tests](REPOSITORY_GUIDE.md#tests).
