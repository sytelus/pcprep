# Ubuntu and WSL

`ubuntu/` sets up a workstation or WSL, and [a VPS](VPS.md), and has many standalone
helpers. They support Ubuntu 24.04 and 26.04 on amd64 and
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
| `INSTALL_SERVER_PACKAGES` | `0` (VPS `1`) | `1` installs cloudflared, Caddy, Cockpit, sysstat history collection and etckeeper. See [what a VPS gets](VPS.md#what-it-installs). |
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
