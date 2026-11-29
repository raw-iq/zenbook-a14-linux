#!/usr/bin/env python3
"""Install the ASUS Zenbook A14 (UX3407NA) firmware that linux-firmware does not carry.

The firmware comes from ASUS's public Qualcomm board support package for Windows. This script
holds no firmware: only file names, versions, URLs and SHA-256 hashes. It downloads the package,
extracts the needed files with 7-Zip, checks them against the hashes below, builds the Wi-Fi board
file and the Bluetooth NVM file from the distribution's linux-firmware, installs everything under
/lib/firmware/updates and rebuilds the initramfs.

Commands: install [--dry-run], status, check, uninstall. Run with --help for the options.
"""

import argparse
import hashlib
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# Tested ASUS packages, oldest first. An entry is added once the package has passed the
# regression tests on the laptop. "files" maps each file the script takes from the package to
# its SHA-256; where the package holds two files with one name, the hash picks the right one.
PACKAGES = [
    {
        "version": "V1.315.4500.0",
        "url": "https://dlcdnets.asus.com/pub/ASUS/nb/Image/Driver/DriverPackage/51123/"
               "SOCPackage_forWebSite_Qualcomm_Z_V1.315.4500.0_51123.exe",
        "size": 412863920,
        "sha256": "e4449d2616b7fdd53b54a2c7f3f0779608914b5203047e74dec7156d77eed886",
        "min_bios": 315,
        "folders": [
            "QualcommBSP/Subsystem/qcsubsys_ext_adsp8480",
            "QualcommBSP/NPU/qcnspmcdm8480",
            "QualcommBSP/WIFI_BT/qcwlancol8480",
            "QualcommBSP/WIFI_BT/qcbluetooth8480",
        ],
        "files": {
            "qcadsp8480.mbn": "67b4e129d4d60fccd05d85be3754168f46535549a03a3627c598d634e73df49d",
            "adsp_dtbs.elf": "7906466c734b2f360d48cf086f80b6e04d84e9b02255c74545aa28d5df1e932c",
            "adspr.jsn": "66ce8531efb7979d234e0f0eabbe18d038ac97da771a8a194f613df8f0724e81",
            "adsps.jsn": "12ac2f3ae8ced12aa4b06b3ab3a01bc4d8efe1c92ebea503c002f209a6ec176f",
            "adspua.jsn": "982a99853495e34726b8e44697fdfad303334de0a67cbf6cde306c8f1731000b",
            "qccdsp8480.mbn": "acf13d29288d283793f418a36650e8a261eed927d30de109a59cb2210f458794",
            "cdsp_dtbs.elf": "9bee104a48d4aac647287d6c1454df170c1cff7158a2352711fd1e2163ea6d1d",
            "bdwlan_qcc2072_1p0_ncm820A.elf":
                "eeb1311ec3e4955323f1b62247d4caeaad1f292938e2077dfdc466d6a4d3be86",
            "clnbtnv10.b17": "5d136624e4738057d18c2f3e27086938c85c1e1c7d0c678f40c7e1fd1bbea182",
        },
    },
]

# The ASUS driver list for the UX3407NA on Windows 11 ARM64 (osid 52).
DRIVER_LIST_URL = ("https://www.asus.com/support/api/product.asmx/GetPDDrivers?website=global"
                   "&model=ux3407na&pdhashedid=&pdid=99999&cpu=&osid=52&siteID=www&sitelang=")
DRIVER_LIST_TITLE = "Qualcomm Board Support Package"
USER_AGENT = "a14-firmware"

# The file system paths the script reads and writes, under ROOT. ROOT is None for a normal run
# (the paths are under /); --root DIR sets it to DIR, and then the install steps do not need root
# and the initramfs is not rebuilt.
ROOT = None


def set_root(root):
    """Put the firmware directory, manifest, device tree and DMI paths under root (None: /)."""
    global ROOT, FIRMWARE, UPDATES, MANIFEST, DEVICE_TREE, BIOS_VERSION, DRACUT_CONF
    ROOT = Path(root).resolve() if root else None
    base = ROOT or Path("/")
    FIRMWARE = base / "lib/firmware"
    UPDATES = FIRMWARE / "updates"
    MANIFEST = UPDATES / "a14-firmware.json"
    DEVICE_TREE = base / "proc/device-tree"
    BIOS_VERSION = base / "sys/class/dmi/id/bios_version"
    DRACUT_CONF = base / "etc/dracut.conf.d/a14-firmware.conf"


set_root(None)

# Remoteproc nodes whose firmware-name properties give the DSP paths. The ADSP's JSON service
# files go in the directory of its firmware.
DSP_NODES = {"qcom,glymur-adsp-pas": ("qcadsp8480.mbn", "adsp_dtbs.elf"),
             "qcom,glymur-cdsp-pas": ("qccdsp8480.mbn", "cdsp_dtbs.elf")}
ADSP_JSON = ("adspr.jsn", "adsps.jsn", "adspua.jsn")
DSP_FILES = {n for names in DSP_NODES.values() for n in names} | set(ADSP_JSON)

# linux-firmware base files the derived files are built from, with the SHA-256 of the
# uncompressed versions this script knows.
WIFI_BASE = "ath12k/QCC2072/hw1.0/board-2.bin"
WIFI_BASE_SHA256 = {"1574ec9c30ef21a0d3a45c02db49d04f36c9f10328537cc6c29e5f00880f2ad2"}
BT_BASE = "qca/ornnv11.bin"
BT_BASE_SHA256 = {"c9eb6ccbdfad475fa0ea39949e8ef49080ca15ce853553687ced7812560410d3"}
BT_TARGET = "qca/ornnv11.b17"

# The A14's QCC2072 board names, with and without the variant its firmware reports.
WIFI_BOARD = ("bus=pci,vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e14f,"
              "qmi-chip-id=33,qmi-board-id=255")
WIFI_NAMES = (WIFI_BOARD + ",variant=UX3407Q", WIFI_BOARD)
WIFI_BDF = "bdwlan_qcc2072_1p0_ncm820A.elf"
BOARD_MAGIC = b"QCA-ATH12K-BOARD\0"
BOARD_IE_BOARD, BOARD_IE_REGDB = 0, 1
BOARD_IE_NAME, BOARD_IE_DATA = 0, 1

# Bluetooth NVM: the A14 board file differs from Qualcomm's default in tag 56 and in one byte of
# tag 224. Both are taken from the package's board file.
BT_BOARD = "clnbtnv10.b17"
BT_TAG_FULL = 56
BT_TAG_BYTE, BT_TAG_BYTE_OFFSET = 224, 30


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


def version_key(version):
    return tuple(int(part) for part in version.lstrip("Vv").split("."))


# Package selection, download and extraction

def select_package(args):
    tested = {entry["version"]: entry for entry in PACKAGES}
    if args.version:
        version = "V" + args.version.lstrip("Vv")
        if version not in tested:
            raise Failure(f"package {version} is not a tested version (tested: "
                          f"{', '.join(tested)})")
        entry = tested[version]
    elif args.package:
        entry = None
    else:
        entry = max(PACKAGES, key=lambda e: version_key(e["version"]))
    if args.package:
        path = Path(args.package)
        digest = sha256_file(path)
        matches = [e for e in PACKAGES if e["sha256"] == digest]
        if not matches or (entry and matches[0] is not entry):
            wanted = entry["version"] if entry else "any tested version"
            raise Failure(f"{path}: SHA-256 {digest} does not match {wanted}; refused")
        entry = matches[0]
        say(f"checked {path}: SHA-256 matches package {entry['version']}")
    return entry


def check_bios(entry):
    if not entry.get("min_bios"):
        return
    try:
        text = BIOS_VERSION.read_text().strip()
        bios = int(text.rsplit(".", 1)[-1])
    except (OSError, ValueError):
        raise Failure(f"cannot read the BIOS version from {BIOS_VERSION}; package "
                      f"{entry['version']} needs BIOS {entry['min_bios']} or newer")
    if bios < entry["min_bios"]:
        raise Failure(f"BIOS {text} is older than {entry['min_bios']}, which package "
                      f"{entry['version']} needs; update the BIOS first")
    say(f"BIOS {text}: at least {entry['min_bios']}, as package {entry['version']} needs")


def fetch_package(entry, cache):
    """Return the path of a cached package whose SHA-256 matches, downloading it if needed."""
    cache.mkdir(parents=True, exist_ok=True)
    name = entry["url"].rsplit("/", 1)[-1]
    path = cache / name
    if path.exists():
        if sha256_file(path) == entry["sha256"]:
            say(f"using cached {path} (SHA-256 matches)")
            return path
        say(f"cached {path} fails the SHA-256 check; deleted, fetching again")
        path.unlink()
    part = cache / (name + ".part")
    have = part.stat().st_size if part.exists() else 0
    request = urllib.request.Request(entry["url"], headers={"User-Agent": USER_AGENT})
    if have:
        request.add_header("Range", f"bytes={have}-")
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as error:
        if error.code != 416:
            raise Failure(f"download of {entry['url']} failed: HTTP {error.code}")
        response = None
    except urllib.error.URLError as error:
        raise Failure(f"download of {entry['url']} failed: {error.reason}")
    if response is not None:
        with response:
            if have and response.status == 206:
                say(f"resuming download of {name} at {have} of {entry['size']} bytes")
                mode = "ab"
            else:
                say(f"downloading {entry['url']} ({entry['size']} bytes)")
                have, mode = 0, "wb"
            step = have * 10 // entry["size"] * 10 + 10
            with open(part, mode) as stream:
                for block in iter(lambda: response.read(1 << 20), b""):
                    stream.write(block)
                    have += len(block)
                    while have * 100 >= step * entry["size"] and step <= 100:
                        say(f"downloaded {step}%")
                        step += 10
    digest = sha256_file(part)
    if digest != entry["sha256"]:
        part.unlink()
        raise Failure(f"downloaded {name} has SHA-256 {digest}, not {entry['sha256']}; deleted")
    part.rename(path)
    say(f"downloaded {path} (SHA-256 matches)")
    return path


def find_7z():
    for name in ("7z", "7zz"):
        found = shutil.which(name)
        if found:
            return found
    raise Failure("7-Zip (7z or 7zz) not found; install it (Debian and Ubuntu: package 7zip)")


def extract_files(entry, package, workdir):
    """Unpack the needed INF folders and return {name: bytes} for the files in the table."""
    seven = find_7z()
    result = subprocess.run([seven, "x", "-y", "-bso0", "-bsp0", f"-o{workdir}", str(package),
                             *entry["folders"]], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    if result.returncode != 0:
        raise Failure(f"7z could not extract {package}: {result.stderr.strip()}")
    found = {}
    for path in sorted(Path(workdir).rglob("*")):
        expected = entry["files"].get(path.name)
        if expected and path.is_file() and path.name not in found:
            if sha256_file(path) == expected:
                found[path.name] = path.read_bytes()
                say(f"extracted {path.relative_to(workdir)} (SHA-256 matches)")
    missing = sorted(set(entry["files"]) - set(found))
    if missing:
        raise Failure(f"package {entry['version']} has no file matching the hash of "
                      f"{', '.join(missing)}")
    return found


# linux-firmware base files

def read_base(relative, known):
    """Read a linux-firmware file, compressed or not, and check it is a known version."""
    for suffix in ("", ".zst", ".xz"):
        path = FIRMWARE / (relative + suffix)
        if not path.exists():
            continue
        if suffix == ".zst":
            result = subprocess.run(["zstd", "-dqc", str(path)], stdout=subprocess.PIPE)
            if result.returncode != 0:
                raise Failure(f"zstd could not decompress {path}")
            data = result.stdout
        elif suffix == ".xz":
            data = lzma.decompress(path.read_bytes())
        else:
            data = path.read_bytes()
        return path, data, sha256_bytes(data) in known
    raise Failure(f"linux-firmware file {FIRMWARE / relative} not found (also tried .zst, .xz)")


def board_elements(data):
    """Split an ath12k board-2.bin into its top-level elements: (type, start, end, names)."""
    if not data.startswith(BOARD_MAGIC):
        raise Failure("board-2.bin has no QCA-ATH12K-BOARD signature")
    offset = len(BOARD_MAGIC) + (-len(BOARD_MAGIC) % 4)
    elements = []
    while offset < len(data):
        kind, length = struct.unpack_from("<II", data, offset)
        body, end = offset + 8, offset + 8 + length
        if end > len(data):
            raise Failure("board-2.bin element runs past the end of the file")
        names, inner = [], body
        while inner < end:
            sub_kind, sub_length = struct.unpack_from("<II", data, inner)
            if sub_kind == BOARD_IE_NAME:
                names.append(data[inner + 8:inner + 8 + sub_length].decode())
            inner += 8 + sub_length + (-sub_length % 4)
        end += -length % 4
        elements.append((kind, offset, end, names))
        offset = end
    return elements


def board_element(kind, payload):
    return struct.pack("<II", kind, len(payload)) + payload + b"m" * (-len(payload) % 4)


def build_board(base, bdf):
    """Add the A14 entry (both names, one board file) after the last board in the container."""
    elements = board_elements(base)
    boards = [e for e in elements if e[0] == BOARD_IE_BOARD]
    if not boards:
        raise Failure("board-2.bin holds no board entries")
    entry = b"".join(board_element(BOARD_IE_NAME, name.encode()) for name in WIFI_NAMES)
    entry = board_element(BOARD_IE_BOARD, entry + board_element(BOARD_IE_DATA, bdf))
    at = boards[-1][2]
    return base[:at] + entry + base[at:]


def nvm_tags(data, label):
    """Return {tag: (value offset, length)} of a Qualcomm Bluetooth NVM (TLV type 2) file."""
    header = int.from_bytes(data[0:4], "little")
    if header & 0xff != 2 or (header >> 8) + 4 > len(data):
        raise Failure(f"{label} is not a Bluetooth NVM file")
    end, offset, tags = 4 + (header >> 8), 4, {}
    while offset + 12 <= end:
        tag = int.from_bytes(data[offset:offset + 2], "little")
        length = int.from_bytes(data[offset + 2:offset + 4], "little")
        tags[tag] = (offset + 12, length)
        offset += 12 + length
    return tags


def build_nvm(base, board):
    """Copy tag 56 and byte 30 of tag 224 from the A14 board file into linux-firmware's NVM."""
    out = bytearray(base)
    base_tags, board_tags = nvm_tags(base, BT_BASE), nvm_tags(board, BT_BOARD)
    for tag in (BT_TAG_FULL, BT_TAG_BYTE):
        if tag not in base_tags or tag not in board_tags:
            raise Failure(f"tag {tag} missing from {BT_BASE} or {BT_BOARD}")
    (at, length), (src, src_length) = base_tags[BT_TAG_FULL], board_tags[BT_TAG_FULL]
    if length != src_length:
        raise Failure(f"tag {BT_TAG_FULL} has different lengths in {BT_BASE} and {BT_BOARD}")
    out[at:at + length] = board[src:src + length]
    (at, length), (src, src_length) = base_tags[BT_TAG_BYTE], board_tags[BT_TAG_BYTE]
    if min(length, src_length) <= BT_TAG_BYTE_OFFSET:
        raise Failure(f"tag {BT_TAG_BYTE} is too short in {BT_BASE} or {BT_BOARD}")
    out[at + BT_TAG_BYTE_OFFSET] = board[src + BT_TAG_BYTE_OFFSET]
    return bytes(out)


# Targets

def dsp_targets():
    """Return {file name: firmware-relative path} from the running kernel's device tree."""
    paths = {}
    for compatible_file in DEVICE_TREE.rglob("compatible"):
        try:
            compatible = compatible_file.read_bytes().split(b"\0")
        except OSError:
            continue
        for node, names in DSP_NODES.items():
            if node.encode() not in compatible:
                continue
            firmware = compatible_file.parent / "firmware-name"
            if not firmware.exists():
                raise Failure(f"{compatible_file.parent} ({node}) has no firmware-name")
            for item in firmware.read_bytes().rstrip(b"\0").split(b"\0"):
                item = item.decode()
                if Path(item).name not in names:
                    raise Failure(f"{node} firmware-name {item} is not a file this script knows")
                paths[Path(item).name] = item
    missing = [n for names in DSP_NODES.values() for n in names if n not in paths]
    if missing:
        raise Failure(f"the running kernel's device tree names no path for {', '.join(missing)} "
                      f"(no {' or '.join(DSP_NODES)} node under {DEVICE_TREE}); is this a "
                      f"Zenbook A14 UX3407NA?")
    adsp_dir = Path(paths["qcadsp8480.mbn"]).parent
    for name in ADSP_JSON:
        paths[name] = str(adsp_dir / name)
    return paths


def plan_install(entry, files):
    """Return a list of (target path, bytes, source) for everything install would write."""
    plan = []
    source = f"ASUS package {entry['version']}"
    for name, relative in dsp_targets().items():
        plan.append((UPDATES / relative, files[name], source))
    path, base, known = read_base(WIFI_BASE, WIFI_BASE_SHA256)
    present = {n for e in board_elements(base) for n in e[3]}
    if all(name in present for name in WIFI_NAMES):
        say(f"{path} already holds the A14 board entries; left as is")
    else:
        if not known:
            raise Failure(f"{path} (SHA-256 {sha256_bytes(base)}) is not a linux-firmware "
                          f"version this script knows")
        say(f"checked {path}: a known linux-firmware version")
        data = build_board(base, files[WIFI_BDF])
        say(f"built board-2.bin from {path} and {WIFI_BDF} (SHA-256 {sha256_bytes(data)})")
        plan.append((UPDATES / WIFI_BASE, data, f"{path} with {WIFI_BDF} from {source}"))
    path, base, known = read_base(BT_BASE, BT_BASE_SHA256)
    if not known:
        raise Failure(f"{path} (SHA-256 {sha256_bytes(base)}) is not a linux-firmware version "
                      f"this script knows")
    say(f"checked {path}: a known linux-firmware version")
    data = build_nvm(base, files[BT_BOARD])
    say(f"built ornnv11.b17 from {path} and {BT_BOARD} (SHA-256 {sha256_bytes(data)})")
    plan.append((UPDATES / BT_TARGET, data, f"{path} with tags from {BT_BOARD} of {source}"))
    return plan


# Writing, manifest and initramfs

def write_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".a14-firmware-new")
    with open(temporary, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def read_manifest():
    try:
        return json.loads(MANIFEST.read_text())
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise Failure(f"{MANIFEST} is not valid JSON: {error}")


def write_manifest(version, files):
    manifest = {"package": version, "files": files}
    write_file(MANIFEST, (json.dumps(manifest, indent=2) + "\n").encode())
    say(f"wrote manifest {MANIFEST} ({len(files)} files)")


def initramfs_tool():
    for tool in ("dracut", "update-initramfs", "mkinitcpio"):
        if shutil.which(tool):
            return tool
    return None


def initramfs_lacks(kernel, paths):
    """Return the paths that lsinitrd does not list in the running kernel's initramfs."""
    result = subprocess.run(["lsinitrd", "--kver", kernel], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        raise Failure(f"lsinitrd --kver {kernel} failed: {result.stderr.strip()}")
    listed = {line.split()[-1] for line in result.stdout.splitlines() if line.split()}
    return [p for p in paths
            if str(p).lstrip("/") not in listed and os.path.realpath(p).lstrip("/") not in listed]


def rebuild_initramfs(dsp_paths):
    """Rebuild the running kernel's initramfs; with dracut, check that it holds dsp_paths."""
    if ROOT is not None:
        say(f"initramfs not rebuilt (--root {ROOT})")
        return
    kernel = os.uname().release
    tool = initramfs_tool()
    commands = {"dracut": ["dracut", "--force", "--kver", kernel],
                "update-initramfs": ["update-initramfs", "-u", "-k", kernel],
                "mkinitcpio": ["mkinitcpio", "-P"]}
    if tool is None:
        raise Failure("no initramfs tool (dracut, update-initramfs, mkinitcpio) found; the "
                      "initramfs was not rebuilt")

    def run():
        say(f"rebuilding the initramfs for {kernel}: {' '.join(commands[tool])}")
        result = subprocess.run(commands[tool], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        if result.returncode != 0:
            raise Failure(f"{tool} failed (exit {result.returncode}): {result.stdout.strip()}")

    run()
    if not dsp_paths:
        say(f"initramfs for {kernel} rebuilt with {tool}")
        return
    if tool != "dracut":
        say(f"warning: cannot confirm that the {tool} initramfs holds the DSP firmware; check "
            f"that it contains {', '.join(str(p) for p in dsp_paths)}")
        return
    missing = initramfs_lacks(kernel, dsp_paths)
    if missing:
        items = " ".join(os.path.realpath(p) for p in dsp_paths)
        data = (f"# Written by a14-firmware.py: the Zenbook A14 DSP firmware.\n"
                f'install_items+=" {items} "\n').encode()
        write_file(DRACUT_CONF, data)
        say(f"the initramfs lacked {', '.join(str(p) for p in missing)}; wrote {DRACUT_CONF} "
            f"naming the DSP files")
        run()
        missing = initramfs_lacks(kernel, dsp_paths)
        if missing:
            raise Failure(f"the initramfs still lacks {', '.join(str(p) for p in missing)}")
    say(f"initramfs for {kernel} rebuilt with dracut; lsinitrd lists the "
        f"{len(dsp_paths)} DSP files")


def need_root(command):
    if ROOT is None and os.geteuid() != 0:
        raise Failure(f"{command} needs root; run it with sudo")


# Commands

def default_cache():
    if os.geteuid() == 0:
        return Path("/var/cache/a14-firmware")
    return Path.home() / ".cache" / "a14-firmware"


def cmd_install(args):
    if not args.dry_run:
        need_root("install")
    entry = select_package(args)
    check_bios(entry)
    dsp_targets()
    cache = Path(args.cache) if args.cache else default_cache()
    package = Path(args.package) if args.package else fetch_package(entry, cache)
    cache.mkdir(parents=True, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="extract-", dir=cache)
    try:
        files = extract_files(entry, package, workdir)
    finally:
        shutil.rmtree(workdir)
    plan = plan_install(entry, files)
    if args.dry_run:
        for path, data, source in plan:
            say(f"would install {path} (SHA-256 {sha256_bytes(data)}, from {source})")
        if ROOT is not None:
            say(f"would write manifest {MANIFEST}; initramfs not rebuilt (--root {ROOT})")
        else:
            say(f"would write manifest {MANIFEST} and rebuild the initramfs for "
                f"{os.uname().release} with {initramfs_tool() or 'no tool found'}")
        return 0
    manifest_files = []
    for path, data, source in plan:
        digest = sha256_bytes(data)
        if path.is_file() and sha256_file(path) == digest:
            say(f"{path} already in place (SHA-256 {digest})")
        else:
            write_file(path, data)
            say(f"installed {path} (SHA-256 {digest}, from {source})")
        manifest_files.append({"path": str(path), "sha256": digest, "source": source})
    write_manifest(entry["version"], manifest_files)
    rebuild_initramfs([path for path, _, _ in plan if path.name in DSP_FILES])
    if DRACUT_CONF.is_file():
        manifest_files.append({"path": str(DRACUT_CONF), "sha256": sha256_file(DRACUT_CONF),
                               "source": "a14-firmware.py dracut config"})
        write_manifest(entry["version"], manifest_files)
    say(f"done: package {entry['version']} installed")
    return 0


def cmd_status(args):
    manifest = read_manifest()
    if manifest is None:
        say(f"no manifest at {MANIFEST}: nothing installed by this script")
        return 1
    ok = True
    for item in manifest["files"]:
        path = Path(item["path"])
        if not path.is_file():
            state, ok = "missing", False
        elif sha256_file(path) == item["sha256"]:
            state = "installed, hash matches"
        else:
            state, ok = "installed, hash DIFFERS", False
        say(f"{path}: {state}; package {manifest['package']}")
    return 0 if ok else 1


def cmd_check(args):
    manifest = read_manifest()
    installed = manifest["package"] if manifest else "none"
    tested = max(PACKAGES, key=lambda e: version_key(e["version"]))["version"]
    request = urllib.request.Request(DRIVER_LIST_URL, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            listing = json.load(response)
    except (urllib.error.URLError, ValueError) as error:
        raise Failure(f"cannot read the ASUS driver list: {error}")
    versions = [f["Version"] for group in listing["Result"]["Obj"] for f in group["Files"]
                if f.get("Title") == DRIVER_LIST_TITLE]
    if not versions:
        raise Failure(f"the ASUS driver list has no '{DRIVER_LIST_TITLE}' entry")
    available = max(versions, key=version_key)
    say(f"installed: {installed}")
    say(f"newest tested: {tested}")
    say(f"newest available: {available}")
    if version_key(available) > version_key(tested):
        say(f"{available} is newer than the newest tested version and is not supported yet")
        return 2
    if installed != tested:
        say(f"the newest tested version {tested} is not installed")
        return 1
    return 0


def cmd_uninstall(args):
    need_root("uninstall")
    manifest = read_manifest()
    if manifest is None:
        say(f"no manifest at {MANIFEST}: nothing installed by this script")
        return 0
    dirs = set()
    for item in manifest["files"]:
        path = Path(item["path"])
        if not path.is_file():
            say(f"{path} already gone")
        elif sha256_file(path) != item["sha256"]:
            say(f"{path} changed since it was installed; left in place")
        else:
            path.unlink()
            dirs.add(path.parent)
            say(f"removed {path}")
    MANIFEST.unlink()
    say(f"removed manifest {MANIFEST}")
    for directory in sorted(dirs, key=lambda d: len(d.parts), reverse=True):
        while directory != UPDATES and UPDATES in directory.parents:
            try:
                directory.rmdir()
            except OSError:
                break
            say(f"removed empty directory {directory}")
            directory = directory.parent
    rebuild_initramfs([])
    say("done: uninstalled")
    return 0


def main(argv=None):
    rooted = argparse.ArgumentParser(add_help=False)
    rooted.add_argument("--root", metavar="DIR",
                        help="treat DIR as the file system root (firmware directory, manifest, "
                             "device tree, DMI) and do not rebuild the initramfs; for tests")
    common = argparse.ArgumentParser(add_help=False, parents=[rooted])
    common.add_argument("--cache", metavar="DIR",
                        help="package cache (default ~/.cache/a14-firmware, or "
                             "/var/cache/a14-firmware as root)")
    common.add_argument("--package", metavar="FILE",
                        help="use this already downloaded package instead of fetching it")
    common.add_argument("--version", metavar="VERSION",
                        help="install this tested package version instead of the newest")
    parser = argparse.ArgumentParser(
        description="Install the ASUS Zenbook A14 (UX3407NA) firmware from ASUS's driver "
                    "package.")
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install", parents=[common],
                                  help="download, check, build and install the firmware")
    install.add_argument("--dry-run", action="store_true",
                         help="print what would be written where; write nothing outside the "
                              "cache")
    install.set_defaults(run=cmd_install)
    commands.add_parser("status", parents=[rooted],
                        help="show the installed files and whether they match"
                        ).set_defaults(run=cmd_status)
    commands.add_parser("check", parents=[rooted],
                        help="compare the installed, newest tested and newest available "
                             "package versions (exit 2: newer untested version)"
                        ).set_defaults(run=cmd_check)
    commands.add_parser("uninstall", parents=[rooted],
                        help="remove the files this script installed"
                        ).set_defaults(run=cmd_uninstall)
    args = parser.parse_args(argv)
    set_root(args.root)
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
