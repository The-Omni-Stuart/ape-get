#!/usr/bin/env bash
set -euo pipefail

die() { printf '%s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
need() { have "$1" || die "Missing dependency: $1"; }
usage() {
  cat <<'USAGE'
Usage: bin/build.sh [options]

Build both architectures and package portable APEs on Linux or macOS.
  --arch x86_64|aarch64   Build only one architecture (ELF, no packaging).
  --out DIR             Package output directory (default: build).
  --version VERSION     Set the version reported by the binary.
  --test                Build host test targets and run CTest and CLI scenarios.
  --deps-only           Install the pinned toolchain without building.
  --dry-run             Print the plan without changing files.
  -h, --help            Show this help.

COSMO_DIR overrides the versioned toolchain directory in the apeget cache.
Relative paths are resolved from the repository root.
USAGE
}

arch=
out=
version=
test_build=0
dry_run=0
deps_only=0
while [ "$#" -gt 0 ]; do
  case $1 in
    --arch|--out|--version)
      [ "$#" -ge 2 ] || die "$1 needs a value"
      case $2 in ''|--*) die "$1 needs a value" ;; esac
      flag=$1 value=$2
      shift 2 ;;
    --arch=*|--out=*|--version=*)
      flag=${1%%=*} value=${1#*=}
      [ -n "$value" ] || die "$flag needs a value"
      shift ;;
    --test) test_build=1; shift; continue ;;
    --deps-only) deps_only=1; shift; continue ;;
    --dry-run) dry_run=1; shift; continue ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1 (see --help)" ;;
  esac
  case $flag in
    --arch)
      case $value in x86_64|aarch64) arch=$value ;; *) die "Unsupported architecture: $value" ;; esac ;;
    --out) out=$value ;;
    --version) version=$value ;;
  esac
done

if [ "$deps_only" = 1 ]; then
  [ -z "$arch$out$version" ] && [ "$test_build" = 0 ] || die "--deps-only cannot be combined with build options"
fi
[ -z "$out" ] || [ -z "$arch" ] || die "--out requires packaging both architectures"
cd "$(dirname "$0")/.."

host_os=$(uname -s)
case $host_os in
  Darwin) hash_cmd=(shasum -a 256) ;;
  Linux) hash_cmd=(sha256sum) ;;
  *) die "Build on Linux or macOS. On Windows, use WSL or the published APE." ;;
esac
need "${hash_cmd[0]}"

package_output_path() {
  python3 - "$1" <<'PY'
from pathlib import Path
import sys

out = Path(sys.argv[1]).resolve()
ancestors = (out, *out.parents)
for arch in ("x86_64", "aarch64"):
    tree = Path("build", arch).resolve()
    # Path equality catches missing paths. File identity catches alternate
    # spellings of existing directories on case-insensitive filesystems.
    if tree in ancestors or (tree.exists() and any(
        path.exists() and path.samefile(tree) for path in ancestors
    )):
        sys.exit(f"Package output cannot be inside the {arch} build directory: {out}")
print(out)
PY
}

if [ "$deps_only" = 0 ]; then
  need cmake
  need python3
  if [ "$host_os" = Darwin ]; then
    xcode-select -p >/dev/null 2>&1 || die "Install Apple Command Line Tools with xcode-select --install"
  fi
  if [ -z "$arch" ]; then
    need xz
    out=$(package_output_path "${out:-build}")
  fi
  if [ "$test_build" = 1 ]; then
    need ctest
    need gpg
    need xdelta3
    case $(uname -m) in
      x86_64|amd64) host_arch=x86_64 ;;
      arm64|aarch64) host_arch=aarch64 ;;
      *) die "Unsupported host architecture for tests: $(uname -m)" ;;
    esac
    [ -z "$arch" ] || [ "$arch" = "$host_arch" ] || die "--test requires $host_arch on this host"
  fi
fi

pin() { awk -v key="$1:" '$1 == key { print $2 }' toolchain/PIN; }
url=$(pin url)
sha=$(pin sha256)
release=$(pin version)
[[ -n "$url" && "$sha" =~ ^[0-9a-f]{64}$ && "$release" =~ ^[0-9a-zA-Z._-]+$ ]] || die "Invalid toolchain/PIN"
cache=${XDG_CACHE_HOME:-$HOME/.cache}/apeget
archive=$cache/cosmocc-$release-$sha.zip
COSMO_DIR=${COSMO_DIR:-$cache/cosmocc-$release-${sha:0:12}}
case $COSMO_DIR in /*) ;; *) COSMO_DIR=$PWD/$COSMO_DIR ;; esac
export COSMO_DIR

run() { printf '+ '; printf '%q ' "$@"; printf '\n'; [ "$dry_run" = 1 ] || "$@"; }
verified_archive() { printf '%s  %s\n' "$sha" "$1" | "${hash_cmd[@]}" -c -; }
toolchain_ready() {
  [ -x "$COSMO_DIR/bin/cosmocc" ] && [ -x "$COSMO_DIR/bin/apelink" ] &&
    [ "$(cat "$COSMO_DIR/.apeget-pin" 2>/dev/null)" = "$sha" ]
}

install_toolchain() (
  need unzip
  need python3
  mkdir -p "$cache" "$(dirname "$COSMO_DIR")"
  lock=$COSMO_DIR.lock
  mkdir "$lock" || die "Cannot obtain toolchain install lock: $lock"
  stage= download=
  cleanup() {
    if [ -n "$download" ]; then rm -f "$download"; fi
    if [ -n "$stage" ]; then rm -rf "$stage"; fi
    rmdir "$lock"
  }
  trap cleanup EXIT
  trap 'exit 1' HUP INT TERM
  if toolchain_ready; then exit 0; fi
  [ ! -e "$COSMO_DIR" ] && [ ! -L "$COSMO_DIR" ] ||
    die "Refusing to replace existing toolchain directory: $COSMO_DIR (choose a new COSMO_DIR)"

  if [ -f "$archive" ] && verified_archive "$archive" >/dev/null 2>&1; then
    printf 'Using verified archive %s\n' "$archive"
  else
    need curl
    download=$(mktemp "$cache/cosmocc-$release.XXXXXX")
    curl -fL --retry 3 --progress-bar "$url" -o "$download"
    verified_archive "$download"
    mv -f "$download" "$archive"
    download=
  fi
  stage=$(mktemp -d "$COSMO_DIR.XXXXXX")
  unzip -q "$archive" -d "$stage"
  # The compiler drivers include symlinks, so check that unzip restored them.
  expected=$(python3 -c 'import sys, zipfile; print(sum((i.external_attr >> 16 & 0xF000) == 0xA000 for i in zipfile.ZipFile(sys.argv[1]).infolist()))' "$archive")
  actual=$(find "$stage" -type l | wc -l)
  [ "$expected" -eq "$actual" ] || die "Toolchain archive restored $actual of $expected symlinks"
  [ -x "$stage/bin/cosmocc" ] && [ -x "$stage/bin/apelink" ] || die "Toolchain executables missing after unpacking"
  printf '%s\n' "$sha" > "$stage/.apeget-pin"
  mv "$stage" "$COSMO_DIR"
  stage=
  printf 'Installed Cosmopolitan %s at %s\n' "$release" "$COSMO_DIR"
)

if toolchain_ready; then
  printf 'Using Cosmopolitan %s at %s\n' "$release" "$COSMO_DIR"
elif [ "$dry_run" = 1 ]; then
  printf '+ verify cached archive or fetch %s, then install into %s\n' "$url" "$COSMO_DIR"
else
  install_toolchain
fi
[ "$deps_only" = 0 ] || exit 0

version_arg=-UAPEGET_VERSION
if [ -n "$version" ]; then version_arg=-DAPEGET_VERSION=$version; fi
jobs=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)
for target_arch in ${arch:-x86_64 aarch64}; do
  run cmake -S . -B "build/$target_arch" \
    -DCMAKE_TOOLCHAIN_FILE="$PWD/toolchain/cosmo.cmake" \
    -DCOSMO_DIR="$COSMO_DIR" -DAPEGET_ARCH="$target_arch" "$version_arg"
  if [ "$test_build" = 1 ] && [ "$target_arch" = "$host_arch" ]; then
    run cmake --build "build/$target_arch" --parallel "$jobs"
  else
    run cmake --build "build/$target_arch" --parallel "$jobs" --target ape-get
  fi
done

if [ -z "$arch" ]; then
  # Recheck after CMake creates the build trees, so aliases that did not
  # exist at preflight are detected before publishing any artifacts.
  out=$(package_output_path "$out")
  for name in SHA256SUMS.txt ape-get; do
    entry=$out/$name
    if [ -L "$entry" ] || { [ -e "$entry" ] && [ ! -f "$entry" ]; }; then
      die "Package output is not a regular file: $entry"
    fi
  done
  run "$BASH" bin/package.sh build/x86_64 build/aarch64 "$out"
  if [ "$dry_run" = 0 ]; then
    (
      cd "$out"
      files=(ape-get.com ape-get-x86_64.com ape-get-aarch64.com)
      for f in "${files[@]}"; do if [ -f "$f.xz" ]; then files+=("$f.xz"); fi; done
      "${hash_cmd[@]}" "${files[@]}" > SHA256SUMS.txt
    )
    entry=$out/ape-get.com
    if [ "$host_os" = Darwin ]; then
      entry=$out/ape-get
      cat > "$entry" <<'LAUNCHER'
#!/bin/sh
exec /bin/sh "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/ape-get.com" "$@"
LAUNCHER
      chmod +x "$entry"
    fi
    APEGET_NO_SELF=1 "$entry" help >/dev/null
    printf 'Packaged binaries in %s. Run %s help\n' "$out" "$entry"
  fi
fi

if [ "$test_build" = 1 ]; then
  tree=build/$host_arch
  scenario_bin=$tree/ape-get
  if [ "$host_os" = Darwin ]; then scenario_bin=$tree/run/ape-get; fi
  test_result=0
  run ctest --test-dir "$tree" --output-on-failure || test_result=1
  run python3 -u src/test/scenarios/run.py --bin "$scenario_bin" || test_result=1
  exit "$test_result"
fi
