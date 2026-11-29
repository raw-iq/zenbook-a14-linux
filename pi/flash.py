#!/usr/bin/env python3
"""Writes the bench image to a microSD card and puts the bench settings on it.

    sudo python3 pi/flash.py --image pi-bench-<branch>-<run>.img.xz --device /dev/sdX \\
        --hostname a14-bench --user <name> --ssh-key ~/.ssh/id_ed25519.pub --wifi-ssid <network>

The image is checked against the .sha256 file beside it. The Wi-Fi password is
asked for with a hidden prompt and goes nowhere but the card: the boot
partition's bench-flash.json, which the Pi applies and deletes on its first
boot. The device must be a removable USB or SD card reader of 256 GB or less
with nothing mounted, and its name is typed again to confirm.
"""

import argparse
import fcntl
import getpass
import hashlib
import json
import lzma
import os
import re
import subprocess
import sys
import tempfile
import time

SYS_BLOCK = "/sys/block"
MOUNTS = "/proc/self/mounts"
MAX_BYTES = 256 * 10**9
CHUNK = 4 << 20
BLKRRPART = 0x125F  # re-read the partition table
CONFIG_NAME = "bench-flash.json"
HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
KEY_TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-")


class FlashError(Exception):
    pass


def step(text):
    print("flash: " + text, flush=True)


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


# Device


def check_device(device, sys_block=SYS_BLOCK, mounts=MOUNTS):
    """Returns (name, description, size in bytes) for a whole-disk device that
    is a removable USB or SD card reader of at most 256 GB with no mounted
    partition; raises FlashError otherwise."""
    name = os.path.basename(os.path.realpath(device)) if device.startswith("/dev/") else device
    base = os.path.join(sys_block, name)
    if not os.path.isdir(base):
        raise FlashError("%s is not a whole disk (no %s)" % (device, base))
    path = os.path.realpath(base)
    sd_reader = name.startswith("mmcblk")
    usb_removable = read(os.path.join(base, "removable")) == "1" and "/usb" in path
    if not (sd_reader or usb_removable):
        raise FlashError("%s is not a removable USB or SD card reader" % device)
    size = int(read(os.path.join(base, "size"), "0")) * 512
    if size == 0:
        raise FlashError("%s has no medium (size 0): is the card in the reader?" % device)
    if size > MAX_BYTES:
        raise FlashError("%s is %.0f GB, over 256 GB: not a microSD card for the bench" % (device, size / 1e9))
    parts = {name} | {p for p in os.listdir(base) if p.startswith(name)}
    with open(mounts) as f:
        for line in f:
            source, target = line.split()[:2]
            if source.startswith("/dev/") and os.path.basename(source) in parts:
                raise FlashError("%s is mounted on %s: unmount it first" % (source, target))
    model = " ".join(read(os.path.join(base, "device", f)) for f in ("vendor", "model")).strip()
    return name, model or "unknown model", size


def partition_path(name, number):
    sep = "p" if name[-1].isdigit() else ""
    return "/dev/%s%s%d" % (name, sep, number)


# Settings


def read_key(path):
    """The SSH public key, read as the user who ran sudo."""
    uid, gid = int(os.environ.get("SUDO_UID", os.getuid())), int(os.environ.get("SUDO_GID", os.getgid()))
    if path.startswith("~") and "SUDO_USER" in os.environ:
        path = os.path.expanduser(path.replace("~", "~" + os.environ["SUDO_USER"], 1))
    path = os.path.expanduser(path)
    switched = os.geteuid() == 0 and uid != 0
    if switched:
        os.setegid(gid)
        os.seteuid(uid)
    try:
        with open(path) as f:
            text = f.read()
    except OSError as e:
        raise FlashError("cannot read the SSH key %s: %s" % (path, e.strerror))
    finally:
        if switched:
            os.seteuid(0)
            os.setegid(0)
    if "PRIVATE KEY" in text:
        raise FlashError("%s is a private key: give the .pub file" % path)
    keys = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
    if len(keys) != 1 or not keys[0].startswith(KEY_TYPES):
        raise FlashError("%s does not hold one SSH public key" % path)
    return keys[0]


def wifi_country(given):
    if given:
        country = given.upper()
    else:
        country = ""
        try:
            out = subprocess.run(["iw", "reg", "get"], capture_output=True, text=True).stdout
            found = [c for c in re.findall(r"^country ([A-Z]{2}):", out, re.M) if c != "00"]
            country = found[0] if found else ""
        except OSError:
            pass
        if country:
            step("Wi-Fi country %s (from iw reg get)" % country)
        else:
            country = input("Wi-Fi country (two letters, for example NO): ").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise FlashError("Wi-Fi country %r is not two letters" % country)
    return country


def config_json(hostname, user, ssh_key, ssid, password, country):
    """The settings bench-firstboot applies on the Pi's first boot."""
    if not HOSTNAME.fullmatch(hostname):
        raise FlashError("host name %r: use a-z, 0-9 and -" % hostname)
    if not USER.fullmatch(user) or user == "root":
        raise FlashError("user name %r: use a-z, 0-9, _ and -, starting with a letter" % user)
    if password and not 8 <= len(password) <= 63:
        raise FlashError("a WPA password has 8 to 63 characters")
    config = {
        "hostname": hostname,
        "user": user,
        "ssh_key": ssh_key,
        "wifi": {"ssid": ssid, "password": password, "country": country},
    }
    return json.dumps(config, indent=2) + "\n"


# Image


def check_sha256(image):
    sums = image + ".sha256"
    try:
        with open(sums) as f:
            want = f.read().split()[0].lower()
    except (OSError, IndexError):
        raise FlashError("no checksum file %s" % sums)
    h = hashlib.sha256()
    with open(image, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    if h.hexdigest() != want:
        raise FlashError("%s does not match %s" % (image, sums))


def write_image(image, fd):
    """Decompresses image into the open file descriptor; returns bytes written."""
    total = 0
    with lzma.open(image, "rb") as src:
        for chunk in iter(lambda: src.read(CHUNK), b""):
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view) :]
            total += len(chunk)
    os.fsync(fd)
    return total


def put_config(name, text):
    boot = partition_path(name, 1)
    for _ in range(50):
        if os.path.exists(boot):
            break
        time.sleep(0.2)
    else:
        raise FlashError("%s did not appear after re-reading the partition table" % boot)
    with tempfile.TemporaryDirectory(prefix="bench-flash-") as mnt:
        subprocess.run(["mount", "-t", "vfat", "-o", "umask=077", boot, mnt], check=True)
        try:
            fd = os.open(os.path.join(mnt, CONFIG_NAME), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
        finally:
            subprocess.run(["umount", mnt], check=True)
    return boot


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--image", required=True, help="pi-bench-<branch>-<run>.img.xz, with its .sha256 beside it")
    p.add_argument("--device", required=True, help="the card reader, for example /dev/sdb or /dev/mmcblk0")
    p.add_argument("--hostname", required=True, help="the Pi's host name, for example a14-bench")
    p.add_argument("--user", required=True, help="the user to log in as over SSH")
    p.add_argument("--ssh-key", required=True, help="SSH public key file, for example ~/.ssh/id_ed25519.pub")
    p.add_argument("--wifi-ssid", required=True, help="Wi-Fi network name")
    p.add_argument("--wifi-country", help="two-letter country (default: iw reg get, else asked)")
    args = p.parse_args(argv)

    if os.geteuid() != 0:
        raise FlashError("needs root: run it with sudo")
    image = os.path.abspath(args.image)
    if not image.endswith(".img.xz") or not os.path.isfile(image):
        raise FlashError("%s is not an .img.xz file" % args.image)
    name, model, size = check_device(args.device)
    ssh_key = read_key(args.ssh_key)
    step("checking %s against its .sha256" % os.path.basename(image))
    check_sha256(image)
    country = wifi_country(args.wifi_country)
    password = getpass.getpass("Wi-Fi password for %s (hidden; empty for an open network): " % args.wifi_ssid)
    text = config_json(args.hostname.lower(), args.user, ssh_key, args.wifi_ssid, password, country)

    step("/dev/%s: %s, %.1f GB; everything on it will be overwritten" % (name, model, size / 1e9))
    answer = input("Type the device name (%s) to write to it: " % name).strip()
    if answer not in (name, "/dev/" + name):
        raise FlashError("not confirmed: nothing written")

    step("writing %s to /dev/%s" % (os.path.basename(image), name))
    t0 = time.monotonic()
    fd = os.open("/dev/" + name, os.O_WRONLY | os.O_EXCL)
    try:
        written = write_image(image, fd)
        step("wrote %d MiB in %.0f s; syncing" % (written >> 20, time.monotonic() - t0))
        os.sync()
        step("re-reading the partition table")
        fcntl.ioctl(fd, BLKRRPART)
    finally:
        os.close(fd)
    boot = put_config(name, text)
    step("wrote %s to the boot partition (%s) and unmounted it" % (CONFIG_NAME, boot))
    os.sync()
    step("done: put the card in the Pi (see docs/pi-bench.md, Wiring)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FlashError as e:
        print("flash: %s" % e, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("flash: interrupted", file=sys.stderr)
        sys.exit(130)
