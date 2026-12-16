#!/usr/bin/env python3
"""U4 Task 0.5: the Linux libvips output of the user's photo against macOS sips output
after its EXIF rotation. Run (Mac):
envs/bin/python -I spike/u4_images/orientation.py tmp/u4/iphone-sips.jpg tmp/u4/iphone-vips.jpg"""

from __future__ import annotations

import sys

from PIL import Image, ImageChops, ImageOps, ImageStat

mac = ImageOps.exif_transpose(Image.open(sys.argv[1])).convert("RGB")
linux = ImageOps.exif_transpose(Image.open(sys.argv[2])).convert("RGB")
print("mac", mac.size, "linux", linux.size)
assert mac.size == linux.size, "orientation differs"
small = (mac.size[0] // 8, mac.size[1] // 8)
diff = ImageStat.Stat(ImageChops.difference(mac.resize(small), linux.resize(small))).mean
print("mean abs diff per channel", [round(value, 2) for value in diff])
assert max(diff) < 8, "content differs"
