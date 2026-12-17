# U4 Task 9.2a: header-only (vipsheader -a) vs full decode (vips avg) for JPEG XL and OpenEXR.
# Run (VM): bash spike/u4_images/predecode.sh FIXTURES_DIR SAMPLES_DIR > predecode.txt
# Each run keeps its trace and timings in its own files under the checkout's ignored tmp/
# (review Q3, 2026-12-17), and stops on a failed command or a file it saw no reads of.
set -u
F=${1:?fixtures dir}; S=${2:?samples dir}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$ROOT/tmp"
TRACE=$(mktemp "$ROOT/tmp/u4-strace.XXXXXX") || exit 1
TIMES=$(mktemp "$ROOT/tmp/u4-time.XXXXXX") || { rm -f "$TRACE"; exit 1; }
trap 'rm -f "$TRACE" "$TIMES"' EXIT
fail() { echo "predecode: $*" >&2; exit 1; }
med() { printf "%s\n" "$@" | sort -g | sed -n 2p; }
FILES=("$F/pattern.jxl" "$F/pattern-box.jxl" "$F/pattern.exr" "$S/photo16.jxl" "$S/photo16-box.jxl" "$S/photo16.exr")
for f in "${FILES[@]}"; do [ -f "$f" ] || fail "missing input $f"; done
vips --version
printf "%-18s %-12s %-6s %8s %8s %8s %12s %10s\n" file loader step cpu_s maxrss_MiB wall_s bytes_read file_bytes
for f in "${FILES[@]}"; do
  loader=$(vipsheader -f vips-loader "$f" 2>/dev/null) || fail "vipsheader failed on $f"
  size=$(stat -c %s "$f")
  for step in header decode; do
    if [ $step = header ]; then cmd=(vipsheader -a "$f"); else cmd=(vips avg "$f"); fi
    cpus=(); rss=(); walls=()
    for i in 1 2 3; do
      VIPS_CONCURRENCY=2 /usr/bin/time -f "%U %S %M %e" -o "$TIMES" "${cmd[@]}" >/dev/null 2>&1 \
        || fail "$step failed on $f"
      read -r user sys maxrss wall < <(tail -1 "$TIMES")
      cpus+=($(echo "$user + $sys" | bc)); rss+=($maxrss); walls+=($wall)
    done
    VIPS_CONCURRENCY=2 strace -f -y -e trace=read,pread64 -o "$TRACE" "${cmd[@]}" >/dev/null 2>&1 \
      || fail "$step failed under strace on $f"
    read_bytes=$(grep -F "<$(readlink -f "$f")>" "$TRACE" | sed -n 's/.*= \([0-9]\+\)$/\1/p' | awk '{s+=$1} END {print s+0}')
    [ "$read_bytes" -gt 0 ] || fail "no reads of $f in the trace"
    printf "%-18s %-12s %-6s %8s %8.1f %8s %12s %10s\n" "$(basename "$f")" "$loader" $step \
      "$(med "${cpus[@]}")" "$(echo "$(med "${rss[@]}") / 1024" | bc -l)" "$(med "${walls[@]}")" "$read_bytes" "$size"
  done
done
