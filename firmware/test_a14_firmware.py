#!/usr/bin/env python3
"""Unit tests for a14-firmware.py, with made-up data only.

No test reads, downloads or holds an ASUS file, and no test reaches the internet: every package,
board file and NVM file here is built by the tests from invented bytes, and urllib's urlopen is
replaced by a guard that fails any request to a host other than the local test server.

Needs 7-Zip (7z or 7zz) on PATH. Run: python3 -m unittest -v firmware/test_a14_firmware.py
"""

import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("a14_firmware", HERE / "a14-firmware.py")
fw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fw)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# Network guard: every urlopen goes through here. Requests to a running or stopped local test
# server go direct (no proxy); anything else is recorded and fails the test that made it.

ALLOWED = set()
REQUESTS = []
FORBIDDEN = []
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def guarded_urlopen(request, *args, timeout=None, **kwargs):
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname, parts.port) not in ALLOWED:
        print(f"urlopen refused, no connection made: {url}", file=sys.stderr, flush=True)
        FORBIDDEN.append(url)
        raise AssertionError(f"request to {url}: not the local test server")
    print(f"urlopen: {url}", file=sys.stderr, flush=True)
    REQUESTS.append(url)
    return _DIRECT.open(request, timeout=timeout)


_GUARD = mock.patch("urllib.request.urlopen", guarded_urlopen)


class Server:
    """A local HTTP server on 127.0.0.1 serving {path: bytes}, with range requests."""

    def __init__(self, files):
        self.files = files
        self.seen = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                server.seen.append((self.path, self.headers.get("Range")))
                data = server.files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                start, status = 0, 200
                wanted = self.headers.get("Range")
                if wanted:
                    start = int(wanted.removeprefix("bytes=").split("-")[0])
                    if start >= len(data):
                        self.send_error(416)
                        return
                    status = 206
                self.send_response(status)
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                self.wfile.write(data[start:])

            def log_message(self, format, *args):
                print(f"test server {server.base}: {format % args}", file=sys.stderr, flush=True)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        ALLOWED.add(("127.0.0.1", self.httpd.server_port))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.thread is None:
            return
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()
        self.thread = None


def run(*argv):
    """Run the script's main() with argv; return (exit code, output)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fw.main([str(a) for a in argv])
    return code, out.getvalue()


# Made-up ath12k board file (kernel ath12k core.c: magic "QCA-ATH12K-BOARD" with its NUL, padded
# to 4 bytes, then elements of le32 id, le32 length and the payload padded to 4 bytes; a board
# element holds name (0) and data (1) elements).

MAGIC = b"QCA-ATH12K-BOARD\0"
A14_NAMES = [
    "bus=pci,vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e14f,"
    "qmi-chip-id=33,qmi-board-id=255,variant=UX3407Q",
    "bus=pci,vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e14f,"
    "qmi-chip-id=33,qmi-board-id=255",
]


def element(kind, payload):
    return struct.pack("<II", kind, len(payload)) + payload + b"\0" * (-len(payload) % 4)


def board(names, data, kind=0):
    return element(kind, b"".join(element(0, n.encode()) for n in names) + element(1, data))


def make_board_file(elements):
    return MAGIC + b"\0" * (-len(MAGIC) % 4) + b"".join(elements)


def parse_elements(data):
    """Split a board file the way the kernel walks it: [(id, raw bytes, [(sub id, payload)])]."""
    assert data.startswith(MAGIC), "no magic"
    offset = len(MAGIC) + (-len(MAGIC) % 4)
    result = []
    while offset < len(data):
        assert offset + 8 <= len(data), "element header runs past the end"
        kind, length = struct.unpack_from("<II", data, offset)
        end = offset + 8 + length
        assert end <= len(data), "element runs past the end"
        subs, inner = [], offset + 8
        while inner < end:
            sub_kind, sub_length = struct.unpack_from("<II", data, inner)
            assert inner + 8 + sub_length <= end, "sub-element runs past its element"
            subs.append((sub_kind, data[inner + 8:inner + 8 + sub_length]))
            inner += 8 + sub_length + (-sub_length % 4)
        end += -length % 4
        result.append((kind, data[offset:end], subs))
        offset = end
    return result


BASE_ELEMENTS = [
    board(["bus=pci,vendor=17cb,device=1112,qmi-chip-id=1,qmi-board-id=1"], b"made-up board one"),
    board(["bus=pci,vendor=17cb,device=1112,qmi-chip-id=1,qmi-board-id=2",
           "bus=pci,vendor=17cb,device=1112,qmi-chip-id=1,qmi-board-id=3"], b"board two!"),
    board(["bus=pci,vendor=17cb,device=1112,qmi-chip-id=1,qmi-board-id=1"], b"made-up regdb",
          kind=1),
]
BASE_BOARD = make_board_file(BASE_ELEMENTS)
BDF = b"made-up QCC2072 board data, 43 bytes long.."


# Made-up Qualcomm Bluetooth NVM file (kernel btqca.c: le32 header, type 2 in the low byte and
# the length in the upper 24 bits, then tags of le16 id, le16 length, 8 reserved bytes, data).

def nvm(tags):
    body = b"".join(struct.pack("<HHII", tag, len(data), 0, 0) + data for tag, data in tags)
    return struct.pack("<I", 2 | len(body) << 8) + body


def parse_nvm(data):
    header = struct.unpack_from("<I", data)[0]
    assert header & 0xff == 2 and (header >> 8) + 4 == len(data), "bad NVM header"
    offset, tags = 4, []
    while offset < len(data):
        tag, length = struct.unpack_from("<HH", data, offset)
        tags.append((tag, data[offset + 12:offset + 12 + length]))
        offset += 12 + length
    assert offset == len(data), "tags run past the end"
    return tags


BASE_NVM = nvm([(1, b"base"), (56, bytes(range(10, 26))), (100, b"abc"),
                (224, bytes(range(40)))])
BOARD_NVM = nvm([(1, b"brd!"), (56, bytes(range(100, 116))), (100, b"xyz"),
                 (224, bytes(range(200, 240)))])


# Made-up package in the folder layout the script's table names.

FOLDERS = fw.PACKAGES[0]["folders"]
ADSP_DIR, NSP_DIR, WLAN_DIR, BT_DIR = FOLDERS
TOP_ADSP = b"made-up adsp image, top level"
SUB_ADSP = b"made-up adsp image, under ADSP/"
PACKAGE_FILES = {
    f"{ADSP_DIR}/qcadsp8480.mbn": TOP_ADSP,
    f"{ADSP_DIR}/ADSP/qcadsp8480.mbn": SUB_ADSP,
    f"{ADSP_DIR}/adsp_dtbs.elf": b"made-up adsp dtbs",
    f"{ADSP_DIR}/adspr.jsn": b'{"made": "up r"}',
    f"{ADSP_DIR}/adsps.jsn": b'{"made": "up s"}',
    f"{ADSP_DIR}/adspua.jsn": b'{"made": "up ua"}',
    f"{NSP_DIR}/qccdsp8480.mbn": b"made-up cdsp image",
    f"{NSP_DIR}/cdsp_dtbs.elf": b"made-up cdsp dtbs",
    f"{WLAN_DIR}/{fw.WIFI_BDF}": BDF,
    f"{BT_DIR}/{fw.BT_BOARD}": BOARD_NVM,
    "QualcommBSP/Other/qcother/unneeded.bin": b"not in any listed folder",
}
DSP_CONTENT = {Path(p).name: d for p, d in PACKAGE_FILES.items()
               if Path(p).name in fw.DSP_FILES and p != f"{ADSP_DIR}/qcadsp8480.mbn"}
VERSION = "V1.0.0.0"
PACKAGE_NAME = f"Made_Up_Package_{VERSION}.exe"


def find_7z():
    for name in ("7z", "7zz"):
        if shutil.which(name):
            return shutil.which(name)
    raise RuntimeError("the tests need 7-Zip (7z or 7zz) on PATH")


def make_package(directory):
    src = Path(directory) / "src"
    for relative, data in PACKAGE_FILES.items():
        path = src / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    out = Path(directory) / PACKAGE_NAME
    subprocess.run([find_7z(), "a", "-t7z", "-bso0", "-bsp0", str(out), "QualcommBSP"],
                   cwd=src, check=True)
    return out.read_bytes()


def make_entry(package, url, **changes):
    files = {Path(p).name: sha256(d) for p, d in PACKAGE_FILES.items()
             if Path(p).name in fw.PACKAGES[0]["files"]}
    files["qcadsp8480.mbn"] = sha256(SUB_ADSP)
    entry = {"version": VERSION, "url": url, "size": len(package), "sha256": sha256(package),
             "min_bios": 315, "folders": list(FOLDERS), "files": files}
    entry.update(changes)
    return entry


PACKAGE = None
TEMP = None


def setUpModule():
    global PACKAGE, TEMP
    _GUARD.start()
    TEMP = tempfile.TemporaryDirectory(prefix="a14-firmware-test-")
    PACKAGE = make_package(TEMP.name)


def tearDownModule():
    _GUARD.stop()
    TEMP.cleanup()
    hosts = sorted({urllib.parse.urlsplit(u).hostname for u in REQUESTS})
    print(f"\nnetwork requests: {len(REQUESTS)}, to hosts: {', '.join(hosts) or 'none'} (the "
          f"local test server); refused requests to other hosts: {len(FORBIDDEN)}",
          file=sys.stderr)


class Case(unittest.TestCase):
    """A test with its own temporary directory, the made-up package served locally, and the
    script's tables replaced by the made-up files' hashes."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="case-", dir=TEMP.name))
        self.server = Server({f"/pkg/{PACKAGE_NAME}": PACKAGE})
        self.addCleanup(self.server.stop)
        self.entry = make_entry(PACKAGE, f"{self.server.base}/pkg/{PACKAGE_NAME}")
        for name, value in (("PACKAGES", [self.entry]),
                            ("WIFI_BASE_SHA256", {sha256(BASE_BOARD)}),
                            ("BT_BASE_SHA256", {sha256(BASE_NVM)})):
            patcher = mock.patch.object(fw, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.forbidden = len(FORBIDDEN)
        self.addCleanup(self.assert_no_forbidden)
        self.cache = self.dir / "cache"
        self.package = self.dir / PACKAGE_NAME
        self.package.write_bytes(PACKAGE)

    def assert_no_forbidden(self):
        self.assertEqual(FORBIDDEN[self.forbidden:], [], "request to a host other than the "
                         "local test server")

    def make_root(self, bios="UX3407NA.315", board_file=BASE_BOARD, xz=False):
        """A fake root: device tree, DMI BIOS version and linux-firmware base files."""
        root = self.dir / "root"
        tree = root / "proc/device-tree/soc@0"
        nodes = {"remoteproc@6800000": (b"qcom,glymur-adsp-pas\0",
                                        b"qcom/made-up/a/qcadsp8480.mbn\0"
                                        b"qcom/made-up/a/adsp_dtbs.elf\0"),
                 "remoteproc@32300000": (b"qcom,glymur-cdsp-pas\0",
                                         b"qcom/made-up/b/qccdsp8480.mbn\0"
                                         b"qcom/made-up/b/cdsp_dtbs.elf\0"),
                 "gpu@3d00000": (b"qcom,made-up-gpu\0", None)}
        for node, (compatible, firmware) in nodes.items():
            (tree / node).mkdir(parents=True)
            (tree / node / "compatible").write_bytes(compatible)
            if firmware:
                (tree / node / "firmware-name").write_bytes(firmware)
        if bios is not None:
            (root / "sys/class/dmi/id").mkdir(parents=True)
            (root / "sys/class/dmi/id/bios_version").write_text(bios + "\n")
        wifi = root / "lib/firmware" / fw.WIFI_BASE
        wifi.parent.mkdir(parents=True)
        if xz:
            wifi.with_name(wifi.name + ".xz").write_bytes(lzma.compress(board_file))
        else:
            wifi.write_bytes(board_file)
        bt = root / "lib/firmware" / fw.BT_BASE
        bt.parent.mkdir(parents=True)
        bt.write_bytes(BASE_NVM)
        return root

    def expected_targets(self, root):
        updates = root / "lib/firmware/updates"
        targets = {updates / "qcom/made-up/a" / n: DSP_CONTENT[n]
                   for n in ("qcadsp8480.mbn", "adsp_dtbs.elf", "adspr.jsn", "adsps.jsn",
                             "adspua.jsn")}
        targets.update({updates / "qcom/made-up/b" / n: DSP_CONTENT[n]
                        for n in ("qccdsp8480.mbn", "cdsp_dtbs.elf")})
        return targets


def tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


class PackageTests(Case):
    def test_extracts_the_listed_folders_and_checks_hashes(self):
        work = self.dir / "work"
        work.mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            files = fw.extract_files(self.entry, self.package, work)
        self.assertEqual(set(files), set(self.entry["files"]))
        for name, data in DSP_CONTENT.items():
            self.assertEqual(files[name], data)
        self.assertEqual(files[fw.WIFI_BDF], BDF)
        self.assertEqual(files[fw.BT_BOARD], BOARD_NVM)
        self.assertFalse((work / "QualcommBSP/Other").exists(), "an unlisted folder was extracted")

    def test_hash_table_picks_between_two_files_of_one_name(self):
        for wanted in (SUB_ADSP, TOP_ADSP):
            entry = dict(self.entry, files=dict(self.entry["files"]))
            entry["files"]["qcadsp8480.mbn"] = sha256(wanted)
            work = Path(tempfile.mkdtemp(dir=self.dir))
            with contextlib.redirect_stdout(io.StringIO()):
                files = fw.extract_files(entry, self.package, work)
            self.assertEqual(files["qcadsp8480.mbn"], wanted)

    def test_file_with_no_matching_hash_fails(self):
        entry = dict(self.entry, files=dict(self.entry["files"]))
        entry["files"]["adsp_dtbs.elf"] = sha256(b"something else")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(fw.Failure, "adsp_dtbs.elf"):
                fw.extract_files(entry, self.package, self.dir)

    def test_package_with_one_changed_byte_is_refused(self):
        root = self.make_root()
        changed = bytearray(PACKAGE)
        changed[len(changed) // 2] ^= 1
        bad = self.dir / "changed.exe"
        bad.write_bytes(bytes(changed))
        code, out = run("install", "--root", root, "--cache", self.cache, "--package", bad)
        self.assertEqual(code, 1)
        self.assertIn("does not match", out)
        self.assertFalse((root / "lib/firmware/updates").exists())

    def test_downloaded_package_with_one_changed_byte_is_refused(self):
        root = self.make_root()
        changed = bytearray(PACKAGE)
        changed[100] ^= 0x80
        self.server.files[f"/pkg/{PACKAGE_NAME}"] = bytes(changed)
        code, out = run("install", "--root", root, "--cache", self.cache)
        self.assertEqual(code, 1)
        self.assertIn("deleted", out)
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertFalse((root / "lib/firmware/updates").exists())

    def test_version_not_in_table_is_refused(self):
        root = self.make_root()
        code, out = run("install", "--root", root, "--cache", self.cache, "--version", "9.9.9.9")
        self.assertEqual(code, 1)
        self.assertIn("V9.9.9.9 is not a tested version", out)
        self.assertEqual(self.server.seen, [])

    def test_package_not_in_table_is_refused(self):
        other = self.dir / "other.exe"
        other.write_bytes(b"not a tested package")
        code, out = run("install", "--root", self.make_root(), "--cache", self.cache,
                        "--package", other, "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("refused", out)

    def test_older_bios_is_refused(self):
        root = self.make_root(bios="UX3407NA.314")
        code, out = run("install", "--root", root, "--cache", self.cache, "--package",
                        self.package)
        self.assertEqual(code, 1)
        self.assertIn("BIOS UX3407NA.314 is older than 315", out)
        self.assertFalse((root / "lib/firmware/updates").exists())

    def test_unreadable_bios_is_refused(self):
        code, out = run("install", "--root", self.make_root(bios=None), "--cache", self.cache,
                        "--package", self.package)
        self.assertEqual(code, 1)
        self.assertIn("cannot read the BIOS version", out)

    def test_new_enough_bios_is_accepted(self):
        code, out = run("install", "--root", self.make_root(bios="UX3407NA.316"), "--cache",
                        self.cache, "--package", self.package, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("BIOS UX3407NA.316: at least 315", out)


class BoardFileTests(unittest.TestCase):
    def test_merge_adds_the_a14_entry_after_the_last_board(self):
        merged = fw.build_board(BASE_BOARD, BDF)
        base, out = parse_elements(BASE_BOARD), parse_elements(merged)
        self.assertEqual(merged[:20], BASE_BOARD[:20])
        self.assertEqual(len(out), len(base) + 1)
        self.assertEqual([e[1] for e in out[:2]], [e[1] for e in base[:2]])
        self.assertEqual(out[3][1], base[2][1], "the regdb element moved or changed")
        kind, raw, subs = out[2]
        self.assertEqual(kind, 0)
        self.assertEqual(len(raw) % 4, 0)
        self.assertEqual(subs, [(0, A14_NAMES[0].encode()), (0, A14_NAMES[1].encode()),
                                (1, BDF)])

    def test_merge_without_a_regdb_appends_at_the_end(self):
        base = make_board_file(BASE_ELEMENTS[:2])
        merged = fw.build_board(base, BDF)
        self.assertTrue(merged.startswith(base))
        out = parse_elements(merged)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[2][2], [(0, A14_NAMES[0].encode()), (0, A14_NAMES[1].encode()),
                                     (1, BDF)])

    def test_board_file_without_magic_or_boards_fails(self):
        with self.assertRaisesRegex(fw.Failure, "signature"):
            fw.build_board(b"NOT-A-BOARD-FILE" + BASE_BOARD[20:], BDF)
        with self.assertRaisesRegex(fw.Failure, "no board entries"):
            fw.build_board(make_board_file([BASE_ELEMENTS[2]]), BDF)
        with self.assertRaisesRegex(fw.Failure, "past the end"):
            fw.build_board(BASE_BOARD[:-8], BDF)


class NvmTests(unittest.TestCase):
    def test_merge_copies_tag_56_and_byte_30_of_tag_224(self):
        merged = fw.build_nvm(BASE_NVM, BOARD_NVM)
        self.assertEqual(len(merged), len(BASE_NVM))
        self.assertEqual(merged[:4], BASE_NVM[:4])
        base, board_tags, out = dict(parse_nvm(BASE_NVM)), dict(parse_nvm(BOARD_NVM)), \
            parse_nvm(merged)
        self.assertEqual([t for t, _ in out], [1, 56, 100, 224])
        out = dict(out)
        self.assertEqual(out[1], base[1])
        self.assertEqual(out[56], board_tags[56])
        self.assertEqual(out[100], base[100])
        want = bytearray(base[224])
        want[30] = board_tags[224][30]
        self.assertEqual(out[224], bytes(want))
        self.assertNotEqual(out[224], base[224])

    def test_tag_56_of_another_length_fails(self):
        board = nvm([(56, bytes(12)), (224, bytes(40))])
        with self.assertRaisesRegex(fw.Failure, "different lengths"):
            fw.build_nvm(BASE_NVM, board)

    def test_missing_tag_fails(self):
        board = nvm([(56, bytes(16))])
        with self.assertRaisesRegex(fw.Failure, "tag 224 missing"):
            fw.build_nvm(BASE_NVM, board)

    def test_short_tag_224_fails(self):
        board = nvm([(56, bytes(16)), (224, bytes(30))])
        with self.assertRaisesRegex(fw.Failure, "too short"):
            fw.build_nvm(BASE_NVM, board)

    def test_not_an_nvm_file_fails(self):
        with self.assertRaisesRegex(fw.Failure, "not a Bluetooth NVM file"):
            fw.build_nvm(b"\x05" + BASE_NVM[1:], BOARD_NVM)


class DownloadTests(Case):
    def fetch(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            path = fw.fetch_package(self.entry, self.cache)
        self.assertEqual(path, self.cache / PACKAGE_NAME)
        self.assertEqual(path.read_bytes(), PACKAGE)
        self.assertFalse((self.cache / (PACKAGE_NAME + ".part")).exists())
        return out.getvalue()

    def test_fresh_download(self):
        out = self.fetch()
        self.assertEqual(self.server.seen, [(f"/pkg/{PACKAGE_NAME}", None)])
        self.assertIn("downloaded 100%", out)

    def test_partial_download_resumes(self):
        self.cache.mkdir()
        half = len(PACKAGE) // 2
        (self.cache / (PACKAGE_NAME + ".part")).write_bytes(PACKAGE[:half])
        out = self.fetch()
        self.assertEqual(self.server.seen, [(f"/pkg/{PACKAGE_NAME}", f"bytes={half}-")])
        self.assertIn(f"resuming download of {PACKAGE_NAME} at {half}", out)

    def test_cached_copy_that_fails_its_check_is_fetched_again(self):
        self.cache.mkdir()
        (self.cache / PACKAGE_NAME).write_bytes(PACKAGE[:-1] + b"?")
        out = self.fetch()
        self.assertIn("fails the SHA-256 check", out)
        self.assertEqual(len(self.server.seen), 1)

    def test_cached_copy_is_used_with_the_server_stopped(self):
        self.cache.mkdir()
        (self.cache / PACKAGE_NAME).write_bytes(PACKAGE)
        self.server.stop()
        requests = len(REQUESTS)
        out = self.fetch()
        self.assertIn("using cached", out)
        self.assertEqual(len(REQUESTS), requests)

    def test_download_with_the_server_stopped_fails(self):
        self.server.stop()
        code, out = run("install", "--root", self.make_root(), "--cache", self.cache,
                        "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("download of", out)


class CheckTests(Case):
    def serve_list(self, *versions):
        listing = {"Result": {"Obj": [
            {"Name": "Other", "Files": [{"Title": "Made-up audio driver", "Version": "V99.0"}]},
            {"Name": "Chipset", "Files": [{"Title": fw.DRIVER_LIST_TITLE, "Version": v}
                                          for v in versions]},
        ]}}
        self.server.files["/list"] = json.dumps(listing).encode()
        patcher = mock.patch.object(fw, "DRIVER_LIST_URL", f"{self.server.base}/list")
        patcher.start()
        self.addCleanup(patcher.stop)

    def install_manifest(self, version):
        root = self.dir / "root"
        manifest = root / "lib/firmware/updates/a14-firmware.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"package": version, "files": []}))
        return root

    def test_newest_tested_installed_and_nothing_newer_exits_0(self):
        self.serve_list("V0.9.0.0", VERSION)
        code, out = run("check", "--root", self.install_manifest(VERSION))
        self.assertEqual(code, 0, out)
        self.assertIn(f"installed: {VERSION}\nnewest tested: {VERSION}\n"
                      f"newest available: {VERSION}\n", out)

    def test_nothing_installed_exits_1(self):
        self.serve_list(VERSION)
        root = self.dir / "root"
        root.mkdir()
        code, out = run("check", "--root", root)
        self.assertEqual(code, 1)
        self.assertIn("installed: none", out)

    def test_older_tested_version_installed_exits_1(self):
        older = dict(self.entry, version="V0.9.0.0")
        self.serve_list(VERSION)
        with mock.patch.object(fw, "PACKAGES", [older, self.entry]):
            code, out = run("check", "--root", self.install_manifest("V0.9.0.0"))
        self.assertEqual(code, 1)
        self.assertIn(f"the newest tested version {VERSION} is not installed", out)

    def test_newer_untested_version_exits_2(self):
        self.serve_list(VERSION, "V1.0.10.0")
        code, out = run("check", "--root", self.install_manifest(VERSION))
        self.assertEqual(code, 2)
        self.assertIn("newest available: V1.0.10.0", out)

    def test_list_without_the_package_fails(self):
        self.serve_list()
        code, out = run("check", "--root", self.install_manifest(VERSION))
        self.assertEqual(code, 1)
        self.assertIn("has no", out)


class InstallTests(Case):
    def test_dry_run_writes_nothing_under_the_root(self):
        root = self.make_root()
        before = tree(root)
        code, out = run("install", "--root", root, "--cache", self.cache, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(tree(root), before)
        self.assertEqual(out.count("would install "), 9)
        self.assertIn("initramfs not rebuilt", out)
        self.assertEqual([p.name for p in self.cache.iterdir()], [PACKAGE_NAME])

    def test_install_status_uninstall(self):
        root = self.make_root(xz=True)
        updates = root / "lib/firmware/updates"
        stray = updates / "qca/not-installed-by-the-script.bin"
        stray.parent.mkdir(parents=True)
        stray.write_bytes(b"someone else's file")

        code, out = run("install", "--root", root, "--cache", self.cache,
                        "--package", self.package)
        self.assertEqual(code, 0, out)
        self.assertIn("initramfs not rebuilt", out)
        targets = self.expected_targets(root)
        targets[updates / fw.WIFI_BASE] = fw.build_board(BASE_BOARD, BDF)
        targets[updates / fw.BT_TARGET] = fw.build_nvm(BASE_NVM, BOARD_NVM)
        for path, data in targets.items():
            self.assertEqual(path.read_bytes(), data, path)
        manifest = json.loads((updates / "a14-firmware.json").read_text())
        self.assertEqual(manifest["package"], VERSION)
        self.assertEqual({Path(f["path"]): f["sha256"] for f in manifest["files"]},
                         {p: sha256(d) for p, d in targets.items()})
        self.assertEqual(stray.read_bytes(), b"someone else's file")

        code, out = run("status", "--root", root)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("installed, hash matches"), 9)

        changed = updates / "qcom/made-up/a/adspr.jsn"
        changed.write_bytes(b"edited after the install")
        code, out = run("status", "--root", root)
        self.assertEqual(code, 1)
        self.assertIn(f"{changed}: installed, hash DIFFERS", out)

        code, out = run("uninstall", "--root", root)
        self.assertEqual(code, 0, out)
        self.assertEqual(tree(updates), ["qca", "qca/not-installed-by-the-script.bin", "qcom",
                                         "qcom/made-up", "qcom/made-up/a",
                                         "qcom/made-up/a/adspr.jsn"])
        self.assertEqual(changed.read_bytes(), b"edited after the install")
        self.assertTrue((root / "lib/firmware" / (fw.WIFI_BASE + ".xz")).is_file())
        self.assertTrue((root / "lib/firmware" / fw.BT_BASE).is_file())

        code, out = run("status", "--root", root)
        self.assertEqual(code, 1)
        self.assertIn("no manifest", out)

    def test_board_file_that_already_holds_the_a14_entries_is_left_as_is(self):
        merged = fw.build_board(BASE_BOARD, BDF)
        root = self.make_root(board_file=merged)
        code, out = run("install", "--root", root, "--cache", self.cache,
                        "--package", self.package)
        self.assertEqual(code, 0, out)
        self.assertIn("already holds the A14 board entries; left as is", out)
        updates = root / "lib/firmware/updates"
        self.assertFalse((updates / fw.WIFI_BASE).exists())
        manifest = json.loads((updates / "a14-firmware.json").read_text())
        self.assertEqual(len(manifest["files"]), 8)

    def test_unknown_base_file_is_refused(self):
        other = make_board_file(BASE_ELEMENTS[1:])
        root = self.make_root(board_file=other)
        code, out = run("install", "--root", root, "--cache", self.cache,
                        "--package", self.package)
        self.assertEqual(code, 1)
        self.assertIn("is not a linux-firmware version this script knows", out)
        self.assertFalse((root / "lib/firmware/updates").exists())

    def test_device_tree_without_the_dsp_nodes_is_refused(self):
        root = self.make_root()
        shutil.rmtree(root / "proc/device-tree/soc@0/remoteproc@32300000")
        code, out = run("install", "--root", root, "--cache", self.cache,
                        "--package", self.package)
        self.assertEqual(code, 1)
        self.assertIn("names no path for qccdsp8480.mbn, cdsp_dtbs.elf", out)


class GuardTests(unittest.TestCase):
    def test_request_to_another_host_fails(self):
        before = len(FORBIDDEN)
        with self.assertRaisesRegex(AssertionError, "not the local test server"):
            urllib.request.urlopen("https://example.invalid/", timeout=1)
        self.assertEqual(FORBIDDEN[before:], ["https://example.invalid/"])
        del FORBIDDEN[before:]


if __name__ == "__main__":
    unittest.main()
