#!/usr/bin/env python3
"""Write a Raspberry Pi Imager manifest for a downloaded bench image.

Raspberry Pi Imager 2 offers its customisation settings (host name, user,
SSH key, Wi-Fi) only for images listed in a manifest that names their
customisation format. This writes one next to the image, pointing at it by
its absolute path:

    python3 imager-manifest.py pi-bench-<branch>-<run>.img.xz

Then open the .rpi-imager-manifest file with Imager (double-click it, or App
Options > Content Repository > Use custom file).
"""

import datetime
import hashlib
import json
import lzma
import os
import pathlib
import sys

CHUNK = 1 << 20


def main():
    if len(sys.argv) != 2 or not sys.argv[1].endswith(".img.xz"):
        print("usage: imager-manifest.py <image.img.xz>", file=sys.stderr)
        return 2
    image = pathlib.Path(sys.argv[1]).resolve()
    if not image.is_file():
        print("imager-manifest: no such file: %s" % image, file=sys.stderr)
        return 1

    download = hashlib.sha256()
    with open(image, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            download.update(chunk)
    extract = hashlib.sha256()
    extract_size = 0
    with lzma.open(image, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            extract.update(chunk)
            extract_size += len(chunk)

    name = image.name[: -len(".img.xz")]
    released = datetime.date.fromtimestamp(image.stat().st_mtime).isoformat()
    manifest = {
        "os_list": [
            {
                "name": "A14 bench (%s)" % name,
                "description": "Zenbook A14 bench controller for the Raspberry Pi Zero 2 W",
                "icon": "https://downloads.raspberrypi.com/raspios_armhf/Raspberry_Pi_OS_(32-bit).png",
                "url": image.as_uri(),
                "release_date": released,
                "extract_size": extract_size,
                "extract_sha256": extract.hexdigest(),
                "image_download_size": image.stat().st_size,
                "image_download_sha256": download.hexdigest(),
                "devices": ["pi3-64bit"],
                "init_format": "systemd",
                "architecture": "armv8",
            }
        ]
    }
    out = image.with_name(name + ".rpi-imager-manifest")
    with open(out, "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
