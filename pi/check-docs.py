#!/usr/bin/env python3
"""Test 16: checks the owner's guide docs/pi-bench.md. Every section the
spec's Documentation list names is there, every image it links exists (and the
three named in the spec are linked), every SVG parses, and exiftool finds no
camera make, model, GPS position or date in any photo under docs/.

    check-docs.py [<repository root>]
"""

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

SECTIONS = (
    "What the bench is",
    "Parts",
    "Making the cable",
    "Flashing",
    "Wiring",
    "The bench command",
    "Updating the bench",
    "Running the tests",
)
IMAGES = ("images/cable-vbus-cut.jpg", "images/usb-a-pinout.svg", "images/wiring.svg")
PHOTO = (".jpg", ".jpeg", ".png", ".heic", ".tif", ".tiff", ".webp")
TAGS = ("Make", "Model", "GPSLatitude", "GPSLongitude", "GPSPosition", "DateTimeOriginal", "CreateDate", "ModifyDate")


def main():
    top = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), ".."))
    docs = os.path.join(top, "docs")
    guide = os.path.join(docs, "pi-bench.md")
    problems = []

    if not os.path.isfile(guide):
        print("FAIL: %s is missing" % guide)
        return 1
    text = open(guide).read()
    headings = re.findall(r"^## (.+?)\s*$", text, re.M)
    for s in SECTIONS:
        if s not in headings:
            problems.append("no section '## %s'" % s)
    print("sections: %s" % ", ".join(headings))

    parts = text.split("## Parts", 1)[-1].split("\n## ", 1)[0]
    links = re.findall(r"\]\((https://[^)]+)\)", parts)
    if not links:
        problems.append("the Parts section has no product links")
    print("product links: %d" % len(links))

    targets = re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", text)
    for t in targets:
        if not os.path.isfile(os.path.join(docs, t)):
            problems.append("linked image %s does not exist" % t)
    for t in IMAGES:
        if t not in targets:
            problems.append("the guide does not show %s" % t)
    print("images linked: %s" % ", ".join(targets))

    photos, svgs = [], []
    for d, _, names in os.walk(docs):
        for n in names:
            path = os.path.join(d, n)
            if n.lower().endswith(PHOTO):
                photos.append(path)
            elif n.lower().endswith(".svg"):
                svgs.append(path)
    for path in svgs:
        try:
            ET.parse(path)
        except ET.ParseError as e:
            problems.append("%s does not parse: %s" % (os.path.relpath(path, top), e))
    if photos:
        out = subprocess.run(
            ["exiftool", "-json", "-a", "-G0"] + ["-" + t for t in TAGS] + photos, capture_output=True, text=True
        )
        if out.returncode not in (0, 1):
            problems.append("exiftool failed: %s" % out.stderr.strip())
        for entry in json.loads(out.stdout or "[]"):
            found = {k: v for k, v in entry.items() if k.split(":")[-1] in TAGS}
            name = os.path.relpath(entry["SourceFile"], top)
            if found:
                problems.append("%s carries %s" % (name, ", ".join(sorted(found))))
            else:
                print("no camera, GPS or date metadata: %s" % name)

    for p in problems:
        print("FAIL: " + p)
    print("test 16: %s" % ("FAIL" if problems else "pass"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
