#!/usr/bin/env python3
"""Set up Ubuntu Concept 26.10 on the ASUS Zenbook A14 (UX3407NA).

Run once after a normal install of the Concept image. It installs the A14 kernel built by this
repository's kernel workflow with its device tree and boot entry, the firmware (through
firmware/a14-firmware.py), the sound topology and UCM files, the CPU cap, the battery charge limit
and the Wi-Fi regulatory domain, then rebuilds the initramfs and GRUB. The Concept kernel stays as
a fallback entry; Windows, the disk layout and disk encryption are never touched.

Commands: install [--dry-run], status, uninstall. Run with --help for the options.
"""

import argparse
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIRMWARE_SCRIPT = HERE.parent / "firmware" / "a14-firmware.py"

MODEL = "UX3407NA"
DISTRIBUTION = ("ubuntu", "26.10")

# Kernel releases published by this repository's kernel workflow (see specs/KERNEL-BUILD.md).
REPOSITORY = "raw-iq/zenbook-a14-linux"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
DTB_NAME = "glymur-asus-zenbook-a14-ux3407na.dtb"
SUMS_NAME = "SHA256SUMS"
USER_AGENT = "a14-setup"

# The A14 sound topology, built from linux-msm/audioreach-topology at a pinned commit.
TOPOLOGY_COMMIT = "31eaaac08da364cb346681b132129028b9c583f4"
TOPOLOGY_URL = ("https://github.com/linux-msm/audioreach-topology/archive/"
                f"{TOPOLOGY_COMMIT}.tar.gz")
TOPOLOGY_SHA256 = "e8d984dffc1aad4c53c403ab7f45046b7a53202b65944f249c46cd97599ab49e"
TOPOLOGY_SOURCE = "glymur/GLYMUR-ASUS-Zenbook-A14-UX3407NA.m4"
TOPOLOGY_NAME = "GLYMUR-ASUS-Zenbook-A14-UX3407NA-tplg.bin"

# The UCM files go beside alsa-ucm-conf's. ALSA looks the card up as
# conf.d/<driver>/<long name>.conf, and the long name comes from the A14's DMI strings.
UCM = "/usr/share/alsa/ucm2"
UCM_CARD = "GLYMUR-ASUS-Zenbook-A14-UX3407NA.conf"
UCM_LONG_NAME = "ASUSTeKCOMPUTERINC.-ZenbookA14UX3407NA-1.0-UX3407NA"

# What the initramfs of the A14 kernel must hold besides the DSP firmware.
CPU_CAP_HOOK = "a14-cpu-cap-early"

STEPS = {1: "checks", 2: "kernel", 3: "boot entry", 4: "firmware", 5: "sound", 6: "CPU cap",
         7: "battery and Wi-Fi", 8: "initramfs and GRUB", 9: "manifest"}

# Files from setup/ per step: (source under setup/, target, mode).
FILES = {
    3: [("grub/09_a14-kernel", "/etc/grub.d/09_a14-kernel", 0o755),
        ("grub/90-a14.cfg", "/etc/default/grub.d/90-a14.cfg", 0o644)],
    5: [(f"ucm/{UCM_CARD}", f"{UCM}/Qualcomm/glymur/{UCM_CARD}", 0o644),
        ("ucm/A14-UX3407NA-HiFi.conf", f"{UCM}/Qualcomm/glymur/A14-UX3407NA-HiFi.conf", 0o644)],
    6: [("cpu-cap/a14-cpu-cap", "/usr/local/sbin/a14-cpu-cap", 0o755),
        ("cpu-cap/a14-cpu-cap.service", "/etc/systemd/system/a14-cpu-cap.service", 0o644),
        ("cpu-cap/dracut/module-setup.sh",
         "/usr/lib/dracut/modules.d/90a14-cpu-cap/module-setup.sh", 0o755),
        ("cpu-cap/dracut/a14-cpu-cap-early.sh",
         "/usr/lib/dracut/modules.d/90a14-cpu-cap/a14-cpu-cap-early.sh", 0o755),
        ("cpu-cap/90-a14-cpu-cap.conf", "/etc/dracut.conf.d/90-a14-cpu-cap.conf", 0o644)],
    7: [("udev/90-a14-charge-limit.rules", "/etc/udev/rules.d/90-a14-charge-limit.rules",
         0o644)],
}
LINKS = {
    5: [(f"{UCM}/conf.d/glymur/{UCM_LONG_NAME}.conf", f"../../Qualcomm/glymur/{UCM_CARD}")],
    6: [("/etc/systemd/system/sysinit.target.wants/a14-cpu-cap.service",
         "/etc/systemd/system/a14-cpu-cap.service")],
}
TOPOLOGY_TARGET = f"/lib/firmware/updates/qcom/glymur/{TOPOLOGY_NAME}"
REGDOM_TARGET = "/etc/modprobe.d/a14-regdom.conf"
GRUB_CFG_TARGET = "/etc/default/grub.d/90-a14.cfg"
# Written by uninstall in place of 90-a14.cfg while an A14 kernel it cannot remove still runs.
GRUB_KEPT_SOURCE = "grub/90-a14-kept.cfg"

# File system root. None for a normal run; the unit tests set a temporary directory with
# set_root(), and then root is not needed and no unit or GRUB state of the host is touched.
ROOT = None


def set_root(root):
    global ROOT, STATE, MANIFEST, BACKUP
    ROOT = Path(root).resolve() if root else None
    STATE = "/var/lib/a14-setup"
    MANIFEST = STATE + "/manifest.json"
    BACKUP = STATE + "/backup"


set_root(None)


def host(path):
    """The path of a system path (/etc/...) under ROOT."""
    return (ROOT / str(path).lstrip("/")) if ROOT else Path(path)


class Failure(Exception):
    """A check failed; the message is the reason."""


def say(*parts):
    print(*parts, flush=True)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def version_key(text):
    """Order release names as sort -V does: runs of digits compare as numbers."""
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.findall(r"\d+|\D+", text)]


def is_a14(release):
    return release.endswith("-a14") or "-a14-" in release


def machine():
    return os.uname().machine


def running_release():
    return os.uname().release


def run(command, what=None):
    """Run an outside program; return its output, or fail with its last lines."""
    result = subprocess.run([str(c) for c in command], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        tail = " | ".join(result.stdout.strip().splitlines()[-5:])
        raise Failure(f"{what or command[0]} failed (exit {result.returncode}): {tail}")
    return result.stdout


# Manifest: every file, package and setting this script installed, with what was there before.

def read_manifest():
    path = host(MANIFEST)
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise Failure(f"{MANIFEST} is not valid JSON: {error}")


def empty_manifest():
    return {"version": 1, "files": [], "dirs": [], "packages": [], "firmware": None}


def write_atomic(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".a14-setup-new")
    with open(temporary, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def save_manifest(manifest):
    write_atomic(host(MANIFEST), (json.dumps(manifest, indent=2) + "\n").encode(), 0o644)


def entry_for(manifest, path):
    for item in manifest["files"]:
        if item["path"] == path:
            return item
    return None


# Packages

def installed_version(package):
    result = subprocess.run(["dpkg-query", "-W", "-f=${Status}\t${Version}", package],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if result.returncode != 0:
        return None
    status, _, version = result.stdout.partition("\t")
    return version if status == "install ok installed" else None


def package_owner(path):
    """The package that owns path, or None."""
    result = subprocess.run(["dpkg-query", "-S", path], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    if result.returncode != 0:
        return None
    return result.stdout.split(":", 1)[0].strip() or None


def deb_fields(deb):
    out = run(["dpkg-deb", "-f", deb, "Package", "Version", "Architecture"], "dpkg-deb -f")
    fields = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)
    return fields.get("Package", ""), fields.get("Version", ""), fields.get("Architecture", "")


def deb_member(deb, suffix):
    """The bytes of the one file in a .deb whose path ends with suffix."""
    result = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise Failure(f"dpkg-deb --fsys-tarfile {deb} failed: {result.stderr.decode().strip()}")
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for member in archive:
            if member.isfile() and member.name.lstrip("./").endswith(suffix):
                return archive.extractfile(member).read()
    raise Failure(f"{deb} holds no {suffix}")


# Downloads

def fetch(url, path, sha256=None):
    """Download url to path (kept in the cache); a cached copy with the right hash is reused."""
    if path.is_file() and (sha256 is None or sha256_file(path) == sha256):
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, open(part, "wb") as out:
            shutil.copyfileobj(response, out, 1 << 20)
    except (urllib.error.URLError, OSError) as error:
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        part.unlink(missing_ok=True)
        raise Failure(f"download of {url} failed: {getattr(error, 'reason', error)}")
    if sha256 is not None and sha256_file(part) != sha256:
        digest = sha256_file(part)
        part.unlink()
        raise Failure(f"{url} has SHA-256 {digest}, not {sha256}; deleted")
    part.rename(path)
    return path


def newest_release():
    request = urllib.request.Request(RELEASES_URL, headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            raise Failure(f"{REPOSITORY} has published no kernel release yet; give --kernel FILE")
        raise Failure(f"cannot read the kernel releases of {REPOSITORY}: HTTP {error.code}")
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise Failure(f"cannot read the kernel releases of {REPOSITORY} "
                      f"({getattr(error, 'reason', error)}); without a network give --kernel FILE")


# Firmware installer: run as a separate program; its table and manifest are read as data.

def firmware_module():
    sys.dont_write_bytecode = True  # no __pycache__ beside the firmware script
    spec = importlib.util.spec_from_file_location("a14_firmware", FIRMWARE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.set_root(ROOT)
    return module


def firmware_args(args):
    extra = []
    if args.firmware_package:
        extra += ["--package", args.firmware_package]
    if args.cache:
        extra += ["--cache", args.cache]
    return extra


def firmware_entry(fw, args):
    """The firmware package the install will use: the given file's, or the newest tested."""
    if args.firmware_package:
        digest = sha256_file(args.firmware_package)
        for entry in fw.PACKAGES:
            if entry["sha256"] == digest:
                return entry
        raise Failure(f"{args.firmware_package} is not a firmware package a14-firmware.py has "
                      f"tested (SHA-256 {digest})")
    return max(fw.PACKAGES, key=lambda e: version_key(e["version"]))


# Steps

class Context:
    def __init__(self, args):
        self.args = args
        self.dry_run = getattr(args, "dry_run", False)
        self.cache = Path(args.cache) if args.cache else (
            Path("/var/cache/a14-setup") if ROOT is None and os.geteuid() == 0
            else Path.home() / ".cache" / "a14-setup")
        self.manifest = read_manifest() or empty_manifest()
        self.changed = False
        self.release = None
        self.fw = None
        self.fw_entry = None

    def setup_file(self, source):
        return (HERE / source).read_bytes()


def file_state(path, data, mode):
    """'in place', 'missing' or 'differs' for a file that should hold data with mode."""
    target = host(path)
    if target.is_symlink() or not target.is_file():
        return "missing" if not os.path.lexists(target) else "differs"
    if target.read_bytes() != data:
        return "differs"
    if (target.stat().st_mode & 0o7777) != mode:
        return "differs (mode)"
    return "in place"


def link_state(path, target):
    link = host(path)
    if link.is_symlink():
        return "in place" if os.readlink(link) == target else "differs"
    return "missing" if not os.path.lexists(link) else "differs"


def note_dirs(ctx, path):
    """Record the directories install creates for path, so uninstall can remove them."""
    missing = []
    parent = Path(path).parent
    while not host(parent).exists():
        missing.append(str(parent))
        parent = parent.parent
    for directory in reversed(missing):
        if directory not in ctx.manifest["dirs"]:
            ctx.manifest["dirs"].append(directory)


def record_before(ctx, path, step):
    """Back up what is at path before this script first writes it."""
    item = entry_for(ctx.manifest, path)
    if item is not None:
        return item
    target = host(path)
    before = None
    if target.is_symlink():
        before = {"kind": "link", "target": os.readlink(target)}
    elif target.is_file():
        backup = BACKUP + path
        write_atomic(host(backup), target.read_bytes(), target.stat().st_mode & 0o7777)
        before = {"kind": "file", "backup": backup, "mode": target.stat().st_mode & 0o7777}
    else:
        note_dirs(ctx, path)
    item = {"path": path, "step": step, "before": before}
    ctx.manifest["files"].append(item)
    return item


def put_file(ctx, step, path, data, mode):
    """Install a file; return a short note for the step's line, or None when in place."""
    state = file_state(path, data, mode)
    if state == "in place":
        return None
    if ctx.dry_run:
        return f"would write {path} ({state})"
    if os.path.lexists(host(path)) and entry_for(ctx.manifest, path) is None:
        owner = package_owner(path)
        if owner:
            raise Failure(f"{path} belongs to package {owner}; not changed")
    item = record_before(ctx, path, step)
    target = host(path)
    if target.is_symlink():
        target.unlink()
    write_atomic(target, data, mode)
    item.update({"kind": "file", "sha256": sha256_bytes(data), "mode": mode})
    item.pop("target", None)
    ctx.changed = True
    return f"wrote {path}"


def put_link(ctx, step, path, target):
    state = link_state(path, target)
    if state == "in place":
        return None
    if ctx.dry_run:
        return f"would link {path} -> {target} ({state})"
    if os.path.lexists(host(path)) and entry_for(ctx.manifest, path) is None:
        owner = package_owner(path)
        if owner:
            raise Failure(f"{path} belongs to package {owner}; not changed")
    item = record_before(ctx, path, step)
    link = host(path)
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(link):
        link.unlink()
    os.symlink(target, link)
    item.update({"kind": "link", "target": target})
    item.pop("sha256", None)
    ctx.changed = True
    return f"linked {path}"


def step_line(number, notes, in_place_detail=""):
    notes = [n for n in notes if n]
    if notes:
        say(f"{number} {STEPS[number]}: " + "; ".join(notes))
    else:
        say(f"{number} {STEPS[number]}: in place" + (f" ({in_place_detail})" if in_place_detail
                                                    else ""))


def step_checks(ctx):
    args, reasons = ctx.args, []
    product = read_text(host("/sys/class/dmi/id/product_name"))
    if MODEL not in product:
        reasons.append(f"this is not a Zenbook A14 {MODEL} (DMI product {product or 'unknown'!r})")
    if machine() != "aarch64":
        reasons.append(f"this is {machine()}, not arm64")
    release = os_release()
    if (release.get("ID"), release.get("VERSION_ID")) != DISTRIBUTION:
        reasons.append(f"this is {release.get('PRETTY_NAME', 'an unknown distribution')}, not "
                       f"Ubuntu {DISTRIBUTION[1]}")
    if ROOT is None and os.geteuid() != 0 and not ctx.dry_run:
        reasons.append("install needs root; run it with sudo")
    ctx.fw = firmware_module()
    ctx.fw_entry = firmware_entry(ctx.fw, args)
    bios_text = read_text(host("/sys/class/dmi/id/bios_version"))
    try:
        bios = int(bios_text.rsplit(".", 1)[-1])
    except ValueError:
        bios = None
    if bios is None:
        reasons.append(f"cannot read the BIOS version (DMI bios_version {bios_text!r})")
    elif bios < ctx.fw_entry["min_bios"]:
        reasons.append(f"BIOS {bios_text} is older than {ctx.fw_entry['min_bios']}, which "
                       f"firmware package {ctx.fw_entry['version']} needs; update the BIOS first")
    programs = {"dpkg": "dpkg", "dpkg-deb": "dpkg", "dracut": "dracut", "lsinitrd": "dracut",
                "update-grub": "grub2-common", "m4": "m4", "alsatplg": "alsa-utils"}
    missing = [f"{p} (package {pkg})" for p, pkg in programs.items() if not shutil.which(p)]
    if not (shutil.which("7z") or shutil.which("7zz")):
        missing.append("7z (package 7zip)")
    if missing:
        reasons.append("missing programs: " + ", ".join(missing))
    if args.topology_source:
        digest = sha256_file(args.topology_source)
        if digest != TOPOLOGY_SHA256:
            reasons.append(f"{args.topology_source} has SHA-256 {digest}, not the "
                           f"audioreach-topology {TOPOLOGY_COMMIT[:12]} source archive "
                           f"({TOPOLOGY_SHA256})")
    if reasons:
        raise Failure("; ".join(reasons))
    say(f"1 checks: {MODEL}, arm64, Ubuntu {DISTRIBUTION[1]}, BIOS {bios_text} (at least "
        f"{ctx.fw_entry['min_bios']})")


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def os_release():
    values = {}
    for line in read_text(host("/etc/os-release")).splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value.strip().strip('"')
    return values


def kernel_source(ctx):
    """Return (deb path, dtb bytes, where they came from)."""
    args = ctx.args
    if args.kernel:
        deb = Path(args.kernel)
        package, _, _ = deb_fields(deb)
        release = package[len("linux-image-"):]
        dtb = deb_member(deb, f"linux-image-{release}/qcom/{DTB_NAME}")
        return deb, dtb, f"{deb.name} given with --kernel (SHA-256 {sha256_file(deb)})"
    info = newest_release()
    tag = info.get("tag_name", "")
    assets = {a["name"]: a["browser_download_url"] for a in info.get("assets", [])}
    debs = [n for n in assets if n.startswith("linux-image-") and n.endswith(".deb")]
    if len(debs) != 1 or DTB_NAME not in assets or SUMS_NAME not in assets:
        raise Failure(f"kernel release {tag} lacks its linux-image package, {DTB_NAME} or "
                      f"{SUMS_NAME}")
    folder = ctx.cache / "kernel" / tag
    sums_path = fetch(assets[SUMS_NAME], folder / SUMS_NAME)
    sums = {}
    for line in sums_path.read_text().splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip("*")] = parts[0]
    for name in (debs[0], DTB_NAME):
        if name not in sums:
            raise Failure(f"{SUMS_NAME} of kernel release {tag} lists no {name}")
    deb = fetch(assets[debs[0]], folder / debs[0], sums[debs[0]])
    dtb = fetch(assets[DTB_NAME], folder / DTB_NAME, sums[DTB_NAME]).read_bytes()
    return deb, dtb, f"kernel release {tag} (SHA-256 matches {SUMS_NAME})"


def step_kernel(ctx):
    deb, dtb, origin = kernel_source(ctx)
    package, version, architecture = deb_fields(deb)
    release = package[len("linux-image-"):] if package.startswith("linux-image-") else ""
    if not release or not is_a14(release) or architecture != "arm64":
        raise Failure(f"{deb.name} is {package} {version} ({architecture}), not an arm64 A14 "
                      f"kernel package")
    ctx.release = release
    notes = []
    have = installed_version(package)
    if have != version:
        if ctx.dry_run:
            notes.append(f"would install {package} {version}"
                         + (f" (installed: {have})" if have else ""))
        else:
            item = next((p for p in ctx.manifest["packages"] if p["name"] == package), None)
            if item is None:
                item = {"name": package, "release": release, "before": have}
                ctx.manifest["packages"].append(item)
                save_manifest(ctx.manifest)
            run(["dpkg", "-i", deb], f"dpkg -i {deb.name}")
            item["version"] = version
            ctx.changed = True
            save_manifest(ctx.manifest)
            notes.append(f"installed {package} {version}")
    notes.append(put_file(ctx, 2, f"/boot/dtb-{release}", dtb, 0o644))
    if any(notes):
        notes.append(f"from {origin}")
    step_line(2, notes, f"{package} {version}, /boot/dtb-{release}; from {origin}")


def concept_kernels():
    names = [p.name[len("vmlinuz-"):] for p in host("/boot").glob("vmlinuz-*")]
    return sorted((n for n in names if not is_a14(n)), key=version_key, reverse=True)


def step_boot_entry(ctx):
    notes = [put_file(ctx, 3, target, ctx.setup_file(source), mode)
             for source, target, mode in FILES[3]]
    concept = concept_kernels()
    fallback = f"Concept kernel {concept[0]} as fallback" if concept else \
        "no Concept kernel installed, so no fallback entry"
    if any(notes):
        notes.append(fallback)
    step_line(3, notes, fallback)


def firmware_state(ctx):
    """None when the firmware is in place, else the difference."""
    fw_manifest = ctx.fw.MANIFEST
    try:
        installed = json.loads(Path(fw_manifest).read_text())["package"]
    except (OSError, ValueError, KeyError):
        return "not installed"
    if installed != ctx.fw_entry["version"]:
        return f"package {installed} installed, not {ctx.fw_entry['version']}"
    result = subprocess.run([sys.executable, FIRMWARE_SCRIPT, "status"], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        bad = [l for l in result.stdout.splitlines() if "missing" in l or "DIFFERS" in l]
        return "a14-firmware.py status: " + ("; ".join(bad) or result.stdout.strip())
    return None


def step_firmware(ctx):
    difference = firmware_state(ctx)
    if difference is None:
        step_line(4, [], f"package {ctx.fw_entry['version']}, every file matches")
        return
    command = [sys.executable, FIRMWARE_SCRIPT, "install"] + firmware_args(ctx.args)
    if ctx.dry_run:
        out = run(command + ["--dry-run"], "a14-firmware.py install --dry-run")
        writes = [l for l in out.splitlines() if l.startswith("would install ")]
        step_line(4, [f"{difference}; a14-firmware.py would install {len(writes)} files"])
        return
    if ctx.manifest.get("firmware") is None:
        ctx.manifest["firmware"] = {"before": difference}
    run(command, "a14-firmware.py install")
    ctx.manifest["firmware"]["package"] = ctx.fw_entry["version"]
    ctx.changed = True
    save_manifest(ctx.manifest)
    step_line(4, [f"a14-firmware.py installed package {ctx.fw_entry['version']}"])


def build_topology(ctx):
    """Build the A14 topology from the pinned audioreach-topology source; return its bytes."""
    if ctx.args.topology_source:
        archive = Path(ctx.args.topology_source)  # its hash is checked in step 1
    else:
        archive = fetch(TOPOLOGY_URL, ctx.cache / "topology" / f"{TOPOLOGY_COMMIT}.tar.gz",
                        TOPOLOGY_SHA256)
    ctx.cache.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="topology-"))
    try:
        with tarfile.open(archive) as source:
            source.extractall(workdir, filter="data")
        tops = [p for p in workdir.iterdir() if p.is_dir()]
        if len(tops) != 1 or not (tops[0] / TOPOLOGY_SOURCE).is_file():
            raise Failure(f"{archive} holds no {TOPOLOGY_SOURCE}")
        top = tops[0]
        conf = workdir / "topology.conf"
        conf.write_text(run(["m4", "-I", top, top / TOPOLOGY_SOURCE], "m4"))
        output = workdir / TOPOLOGY_NAME
        run(["alsatplg", "-c", conf, "-o", output], "alsatplg")
        return output.read_bytes()
    finally:
        shutil.rmtree(workdir)


def step_sound(ctx):
    topology = build_topology(ctx)
    notes = [put_file(ctx, 5, TOPOLOGY_TARGET, topology, 0o644)]
    notes += [put_file(ctx, 5, target, ctx.setup_file(source), mode)
              for source, target, mode in FILES[5]]
    notes += [put_link(ctx, 5, path, target) for path, target in LINKS[5]]
    step_line(5, notes, f"topology from audioreach-topology {TOPOLOGY_COMMIT[:12]} "
                        f"(SHA-256 {sha256_bytes(topology)[:16]}...), UCM files")


def step_cpu_cap(ctx):
    notes = [put_file(ctx, 6, target, ctx.setup_file(source), mode)
             for source, target, mode in FILES[6]]
    notes += [put_link(ctx, 6, path, target) for path, target in LINKS[6]]
    if any(notes) and not ctx.dry_run and ROOT is None:
        run(["systemctl", "daemon-reload"])
    step_line(6, notes, "a14-cpu-cap.service enabled, dracut hook")


def regdom_text(country):
    return (f"# ASUS Zenbook A14, installed by setup/a14-setup.py: the Wi-Fi regulatory domain.\n"
            f"options cfg80211 ieee80211_regdom={country}\n").encode()


def wifi_country(ctx):
    country = ctx.args.wifi_country
    if not country:
        found = re.search(r"ieee80211_regdom=([A-Z]{2})", read_text(host(REGDOM_TARGET)))
        if found and entry_for(ctx.manifest, REGDOM_TARGET):
            country = found.group(1)
    if not country and sys.stdin.isatty():
        country = input("Wi-Fi country, two letters (for example DE, NO, US): ").strip()
    if not country:
        raise Failure("no Wi-Fi country: give --wifi-country CC")
    country = country.upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise Failure(f"Wi-Fi country {country!r} is not two letters")
    return country


def step_battery_wifi(ctx):
    country = wifi_country(ctx)
    notes = [put_file(ctx, 7, target, ctx.setup_file(source), mode)
             for source, target, mode in FILES[7]]
    notes.append(put_file(ctx, 7, REGDOM_TARGET, regdom_text(country), 0o644))
    step_line(7, notes, f"charge limit 75 to 80 %, Wi-Fi country {country}")


def initramfs_lacks(ctx, release):
    initrd = host(f"/boot/initrd.img-{release}")
    if not initrd.is_file():
        return [f"/boot/initrd.img-{release}"]
    listing = run(["lsinitrd", initrd], "lsinitrd")
    names = [line.split()[-1] for line in listing.splitlines() if line.split()]
    wanted = sorted(ctx.fw.DSP_FILES)
    lacks = [n for n in wanted if not any(p.endswith("/" + n) for p in names)]
    if not any(CPU_CAP_HOOK in p for p in names):
        lacks.append(CPU_CAP_HOOK)
    return lacks


def grub_entries(text):
    return re.findall(r"^\s*menuentry\s+'[^']*'.*?\$menuentry_id_option\s+'([^']+)'", text, re.M)


def grub_default(text):
    """The entry GRUB boots by default, from grub.cfg and, for a saved default, grubenv."""
    fixed = [v for v in re.findall(r'^\s*set default="([^"]*)"', text, re.M)
             if not v.startswith("${")]
    if fixed:
        return fixed[0], ""
    saved = ""
    for line in read_text(host("/boot/grub/grubenv")).splitlines():
        if line.startswith("saved_entry="):
            saved = line.split("=", 1)[1]
    return saved, " (GRUB_DEFAULT=saved)"


def grub_problems(release):
    """What is wrong with grub.cfg for the newest A14 kernel and the Concept fallback."""
    try:
        text = host("/boot/grub/grub.cfg").read_text()
    except OSError as error:
        return [f"cannot read /boot/grub/grub.cfg: {error.strerror}"]
    problems = []
    entries = grub_entries(text)
    a14 = [e for e in entries if e.startswith("a14-")]
    want = f"a14-{release}"
    if want not in entries:
        problems.append(f"no GRUB entry {want}")
    elif a14[0] != want:
        problems.append(f"the newest A14 entry is {a14[0]}, not {want}")
    elif entries[0] != want:
        problems.append(f"the first GRUB entry is {entries[0]}, not {want}")
    block = re.search(r"\$menuentry_id_option\s+'" + re.escape(want) + r"'\s*\{(.*?)^\}",
                      text, re.M | re.S)
    if block and not re.search(r"^\s*devicetree\s+\S*/dtb-" + re.escape(release) + r"\s*$",
                               block.group(1), re.M):
        problems.append(f"entry {want} has no devicetree line")
    default, how = grub_default(text)
    if default != want:
        problems.append(f"the default entry is {default or 'the first one'}{how}, not {want}")
    concept = concept_kernels()
    if not concept:
        problems.append("no Concept kernel entry (no Concept kernel installed)")
    elif not re.search(r"^\s*linux\s+\S*/vmlinuz-" + re.escape(concept[0]) + r"\s", text, re.M):
        problems.append(f"no GRUB entry for the Concept kernel {concept[0]}")
    return problems


def step_initramfs_grub(ctx):
    release = ctx.release
    lacks = initramfs_lacks(ctx, release)
    problems = grub_problems(release)
    if not ctx.changed and not lacks and not problems:
        step_line(8, [], f"initrd.img-{release} holds the DSP firmware and the CPU cap hook; "
                         f"GRUB boots a14-{release}, Concept entry present")
        return
    if ctx.dry_run:
        notes = []
        if lacks:
            notes.append(f"initrd.img-{release} lacks {', '.join(lacks)}")
        notes += problems
        step_line(8, notes or [f"would rebuild initrd.img-{release} and grub.cfg"])
        return
    run(["dracut", "--force", "--kver", release, host(f"/boot/initrd.img-{release}")], "dracut")
    lacks = initramfs_lacks(ctx, release)
    if lacks:
        raise Failure(f"the new initrd.img-{release} lacks {', '.join(lacks)}")
    run(["update-grub"])
    problems = grub_problems(release)
    for problem in problems:
        say(f"  warning: {problem}")
    if any(p.startswith(("no GRUB entry a14-", "entry a14-")) for p in problems):
        raise Failure("GRUB has no working entry for the new kernel; do not reboot: "
                      + "; ".join(problems))
    step_line(8, [f"rebuilt initrd.img-{release} (DSP firmware, CPU cap hook), ran update-grub"]
              + ([f"{len(problems)} warnings above"] if problems else []))


def step_manifest(ctx):
    files = len(ctx.manifest["files"])
    packages = len(ctx.manifest["packages"])
    if ctx.dry_run:
        say(f"9 manifest: would list the installed files in {MANIFEST}")
        return
    save_manifest(ctx.manifest)
    say(f"9 manifest: {MANIFEST} lists {files} files, {packages} packages"
        + (", the firmware" if ctx.manifest.get("firmware") else ""))


def cmd_install(args):
    ctx = Context(args)
    # Outside programs (dpkg-deb, m4) and Python write their temporary files in the cache.
    scratch = ctx.cache / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    saved = os.environ.get("TMPDIR")
    os.environ["TMPDIR"] = str(scratch)
    tempfile.tempdir = None
    try:
        return install(ctx)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if saved is None:
            del os.environ["TMPDIR"]
        else:
            os.environ["TMPDIR"] = saved
        tempfile.tempdir = None


def install(ctx):
    step_checks(ctx)
    for step in (step_kernel, step_boot_entry, step_firmware, step_sound, step_cpu_cap,
                 step_battery_wifi):
        step(ctx)
        if not ctx.dry_run and ctx.changed:
            save_manifest(ctx.manifest)
    step_initramfs_grub(ctx)
    step_manifest(ctx)
    if ctx.dry_run:
        say(f"dry run: nothing written outside {ctx.cache}")
    elif ctx.changed:
        say(f"done: reboot to start {ctx.release}")
    else:
        say("done: everything was in place, nothing changed")
    return 0


def cmd_status(args):
    manifest = read_manifest()
    if manifest is None:
        say(f"no manifest at {MANIFEST}: nothing installed by this script")
        return 1
    ok = True
    for number in range(2, 8):
        notes = []
        for item in manifest["files"]:
            if item["step"] != number:
                continue
            if item.get("kind") == "link":
                state = link_state(item["path"], item["target"])
            else:
                target = host(item["path"])
                state = "in place" if target.is_file() and \
                    sha256_file(target) == item["sha256"] else (
                        "changed" if target.exists() else "missing")
            if state != "in place":
                notes.append(f"{item['path']} {state}")
        if number == 2:
            for package in manifest["packages"]:
                have = installed_version(package["name"])
                if have != package.get("version"):
                    notes.append(f"{package['name']} {have or 'not installed'}")
        if number == 4 and manifest.get("firmware"):
            result = subprocess.run([sys.executable, FIRMWARE_SCRIPT, "status"],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if result.returncode != 0:
                notes.append("a14-firmware.py status reports missing or changed files")
        ok = ok and not notes
        say(f"{number} {STEPS[number]}: " + ("; ".join(notes) if notes else "in place"))
    releases = [p["release"] for p in manifest["packages"] if installed_version(p["name"])]
    say("kernel releases installed: " + (", ".join(sorted(releases, key=version_key,
                                                          reverse=True)) or "none")
        + f"; running {running_release()}")
    return 0 if ok else 1


def restore(item):
    """Put back what was at item's path before install; return what was done."""
    path, target, before = item["path"], host(item["path"]), item["before"]
    if item.get("kind") == "link":
        current = os.readlink(target) if target.is_symlink() else None
        if current != item["target"]:
            return f"{path} changed since install; left in place" if os.path.lexists(target) \
                else None
    elif os.path.lexists(target):
        if target.is_symlink() or not target.is_file() or \
                sha256_file(target) != item.get("sha256"):
            return f"{path} changed since install; left in place"
    if os.path.lexists(target):
        target.unlink()
    if before is None:
        return f"removed {path}"
    if before["kind"] == "link":
        os.symlink(before["target"], target)
        return f"restored the link {path}"
    backup = host(before["backup"])
    write_atomic(target, backup.read_bytes(), before["mode"])
    backup.unlink()
    return f"restored {path}"


def cmd_uninstall(args):
    if ROOT is None and os.geteuid() != 0:
        raise Failure("uninstall needs root; run it with sudo")
    manifest = read_manifest()
    if manifest is None:
        say(f"no manifest at {MANIFEST}: nothing installed by this script")
        return 0
    running = running_release()
    kept_releases = {p["release"] for p in manifest["packages"] if p["release"] == running}
    kept_paths = {f"/boot/dtb-{r}" for r in kept_releases}
    if kept_releases:
        kept_paths.add(GRUB_CFG_TARGET)
    left = []
    for item in reversed(manifest["files"]):
        if item["path"] in kept_paths:
            left.append(item)
            continue
        note = restore(item)
        if note:
            say(note)
    for package in manifest["packages"]:
        if package["release"] in kept_releases:
            say(f"kept {package['name']}: it is the running kernel")
            continue
        if installed_version(package["name"]):
            run(["dpkg", "--purge", package["name"]], f"dpkg --purge {package['name']}")
            say(f"removed {package['name']}")
    if kept_releases:
        # The running A14 kernel's package stays, but not its entry at the top of the menu; the
        # Concept kernel becomes the first entry, the default, through a 90-a14.cfg that sets
        # only the top-level entry.
        item = entry_for(manifest, GRUB_CFG_TARGET)
        data = (HERE / GRUB_KEPT_SOURCE).read_bytes()
        if item is not None:
            write_atomic(host(GRUB_CFG_TARGET), data, 0o644)
            item.update({"kind": "file", "sha256": sha256_bytes(data), "mode": 0o644})
            say(f"wrote {GRUB_CFG_TARGET}: the Concept kernel is the default again")
    if manifest.get("firmware"):
        run([sys.executable, FIRMWARE_SCRIPT, "uninstall"], "a14-firmware.py uninstall")
        say("a14-firmware.py uninstalled the firmware")
    concept = concept_kernels()
    if concept and concept[0] != running and host(f"/boot/initrd.img-{concept[0]}").exists():
        run(["dracut", "--force", "--kver", concept[0], host(f"/boot/initrd.img-{concept[0]}")],
            "dracut")
        say(f"rebuilt initrd.img-{concept[0]}")
    run(["update-grub"])
    say("ran update-grub")
    dirs = []
    for directory in sorted(manifest["dirs"], key=lambda d: len(Path(d).parts), reverse=True):
        try:
            host(directory).rmdir()
            say(f"removed empty directory {directory}")
        except FileNotFoundError:
            pass
        except OSError:
            dirs.append(directory)
    if left:
        manifest = dict(empty_manifest(), files=list(reversed(left)), dirs=dirs,
                        packages=[p for p in manifest["packages"]
                                  if p["release"] in kept_releases])
        save_manifest(manifest)
        say(f"kept {', '.join(sorted(kept_releases))} while it runs; boot the Concept kernel and "
            f"run uninstall again to remove it")
        return 0
    host(MANIFEST).unlink()
    shutil.rmtree(host(STATE), ignore_errors=True)
    say(f"removed {STATE}")
    say("done: reboot to start the Concept kernel")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Set up Ubuntu Concept 26.10 on the ASUS Zenbook A14 (UX3407NA): the A14 "
                    "kernel, its boot entry, firmware, sound, CPU cap, charge limit and Wi-Fi "
                    "country.")
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install", help="install everything; needs root")
    install.add_argument("--dry-run", action="store_true",
                         help="check, download and build, then print what would be installed "
                              "where; write nothing outside the cache")
    install.add_argument("--kernel", metavar="FILE",
                         help="a linux-image package built by this repository's kernel workflow, "
                              "instead of downloading the newest release")
    install.add_argument("--firmware-package", metavar="FILE",
                         help="the ASUS driver package, passed to a14-firmware.py as --package")
    install.add_argument("--topology-source", metavar="FILE",
                         help="the audioreach-topology source archive, instead of downloading it")
    install.add_argument("--wifi-country", metavar="CC",
                         help="Wi-Fi regulatory domain, two letters (default: asked)")
    install.add_argument("--cache", metavar="DIR",
                         help="download cache, also passed to a14-firmware.py (default "
                              "/var/cache/a14-setup as root, ~/.cache/a14-setup otherwise)")
    install.set_defaults(run=cmd_install)
    commands.add_parser("status", help="per step: in place or not; the installed kernel releases"
                        ).set_defaults(run=cmd_status)
    commands.add_parser("uninstall", help="remove what this script installed; needs root"
                        ).set_defaults(run=cmd_uninstall)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except Failure as error:
        say(f"error: {error}")
        return 1
    except OSError as error:
        say(f"error: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
