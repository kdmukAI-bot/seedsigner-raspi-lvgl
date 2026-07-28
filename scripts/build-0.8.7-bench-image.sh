#!/bin/bash
# =============================================================================
# build-0.8.7-bench-image.sh
#
# Build the v0.8.7 camera-pipeline benchmark image: one flashable card that boots
# on both the Pi Zero (pi0 bucket, ARM11) and the Pi Zero 2 W (pi02w bucket,
# A53), running the instrumented v0.8.7 app so the "without PR#114" arm of
# docs/qr-scan-camera-perf-benchmark-todo.md can be collected.
#
# The two per-board images are compiled separately -- they are different
# architectures and share nothing but the app tree -- and then assembled into a
# single image whose config.txt routes each Pi model to its own os_prefix
# subdirectory. Only the board's own kernel is ever read, so RAM use matches a
# single-board image; the other bucket costs card space, not memory.
#
# INPUTS (both are git worktrees, so neither repo's working tree is touched)
#   APP_TREE  seedsigner @ branch bench/0.8.7-instrumented (v0.8.7 + instrumentation)
#   OS_TREE   seedsigner-os @ tag v0.8.7
#
# The app is staged into the OS tree's rootfs overlay and built with
# --skip-repo, so the image contains exactly the local instrumented tree -- no
# clone, no network, and no need to push a branch anywhere.
#
# USAGE
#   scripts/build-0.8.7-bench-image.sh              # stage, build both, combine
#   scripts/build-0.8.7-bench-image.sh stage        # refresh the app overlay only
#   scripts/build-0.8.7-bench-image.sh build pi0    # one board
#   scripts/build-0.8.7-bench-image.sh combine      # assemble already-built images
# =============================================================================

set -o errexit -o nounset -o pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

APP_TREE="${APP_TREE:-${REPO_ROOT}/.tmp/ss-0.8.7-bench}"
OS_TREE="${OS_TREE:-${REPO_ROOT}/.tmp/ss-os-0.8.7-bench}"

# Middle field of seedsigner_os.<version>.<board>.img. Names the arm of the
# benchmark rather than a branch, because --skip-repo means no branch was cloned.
VERSION="${VERSION:-0.8.7-bench}"
BOARDS_TO_BUILD="${BOARDS_TO_BUILD:-pi0 pi02w}"

# The combine script is maintained on the seedsigner-os multiboard branch; it is
# a standalone assembly pass over already-built images, so it is copied in
# rather than requiring this build to sit on that branch.
COMBINE_SRC="${COMBINE_SRC:-/home/kdmukai/dev/seedsigner-os/opt/combine-multiboard.sh}"

log() { echo "[bench-image] $*"; }
die() { echo "[bench-image] ERROR: $*" >&2; exit 1; }


# --- 1. stage the instrumented app into the OS rootfs overlay ----------------
# Mirrors what build.sh's download_app_repo() strips after cloning. The rootfs is
# embedded in the kernel (CONFIG_INITRAMFS_SOURCE), so everything left here is
# resident in RAM on a 512MB board -- the trimming is not cosmetic.
#
# The translations submodule is deliberately not staged: the harness renders with
# OpenSans/Inconsolata out of src/seedsigner/resources/fonts, gettext falls back
# to the msgid when no catalog is bound, and leaving it out keeps both the
# initramfs and the build smaller.
stage_app() {
  [[ -d "$APP_TREE/src/seedsigner" ]] || die "app tree not found: $APP_TREE"
  [[ -d "$OS_TREE/opt" ]] || die "os tree not found: $OS_TREE"

  local overlay="${OS_TREE}/opt/rootfs-overlay/opt"
  log "staging app tree -> ${overlay}"

  rm -rf "$overlay"
  mkdir -p "$overlay"

  tar -C "$APP_TREE" -cf - \
    --exclude='.git' \
    --exclude='.github' \
    --exclude='docker' \
    --exclude='docs' \
    --exclude='enclosures' \
    --exclude='l10n' \
    --exclude='seedsigner-screenshots' \
    --exclude='tests' \
    --exclude='tools' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='seedsigner-translations' \
    . | tar -C "$overlay" -xf -

  rm -f "$overlay"/{docker-compose.yml,LICENSE.md,MANIFEST.in,pyproject.toml,README.md} \
        "$overlay"/{requirements-raspi.txt,requirements.txt,seedsigner_pubkey.gpg} \
        "$overlay"/setup.* 2>/dev/null || true

  [[ -f "$overlay/src/bench.py" ]] || die "bench.py missing from staged overlay"
  [[ -f "$overlay/src/seedsigner/models/bench_stats.py" ]] || die "bench_stats.py missing"

  # Boot into the benchmark harness rather than the app: a release image has no
  # console or shell, and the app's scan flow ends as soon as a payload finishes
  # reassembling, so it can neither hold a fixed measurement window nor report one.
  cat > "${OS_TREE}/opt/rootfs-overlay/start.sh" <<'EOF'
#!/bin/sh

cd /opt/src/

/usr/bin/python3 bench.py &
EOF
  chmod 0755 "${OS_TREE}/opt/rootfs-overlay/start.sh"

  log "staged $(du -sh "$overlay" | cut -f1) of app tree; start.sh -> bench.py"
}


# --- 2. per-board Buildroot builds -------------------------------------------
# Each board is its own container run. Buildroot's download cache lives under
# opt/buildroot/dl, which is bind-mounted, so sources are fetched once for both.
# -T: no pseudo-TTY, so this drives correctly from a script or a log pipe.
compose_run() {
  ( cd "$OS_TREE" && docker compose run --rm -T "$@" )
}

build_container() {
  log "building the Buildroot container image"
  ( cd "$OS_TREE" && docker compose build )
}

write_compose_override() {
  # /output is where build.sh puts the Buildroot tree. The stock compose file
  # leaves it inside the container, which makes every run start from nothing and
  # buries a ~20GB tree in Docker's storage; binding it to the worktree keeps it
  # inspectable and off the overlay.
  cat > "${OS_TREE}/docker-compose.override.yml" <<'EOF'
services:
  build-images:
    volumes:
      - ./output:/output
EOF
  mkdir -p "${OS_TREE}/output" "${OS_TREE}/images"

  # build.sh clears the build directory by removing it, which fails on a bind
  # mount: the contents go but the mount point itself cannot be unlinked, and the
  # script runs under `set -e`. Clearing the contents instead is equivalent for
  # Buildroot and leaves the mount intact. Nothing about the produced image
  # changes -- only where the build tree lives.
  python3 - "$OS_TREE" <<'PY'
import sys, pathlib
p = pathlib.Path(sys.argv[1]) / "opt" / "build.sh"
src = p.read_text()
old = '    # remove previous build dir\n    rm -rf "${build_dir}"\n    mkdir -p "${build_dir}"\n'
new = ('    # clear previous build dir contents; the dir itself may be a bind mount\n'
       '    mkdir -p "${build_dir}"\n'
       '    find "${build_dir}" -mindepth 1 -maxdepth 1 -exec rm -rf {} +\n')
if new in src:
    print("[bench-image] build.sh already patched for bind-mounted output")
elif old in src:
    p.write_text(src.replace(old, new))
    print("[bench-image] patched build.sh clean step for bind-mounted output")
else:
    sys.exit("[bench-image] ERROR: build.sh clean step not found; refusing to guess")
PY
}

build_board() {
  local board="$1"
  log "building ${board} (this takes hours on a cold tree)"
  # Args after the service name replace the compose `command`, and the image's
  # ENTRYPOINT is build.sh, so these are build.sh's own flags.
  compose_run build-images "--${board}" --skip-repo "--app-branch=${VERSION}"
  local img="${OS_TREE}/images/seedsigner_os.${VERSION}.${board}.img"
  [[ -f "$img" ]] || die "build finished but ${img} is missing"
  log "built $(basename "$img") ($(du -h "$img" | cut -f1))"
}


# --- 3. assemble the two buckets into one card -------------------------------
# Run inside the build container: the assembly needs mtools, fdisk and
# dosfstools, which the Dockerfile installs and a typical host does not have.
combine() {
  [[ -f "$COMBINE_SRC" ]] || die "combine script not found: $COMBINE_SRC"
  cp "$COMBINE_SRC" "${OS_TREE}/opt/combine-multiboard.sh"
  chmod 0755 "${OS_TREE}/opt/combine-multiboard.sh"

  log "combining [${BOARDS_TO_BUILD}] into one image"
  compose_run --entrypoint bash build-images -c \
    "cd /opt && MULTIBOARD_BOARDS='${BOARDS_TO_BUILD}' VERSION='${VERSION}' ./combine-multiboard.sh"

  local out="${OS_TREE}/images/seedsigner_os.${VERSION}.multiboard.img"
  [[ -f "$out" ]] || die "combine finished but ${out} is missing"
  log "MULTIBOARD IMAGE: ${out} ($(du -h "$out" | cut -f1))"
  sha256sum "$out"
}


# --- main --------------------------------------------------------------------
cmd="${1:-all}"
case "$cmd" in
  stage)
    stage_app
    ;;
  build)
    write_compose_override
    build_container
    shift || true
    boards="${*:-$BOARDS_TO_BUILD}"
    for b in $boards; do build_board "$b"; done
    ;;
  combine)
    combine
    ;;
  all)
    stage_app
    write_compose_override
    build_container
    for b in $BOARDS_TO_BUILD; do build_board "$b"; done
    combine
    ;;
  *)
    die "unknown command: ${cmd} (stage | build [board...] | combine | all)"
    ;;
esac
