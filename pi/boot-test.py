#!/usr/bin/env python3
"""Boots slot A of a built bench image in QEMU's Raspberry Pi 3B machine (the
BCM2837 of the Zero 2 W) with the image's own kernel, initramfs and kernel
command line, and checks from the serial console that bench-overlay-init,
running as PID 1 on the root the initramfs mounted, made the RAM overlay the
root and handed over to systemd.

    boot-test.py <image.img> [--timeout s]

QEMU's 3B machine stops in systemd's early start-up with this kernel (also
without the overlay), so the check ends when systemd has started on the
overlay. Needs root (a loop mount) and qemu-system-aarch64.
"""

import argparse
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time

OVERLAY = "bench-overlay-init: / is a RAM overlay"
FALLBACK = "starting without the overlay"
SYSTEMD = re.compile(r"systemd\[1\]: systemd \d+")


def loop_nodes():
    if not os.path.exists("/dev/loop-control"):
        os.mknod("/dev/loop-control", 0o600 | stat.S_IFCHR, os.makedev(10, 237))
    for i in range(32):
        path = "/dev/loop%d" % i
        if not os.path.exists(path):
            os.mknod(path, 0o660 | stat.S_IFBLK, os.makedev(7, i))


def prepare(image, work):
    """A power-of-two copy for QEMU's SD card, and the slot A boot files."""
    img = os.path.join(work, "sd.img")
    shutil.copyfile(image, img)
    card = 1 << 31
    while card < os.path.getsize(img):
        card <<= 1
    os.truncate(img, card)
    table = json.loads(subprocess.run(["sfdisk", "-J", img], capture_output=True, text=True, check=True).stdout)
    boot = [p for p in table["partitiontable"]["partitions"] if p["node"].endswith("1")][0]
    mnt = os.path.join(work, "boot")
    os.makedirs(mnt)
    subprocess.run(["mount", "-o", "loop,ro,offset=%d,sizelimit=%d" % (boot["start"] * 512, boot["size"] * 512), img, mnt],
                   check=True)
    try:
        files = {}
        for name in ("kernel8.img", "initramfs8", "bcm2710-rpi-3-b.dtb", "cmdline.txt"):
            files[name] = os.path.join(work, name)
            shutil.copyfile(os.path.join(mnt, "a", name), files[name])
    finally:
        subprocess.run(["umount", mnt], check=True)
    with open(files["cmdline.txt"]) as f:
        # The image's console is the Zero 2 W's serial0; in QEMU's 3B device
        # tree the PL011 is ttyAMA1.
        cmdline = " ".join(a for a in f.read().split() if not a.startswith("console=")) + " console=ttyAMA1,115200"
    return img, files["kernel8.img"], files["initramfs8"], files["bcm2710-rpi-3-b.dtb"], cmdline


def boot(img, kernel, initrd, dtb, cmdline, timeout, log):
    """Runs QEMU until systemd has started after the overlay line, the
    fallback line appears, or the timeout; returns (overlay, fallback,
    systemd seen, seconds)."""
    cmd = ["qemu-system-aarch64", "-M", "raspi3b", "-m", "1G", "-smp", "4", "-kernel", kernel, "-dtb", dtb,
           "-initrd", initrd, "-drive", "file=%s,if=sd,format=raw" % img, "-append", cmdline,
           "-serial", "stdio", "-display", "none", "-no-reboot"]
    print("boot-test: " + " ".join(cmd), flush=True)
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    text = ""
    overlay = fallback = started = False
    with open(log, "wb") as out:
        while time.monotonic() - t0 < timeout:
            ready, _, _ = select.select([proc.stdout], [], [], 5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            out.write(chunk)
            text += chunk.decode(errors="replace")
            overlay = OVERLAY in text
            fallback = FALLBACK in text
            started = overlay and bool(SYSTEMD.search(text[text.index(OVERLAY):]))
            if fallback or started:
                break
    proc.kill()
    proc.wait()
    return overlay, fallback, started, time.monotonic() - t0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("image")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--log", default="boot-test.log", help="the serial console of the boot")
    p.add_argument("--work", help="directory for the copy (default: a temporary directory)")
    args = p.parse_args()
    loop_nodes()
    with tempfile.TemporaryDirectory(prefix="bench-boot-test-", dir=args.work) as work:
        overlay, fallback, started, secs = boot(*prepare(os.path.abspath(args.image), work), timeout=args.timeout,
                                                log=os.path.abspath(args.log))
    with open(args.log, errors="replace") as f:
        for line in f:
            if "bench-overlay-init" in line or "Kernel command line" in line:
                print("console: " + line.rstrip())
    problems = []
    if fallback:
        problems.append("bench-overlay-init fell back to the read-only root")
    if not overlay:
        problems.append("no '%s' line within %d s" % (OVERLAY, args.timeout))
    elif not started:
        problems.append("systemd did not start after the overlay within %d s" % args.timeout)
    for line in problems:
        print("FAIL: " + line)
    print("boot-test: %s after %.0f s (console in %s)" % ("FAIL" if problems else "pass: / is the overlay, systemd started on it",
                                                         secs, args.log))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
