#!/usr/bin/env python3
"""Writes the bench image to a microSD card and its settings to the card's
settings partition.

    sudo python3 pi/flash.py --image pi-bench-<branch>-<run>.img.xz --device /dev/sdX \\
        --hostname a14-bench --user <name> --ssh-key ~/.ssh/id_ed25519.pub --wifi-ssid <network>

New card: the image goes into slot A, the settings (host name, user, SSH key,
Wi-Fi network and its WPA2 key, Wi-Fi country) into the settings partition;
the Wi-Fi password is asked for at a hidden prompt. Re-flash: a card that
already has bench settings keeps them (nothing is asked, the settings
partition is not written); --new-settings replaces them. The device must be a
removable USB or SD card reader of 256 GB or less; its name is typed again to
confirm, then flash.py unmounts the card itself and, at the end, powers the
reader off.
"""

import argparse
import getpass
import hashlib
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

SYS_BLOCK = "/sys/block"
MOUNTS = "/proc/self/mounts"
SECTOR = 512
MAX_BYTES = 256 * 10**9
CHUNK = 4 << 20

# The card layout (specs/PI-BENCH.md, Card layout), in sectors. Partitions 1,
# 2 and 5 sit where the image has them, so the image is written as it is.
BOOT = (8192, 1048576)  # 1: vfat, 512 MiB
SETTINGS = (1056768, 65536)  # 2: ext4, 32 MiB, label bench-settings; fixed start
EXTENDED_START = 1122304  # 3: extended, to the end of the card
ROOT_A = (1124352, 8388608)  # 5: 4 GiB
ROOT_B = (9515008, 8388608)  # 6: 4 GiB
BENCH_START = 17905664  # 7: /srv/bench, to the end of the card
MIN_BYTES = BENCH_START * SECTOR + (1 << 30)
SETTINGS_LABEL = "bench-settings"
BENCH_LABEL = "bench"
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


def partition_path(name, number):
    sep = "p" if name[-1].isdigit() else ""
    return "/dev/%s%s%d" % (name, sep, number)


# Device


def check_device(device, sys_block=SYS_BLOCK):
    """(name, description, size in bytes) of a whole-disk removable USB or SD
    card reader holding a card of at most 256 GB; FlashError otherwise."""
    name = os.path.basename(os.path.realpath(device)) if device.startswith("/dev/") else device
    base = os.path.join(sys_block, name)
    if not os.path.isdir(base):
        raise FlashError("%s is not a whole disk (no %s)" % (device, base))
    path = os.path.realpath(base)
    sd_reader = name.startswith("mmcblk")
    usb_removable = read(os.path.join(base, "removable")) == "1" and "/usb" in path
    if not (sd_reader or usb_removable):
        raise FlashError("%s is not a removable USB or SD card reader" % device)
    size = int(read(os.path.join(base, "size"), "0")) * SECTOR
    if size == 0:
        raise FlashError("%s has no medium (size 0): is the card in the reader?" % device)
    if size > MAX_BYTES:
        raise FlashError("%s is %.0f GB, over 256 GB: not a microSD card for the bench" % (device, size / 1e9))
    if size < MIN_BYTES:
        raise FlashError("%s is %.1f GB; the bench layout needs %.1f GB or more" % (device, size / 1e9, MIN_BYTES / 1e9))
    model = " ".join(read(os.path.join(base, "device", f)) for f in ("vendor", "model")).strip()
    return name, model or "unknown model", size


def mounted(name, mounts=MOUNTS):
    """[(device, mount point, options)] for the disk and its partitions."""
    found = []
    with open(mounts) as f:
        for line in f:
            source, target, _, options = line.split()[:4]
            base = os.path.basename(source)
            if source.startswith("/dev/") and (base == name or re.fullmatch(re.escape(name) + r"p?\d+", base)):
                found.append((source, target.replace("\\040", " "), options))
    return found


def holders(target):
    """Names and PIDs of processes using files under a mount point."""
    found = set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        paths = []
        for link in ("cwd", "root"):
            try:
                paths.append(os.readlink("/proc/%s/%s" % (pid, link)))
            except OSError:
                pass
        try:
            for fd in os.listdir("/proc/%s/fd" % pid):
                try:
                    paths.append(os.readlink("/proc/%s/fd/%s" % (pid, fd)))
                except OSError:
                    pass
        except OSError:
            pass
        if any(p == target or p.startswith(target.rstrip("/") + "/") for p in paths):
            found.add("%s (pid %s)" % (read("/proc/%s/comm" % pid, "?"), pid))
    return sorted(found)


def unmount(device, run):
    r = run(["udisksctl", "unmount", "--no-user-interaction", "-b", device], capture_output=True, text=True)
    if r.returncode == 0:
        return True
    return run(["umount", device], capture_output=True, text=True).returncode == 0


def unmount_all(name, mounts=MOUNTS, run=subprocess.run, ask=input, who=holders):
    """Unmounts every mounted partition of the card. A busy read-only mount
    is detached (umount -l); for a busy read-write mount the holders are named
    and the owner is asked to close them once; still busy is refused."""
    for device, target, options in mounted(name, mounts):
        if unmount(device, run):
            step("unmounted %s from %s" % (device, target))
            continue
        if "ro" in options.split(","):
            if run(["umount", "-l", device], capture_output=True, text=True).returncode == 0:
                step("detached the busy read-only mount %s from %s" % (device, target))
                continue
            raise FlashError("cannot detach %s from %s" % (device, target))
        users = who(target)
        step("%s is busy on %s (read-write), used by: %s" % (device, target, ", ".join(users) or "unknown"))
        ask("Close them (for example a file manager window on the card), then press Enter: ")
        if unmount(device, run):
            step("unmounted %s from %s" % (device, target))
            continue
        raise FlashError("%s is still busy on %s and mounted read-write: refusing to write the card" % (device, target))


# Card contents


def parse_mbr(sector):
    """[(type, start, size)] of the four entries of an MBR or EBR sector, or
    [] without the 55 AA signature."""
    if len(sector) < SECTOR or sector[510:512] != b"\x55\xaa":
        return []
    return [
        (sector[446 + 16 * i + 4], int.from_bytes(sector[454 + 16 * i : 458 + 16 * i], "little"),
         int.from_bytes(sector[458 + 16 * i : 462 + 16 * i], "little"))
        for i in range(4)
    ]


def ext4_label(read_at, start):
    """The ext4 label of the file system at sector start, or None."""
    sb = read_at(start * SECTOR + 1024, 1024)
    if len(sb) < 0x88 or sb[0x38:0x3A] != b"\x53\xef":
        return None
    return sb[0x78:0x88].split(b"\0")[0].decode(errors="replace")


def card_state(read_at):
    """Which of the bench layout's partitions the card already has, judged by
    the partition table and file system labels: {"settings": bool, "bench": bool}."""
    primary = parse_mbr(read_at(0, SECTOR))
    settings = len(primary) == 4 and primary[1][1:] == SETTINGS and ext4_label(read_at, SETTINGS[0]) == SETTINGS_LABEL
    bench = False
    ext = [e for e in primary if e[0] in (0x05, 0x0F)]
    if ext and ext[0][1] == EXTENDED_START:
        ebr_at = EXTENDED_START
        for _ in range(3):  # partitions 5, 6, 7
            ebr = parse_mbr(read_at(ebr_at * SECTOR, SECTOR))
            if not ebr:
                break
            start = ebr_at + ebr[0][1]
            if start == BENCH_START and ext4_label(read_at, start) == BENCH_LABEL:
                bench = True
            if ebr[1][0] not in (0x05, 0x0F):
                break
            ebr_at = EXTENDED_START + ebr[1][1]
    return {"settings": settings, "bench": bench}


def sfdisk_script(name, disk_id):
    p = lambda n: partition_path(name, n)  # noqa: E731
    return "\n".join(
        [
            "label: dos",
            "label-id: 0x%s" % disk_id,
            "unit: sectors",
            "",
            "%s : start=%d, size=%d, type=c, bootable" % ((p(1),) + BOOT),
            "%s : start=%d, size=%d, type=83" % ((p(2),) + SETTINGS),
            "%s : start=%d, type=5" % (p(3), EXTENDED_START),
            "%s : start=%d, size=%d, type=83" % ((p(5),) + ROOT_A),
            "%s : start=%d, size=%d, type=83" % ((p(6),) + ROOT_B),
            "%s : start=%d, type=83" % (p(7), BENCH_START),
            "",
        ]
    )


# Settings


def read_key(path):
    """The SSH public key, read as the user who ran sudo."""
    uid, gid = int(os.environ.get("SUDO_UID", os.getuid())), int(os.environ.get("SUDO_GID", os.getgid()))
    if path.startswith("~") and "SUDO_USER" in os.environ:
        path = path.replace("~", "~" + os.environ["SUDO_USER"], 1)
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
    country = (given or "").upper()
    if not country:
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


def settings_files(hostname, user, ssh_key, ssid, password, country):
    """{file name: text} for the settings partition: settings.json and
    wifi.json (the network with its WPA2 PSK, derived from the password)."""
    if not HOSTNAME.fullmatch(hostname):
        raise FlashError("host name %r: use a-z, 0-9 and -" % hostname)
    if not USER.fullmatch(user) or user == "root":
        raise FlashError("user name %r: use a-z, 0-9, _ and -, starting with a letter" % user)
    if not 8 <= len(password) <= 63:
        raise FlashError("a WPA2 password has 8 to 63 characters")
    psk = hashlib.pbkdf2_hmac("sha1", password.encode(), ssid.encode(), 4096, 32).hex()
    settings = {"hostname": hostname, "user": user, "ssh_keys": [ssh_key], "wifi_country": country}
    wifi = {"networks": [{"ssid": ssid, "psk": psk}]}
    return {
        "settings.json": json.dumps(settings, indent=2) + "\n",
        "wifi.json": json.dumps(wifi, indent=2) + "\n",
    }


def write_settings(directory, files):
    """Writes the settings files into the mounted settings partition, owned
    by root (the caller), mode 0600, with an empty ssh/ for the host keys the
    Pi makes on its first boot."""
    for name, text in files.items():
        fd = os.open(os.path.join(directory, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(os.path.join(directory, name), 0o600)
    os.makedirs(os.path.join(directory, "ssh"), mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)


def kept_settings(name):
    """settings.json of a card's settings partition, read-only, or None."""
    with tempfile.TemporaryDirectory(prefix="bench-flash-") as mnt:
        if subprocess.run(["mount", "-t", "ext4", "-o", "ro", partition_path(name, 2), mnt]).returncode:
            return None
        try:
            with open(os.path.join(mnt, "settings.json")) as f:
                data = json.load(f)
            if not HOSTNAME.fullmatch(data["hostname"]) or not USER.fullmatch(data["user"]) or not data["ssh_keys"]:
                return None
            networks = []
            if os.path.exists(os.path.join(mnt, "wifi.json")):
                with open(os.path.join(mnt, "wifi.json")) as f:
                    networks = [n["ssid"] for n in json.load(f)["networks"]]
            data["networks"] = networks
            return data
        except (OSError, ValueError, KeyError, TypeError):
            return None
        finally:
            subprocess.run(["umount", mnt], check=True)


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


def write_image(image, fd, skip=None):
    """Decompresses image into the open file descriptor from offset 0.
    skip=(start, end) in bytes: that range of the card is left untouched.
    Returns (bytes in the image, the image's MBR sector)."""
    total = 0
    first = b""
    with lzma.open(image, "rb") as src:
        for chunk in iter(lambda: src.read(CHUNK), b""):
            if not first:
                first = chunk[:SECTOR]
            start, end = total, total + len(chunk)
            pieces = [(start, chunk)]
            if skip and start < skip[1] and end > skip[0]:
                pieces = []
                if start < skip[0]:
                    pieces.append((start, chunk[: skip[0] - start]))
                if end > skip[1]:
                    pieces.append((skip[1], chunk[skip[1] - start :]))
            for offset, data in pieces:
                os.lseek(fd, offset, os.SEEK_SET)
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
            total = end
    os.fsync(fd)
    return total, first


def run(*cmd, **kw):
    kw.setdefault("check", True)
    return subprocess.run(cmd, **kw)


def wait_for(path):
    for _ in range(50):
        if os.path.exists(path):
            return
        time.sleep(0.2)
    raise FlashError("%s did not appear" % path)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--image", required=True, help="pi-bench-<branch>-<run>.img.xz, with its .sha256 beside it")
    p.add_argument("--device", required=True, help="the card reader, for example /dev/sdb or /dev/mmcblk0")
    p.add_argument("--hostname", help="the Pi's host name, for example a14-bench (new settings)")
    p.add_argument("--user", help="the user to log in as over SSH (new settings)")
    p.add_argument("--ssh-key", help="SSH public key file, for example ~/.ssh/id_ed25519.pub (new settings)")
    p.add_argument("--wifi-ssid", help="Wi-Fi network name (new settings)")
    p.add_argument("--wifi-country", help="two-letter country (default: iw reg get, else asked)")
    p.add_argument("--new-settings", action="store_true", help="replace the settings a re-flashed card has")
    args = p.parse_args(argv)

    if os.geteuid() != 0:
        raise FlashError("needs root: run it with sudo")
    image = os.path.abspath(args.image)
    if not image.endswith(".img.xz") or not os.path.isfile(image):
        raise FlashError("%s is not an .img.xz file" % args.image)
    name, model, size = check_device(args.device)
    disk = "/dev/" + name
    step("checking %s against its .sha256" % os.path.basename(image))
    check_sha256(image)

    step("%s: %s, %.1f GB; everything on it except its bench settings will be overwritten" % (disk, model, size / 1e9))
    answer = input("Type the device name (%s) to write to it: " % name).strip()
    if answer not in (name, disk):
        raise FlashError("not confirmed: nothing written")
    unmount_all(name)

    with open(disk, "rb") as f:
        def read_at(offset, n):
            f.seek(offset)
            return f.read(n)

        state = card_state(read_at)
    kept = None if args.new_settings or not state["settings"] else kept_settings(name)
    files = None
    if kept:
        step("re-flash: keeping the settings partition: host %s, user %s, Wi-Fi %s"
             % (kept["hostname"], kept["user"], ", ".join(kept["networks"]) or "none"))
        if any((args.hostname, args.user, args.ssh_key, args.wifi_ssid)):
            step("--hostname, --user, --ssh-key and --wifi-ssid are not used; --new-settings replaces the settings")
    else:
        missing = [o for o, v in (("--hostname", args.hostname), ("--user", args.user), ("--ssh-key", args.ssh_key),
                                  ("--wifi-ssid", args.wifi_ssid)) if not v]
        if missing:
            raise FlashError("new settings need %s" % ", ".join(missing))
        ssh_key = read_key(args.ssh_key)
        country = wifi_country(args.wifi_country)
        password = getpass.getpass("Wi-Fi password for %s (hidden): " % args.wifi_ssid)
        files = settings_files(args.hostname.lower(), args.user, ssh_key, args.wifi_ssid, password, country)

    step("writing %s to %s%s" % (os.path.basename(image), disk, " around the settings partition" if kept else ""))
    t0 = time.monotonic()
    skip = (SETTINGS[0] * SECTOR, (SETTINGS[0] + SETTINGS[1]) * SECTOR) if kept else None
    fd = os.open(disk, os.O_RDWR | os.O_EXCL)
    try:
        written, mbr = write_image(image, fd, skip)
        step("wrote %d MiB in %.0f s" % (written >> 20, time.monotonic() - t0))
        # Slot B starts empty.
        os.lseek(fd, ROOT_B[0] * SECTOR, os.SEEK_SET)
        os.write(fd, bytes(4 << 20))
        os.fsync(fd)
    finally:
        os.close(fd)
    disk_id = "%08x" % int.from_bytes(mbr[440:444], "little")

    step("partition table: boot, settings, root A and B (4 GiB each), /srv/bench (disk id %s)" % disk_id)
    run("sfdisk", "--quiet", "--wipe", "never", disk, input=sfdisk_script(name, disk_id), text=True)
    run("partx", "-u", disk, check=False)
    run("udevadm", "settle", check=False)
    for n in (1, 2, 5, 6, 7):
        wait_for(partition_path(name, n))

    step("growing root A to fill its slot")
    run("e2fsck", "-f", "-y", "-q", partition_path(name, 5), check=False, capture_output=True)
    run("resize2fs", partition_path(name, 5), capture_output=True)
    if state["bench"] and kept:
        step("keeping /srv/bench (%s)" % partition_path(name, 7))
    else:
        step("making /srv/bench (%s)" % partition_path(name, 7))
        run("mkfs.ext4", "-q", "-F", "-L", BENCH_LABEL, partition_path(name, 7))

    if files:
        with tempfile.TemporaryDirectory(prefix="bench-flash-") as mnt:
            run("mount", "-t", "ext4", partition_path(name, 2), mnt)
            try:
                write_settings(mnt, files)
            finally:
                run("umount", mnt)
        step("wrote the settings to the settings partition (%s), mode 0600" % partition_path(name, 2))
    os.sync()
    if shutil.which("udisksctl"):
        r = subprocess.run(["udisksctl", "power-off", "--no-user-interaction", "-b", disk], capture_output=True, text=True)
        step("powered off the reader" if r.returncode == 0 else "could not power off the reader: %s" % r.stderr.strip())
    step("done: put the card in the Pi (docs/pi-bench.md, Wiring)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FlashError as e:
        print("flash: %s" % e, file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        print("flash: %s failed (exit %d)" % (" ".join(e.cmd), e.returncode), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("flash: interrupted", file=sys.stderr)
        sys.exit(130)
