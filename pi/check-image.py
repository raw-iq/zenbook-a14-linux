#!/usr/bin/env python3
"""Mounts the three partitions of a built bench image read-only and checks
them: the layout, the bench files, and that the image holds no Wi-Fi password,
SSH private key or user password. Needs root (loop mounts).

    check-image.py <image.img>
"""

import glob
import json
import os
import re
import stat
import subprocess
import sys
import tempfile

PARTS = ("boot", "root", "bench")
KEY_HEADER = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
WIFI_KEY = re.compile(r"^\s*(psk|wpa-psk|sae_password|password|Passphrase|PreSharedKey)\s*=", re.M)
FIRSTBOOT_FILES = ("userconf", "userconf.txt", "firstrun.sh", "user-data", "network-config", "meta-data", "rpi-preseed.toml")
ENABLED_UNITS = (
    "sysinit.target.wants/bench-gadget.service",
    "multi-user.target.wants/bench-firstboot.service",
    "multi-user.target.wants/wpa_supplicant@wlan0.service",
)
PROGRAMS = ("usr/local/bin/bench", "usr/local/sbin/bench-firstboot", "usr/local/sbin/bench-overlay-init")


class Check:
    def __init__(self):
        self.failed = False

    def ok(self, text):
        print("ok: " + text)

    def bad(self, text):
        print("FAIL: " + text)
        self.failed = True

    def expect(self, cond, good, fail):
        self.ok(good) if cond else self.bad(fail)


def sh(*cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def loop_nodes():
    """A container's /dev only holds the loop devices present at its start."""
    if not os.path.exists("/dev/loop-control"):
        os.mknod("/dev/loop-control", 0o600 | stat.S_IFCHR, os.makedev(10, 237))
    for i in range(32):
        path = "/dev/loop%d" % i
        if not os.path.exists(path):
            os.mknod(path, 0o660 | stat.S_IFBLK, os.makedev(7, i))


def files(top):
    for d, _, names in os.walk(top):
        for n in names:
            path = os.path.join(d, n)
            if os.path.isfile(path) and not os.path.islink(path):
                yield path


def check(c, img, mnt):
    print("== partitions")
    print(sh("sfdisk", "-d", img))
    table = json.loads(sh("sfdisk", "-J", img))["partitiontable"]
    parts = table["partitions"]
    types = [p["type"] for p in parts]
    c.expect(types == ["c", "83", "83"], "partition types c 83 83", "partition types %s, not c 83 83" % types)
    if len(parts) != 3:
        return
    for name, p in zip(PARTS, parts):
        path = os.path.join(mnt, name)
        os.mkdir(path)
        subprocess.run(
            ["mount", "-o", "loop,ro,offset=%d,sizelimit=%d" % (p["start"] * 512, p["size"] * 512), img, path], check=True
        )
        print("%s: %d MiB, %s" % (name, p["size"] * 512 // 2**20, sh("findmnt", "-n", "-o", "FSTYPE", path).strip()))
    boot, root, bench = (os.path.join(mnt, n) for n in PARTS)
    sig = table["id"].lower().removeprefix("0x")

    print("== bench files")
    for f in PROGRAMS:
        c.expect(os.access(os.path.join(root, f), os.X_OK), "/" + f, "/%s missing or not executable" % f)
    for unit in ENABLED_UNITS:
        c.expect(os.path.islink(os.path.join(root, "etc/systemd/system", unit)), "enabled: " + unit, "not enabled: " + unit)
    c.expect(os.path.isdir(os.path.join(bench, "drives")), "/srv/bench/drives", "/srv/bench/drives missing")
    for prog in ("usr/local/bin/bench", "usr/local/sbin/bench-firstboot"):
        path = os.path.join(root, prog)
        try:
            compile(open(path).read(), path, "exec")
            c.ok("/%s compiles" % prog)
        except (OSError, SyntaxError) as e:
            c.bad("/%s does not compile: %s" % (prog, e))

    # Raspberry Pi Imager's first-boot script renames the user with UID 1000.
    users = [l.split(":") for l in open(os.path.join(root, "etc/passwd"))]
    first = [u[0] for u in users if u[2] == "1000"]
    groups = [g.split(":")[0] for g in open(os.path.join(root, "etc/group")) if first and first[0] in g.strip().split(":")[3].split(",")]
    c.expect(first, "first user (UID 1000): %s, groups: %s" % (first[0] if first else "", " ".join(groups)), "no user with UID 1000")
    c.expect("sudo" in groups, "UID 1000 is in group sudo", "UID 1000 is not in group sudo")

    config = open(os.path.join(boot, "config.txt")).read()
    c.expect(
        re.search(r"^dtoverlay=dwc2,dr_mode=peripheral$", config, re.M),
        "config.txt: dwc2 peripheral",
        "config.txt has no dtoverlay=dwc2,dr_mode=peripheral",
    )
    cmdline = open(os.path.join(boot, "cmdline.txt")).read().split()
    print("cmdline.txt: " + " ".join(cmdline))
    c.expect(
        "root=PARTUUID=%s-02" % sig in cmdline and "rw" in cmdline,
        "cmdline.txt: root=PARTUUID=%s-02 rw" % sig,
        "cmdline.txt: no root=PARTUUID=%s-02 or no rw" % sig,
    )
    fstab = [l.split() for l in open(os.path.join(root, "etc/fstab")) if l.strip() and not l.startswith("#")]
    print("fstab: %s" % fstab)
    mounts = {f[1]: f[0] for f in fstab}
    c.expect(
        mounts.get("/boot") == "PARTUUID=%s-01" % sig and mounts.get("/srv/bench") == "PARTUUID=%s-03" % sig and "/" not in mounts,
        "fstab: /boot and /srv/bench by PARTUUID, no root line",
        "fstab does not mount /boot and /srv/bench by PARTUUID=%s, or lists /" % sig,
    )

    print("== secrets")
    hostkeys = glob.glob(os.path.join(root, "etc/ssh/ssh_host_*"))
    c.expect(not hostkeys, "no SSH host keys in /etc/ssh", "SSH host keys: %s" % hostkeys)
    # A key file starts with the PEM or OpenSSH header. Library test vectors
    # carry such blocks inside source code (pycryptodome's SelfTest); they
    # are listed, not counted.
    keys, vectors = [], 0
    for top in (boot, root, bench):
        for path in files(top):
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if b"PRIVATE KEY-----" not in data or not KEY_HEADER.search(data):
                continue
            if KEY_HEADER.match(data.lstrip()):
                keys.append(path[len(mnt) :])
            else:
                vectors += 1
                print("test vector in source: " + path[len(mnt) :])
    c.expect(not keys, "no private key file on any partition (%d source files with test vectors)" % vectors, "private key files: %s" % keys)

    hashed = [l.split(":")[0] for l in open(os.path.join(root, "etc/shadow")) if l.split(":")[1].startswith("$")]
    c.expect(not hashed, "no password hash in /etc/shadow", "password hashes for: %s" % hashed)
    custom = [f for f in FIRSTBOOT_FILES if os.path.exists(os.path.join(boot, f))]
    c.expect(not custom, "no first-boot customisation files on the boot partition", "boot partition holds %s" % custom)

    wifi = []
    for top in (os.path.join(root, "etc"), os.path.join(root, "var/lib/iwd"), boot):
        for path in files(top):
            try:
                text = open(path, errors="replace").read()
            except OSError:
                continue
            network_file = path.endswith((".conf", ".nmconnection", ".psk")) and (
                "wpa_supplicant" in path or "NetworkManager" in path or "iwd" in path
            )
            if re.search(r"^\s*psk=", text, re.M) or (network_file and WIFI_KEY.search(text)):
                wifi.append(path[len(mnt) :])
    c.expect(not wifi, "no Wi-Fi key in /etc, /var/lib/iwd or on the boot partition", "Wi-Fi keys in: %s" % wifi)
    c.expect(
        not os.path.exists(os.path.join(root, "etc/wpa_supplicant/wpa_supplicant.conf")),
        "no wpa_supplicant.conf",
        "/etc/wpa_supplicant/wpa_supplicant.conf exists",
    )

    print("== authorized_keys (filled in at flash time)")
    for path in glob.glob(os.path.join(root, "home/*/.ssh/authorized_keys")) + glob.glob(os.path.join(root, "root/.ssh/authorized_keys")):
        n = sum(1 for l in open(path) if l.strip())
        print("%s: %d keys" % (path[len(mnt) :], n))


def main():
    if len(sys.argv) != 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    img = os.path.realpath(sys.argv[1])
    loop_nodes()
    c = Check()
    with tempfile.TemporaryDirectory() as mnt:
        try:
            check(c, img, mnt)
        finally:
            for name in reversed(PARTS):
                path = os.path.join(mnt, name)
                if os.path.ismount(path):
                    subprocess.run(["umount", path], check=False)
    return 1 if c.failed else 0


if __name__ == "__main__":
    sys.exit(main())
