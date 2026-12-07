# Set up a VPS

One script takes a brand-new Ubuntu server from your provider's password to finished. Run it on **your own computer**, with the server's address:

```bash
python3 ubuntu/new_vps.py ADDRESS
```

(On Windows, `python`.) It asks its questions first, then works for 30 to 45 minutes. **If it stops, fix what it says and run it again.** `--help` lists its options.

![new_vps.py on your computer takes eight steps, each of which runs a script on the server.](vps-map.svg)

Then, to host websites on the server, use [vpsman](https://github.com/sytelus/vpsman).

## If you can't log in

Once set up, the server takes ssh only over [Tailscale](https://tailscale.com), a private network of your own devices. It watches that this works, and mends what it can:

| Trouble | What happens |
|---|---|
| Tailscale fails on the server | After 10 minutes, ssh opens to the internet, for your ssh key only: `ssh vps-rescue`. It closes again once Tailscale works. |
| New ssh or firewall settings keep you out | The server restores the old ones after 10 minutes, or when it restarts |
| An error in ssh's settings | ssh runs with the last ones that worked |

The rest is yours to mend:

| Trouble | What to do |
|---|---|
| Tailscale fails on your computer | Turn it on there, or use another of your devices |
| Access rules at Tailscale keep you out | Undo them in [its admin console](https://login.tailscale.com/admin/acls) |
| Anything else, or you lost your ssh key | Log in at your provider's web console, with your account's password. `sudo ufw allow 22/tcp` opens ssh. |
| You have no password either | Start the server in your provider's rescue mode, mount its disk, and set `ENABLED=no` in `etc/ufw/ufw.conf` there, which turns off the firewall |

Four things make that unlikely to be needed. Do them once:

- Keep a copy of your ssh key.
- Set a password for your account on the server: `sudo passwd you`. ssh never accepts it.
- [Turn off key expiry](https://login.tailscale.com/admin/machines) for the server at Tailscale.
- Turn on two-factor sign-in at Tailscale and at your provider. Those accounts are keys to the server too.

On the server, `sudo python3 ubuntu/vps_ssh_guard.py status` says how things are.

## Later

On the server, in `~/GitHubSrc/pcprep`:

| To | Run |
|---|---|
| check for break-ins and weak spots | `bash ubuntu/vps_sec_check.sh` |
| update pcprep and set up everything again | `git pull`, then `bash ubuntu/prepare_new_vps.sh` |
| only harden it again | `sudo bash ubuntu/vps_harden.sh` |
| open or close ssh to the internet | `sudo bash ubuntu/enable_ssh.sh --enable` or `--disable` |
| add an account | `sudo bash ubuntu/add_vps_users.sh NAME` |
| work on private GitHub repositories | `bash ubuntu/vps_setup_git.sh` |
| connect a Cloudflare tunnel without vpsman | `sudo bash ubuntu/vps_tunnel.sh` |
| see what changed in `/etc` | `sudo git -C /etc log -p` |
| see load and memory over time | `sar`, or Cockpit at `https://vps:9090` |

The security check flags service files that no package installed, except those of vpsman and pcprep. Once you know that the rest are yours, `sudo bash ubuntu/vps_sec_check.sh --trust-units` stops that.

## What hardening does

| Area | What | Why |
|---|---|---|
| ssh | Keys only. No root, no password, no agent or X11 forwarding. Only the accounts that pcprep made, yours included. | Passwords get guessed all day long |
| Firewall | Nothing may come in, except ssh over Tailscale | |
| fail2ban | An address with 10 failed logins is banned for an hour. Never one of your Tailscale devices. | |
| Updates | Security updates every day, for Ubuntu and for Tailscale, Node, cloudflared, Caddy and mise. Restarts at 03:30 when one needs it. | Old software is the usual way in |
| Services | Modem, desktop disk and firmware services are off | A server does not use them |
| Kernel | Safer network and memory settings | |
| Records | `auditd` notes who changes accounts, sudo, ssh and startup files: `sudo ausearch -k sudoers -i`. `debsums` checks program files each week. | To find out what happened |
| Provider's login | Disabled, its files kept | |

It keeps port forwarding, which VS Code needs, and prints what it does and why it skips anything. Before it changes a file, it copies it to `/root/vps_setup_backup_*`, with instructions to put it back.

To choose differently, set these before `sudo --preserve-env=NAME bash ubuntu/vps_harden.sh`, or before `prepare_new_vps.sh`:

| Variable | Effect |
|---|---|
| `AUTO_REBOOT=0` | Never restarts by itself |
| `AUTO_REBOOT_TIME=04:00` | Restarts at this time instead |
| `SSH_ACCESS_MODE=preserve` | Leaves the firewall as it is. `tailscale` insists that ssh is closed to the internet. `direct` turns the firewall on, and keeps its rules for ssh, or on a new server lets ssh in from anywhere. Normally hardening looks at how you reach the server, and decides. |
| `SSH_PORT=2222` | With `direct`, moves ssh to this port |
| `SSH_ALLOWED_USER=you` | Names the administrator, if not whoever runs it |
| `VPS_KEEP_UNITS="udisks2.service"` | Keeps these services |
| `RECIDIVE=1` | Bans repeat offenders from everything for a week |

## What it installs

The [usual tools](UBUNTU.md#set-up-a-workstation-or-wsl), without those for a desktop or graphics card, and for a server:

| Tool | Notes |
|---|---|
| cloudflared | Cloudflare's tunnel. Connect it with `vpsman setup` or `vps_tunnel.sh`. Cloudflare's own `cloudflared service install <token>` leaves the token in the server's logs. |
| Caddy | A web server, always running. It serves nothing until you put a file in `/etc/caddy/sites` and run `sudo systemctl reload caddy`. |
| Cockpit | The server in a web page, reachable over Tailscale |
| sysstat, etckeeper | Load over time, and a history of `/etc` |

Swap gets as much disk as there is memory, at most 2 GB and a tenth of the free space. Logs get 2% of the disk, at most 1 GB.

## Check from outside

From a computer that is not on your Tailscale network, this checks that a site works and that its server's own ports are closed:

```bash
python3 ubuntu/vps_audit.py external www.example.com --origin 192.0.2.10 --port 22 --port 80 --port 443
```
