# Run as: limactl shell u4-fresh-20261216 -- bash -s < spike/u4_images/fresh_size.sh
set -euo pipefail
sudo apt-get update -qq
before=$(df -B1 --output=used / | tail -1)
apt-get install --print-uris -y --no-install-recommends libvips-tools libheif-plugin-libde265 \
  | awk -F"'" 'NF > 1 {split($3, f, " "); s += f[2]} END {print "download_bytes", s}'
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  libvips-tools libheif-plugin-libde265 >/dev/null
after=$(df -B1 --output=used / | tail -1)
echo "installed_bytes $((after - before))"
