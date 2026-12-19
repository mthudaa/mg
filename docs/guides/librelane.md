# LibreLane

MG uses LibreLane through its official Docker workflow. A small Python CLI,
installed in its own virtual environment, launches the EDA tools inside the
LibreLane image. `./install.sh` installs it on any Linux distribution as the
optional `librelane` stage. If the stage fails, you get a warning and MG
stays usable.

```bash
./install.sh --stage librelane          # install or refresh (idempotent)
./install.sh --stage librelane --yes    # also install Docker Engine / OS packages (sudo)
./install.sh --check --stage librelane  # report only; changes nothing
./install.sh --deps                     # print the OS commands for this distribution
```

| Variable | Default | Effect |
| :--- | :--- | :--- |
| `MG_LIBRELANE_VERSION` | `3.0.17` | CLI version installed with pip |
| `MG_LIBRELANE_VENV` | `~/.venvs/librelane-<version>` | CLI virtual environment |
| `MG_LIBRELANE_SKIP` | `0` | `1` skips the stage in the default run |
| `MG_LIBRELANE_SMOKE` | `1` | `0` skips the smoke test |
| `MG_LIBRELANE_SMOKE_TIMEOUT` | `1800` | seconds before a hung smoke test is stopped and reported FAIL |
| `MG_LIBRELANE_TRANSPORT` | auto | `image` or `native`, used by MG's integration runner |

## Prerequisites

The LibreLane Linux guide requires:

- Docker 25.0.5 or newer
- Git 2.35 or newer
- Python 3.10 or newer, with pip, venv and Tkinter

The CLI venv may use any Python 3.10 or newer, including 3.13 and 3.14. MG's
own `.venv` stays within its supported range.

Docker Engine is installed only when you pass `--yes`. Without it, the stage
prints the exact command for your distribution:

| Distribution (from `/etc/os-release`) | Docker Engine source |
| :--- | :--- |
| Ubuntu and derivatives (`UBUNTU_CODENAME`: Mint, Pop!_OS, …) | Docker apt repository, `linux/ubuntu` |
| Debian bullseye, bookworm, trixie | Docker apt repository, `linux/debian` |
| Other Debian derivatives | the distribution's `docker.io` |
| Fedora | `docker-ce.repo`, `linux/fedora` |
| RHEL, Rocky, AlmaLinux / CentOS Stream | `docker-ce.repo`, `linux/rhel` / `linux/centos` |
| Arch, Manjaro | `pacman -S docker` |
| openSUSE | `zypper install docker` |
| anything else | <https://docs.docker.com/engine/install/> |

Every command ends with `systemctl enable --now docker`. Once it finishes, the
stage checks the server version against 25.0.5.

## Steps of the stage

1. Check Docker (server version and socket access), Git, Python and Tkinter.
2. Create `~/.venvs/librelane-3.0.17` and run `pip install librelane==3.0.17`.
   This step is skipped when that venv already reports the version.
3. Link `~/.local/bin/librelane` to the venv. An existing file there is replaced
   only if it is a symlink into a `librelane-*` venv. `~/.mg/activate.sh` adds
   `~/.local/bin` to `PATH`.
4. Pull the image MG pins by digest, the same one `mg.integrate.LIBRELANE_IMAGE`
   names. Before pulling, it warns if the Docker root has less than 15 GB free.
5. Run `librelane --docker-no-tty --dockerized --smoke-test`. It passes only if
   the log contains `Smoke test passed`. Logs go to
   `${MG_OUT:-~/mg}/librelane/smoke-<time>.log`.

`--uninstall` removes only the symlink. The venv and the image are large and
are kept.

## The docker group

If `docker info` reports *permission denied*, add yourself to the `docker` group,
then log out and back in:

```bash
sudo usermod -aG docker "$USER"
```

Membership in this group gives root-equivalent control of the host, so add
only trusted users. The installer never changes it for you.

## How MG runs LibreLane

`mg.integrate.run_librelane`, which `macro harden` and integration runs use,
calls LibreLane directly on the host only when the host can run the flow, that
is, when `librelane` and both `yosys` and `openroad` are on `PATH`.

A `librelane` that is only the Docker launcher, which is what this stage
installs, is not used directly. MG then runs its digest-pinned image, with
the repository and PDK mounted read-only, `--network none`, and a writable run
directory. `MG_LIBRELANE_TRANSPORT=native` or `=image` forces one path.

To run a design yourself with the CLI:

```bash
librelane --dockerized /path/to/design/config.yaml
librelane --docker-no-tty --dockerized /path/to/config.yaml   # scripts/CI: keep this order
```

## Troubleshooting

- **`librelane: command not found`**: open a new shell so `~/.mg/activate.sh`
  runs, or `export PATH="$HOME/.local/bin:$PATH"`.
- **Docker socket permission denied**: see the docker group section above.
- **TTY error in scripts**: use `--docker-no-tty --dockerized`, in that order.
- **Low disk space**: the image takes about 7.4 GB, and the PDK cache is
  stored separately. Check with `docker system df` and `df -h`.
- **Podman instead of Docker**: works if `docker info` succeeds through the
  emulation layer, and the stage reports it as a warning. LibreLane documents
  Docker.

The 3.0.16 → 3.0.17 pin move happened on 2026-12-06. The macro-integration
results recorded in `macros.md` and `sky130.md` were measured on 3.0.16 and
are pending re-qualification on 3.0.17.
