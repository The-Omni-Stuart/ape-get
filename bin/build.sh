#!/usr/bin/env bash
# One build entry point for Linux and macOS: both architectures, packaged
# APEs and the size gates. Host differences stay in the platform block.
#
#   bin/build.sh                  both arches, packaged APEs in build/
#   bin/build.sh --arch x86_64    one arch ELF at build/x86_64/ape-get
#   bin/build.sh --test           also run ctest and the scenario suite
#   bin/build.sh --deps-only      only install the pinned toolchain
#   bin/build.sh --dry-run        print the plan, change nothing
#
# The toolchain is Cosmopolitan (https://github.com/jart/cosmopolitan); the
# release this build is validated against is pinned by hash in toolchain/PIN
# and installed into $COSMO_DIR.
set -euo pipefail
cd "$(dirname "$0")/.."

die() { echo "$*" >&2; exit 1; }

usage() { # print this file's own header, so the two cannot disagree
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"
}

have() { command -v "$1" >/dev/null 2>&1; }

# ---- platform branching -----
case $(uname -s) in
Darwin)
  OS=darwin
  hash_check() { shasum -a 256 -c -; } # macOS ships shasum, not sha256sum
  hash_of() { shasum -a 256 "$@"; }
  ;;
Linux)
  OS=linux
  hash_check() { sha256sum -c -; }
  hash_of() { sha256sum "$@"; }
  ;;
*)
  die "This repo builds on Linux and macOS, not on $(uname -s).
toolchain/cosmo.cmake pins /usr/bin/ar and /usr/bin/ranlib, so there is no
native Windows build. Run the published .com, or build under WSL."
  ;;
esac
if [ "$OS" = darwin ]; then
  have shasum || die "missing dependency: shasum"
  have xcode-select && xcode-select -p >/dev/null ||
    die "Apple Command Line Tools not found; install them with: xcode-select --install"
else
  have sha256sum || die "missing dependency: sha256sum (GNU coreutils)"
fi
# One portable call for both hosts: nproc on Linux, hw.ncpu on macOS.
JOBS=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)

ARCHES="x86_64 aarch64"
OUT=build
VERSION=
TEST=0
DRY=0
DEPS_ONLY=0
while [ $# -gt 0 ]; do
  case $1 in
  --arch) [ $# -ge 2 ] || die "--arch needs a value"; ARCHES=$2; shift 2 ;;
  --arch=*) ARCHES=${1#*=}; shift ;;
  --out) [ $# -ge 2 ] || die "--out needs a value"; OUT=$2; shift 2 ;;
  --out=*) OUT=${1#*=}; shift ;;
  --version) [ $# -ge 2 ] || die "--version needs a value"; VERSION=$2; shift 2 ;;
  --version=*) VERSION=${1#*=}; shift ;;
  --test) TEST=1; shift ;;
  --deps-only) DEPS_ONLY=1; shift ;;
  --dry-run) DRY=1; shift ;;
  -h | --help) usage; exit 0 ;;
  *) die "unknown option: $1 (--help for usage)" ;;
  esac
done
for arch in $ARCHES; do
  case $arch in
  x86_64 | aarch64) ;;
  *) die "--arch must be x86_64 or aarch64, got '$arch'" ;;
  esac
done
# ---- pinned toolchain ----------------------------------------------------
pin() { awk -v k="$1:" '$1 == k { print $2 }' toolchain/PIN; }
URL=$(pin url)
SHA=$(pin sha256)
SIZE=$(pin size)
VER=$(pin version)
[ -n "$URL" ] && [ -n "$SHA" ] || die "toolchain/PIN carries no url/sha256"

COSMO_DIR=${COSMO_DIR:-$HOME/.local/lib/cosmopolitan}
CACHE=${XDG_CACHE_HOME:-$HOME/.cache}/apeget
ARCHIVE=$CACHE/cosmocc-$VER.zip
STAMP=$COSMO_DIR/.apeget-pin
export COSMO_DIR # package.sh and the toolchain file both read it

stamp_ok() { [ -x "$COSMO_DIR/bin/cosmocc" ] && [ "$(cat "$STAMP" 2>/dev/null)" = "$SHA" ]; }

# Checked before the download starts: a host missing dependencies should learn that now, not at the last step of a build.
PKG=1
[ "$ARCHES" = "x86_64 aarch64" ] || PKG=0
if [ "$PKG" = 1 ] && [ "$DEPS_ONLY" = 0 ]; then
  have xz || die "missing dependency: xz (bin/package.sh builds the .xz twins)"
fi
if [ "$DEPS_ONLY" = 0 ]; then
  have cmake || die "cmake 3.21+ is required"
  have python3 || die "python3 is required (CMakeLists.txt embeds the CA bundle with it)"
fi
if ! stamp_ok; then
  if have unzip; then UNPACKER=unzip
  elif have bsdtar; then UNPACKER=bsdtar
  else die "missing dependency: an archive unpacker, unzip or bsdtar"
  fi
fi

run() { echo "+ $*"; [ "$DRY" = 1 ] || "$@"; }


# The stamp is the only proof this tree matches the PIN.
if stamp_ok; then
  echo "toolchain ready (cosmocc $VER): $COSMO_DIR"
elif [ "$DRY" = 1 ]; then
  echo "+ would fetch $URL"
  echo "+ verify against $SHA, unpack into $COSMO_DIR"
else
  have curl || die "curl is required to fetch the toolchain (or install cosmocc $VER yourself and set COSMO_DIR)"

  mkdir -p "$CACHE"
  # A cached archive is reused only once it hashes right, so a truncated
  # download can never be unpacked.
  if [ -f "$ARCHIVE" ] && printf '%s  %s\n' "$SHA" "$ARCHIVE" | hash_check >/dev/null 2>&1; then
    echo "toolchain archive verified from cache: $ARCHIVE"
  else
    echo "fetching cosmocc $VER ($((SIZE / 1048576)) MB) ..."
    curl -fL --retry 3 --progress-bar "$URL" -o "$ARCHIVE.part"
    printf '%s  %s\n' "$SHA" "$ARCHIVE.part" | hash_check
    mv -f "$ARCHIVE.part" "$ARCHIVE"
  fi

  fresh="$COSMO_DIR.fresh"
  rm -rf "$fresh"
  mkdir -p "$fresh"
  echo "unpacking with $UNPACKER ..."
  if [ "$UNPACKER" = unzip ]; then
    unzip -q "$ARCHIVE" -d "$fresh"
  else
    bsdtar -xf "$ARCHIVE" -C "$fresh"
  fi

  # One gate for every unpacker: count what the archive declares against what landed.
  want=$(python3 -c 'import sys, zipfile; print(sum(1 for i in zipfile.ZipFile(sys.argv[1]).infolist() if (i.external_attr >> 16 & 0xF000) == 0xA000))' "$ARCHIVE")
  got=$(find "$fresh" -type l | wc -l)
  [ "$got" -eq "$want" ] ||
    die "unpacked toolchain is wrong: $UNPACKER restored $got of $want symlinks"
  [ -x "$fresh/bin/cosmocc" ] && [ -x "$fresh/bin/apelink" ] ||
    die "unpacked toolchain is wrong: cosmocc or apelink is not executable"

  printf '%s\n' "$SHA" >"$fresh/.apeget-pin"
  if [ -d "$COSMO_DIR" ]; then
    mv -f "$COSMO_DIR" "$COSMO_DIR.stale"
    mv "$fresh" "$COSMO_DIR"
    rm -rf "$COSMO_DIR.stale"
  else
    mkdir -p "$(dirname "$COSMO_DIR")"
    mv "$fresh" "$COSMO_DIR"
  fi
  echo "toolchain installed: $COSMO_DIR"
fi

if [ "$DEPS_ONLY" = 1 ]; then
  echo "cosmocc $VER is ready at $COSMO_DIR"
  exit 0
fi

# ---- build ---------------------------------------------------------------
if [ -n "$VERSION" ]; then
  VARGS=(-DAPEGET_VERSION="$VERSION")
else
  VARGS=(-UAPEGET_VERSION)
fi
for arch in $ARCHES; do
  run cmake -S . -B "build/$arch" \
    -DCMAKE_TOOLCHAIN_FILE="$PWD/toolchain/cosmo.cmake" \
    -DCOSMO_DIR="$COSMO_DIR" -DAPEGET_ARCH="$arch" ${VARGS+"${VARGS[@]}"}
  run cmake --build "build/$arch" -j"$JOBS"
done

FIRST_ARCH=$(echo "$ARCHES" | awk '{print $1}')

if [ "$TEST" = 1 ]; then
  for tool in xdelta3 gpg bash; do
    have "$tool" || echo "warning: $tool not found; some ctest gates and scenario cases need it" >&2
  done
  if have wine || have wine64; then
    echo "warning: wine detected; the compat/no-wine scenario will fail here, by design" >&2
  fi
  for arch in $ARCHES; do
    run ctest --test-dir "build/$arch" --output-on-failure
  done
  echo "note: the scenario suite needs outbound network and a free 127.0.0.1:18081"
  run python3 src/test/scenarios/run.py --bin "build/$FIRST_ARCH/ape-get"
fi

if [ "$PKG" = 0 ]; then
  echo
  echo "built: build/$FIRST_ARCH/ape-get (per-arch ELF)"
  echo "package it with both arches: bin/build.sh"
  exit 0
fi

run bash bin/package.sh build/x86_64 build/aarch64 "$OUT"

if [ "$DRY" = 0 ]; then
  set --
  for f in "$OUT/ape-get.com" "$OUT/ape-get-x86_64.com" "$OUT/ape-get-aarch64.com"; do
    [ -f "$f" ] && set -- "$@" "$f"
    [ -f "$f.xz" ] && set -- "$@" "$f.xz"
  done
  hash_of "$@" >"$OUT/SHA256SUMS.txt"
  entry="$OUT/ape-get.com"
  if [ "$OS" = darwin ]; then
    cat >"$OUT/ape-get" << 'LAUNCHER'
#!/bin/sh
exec /bin/sh "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/ape-get.com" "$@"
LAUNCHER
    chmod +x "$OUT/ape-get"
    entry="$OUT/ape-get"
  fi
  APEGET_NO_SELF=1 "$entry" help >/dev/null
  echo
  echo "built successfully. Run: $PWD/$entry"
fi
