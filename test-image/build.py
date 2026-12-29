#!/usr/bin/env python3
"""Builds the drive image of the Zenbook A14 test image. Two builds from one commit are the same.

    build.py --out DIR [--work DIR] [--kernel-deb FILE --dtb FILE]

Runs as root on an arm64 Debian or Ubuntu with mmdebstrap. Every other tool (GRUB, mtools,
alsatplg, zstd) comes from the pinned Ubuntu snapshot, in a root of its own, so the host's versions
do not matter. Writes DIR/a14-test-image.img; the inputs and their SHA-256 are in inputs.json.
"""

import argparse
import concurrent.futures
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.dont_write_bytecode = True

SPEC = importlib.util.spec_from_file_location("a14_setup", REPO / "setup" / "a14-setup.py")
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)

IMAGE = "a14-test-image.img"
SNAPSHOT = "https://snapshot.ubuntu.com/ubuntu"
LINUX_FIRMWARE = "https://cdn.kernel.org/pub/linux/kernel/firmware/linux-firmware-{tag}.tar.xz"
RELEASE = "https://github.com/{repository}/releases/download/{tag}/{name}"
WARN_SIZE, MAX_SIZE = 700_000_000, 1_000_000_000

TOOLS = ("alsa-utils", "dosfstools", "fdisk", "grub-common", "grub-efi-arm64-bin", "m4", "mtools",
         "python3", "zstd")
PACKAGES = ("alsa-ucm-conf", "alsa-utils", "dbus", "efibootmgr", "ethtool", "iproute2",
            "iputils-ping", "iw", "kmod", "libpam-systemd", "mesa-vulkan-drivers",
            "openssh-server", "procps", "python3", "stress-ng", "systemd", "systemd-sysv", "udev",
            "util-linux-extra", "v4l-utils", "vkmark", "wireless-regdb", "wpasupplicant", "zstd")
# The linux-firmware files the A14 uses: Wi-Fi, Bluetooth, GPU, audio and compute DSP.
FIRMWARE = ("ath12k/QCC2072/", "qca/orn", "qcom/gen80100_", "qcom/glymur/", "qcom/eliza/cdspr.jsn")

ENABLE = ("a14-test-rearm", "a14-heartbeat", "a14-netconsole", "ssh", "systemd-networkd")
# Nothing runs on a timer or writes to a disk or an EFI variable during a run.
MASK = ("apt-daily.timer", "apt-daily-upgrade.timer", "dpkg-db-backup.timer", "e2scrub_all.timer",
        "e2scrub_reap.service", "fstrim.timer", "motd-news.timer",
        "sshd-keygen.service", "systemd-networkd-wait-online.service", "systemd-pstore.service",
        "wpa_supplicant.service")
# Not needed in memory, or different in every build.
REMOVE = ("boot", "etc/machine-id", "etc/resolv.conf", "etc/ssh/ssh_host_*", "usr/share/doc",
          "usr/share/info", "usr/share/locale", "usr/share/man", "usr/share/lintian",
          "var/cache/apt", "var/cache/debconf", "var/cache/ldconfig", "var/lib/apt/lists",
          "var/lib/dbus/machine-id", "var/lib/dpkg/*-old", "var/lib/systemd/catalog/database",
          "var/log/*", "etc/*-", "tmp/*", "run/*")

GRUB_MODULES = "part_gpt fat normal configfile linux fdt smbios regexp test echo search"
VOLUME_ID = "A14A14A1"
# In the EFI program: take grub.cfg from the partition with the image's volume ID. GRUB's $cmdpath
# is empty here.
GRUB_EARLY = f"""search --no-floppy --set=root --fs-uuid {VOLUME_ID[:4]}-{VOLUME_ID[4:]}
configfile /grub.cfg
"""
COMMAND_LINE = ("clk_ignore_unused pd_ignore_unused regulator_ignore_unused softlockup_panic=1 "
                "hung_task_panic=1 panic=10 module_blacklist=nvme console=tty0")
GRUB_CFG = f"""set default=0
set timeout=0
smbios --type 1 --get-string 5 --set product
menuentry "A14 test image" {{
    echo "Loading the test image ..."
    if regexp "{setup.MODEL}" "$product"; then
        linux /vmlinuz {COMMAND_LINE}
        devicetree /a14.dtb
    else
        linux /vmlinuz {COMMAND_LINE} console=ttyAMA0
    fi
    initrd /root.cpio.zst /run.cpio /firmware.cpio
}}
"""

MIB = 1 << 20
GPT_ESP = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"        # an EFI system partition
FREE = 96 * MIB         # room on the FAT file system for the Pi's firmware.cpio
# Fixed, so that two builds are the same; the sticks they are on never meet in one machine.
DISK_ID = "A14A14A1-0000-4000-8000-000000000001"
PARTITION_ID = "A14A14A1-0000-4000-8000-000000000002"


class Failure(Exception):
    pass


def say(text):
    print(f"build: {time.strftime('%H:%M:%S')} {text}", flush=True)


def run(*argv, **options):
    subprocess.run([str(a) for a in argv], check=True, **options)


# The archive

def cpio_header(number, mode, uid, gid, mtime, size, rdev, name, links=1):
    fields = (number, mode, uid, gid, links, mtime, size, 0, 0, os.major(rdev), os.minor(rdev),
              len(name) + 1, 0)
    data = b"070701" + b"".join(b"%08X" % f for f in fields) + name + b"\0"
    return data + bytes(-len(data) % 4)


def sorted_paths(root):
    """Every path below root, a directory before what it holds, in byte order."""
    for name in sorted(os.listdir(os.fsencode(root))):
        path = os.path.join(os.fsencode(root), name)
        yield path
        if os.path.isdir(path) and not os.path.islink(path):
            yield from sorted_paths(path)


def write_cpio(root, out, epoch):
    """The tree as a newc archive: sorted, numbered from 1, no time later than epoch. The names of
    a hard-linked file (Ubuntu's coreutils has over a hundred) share a number, and the last one
    has the data."""
    top, paths, linked = os.fsencode(root), list(sorted_paths(root)), {}
    for number, path in enumerate(paths, 1):
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode):
            linked.setdefault((info.st_dev, info.st_ino), []).append((number, path))
    for number, path in enumerate(paths, 1):
        info = os.lstat(path)
        kind = stat.S_IFMT(info.st_mode)
        names = linked.get((info.st_dev, info.st_ino), [(number, path)])
        size = info.st_size if kind == stat.S_IFREG and path == names[-1][1] else 0
        target = os.readlink(path) if kind == stat.S_IFLNK else b""
        device = info.st_rdev if kind in (stat.S_IFCHR, stat.S_IFBLK) else 0
        out.write(cpio_header(names[0][0], info.st_mode, info.st_uid, info.st_gid,
                              min(int(info.st_mtime), epoch), size or len(target), device,
                              os.path.relpath(path, top), len(names)))
        if size:
            with open(path, "rb") as stream:
                shutil.copyfileobj(stream, out, MIB)
        out.write(target + bytes(-(size or len(target)) % 4))
    out.write(empty_archive(len(paths) + 1))


def empty_archive(number=1):
    return cpio_header(number, 0, 0, 0, 0, 0, 0, b"TRAILER!!!")


# Roots from the snapshot

def bootstrap(target, packages, ubuntu):
    suite, base = ubuntu["suite"], f"{SNAPSHOT}/{ubuntu['snapshot']}"
    sources = [f"deb [check-valid-until=no] {base} {name} main universe"
               for name in (suite, f"{suite}-updates", f"{suite}-security")]
    run("mmdebstrap", "--mode=root", "--variant=minbase", "--format=directory",
        "--aptopt=Acquire::Retries \"5\"", "--dpkgopt=path-exclude=/usr/share/doc/*",
        "--dpkgopt=path-exclude=/usr/share/man/*", "--include=" + ",".join(packages), suite,
        target, *sources)


class Tools:
    """Programs of the tools root, with the work folder at /work and this repository at /repo."""

    def __init__(self, root, work):
        self.root, self.work = root, work

    def __enter__(self):
        for source, name in ((self.work, "work"), (REPO, "repo"), ("/dev", "dev"),
                             ("/proc", "proc")):
            (self.root / name).mkdir(exist_ok=True)
            run("mount", "--bind", source, self.root / name)
        return self

    def __exit__(self, *_):
        for name in ("proc", "dev", "repo", "work"):
            run("umount", self.root / name)

    def run(self, *argv, **options):
        run("chroot", self.root, *argv, **options)


# The root file system

def read_links(whence):
    """{link: target path} of the Link lines in linux-firmware's WHENCE."""
    links = {}
    for link, target in re.findall(r"^Link: (.+?) -> (.+)$", whence, re.M):
        links[link.replace("\\", "")] = target.strip().replace("\\", "")
    return links


def unpack_firmware(archive, target):
    """The A14's files of linux-firmware, with the links WHENCE lists for them."""
    links = {}
    with tarfile.open(archive, "r|xz") as source:
        for member in source:
            name = member.name.split("/", 1)[-1]
            if name == "WHENCE":
                links = read_links(source.extractfile(member).read().decode())
            elif member.isfile() and name.startswith(FIRMWARE):
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "wb") as out:
                    shutil.copyfileobj(source.extractfile(member), out)
                path.chmod(0o644)
    for link, goal in sorted(links.items()):
        if link.startswith(FIRMWARE):
            path = target / link
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(goal)
            if not path.exists():
                raise Failure(f"firmware link {link} -> {goal} leads nowhere; add it to FIRMWARE")
    for prefix in FIRMWARE:
        folder, _, start = prefix.rpartition("/")
        if not any(p.name.startswith(start) for p in (target / folder).glob("*")):
            raise Failure(f"linux-firmware has no {prefix}*")


def install_kernel(root, deb, work):
    """The kernel's modules into the root; returns its release and image."""
    package, _, _ = setup.deb_fields(deb)
    release = package.removeprefix("linux-image-")
    unpacked = work / "kernel"
    run("dpkg-deb", "-x", deb, unpacked)
    found = [p for p in (unpacked / "lib/modules" / release, unpacked / "usr/lib/modules" / release)
             if p.is_dir()]
    if not found:
        raise Failure(f"{deb} holds no modules of {release}")
    (root / "usr/lib/modules").mkdir(exist_ok=True)
    run("cp", "-a", found[0], root / "usr/lib/modules/")
    for name in ("build", "source"):
        (root / "usr/lib/modules" / release / name).unlink(missing_ok=True)
    run("chroot", root, "depmod", release)
    return release, unpacked / "boot" / f"vmlinuz-{release}"


def copy_files(root):
    """test-image/files, the programs the services import and the sound configuration."""
    for source in sorted((HERE / "files").rglob("*")):
        if source.is_file():
            target = root / source.relative_to(HERE / "files")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o755 if source.stat().st_mode & 0o100 else 0o644)
    library = root / "usr/lib/a14"
    library.mkdir()
    shutil.copyfile(REPO / "tools/netconsole.py", library / "netconsole.py")
    shutil.copyfile(REPO / "load/load-test.py", library / "load_test.py")
    for source, target, mode in setup.FILES[5]:
        path = root / target.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / "setup" / source, path)
        path.chmod(mode)
    for link, target in setup.LINKS[5]:
        path = root / link.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)


def set_services(root):
    for name in MASK:
        (root / "etc/systemd/system" / name).unlink(missing_ok=True)
        (root / "etc/systemd/system" / name).symlink_to("/dev/null")
    # No file system of the laptop's disk or of the bench drive is mounted.
    generators = root / "etc/systemd/system-generators"
    generators.mkdir(parents=True, exist_ok=True)
    (generators / "systemd-gpt-auto-generator").unlink(missing_ok=True)
    (generators / "systemd-gpt-auto-generator").symlink_to("/dev/null")
    (root / "etc/fstab").write_text("")
    # Ubuntu's ssh.service requires ssh.socket, which would open the port with no host key too.
    run("chroot", root, "systemctl", "disable", "ssh.socket")
    run("chroot", root, "systemctl", "enable", *(f"{name}.service" for name in ENABLE))


def clean(root):
    for pattern in REMOVE:
        for path in sorted(root.glob(pattern)):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
    for path in sorted(root.rglob("__pycache__")):
        shutil.rmtree(path)
    shutil.rmtree(root / "dev")
    (root / "dev").mkdir()
    # The kernel opens /dev/console for the first process before anything mounts /dev.
    os.mknod(root / "dev/console", 0o600 | stat.S_IFCHR, os.makedev(5, 1))
    (root / "etc/machine-id").write_text("")        # systemd makes one for each boot
    (root / "etc/hostname").write_text("a14-test-image\n")
    (root / "etc/hosts").write_text("127.0.0.1 localhost a14-test-image\n")
    (root / "init").symlink_to("usr/lib/systemd/systemd")


def folder_sizes(root):
    """{folder: bytes of the files below it}, for every folder below root; the first name of a
    hard-linked file counts."""
    sizes, seen = {}, set()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_ino not in seen:
            seen.add(info.st_ino)
            for parent in path.relative_to(root).parents:
                sizes[parent] = sizes.get(parent, 0) + info.st_size
    return sizes


def dead_units(root):
    """Units that require a masked unit: systemd leaves them out without a message."""
    units = root / "etc/systemd/system"
    return [f"{link.parent.name.removesuffix('.requires')} requires the masked {link.name}"
            for link in sorted(units.glob("*.requires/*"))
            if (units / link.name).is_symlink()
            and os.readlink(units / link.name) == "/dev/null"]


def check_root(root):
    """What must and must not be in the image."""
    problems = [f"no {name}" for name in ("usr/lib/systemd/systemd", "usr/sbin/sshd",
                                          "usr/bin/vkmark", "usr/bin/media-ctl",
                                          "usr/sbin/hwclock", "usr/bin/efibootmgr",
                                          "usr/bin/alsaucm", "usr/lib/firmware/regulatory.db",
                                          setup.TOPOLOGY_TARGET.replace("/lib/", "usr/lib/", 1))
                if not (root / name).exists()]
    problems += dead_units(root)
    if "\nnetdev:" not in (root / "etc/group").read_text():
        problems.append("no group netdev, which the Wi-Fi configuration names")
    asus = [p.name for p in (root / "usr/lib/firmware").rglob("*") if re.search(
        r"8480|adsp_dtbs|cdsp_dtbs|\.b17$", p.name)]
    if asus:
        problems.append(f"ASUS firmware in the image: {', '.join(asus)}")
    for pattern in ("etc/ssh/ssh_host_*", "root/.ssh/*", "etc/a14-run.json"):
        problems += [f"{p.relative_to(root)} in the image" for p in root.glob(pattern)]
    for text in (root / "etc/shadow").read_text().splitlines():
        if text.split(":")[1] not in ("*", "!", "!*"):
            problems.append(f"the user {text.split(':')[0]} has a password")
    if problems:
        raise Failure("; ".join(problems))


# The drive

def drive_size(files):
    """Bytes of the FAT partition: the files, room for the Pi's archives, whole MiB."""
    content = sum(path.stat().st_size for path in files)
    return (content * 101 // 100 + FREE + MIB - 1) // MIB * MIB


def make_drive(tools, folder, out, epoch):
    """folder's tree on a FAT32 EFI system partition in a GPT."""
    paths = [Path(os.fsdecode(p)) for p in sorted_paths(folder)]
    for path in paths:
        os.utime(path, (epoch, epoch))
    size = drive_size([p for p in paths if p.is_file()])
    partition = tools.work / "esp.img"
    partition.unlink(missing_ok=True)
    with open(partition, "wb") as stream:
        stream.truncate(size)
    env = dict(os.environ, TZ="UTC", MTOOLS_SKIP_CHECK="1")
    # --invariant sets a volume ID too, so -i comes after it.
    tools.run("mkfs.vfat", "--invariant", "-F", "32", "-n", "A14TEST", "-i", VOLUME_ID,
              "/work/esp.img", env=env)
    with open(partition, "rb") as stream:
        stream.seek(67)
        if stream.read(4) != int(VOLUME_ID, 16).to_bytes(4, "little"):
            raise Failure(f"the file system does not have the volume ID {VOLUME_ID}")
    for path in paths:
        name = path.relative_to(folder)
        if path.is_dir():
            tools.run("mmd", "-i", "/work/esp.img", f"::{name}", env=env)
        else:
            tools.run("mcopy", "-m", "-i", "/work/esp.img",
                      f"/work/{path.relative_to(tools.work)}", f"::{name}", env=env)
    whole = tools.work / IMAGE
    with open(whole, "wb") as stream:
        stream.truncate(size + 2 * MIB)
    tools.run("sfdisk", "--quiet", f"/work/{IMAGE}", text=True, input=(
        f"label: gpt\nlabel-id: {DISK_ID}\n"
        f"start=1MiB, size={size // 512}, type={GPT_ESP}, uuid={PARTITION_ID}, "
        f"name=\"A14 test image\"\n"))
    with open(partition, "rb") as source, open(whole, "r+b") as target:
        target.seek(MIB)
        while block := source.read(MIB):
            if block.strip(b"\0"):
                target.write(block)
            else:
                target.seek(len(block), os.SEEK_CUR)
    out.mkdir(parents=True, exist_ok=True)
    shutil.move(whole, out / IMAGE)
    return out / IMAGE


# The build

def git(*argv):
    return subprocess.run(["git", "-c", f"safe.directory={REPO}", "-C", REPO, *argv],
                          stdout=subprocess.PIPE, text=True, check=True).stdout.strip()


def topology(argv):
    """`_topology ARCHIVE OUT`, in the tools root: the sound topology as a14-setup.py builds it."""
    args = types.SimpleNamespace(topology_source=argv[0])
    Path(argv[1]).write_bytes(setup.build_topology(types.SimpleNamespace(
        args=args, cache=Path("/work"))))


def fetch_inputs(args, inputs, cache):
    """The kernel package, its device tree, linux-firmware and the topology source, checked."""
    kernel, firmware = inputs["kernel"], inputs["linux_firmware"]
    files = {}
    for key in ("deb", "dtb"):
        given = args.kernel_deb if key == "deb" else args.dtb
        files[key] = given or setup.fetch(RELEASE.format(
            repository=setup.REPOSITORY, tag=kernel["tag"], name=kernel[key]),
            cache / kernel[key], kernel[f"{key}_sha256"])
    files["firmware"] = setup.fetch(LINUX_FIRMWARE.format(tag=firmware["tag"]),
                                    cache / f"linux-firmware-{firmware['tag']}.tar.xz",
                                    firmware["sha256"])
    files["topology"] = setup.fetch(setup.TOPOLOGY_URL, cache / "topology.tar.gz",
                                    setup.TOPOLOGY_SHA256)
    return files


def build(args):
    epoch = int(git("log", "-1", "--format=%ct"))
    commit = git("rev-parse", "HEAD")
    os.environ.update(SOURCE_DATE_EPOCH=str(epoch), LC_ALL="C.UTF-8", TZ="UTC")
    os.umask(0o022)
    inputs = json.loads((HERE / "inputs.json").read_text())
    work = args.work.resolve()
    work.mkdir(parents=True)
    say("fetching the inputs")
    files = fetch_inputs(args, inputs, work / "inputs")
    say("making the tools root and the image's root from the Ubuntu snapshot")
    root = work / "root"
    with concurrent.futures.ThreadPoolExecutor() as pool:       # the snapshot server is slow
        for job in [pool.submit(bootstrap, target, packages, inputs["ubuntu"])
                    for target, packages in ((work / "tools", TOOLS), (root, PACKAGES))]:
            job.result()
    say("installing the kernel, the firmware and the A14's files")
    release, vmlinuz = install_kernel(root, files["deb"], work)
    unpack_firmware(files["firmware"], root / "usr/lib/firmware")
    copy_files(root)
    set_services(root)
    (root / "usr/lib/a14/image.json").write_text(json.dumps(
        {"commit": commit, "kernel": release, "snapshot": inputs["ubuntu"]["snapshot"],
         "linux_firmware": inputs["linux_firmware"]["tag"]}) + "\n")
    drive = work / "drive"
    (drive / "EFI/BOOT").mkdir(parents=True)
    with Tools(work / "tools", work) as tools:
        target = root / setup.TOPOLOGY_TARGET.replace("/lib/", "usr/lib/", 1)
        target.parent.mkdir(parents=True, exist_ok=True)
        tools.run("python3", "-I", "/repo/test-image/build.py", "_topology",
                  f"/work/{files['topology'].relative_to(work)}",
                  f"/work/{target.relative_to(work)}")
        clean(root)
        check_root(root)
        sizes = folder_sizes(root)
        say(f"packing the root, {sizes[Path('.')] // MIB} MiB; the largest folders:")
        for path, size in sorted(sizes.items(), key=lambda item: -item[1])[1:25]:
            say(f"  {size // MIB:5} MiB {path}")
        packer = subprocess.Popen(["chroot", work / "tools", "zstd", "-q", "-19", "-T4", "-o",
                                   "/work/drive/root.cpio.zst"], stdin=subprocess.PIPE)
        with packer.stdin:
            write_cpio(root, packer.stdin, epoch)
        if packer.wait() != 0:
            raise Failure("zstd failed")
        say("making the drive")
        (work / "early.cfg").write_text(GRUB_EARLY)
        tools.run("grub-mkstandalone", "-O", "arm64-efi", "-o", "/work/drive/EFI/BOOT/BOOTAA64.EFI",
                  f"--modules={GRUB_MODULES}", f"--install-modules={GRUB_MODULES}", "--locales=",
                  "--fonts=", "--themes=", "boot/grub/grub.cfg=/work/early.cfg")
        shutil.copyfile(vmlinuz, drive / "vmlinuz")
        shutil.copyfile(files["dtb"], drive / "a14.dtb")
        (drive / "grub.cfg").write_text(GRUB_CFG)
        for name in ("run.cpio", "firmware.cpio"):
            (drive / name).write_bytes(empty_archive())
        image = make_drive(tools, drive, args.out.resolve(), epoch)
    parts = ", ".join(f"{p.name} {p.stat().st_size}" for p in sorted(drive.rglob("*"))
                      if p.is_file())
    say(f"files: {parts}")
    say(f"{image}: {image.stat().st_size} bytes, kernel {release}, commit {commit}, "
        f"SHA-256 {setup.sha256_file(image)}")
    if image.stat().st_size > MAX_SIZE:
        raise Failure(f"the image is larger than {MAX_SIZE} bytes")
    if image.stat().st_size > WARN_SIZE:
        print(f"::warning::the test image has {image.stat().st_size} bytes, over {WARN_SIZE}")


def main(argv):
    if argv[:1] == ["_topology"]:
        topology(argv[1:])
        return 0
    parser = argparse.ArgumentParser(description="Builds the drive image of the A14 test image.")
    parser.add_argument("--out", type=Path, required=True, help="folder for the image")
    parser.add_argument("--work", type=Path, default=Path("/var/tmp/a14-test-image"),
                        help="a folder that does not exist yet, for the work files")
    parser.add_argument("--kernel-deb", type=Path, metavar="FILE",
                        help="another linux-image package; needs --dtb")
    parser.add_argument("--dtb", type=Path, metavar="FILE", help="its device tree")
    args = parser.parse_args(argv)
    if bool(args.kernel_deb) != bool(args.dtb):
        parser.error("--kernel-deb and --dtb go together")
    if os.geteuid() != 0:
        parser.error("needs root")
    try:
        build(args)
    except (Failure, setup.Failure, subprocess.CalledProcessError) as error:
        print(f"build: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
