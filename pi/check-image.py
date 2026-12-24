#!/usr/bin/env python3
"""Mounts the partitions of a built bench image read-only and checks them:
the card layout (boot, settings, slot A root in the extended partition), the
slot directory on the boot partition, the bench files, the root contents size,
an empty settings partition, and that the image holds no Wi-Fi password, SSH
private key or user password. Needs root (loop mounts).

    check-image.py <image.img>
"""

import glob
import gzip
import json
import os
import re
import stat
import subprocess
import sys
import tempfile

GiB = 1 << 30
ROOT_WARN = 3 * GiB
ROOT_FAIL = int(3.5 * GiB)
# start, size in sectors (None: any); the layout of specs/PI-BENCH.md
LAYOUT = {1: ("c", 8192, 1048576), 2: ("83", 1056768, 65536), 3: ("5 f", 1122304, None), 5: ("83", 1124352, None)}
MOUNTED = ((1, "boot"), (2, "settings"), (5, "root"))
KEY_HEADER = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
WIFI_KEY = re.compile(r"^\s*(psk|wpa-psk|sae_password|password|Passphrase|PreSharedKey)\s*=", re.M)
ENABLED_UNITS = (
    "sysinit.target.wants/bench-gadget.service",
    "multi-user.target.wants/bench-serial.service",
    "multi-user.target.wants/bench-firstboot.service",
    "multi-user.target.wants/bench-settings.service",
    "multi-user.target.wants/bench-update-check.service",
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


def read(path):
    with open(path, errors="replace") as f:
        return f.read()


def kernel_release(path):
    """The release in a kernel image's version string (gzip-compressed or
    not), or None."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    m = re.search(rb"Linux version (\S+)", data)
    return m.group(1).decode() if m else None


def check(c, img, mnt):
    print("== card layout")
    print(sh("sfdisk", "-d", img))
    table = json.loads(sh("sfdisk", "-J", img))["partitiontable"]
    sig = table["id"].lower().removeprefix("0x")
    parts = {}
    for p in table["partitions"]:
        parts[int(re.search(r"(\d+)$", p["node"]).group(1))] = p
    for n, (ptype, start, size) in LAYOUT.items():
        p = parts.get(n)
        good = p and p["type"] in ptype.split() and p["start"] == start and (size is None or p["size"] == size)
        c.expect(good, "partition %d: type %s, start %d%s" % (n, p and p["type"], start, ", size %d" % size if size else ""),
                 "partition %d is %s, not type %s at %d" % (n, p, ptype, start))
    c.expect(sorted(parts) == [1, 2, 3, 5], "partitions 1, 2, 3 (extended) and 5", "partitions %s" % sorted(parts))
    if c.failed:
        return
    for n, name in MOUNTED:
        p = parts[n]
        path = os.path.join(mnt, name)
        os.mkdir(path)
        subprocess.run(["mount", "-o", "loop,ro,offset=%d,sizelimit=%d" % (p["start"] * 512, p["size"] * 512), img, path],
                       check=True)
        print("%s: partition %d, %d MiB, %s, label %s" % (name, n, p["size"] * 512 >> 20, sh("findmnt", "-n", "-o", "FSTYPE", path).strip(),
                                                    sh("findmnt", "-n", "-o", "LABEL", path).strip() or "?"))
    boot, settings, root = (os.path.join(mnt, n) for _, n in MOUNTED)

    print("== root contents")
    st = os.statvfs(root)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    print("root contents: %d MiB used of a %d MiB file system (slot size 4096 MiB)" % (used >> 20, st.f_blocks * st.f_frsize >> 20))
    if used > ROOT_FAIL:
        c.bad("root contents %d MiB, over 3.5 GiB" % (used >> 20))
    elif used > ROOT_WARN:
        print("::warning::root contents %d MiB, over 3 GiB (the build fails past 3.5 GiB)" % (used >> 20))
    else:
        c.ok("root contents under 3 GiB")
    with open(os.environ.get("GITHUB_ENV", os.devnull), "a") as f:
        f.write("ROOT_USED=%d\n" % used)

    print("== boot partition")
    top = sorted(os.listdir(boot))
    print("top: " + " ".join(top))
    slot = os.path.join(boot, "a")
    print("a/: " + " ".join(sorted(os.listdir(slot))) if os.path.isdir(slot) else "a/: missing")
    c.expect(os.path.exists(os.path.join(boot, "bootcode.bin")) and glob.glob(os.path.join(boot, "start*.elf"))
             and glob.glob(os.path.join(boot, "fixup*.dat")), "firmware at the top", "firmware files missing at the top")
    for f in ("kernel8.img", "bcm2710-rpi-zero-2-w.dtb", "overlays/dwc2.dtbo", "overlays/README", "cmdline.txt", "bench-version"):
        c.expect(os.path.exists(os.path.join(slot, f)), "a/" + f, "a/%s missing" % f)
    stray = [f for f in top if f.endswith((".dtb", ".img")) or f in ("overlays", "cmdline.txt", "tryboot.txt") or f.startswith("initramfs")]
    c.expect(not stray, "no slot files and no tryboot.txt at the top", "at the top: %s" % stray)
    c.expect(not os.path.exists(os.path.join(boot, "b")), "slot b empty", "b/ exists")
    config = read(os.path.join(boot, "config.txt"))
    c.expect(re.search(r"^os_prefix=a/$", config, re.M), "config.txt: os_prefix=a/", "config.txt has no os_prefix=a/")
    c.expect(re.search(r"^dtoverlay=dwc2,dr_mode=peripheral$", config, re.M), "config.txt: dwc2 peripheral",
             "config.txt has no dtoverlay=dwc2,dr_mode=peripheral")
    cmdline = read(os.path.join(slot, "cmdline.txt")).split()
    print("a/cmdline.txt: " + " ".join(cmdline))
    want = ["root=PARTUUID=%s-05" % sig, "ro", "init=/usr/local/sbin/bench-overlay-init"]
    c.expect(all(w in cmdline for w in want) and "rw" not in cmdline and any(a.startswith("panic=") for a in cmdline),
             "a/cmdline.txt: %s, panic=" % " ".join(want), "a/cmdline.txt lacks one of %s, panic= or has rw" % want)
    print("a/bench-version: " + read(os.path.join(slot, "bench-version")).strip())
    release = kernel_release(os.path.join(slot, "kernel8.img"))
    c.expect(release and release.endswith("-bench"), "a/kernel8.img: Linux %s" % release,
             "a/kernel8.img is Linux %s, not a -bench kernel" % release)

    print("== settings partition")
    content = sorted(set(os.listdir(settings)) - {"lost+found"})
    c.expect(not content, "settings partition empty", "settings partition holds %s" % content)

    print("== root")
    modules = sorted(os.listdir(os.path.join(root, "usr/lib/modules")))
    c.expect(modules == [release], "/usr/lib/modules: %s" % release, "/usr/lib/modules holds %s, not only %s" % (modules, release))
    status = {}
    for stanza in read(os.path.join(root, "var/lib/dpkg/status")).split("\n\n"):
        fields = dict(l.split(": ", 1) for l in stanza.splitlines() if ": " in l and not l.startswith(" "))
        if "Package" in fields:
            status[fields["Package"]] = fields.get("Status", "")
    package = "linux-image-%s" % release
    c.expect(status.get(package) == "hold ok installed", "%s installed and held" % package,
             "%s: status %r" % (package, status.get(package)))
    stock = sorted(p for p, st in status.items() if p.startswith(("linux-image-", "linux-base-")) and p.endswith("-rpi-v8")
                   and "installed" in st.split()[-1:])
    c.expect(not stock, "no stock kernel package", "stock kernel packages installed: %s" % stock)
    for f in PROGRAMS:
        c.expect(os.access(os.path.join(root, f), os.X_OK), "/" + f, "/%s missing or not executable" % f)
    for unit in ENABLED_UNITS:
        c.expect(os.path.islink(os.path.join(root, "etc/systemd/system", unit)), "enabled: " + unit, "not enabled: " + unit)
    masked = os.path.realpath(os.path.join(root, "etc/systemd/system/ssh-hostkeys-generate.service"))
    c.expect(masked == "/dev/null", "masked: ssh-hostkeys-generate.service", "ssh-hostkeys-generate.service not masked")
    c.expect("RuntimeWatchdogSec=15" in read(os.path.join(root, "etc/systemd/system.conf.d/10-bench-watchdog.conf")),
             "RuntimeWatchdogSec=15", "no RuntimeWatchdogSec=15")
    avahi = read(os.path.join(root, "etc/avahi/avahi-daemon.conf"))
    c.expect(re.search(r"^allow-interfaces=wlan0$", avahi, re.M), "avahi-daemon: mDNS on wlan0 only",
             "avahi-daemon.conf has no allow-interfaces=wlan0")
    c.expect(os.path.exists(os.path.join(root, "usr/sbin/nft")), "nft (for bench net share)", "no /usr/sbin/nft")
    for d in ("etc/bench-settings", "srv/bench"):
        c.expect(os.path.isdir(os.path.join(root, d)), "mount point /" + d, "/%s missing" % d)
    for prog in ("usr/local/bin/bench", "usr/local/sbin/bench-firstboot"):
        path = os.path.join(root, prog)
        try:
            compile(read(path), path, "exec")
            c.ok("/%s compiles" % prog)
        except (OSError, SyntaxError) as e:
            c.bad("/%s does not compile: %s" % (prog, e))
    users = [l.split(":") for l in read(os.path.join(root, "etc/passwd")).splitlines()]
    first = [u[0] for u in users if u[2] == "1000"]
    groups = [g.split(":")[0] for g in read(os.path.join(root, "etc/group")).splitlines()
              if first and first[0] in g.split(":")[3].split(",")]
    c.expect(first and "sudo" in groups, "UID 1000 (%s) is in group sudo" % (first[0] if first else ""), "no UID 1000 user in group sudo")
    fstab = [l.split() for l in read(os.path.join(root, "etc/fstab")).splitlines() if l.strip() and not l.startswith("#")]
    print("fstab: %s" % fstab)
    mounts = {f[1]: f for f in fstab}
    c.expect(
        mounts.get("/boot", [""])[0] == "LABEL=BENCH-BOOT"
        and mounts.get("/etc/bench-settings", [""])[0] == "LABEL=bench-settings"
        and "ro" in mounts["/etc/bench-settings"][3].split(",")
        and mounts.get("/srv/bench", [""])[0] == "LABEL=bench"
        and "/" not in mounts,
        "fstab: /boot, /etc/bench-settings (ro), /srv/bench by label; no root line",
        "fstab is not as the card layout needs",
    )

    print("== secrets")
    hostkeys = glob.glob(os.path.join(root, "etc/ssh/ssh_host_*")) + glob.glob(os.path.join(settings, "ssh*"))
    c.expect(not hostkeys, "no SSH host keys", "SSH host keys: %s" % hostkeys)
    # A key file starts with the PEM or OpenSSH header. Library test vectors
    # carry such blocks inside source code (pycryptodome's SelfTest); they
    # are listed, not counted.
    keys, vectors = [], 0
    for top_dir in (boot, settings, root):
        for path in files(top_dir):
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if b"PRIVATE KEY-----" not in data or not KEY_HEADER.search(data):
                continue
            if KEY_HEADER.match(data.lstrip()):
                keys.append(path[len(mnt):])
            else:
                vectors += 1
                print("test vector in source: " + path[len(mnt):])
    c.expect(not keys, "no private key file (%d source files with test vectors listed above)" % vectors, "private key files: %s" % keys)
    hashed = [l.split(":")[0] for l in read(os.path.join(root, "etc/shadow")).splitlines() if l.split(":")[1].startswith("$")]
    c.expect(not hashed, "no password hash in /etc/shadow", "password hashes for: %s" % hashed)
    wifi = []
    for top_dir in (os.path.join(root, "etc"), os.path.join(root, "var/lib/iwd"), boot, settings):
        for path in files(top_dir):
            text = read(path)
            network_file = path.endswith((".conf", ".nmconnection", ".psk", ".json")) and (
                "wpa_supplicant" in path or "NetworkManager" in path or "iwd" in path or path.startswith(settings))
            if re.search(r"^\s*psk=", text, re.M) or (network_file and WIFI_KEY.search(text)):
                wifi.append(path[len(mnt):])
    c.expect(not wifi, "no Wi-Fi key anywhere", "Wi-Fi keys in: %s" % wifi)
    c.expect(not glob.glob(os.path.join(root, "etc/wpa_supplicant/wpa_supplicant*.conf")),
             "no wpa_supplicant configuration", "a wpa_supplicant configuration is in the image")
    for path in glob.glob(os.path.join(root, "home/*/.ssh/authorized_keys")) + glob.glob(os.path.join(root, "root/.ssh/authorized_keys")):
        n = sum(1 for l in read(path).splitlines() if l.strip())
        c.expect(n == 0, "%s: empty" % path[len(mnt):], "%s holds %d keys" % (path[len(mnt):], n))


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
            for _, name in reversed(MOUNTED):
                path = os.path.join(mnt, name)
                if os.path.ismount(path):
                    subprocess.run(["umount", path], check=False)
    return 1 if c.failed else 0


if __name__ == "__main__":
    sys.exit(main())
