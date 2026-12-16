# U4 Task 9.2a: header-only (vipsheader -a) vs full decode (vips avg) for JPEG XL and OpenEXR.
# Run (VM): bash spike/u4_images/predecode.sh FIXTURES_DIR SAMPLES_DIR > predecode.txt
set -u
F=${1:?fixtures dir}; S=${2:?samples dir}
vips --version
printf "%-18s %-12s %-6s %8s %8s %8s %12s %10s\n" file loader step cpu_s maxrss_MiB wall_s bytes_read file_bytes
for f in $F/pattern.jxl $F/pattern-box.jxl $F/pattern.exr $S/photo16.jxl $S/photo16-box.jxl $S/photo16.exr; do
  loader=$(vipsheader -f vips-loader "$f" 2>/dev/null)
  size=$(stat -c %s "$f")
  for step in header decode; do
    if [ $step = header ]; then cmd=(vipsheader -a "$f"); else cmd=(vips avg "$f"); fi
    cpus=(); rss=(); walls=()
    for i in 1 2 3; do
      out=$( { VIPS_CONCURRENCY=2 /usr/bin/time -f "%U %S %M %e" "${cmd[@]}" >/dev/null; } 2>&1 | tail -1 )
      set -- $out
      cpus+=($(echo "$1 + $2" | bc)); rss+=($3); walls+=($4)
    done
    med() { printf "%s\n" "$@" | sort -g | sed -n 2p; }
    read_bytes=$(VIPS_CONCURRENCY=2 strace -f -y -e trace=read,pread64 -o /tmp/u4-strace.txt "${cmd[@]}" >/dev/null 2>&1;
                 grep -F "<$(readlink -f "$f")>" /tmp/u4-strace.txt | sed -n 's/.*= \([0-9]\+\)$/\1/p' | awk '{s+=$1} END {print s+0}')
    printf "%-18s %-12s %-6s %8s %8.1f %8s %12s %10s\n" "$(basename "$f")" "$loader" $step \
      "$(med "${cpus[@]}")" "$(echo "$(med "${rss[@]}") / 1024" | bc -l)" "$(med "${walls[@]}")" "$read_bytes" "$size"
  done
done
rm -f /tmp/u4-strace.txt
