# Securing an Ubuntu VPS

A short checklist of what to lock down on a fresh internet-facing Ubuntu VPS, why, and how.
Online VPS preparation runs `vps_harden.sh` automatically. To repeat only hardening,
run `sudo bash ubuntu/vps_harden.sh`. It applies and verifies the compatible
recommendations in sections 1–7. The examples below are for manual
configuration. See the [VPS setup and documented exceptions](../docs/UBUNTU.md#choices-retained-from-the-existing-vps-setup)
before applying an example to an existing installation.

Back up before changing anything, and keep your current SSH session open until a *new*
login works:

```bash
backup=$(sudo mktemp -d /root/hardening-backup-XXXXXXXX)
sudo cp -a /etc/ssh /etc/sudoers.d "$backup/"
```

---

## 1. One clean sshd config

**What:** Put every SSH setting in one drop-in (`/etc/ssh/sshd_config.d/00-vps-hardening.conf`),
and delete leftover cloud-init and image files (`50-cloud-init.conf` often contains
`PasswordAuthentication yes`) plus per-user `Match` blocks that repeat the same settings.

**Why:** sshd uses the **first** value it reads for each setting, and drop-ins are read in
filename order. When several files conflict, one rename or cloud-init re-run can quietly turn
password login back on. Keep keys in the standard `~/.ssh/authorized_keys` so tools like
`ssh-copy-id` work as expected.

**How:**

```conf
# /etc/ssh/sshd_config.d/00-vps-hardening.conf
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PubkeyAuthentication yes
AuthenticationMethods publickey
AuthorizedKeysFile .ssh/authorized_keys
AllowUsers alice bob_agent          # explicit allow-list

X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding no               # see section 2
AllowStreamLocalForwarding no
PermitTunnel no
GatewayPorts no

MaxAuthTries 3
MaxStartups 10:30:60
LoginGraceTime 30
ClientAliveInterval 300
ClientAliveCountMax 3
LogLevel VERBOSE                    # logs key fingerprints on login
```

```bash
sudo rm /etc/ssh/sshd_config.d/50-cloud-init.conf    # and other stale drop-ins
sudo sshd -t                                          # syntax check — never skip
sudo sshd -T -C user=alice,host=x,addr=1.2.3.4 | grep -E 'password|forwarding|authorizedkeys'
sudo systemctl reload ssh                             # existing sessions survive
# Now open a NEW terminal and log in before closing the old one.
```

## 2. Turn off SSH forwarding

**What:** `AllowTcpForwarding no`, `AllowStreamLocalForwarding no`, `PermitTunnel no`.

**Why:** With forwarding on, anyone holding a valid key can use the server as a network
pivot or proxy. They can reach services bound to `127.0.0.1` (databases, admin UIs,
agent control ports), or publish ports with `-R`. Most servers never need it.

**Caveat:** **VS Code Remote-SSH** and `ssh -L` port forwards need TCP forwarding.
If you use them, either set `AllowTcpForwarding local`, which allows `-L` and blocks `-R`, or
reach ports directly over Tailscale (section 8). You can also re-enable it for one user only:

```conf
Match User alice
    AllowTcpForwarding local
```

## 3. Keep patching, including reboots

**What:** Unattended security upgrades plus automatic reboots and cleanup of old kernels.

**Why:** Unpatched packages are the most common way in after weak SSH. A new kernel or libc
does nothing until you reboot, and old kernels just take up `/boot`.

**How:** `prepare_new_vps.sh` does this through `vps_harden.sh`, which writes
`/etc/apt/apt.conf.d/92pcprep-updates` (reboots at 03:30, override with
`AUTO_REBOOT_TIME`). Tailscale, mise, cloudflared and Caddy updates come from
`52pcprep-tailscale-updates` and `53pcprep-app-updates`. On a server set up by
hand, the equivalent is below. Don't keep both: APT reads `92…` last, so its
values win.

```conf
# /etc/apt/apt.conf.d/52unattended-upgrades-local
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-WithUsers "true";
Unattended-Upgrade::Automatic-Reboot-Time "03:30";     # server time; pick a quiet hour
```

```bash
sudo unattended-upgrade --dry-run -d | head   # check which sources are allowed
sudo apt update && apt list --upgradable      # manual check
ls /var/run/reboot-required                   # exists => a reboot is pending
```

Automatic reboots kill tmux sessions and long-running jobs. Set `"false"` if that matters more,
and reboot by hand when `/var/run/reboot-required` appears.

## 4. Turn off services you don't use

**What:** On a cloud VM, disable hardware and desktop services:
`ModemManager`, `udisks2`, `multipathd` (only if the disk isn't multipath; check `lsblk`),
`fwupd`, and `atd` (its `/usr/bin/at` runs setuid root).

**Why:** Each running service adds code to attack, privileged background processes, and
possible privilege-escalation bugs, all for features a VPS never uses.

**How:**

```bash
sudo systemctl disable --now ModemManager udisks2 atd fwupd fwupd-refresh.timer multipathd multipathd.socket
sudo systemctl mask ModemManager multipathd multipathd.socket fwupd-refresh.timer   # stop re-activation
systemctl list-unit-files --state=enabled      # review what's left
sudo ss -tulpn                                 # everything listening should be expected
```

## 5. Kernel and network settings (sysctl)

**What:** A few safer defaults in `/etc/sysctl.d/99-vps-hardening.conf`.

**Why:** A server that doesn't route traffic shouldn't send or accept ICMP redirects or
source-routed packets, which can be used for MITM and routing tricks. Logging packets with
impossible ("martian") source addresses helps spot spoofing. Hiding kernel pointers and
blocking core dumps of setuid programs makes local exploits harder.

**How:**

```conf
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0
net.ipv4.conf.all.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv4.conf.all.secure_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv6.conf.all.accept_source_route = 0
net.ipv4.conf.all.log_martians = 1
net.ipv4.icmp_echo_ignore_broadcasts = 1
net.ipv4.tcp_syncookies = 1
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
fs.protected_fifos = 2
fs.protected_regular = 2
fs.suid_dumpable = 0
```

```bash
sudo sysctl --system
```

Leave `ip_forward` and the redirect settings alone if the box runs Docker or acts as a Tailscale
subnet router or exit node. Those need forwarding.

## 6. Detect tampering: auditd and debsums

**What:** `auditd` watches files that matter for security. `debsums` checks installed package files
against their checksums.

**Why:** Prevention eventually fails. When it does, you want a record of *who* changed
`sudoers`, `authorized_keys` or the sshd config, and a quick way to spot changed system binaries.
Neither is installed by default.

**How:**

```bash
sudo apt install auditd audispd-plugins debsums
```

```conf
# /etc/audit/rules.d/50-vps-hardening.rules
-w /etc/passwd -p wa -k identity
-w /etc/shadow -p wa -k identity
-w /etc/group -p wa -k identity
-w /etc/sudoers -p wa -k sudoers
-w /etc/sudoers.d/ -p wa -k sudoers
-w /etc/ssh/sshd_config.d/ -p wa -k sshd
-w /home/alice/.ssh/ -p wa -k ssh_keys          # one line per user
-w /etc/cron.d/ -p wa -k cron
-w /var/spool/cron/ -p wa -k cron
-w /etc/systemd/system/ -p wa -k systemd
-w /etc/ld.so.preload -p wa -k preload
-w /etc/pam.d/ -p wa -k pam
-a always,exit -F arch=b64 -S init_module,finit_module,delete_module -k kernel_modules
```

```bash
sudo augenrules --load && sudo auditctl -l
sudo ausearch -k sudoers -i          # who touched sudoers
sudo aureport -k --summary           # hits per key
sudo sed -i 's/^CRON_CHECK=.*/CRON_CHECK=weekly/' /etc/default/debsums
sudo debsums -s                      # silent = no modified package files
```

## 7. Permissions on files in ~/.ssh

**What:** `~/.ssh` should be `700`, and `config`, `authorized_keys` and private keys `600`.

**Why:** If another user or group can write to `~/.ssh/config`, they can add a `ProxyCommand` or
`Include` that runs commands as you. OpenSSH also refuses to use some files when their
permissions are too open.

**How:**

```bash
chmod 700 ~/.ssh && chmod 600 ~/.ssh/config ~/.ssh/authorized_keys ~/.ssh/id_*
chmod 644 ~/.ssh/*.pub
```

## 8. Hide SSH behind Tailscale

**What:** Install Tailscale, which sets up a private WireGuard network (a "tailnet") between your
own devices. Then only allow SSH on the `tailscale0` interface and close port 22 to the internet.

**Why:** Internet-facing SSH gets tens of thousands of brute-force attempts a week. Key-only
auth stops them from getting in, but an exposed sshd is still open to the next OpenSSH bug.
Behind Tailscale, port 22 can't be reached from the internet at all. You also get direct access
to dev ports on the VPS without SSH forwarding (section 2).

### 8.1 Install on the VPS

VPS preparation installs the stable APT package and starts `tailscaled` at boot by
default. Both preparation scripts allow unattended updates from the Tailscale
repository, including when `START_TAILSCALE_AT_BOOT=0`. For a standalone install,
run this from the repo root:

```bash
bash ubuntu/install_tailscale.sh --boot 1
```

### 8.2 Join the VPS to your tailnet

```bash
bash ubuntu/vps_tailscale_join.sh
```

Press Enter for the machine's hostname or enter your preferred name. Follow the
login link, then use the name and addresses printed for this device. The script
checks MagicDNS and device key expiry. An optional `TS_API_TOKEN` lets it apply
and verify the settings through the API. Otherwise follow its admin-console steps.

### 8.3 Settings in the Tailscale admin console (login.tailscale.com)

- **DNS → MagicDNS: on.** You can then use `ssh user@vps` instead of the 100.x address.
- **Machines → your VPS → ⋯ → Disable key expiry.** An expiring key can disconnect
  the VPS when it reaches the expiry interval configured for your tailnet.
- **Turn on 2FA on the account you sign in to Tailscale with.** Anyone with that account can
  join your tailnet.
- *(Optional)* **Access controls:** by default every device on your tailnet can reach every
  other one. To allow only your own devices to reach port 22 on the server, tag the VPS
  (`tag:server`) and add a grant like:

  ```json
  "grants": [{ "src": ["autogroup:member"], "dst": ["tag:server"], "ip": ["tcp:22"] }]
  ```

### 8.4 Set up your client devices

1. Install Tailscale on your laptop (Windows/macOS/Linux) or phone, and sign in with **the
   same account**.
2. Test: `ssh user@vps` (or `ssh user@100.x.y.z`).
3. Optionally add an entry to `~/.ssh/config` on the laptop:

   ```
   Host vps
       HostName vps            # MagicDNS name, or the 100.x.y.z address
       User alice
       IdentityFile ~/.ssh/id_ed25519_vps
   ```

**Use plain OpenSSH over the tailnet, not `tailscale up --ssh`.** Tailscale SSH replaces
OpenSSH key login with Tailscale's own login checks, so your keys, `AllowUsers`, fail2ban
and auditd setup would no longer apply.

### 8.5 Set up a way back in *before* you close port 22

Check this first, in case Tailscale ever breaks (expired key, failed update, outage at
Tailscale itself).

On **OVHcloud**:

- **Rescue mode is the way back in.** Control Panel → *Bare Metal Cloud → Virtual private
  servers → your VPS → Boot → Reboot in rescue mode*. The VPS boots a separate Linux system and
  OVH emails a temporary root password. SSH into it, mount your disk (`lsblk`; usually
  `/dev/sdb1` → `mount /dev/sdb1 /mnt`), fix things (e.g. set `ENABLED=no` in
  `/mnt/etc/ufw/ufw.conf`), then reboot back to the normal disk. This works even when every
  local password is locked, because it doesn't use your OS at all.
- **Turn on 2FA on your OVH account** (*My account → Security*). With port 22 closed, the
  OVH login is the other way into the server.
- *(Optional)* **KVM console:** OVH's browser console logs in with a password. If every account
  password is locked (`sudo passwd -S user` shows `L`), it can't log you in. If you want quicker
  console access, set a long, random password just for this (`sudo passwd alice`). SSH still
  refuses passwords.

Other providers have similar options: a serial/VNC console and a rescue or recovery boot.

### 8.6 Close port 22 to the internet

From the repository root, run `./ubuntu/enable_ssh.sh --status` to inspect UFW,
local TCP/22 listeners, and Tailscale. Inactive UFW leaves public reachability
unknown. Use the two SSH login tests below to check access from each network.

With UFW active and a working tailnet SSH login, `./ubuntu/enable_ssh.sh --disable`
applies the rules below and reports any additional SSH allowances for review.
For recovery, `./ubuntu/enable_ssh.sh --enable` (or no arguments) restores the
unrestricted TCP/22 UFW allow rule.

Keep a working Tailscale SSH session (`ssh user@vps`) open while doing this, and run it **from**
that session:

```bash
sudo ufw allow in on tailscale0 to any port 22 proto tcp comment 'SSH via Tailscale'
sudo ufw delete allow 22/tcp           # removes both the v4 and v6 public rules
sudo ufw allow 41641/udp               # optional: lets Tailscale connect directly instead of via relays
sudo ufw status verbose           # 22/tcp only on tailscale0
```

The result should be:

```
22/tcp on tailscale0       ALLOW IN    Anywhere        # SSH via Tailscale
41641/udp                  ALLOW IN    Anywhere
22/tcp (v6) on tailscale0  ALLOW IN    Anywhere (v6)   # SSH via Tailscale
41641/udp (v6)             ALLOW IN    Anywhere (v6)
```

Verify:

```bash
# From a device NOT on the tailnet (or with Tailscale turned off):
ssh -o ConnectTimeout=5 user@<public-ip>    # should time out
# From a device on the tailnet:
ssh user@vps                                # should work
tailscale ping vps                          # "via <ip>:41641" = direct; "via DERP" = relayed
```

**Notes:**
- sshd still listens on `0.0.0.0:22`; ufw is what blocks it. That's fine. If you also want
  sshd itself to listen only on the tailnet address, set `ListenAddress 100.x.y.z` in the sshd
  drop-in. sshd then won't start if `tailscaled` isn't up yet at boot, so only do this
  with rescue access confirmed.
- fail2ban keeps running but will see almost nothing. That's expected. Exempt your
  tailnet so failed logins from your own devices can't ban them:
  `printf '[sshd]\nignoreip = 127.0.0.1/8 ::1 100.64.0.0/10 fd7a:115c:a1e0::/48\n' | sudo tee /etc/fail2ban/jail.d/91-tailscale.local && sudo systemctl try-reload-or-restart fail2ban`
- To open public SSH again temporarily (e.g. from the KVM console): `sudo ufw allow 22/tcp`.
- `ubuntu/vps_sec_check.sh --only access` checks this whole setup and raises a
  CRITICAL lockout risk if any part of the Tailscale path would fail after a reboot.

---

## Quick verification

`ubuntu/vps_sec_check.sh` checks everything in this document, and looks for
signs of a break-in, in one read-only report. Run it after any change and every
few weeks. The commands below check a few items by hand.

```bash
sudo sshd -T | grep -E 'passwordauth|permitroot|allowtcp|allowusers'
sudo ufw status verbose           # 22/tcp only on tailscale0
sudo fail2ban-client status sshd
sudo ss -tulpn
tailscale status
systemctl --failed
sudo auditctl -l | wc -l
sudo debsums -s
sysctl net.ipv4.conf.all.send_redirects net.ipv4.conf.all.log_martians
```
