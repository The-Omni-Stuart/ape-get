# ape-get

The Actually Portable Package Manager.

![Build status](https://github.com/The-Omni-Stuart/ape-get/actions/workflows/c-build.yml/badge.svg)
![License: GPL v3](https://img.shields.io/github/license/The-Omni-Stuart/ape-get)
![Latest release](https://img.shields.io/github/v/release/The-Omni-Stuart/ape-get?label=latest%20release&include_prereleases)

A command-line tool for managing GitHub, Gitea/Forgejo/Codeberg, GitLab, and rngit releases packaged as a Cosmopolitan Libc 'Actually Portable Executable'.

## Features

- **Search** for public repositories by name, across all configured providers
- **Install** the latest release of a repository
- **Update** installed releases if newer versions are available
- **Uninstall** installed release
- **List** all installed releases
- **Setup** so a shell finds `ape-get` as a command
- **Help** for usage guidance

Supported formats: appimage, ape, portable exe (incl. through wine)

---

## Quick Start

Download `ape-get.com` from the
[latest release](https://github.com/The-Omni-Stuart/ape-get/releases/latest).

On Linux and macOS:

```bash
chmod +x ape-get.com
./ape-get.com list
```

On Windows, run it from Command Prompt (`ape-get.com list`) or from PowerShell (`.\ape-get.com list`).
There is no `setup` there yet: the `.com` runs where it is.

The downloaded file works as it is, from wherever you downloaded it. To have
`ape-get` as a command, run `setup`: it installs a copy to `~/.local/bin/ape-get`
and adds that directory to your shell's profile only if the shell cannot already
find it. The downloaded file can then be deleted.

```bash
./ape-get.com setup
ape-get update ape-get
```

`setup` shows its plan and asks once — `--dry-run` writes no copy and touches
no profile, `-y` answers for you. `ape-get update ape-get` keeps the installed copy
current from then on, like any release ape-get manages; a copy you placed there
yourself is left alone, and ape-get running from a download says so and points at
`setup`.

---

## Supported commands

A repository is `owner/repo`, or `provider:owner/repo` to name one provider. `github`, `codeberg`, and `gitlab` are built in; `providers add` registers more. Experimental support for `rngit` repositories is also included.

| Command | Description |
| --- | --- |
| `search [name]` | Search for repositories by name |
| `install [owner/repo]` | Install the latest release of a repository |
| `install --version <tag> [owner/repo]` | Install a specific release |
| `uninstall [owner/repo]` | Uninstall a previously installed release |
| `update [owner/repo]` | Update an installed release if a newer version is available |
| `update` / `update --all` | Update every installed release; `upgrade` is an alias of `update` |
| `rollback [owner/repo]` | Restore the latest local backup |
| `lock` / `unlock [owner/repo]` | Keep updates away from a release |
| `list` | List all installed releases |
| `info [owner/repo]` | Show version, path, checksums, and backups |
| `providers ...` | List, add, update, remove, or recover providers |
| `doctor` | Diagnose state and platform issues, `--heal` applies fixes |
| `adopt [owner/repo]` | Adopt an existing Linux install |
| `setup` | Install ape-get where a shell finds it, and put that directory on PATH |
| `completions bash\|zsh` | Print a shell completion script |
| `help` | Show usage instructions |

Example repositories:

- github:keepassxreboot/keepassxc
- github:ip7z/7zip
- github:obsproject/obs-studio

---

## Advanced

### Prerequisites

- CMake 3.21+, Python 3.9+, and an unpacker: `unzip` or `bsdtar`
- Linux: `ar` and `ranlib` in `/usr/bin` — `toolchain/cosmo.cmake` pins that exact path
- macOS: Apple's Command Line Tools

Packaging additionally needs `xz`; the test gates `xdelta3`, `bash`, `gpg` and a free `127.0.0.1:18081`. The floors: CMake 3.21 for the C17 dialect, Python 3.9. Windows as a build host is not supported yet.

To see what a host is missing:

```bash
for t in cmake python3 unzip /usr/bin/ar /usr/bin/ranlib xz xdelta3 bash gpg; do
  command -v "$t" >/dev/null 2>&1 || echo "missing: $t"
done
```

#### The toolchain

The compiler is `cosmocc`, from [Cosmopolitan](https://github.com/jart/cosmopolitan). The downloaded archive is cached in `~/.cache/apeget`.

### Building

```bash
bash bin/build.sh
./build/ape-get.com help
```

This installs the pinned toolchain if it is missing, builds both
architectures, packages the three APEs and their `.xz` twins.

`build/SHA256SUMS.txt` lists every artefact with paths relative to the repo
root, so verify it from there: `sha256sum -c build/SHA256SUMS.txt`
(`shasum -a 256 -c` on macOS).

| Option                  | Effect                                                        |
| ----------------------- | ------------------------------------------------------------- |
| `--arch x86_64\|aarch64` | build one architecture only; packaging needs both              |
| `--test`                | then run `ctest` per architecture, and the scenario suite      |
| `--deps-only`           | install the toolchain and stop                                 |
| `--out <dir>`           | where the APEs land (default `build`)                          |
| `--version <ver>`       | version baked into the self manifest (default `2.0.0`)         |
| `--dry-run`             | print the plan, change nothing                                 |

### Building from sources

To build one architecture:

```bash
cmake -B build/x86_64 -DCMAKE_TOOLCHAIN_FILE=toolchain/cosmo.cmake -DAPEGET_ARCH=x86_64
cmake --build build/x86_64
```

This produces `build/x86_64/ape-get`, a per-architecture ELF. The full sequence `bin/build.sh` runs:

```bash
for a in x86_64 aarch64; do
  cmake -B build/$a -DCMAKE_TOOLCHAIN_FILE=toolchain/cosmo.cmake -DAPEGET_ARCH=$a
  cmake --build build/$a
done
bin/package.sh build/x86_64 build/aarch64 build/
```

This produces three portable binaries:

| File | Runs on | Size |
| --- | --- | --- |
| `ape-get.com` | everywhere (in theory) | ~1.5 MB |
| `ape-get-x86_64.com` | everywhere x86 (in theory) | < 1 MB |
| `ape-get-aarch64.com` | everywhere arm (in theory) | < 1 MB |

To remove the generated files:

```bash
rm -rf build
```

Neither the toolchain nor its cached archive lives under `build/`.

### Running the application

```bash
./build/ape-get.com [command] [options]
```

Example:

```bash
./build/ape-get.com list
```

### Running the tests

```bash
ctest --test-dir build/x86_64 --output-on-failure
python3 src/test/scenarios/run.py --bin ./build/x86_64/ape-get
```

`bash bin/build.sh --test` runs both gates after building.
