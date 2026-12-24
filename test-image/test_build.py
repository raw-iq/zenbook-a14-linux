#!/usr/bin/env python3
"""Unit tests of build.py with made-up files; no root and no network."""

import importlib.util
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("image_build", HERE / "build.py")
bd = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bd)


class TestArchive(unittest.TestCase):
    def tree(self, folder, names):
        for name in names:
            path = Path(folder) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        (Path(folder) / "link").symlink_to("b/two")

    def pack(self, folder, epoch=1000):
        out = io.BytesIO()
        bd.write_cpio(folder, out, epoch)
        return out.getvalue()

    def test_same_tree_same_archive(self):
        names = ["b/two", "a", "b/one"]
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            self.tree(first, names)
            self.tree(second, reversed(names))
            data = self.pack(first)
            self.assertEqual(data, self.pack(second))
            listing = subprocess.run(["cpio", "-it", "--quiet"], input=data, check=True,
                                     stdout=subprocess.PIPE).stdout.decode().split()
            self.assertEqual(listing, ["a", "b", "b/one", "b/two", "link"])
            subprocess.run(["cpio", "-idm", "--quiet"], input=data, cwd=second, check=True)
            self.assertEqual(os.readlink(Path(second) / "link"), "b/two")

    def test_hard_links(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as out:
            (Path(folder) / "one").write_bytes(b"x" * 5000)
            for name in ("two", "zero"):
                os.link(Path(folder) / "one", Path(folder) / name)
            data = self.pack(folder)
            self.assertLess(len(data), 6000)
            subprocess.run(["cpio", "-id", "--quiet"], input=data, cwd=out, check=True)
            files = [Path(out) / name for name in ("one", "two", "zero")]
            self.assertEqual({path.read_bytes() for path in files}, {b"x" * 5000})
            self.assertEqual(len({path.stat().st_ino for path in files}), 1)

    def test_old_times_stay(self):
        with tempfile.TemporaryDirectory() as folder:
            self.tree(folder, ["a"])
            os.utime(Path(folder) / "a", (500, 500))
            self.assertIn(b"%08X" % 500, self.pack(folder))


    def test_folder_sizes(self):
        with tempfile.TemporaryDirectory() as folder:
            self.tree(folder, ["a", "b/two"])
            self.assertEqual(bd.folder_sizes(Path(folder)), {Path("."): 6, Path("b"): 5})


class TestFirmware(unittest.TestCase):
    WHENCE = "File: qcom/glymur/a.mbn\nLink: qcom/glymur/cdspr.jsn -> ../eliza/cdspr.jsn\n" \
             "Link: other/x -> y\n"

    def archive(self, folder, names):
        path = Path(folder) / "firmware.tar.xz"
        with tarfile.open(path, "w:xz") as out:
            for name in names:
                data = self.WHENCE.encode() if name == "WHENCE" else name.encode()
                member = tarfile.TarInfo("linux-firmware-1/" + name)
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))
        return path

    NAMES = ["ath12k/QCC2072/hw1.0/board-2.bin", "amdgpu/x.bin", "qca/ornnv11.bin",
             "qcom/gen80100_sqe.fw", "qcom/glymur/a.mbn", "WHENCE"]

    def test_only_the_a14s_files(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "out"
            bd.unpack_firmware(self.archive(folder, self.NAMES + ["qcom/eliza/cdspr.jsn"]), target)
            self.assertEqual((target / "qcom/glymur/cdspr.jsn").read_text(),
                             "linux-firmware-1/qcom/eliza/cdspr.jsn".split("/", 1)[1])
            self.assertFalse((target / "amdgpu").exists() or (target / "other").exists())

    def test_link_to_a_missing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(bd.Failure):
                bd.unpack_firmware(self.archive(folder, self.NAMES), Path(folder) / "out")


class TestServices(unittest.TestCase):
    def test_requires_a_masked_unit(self):
        with tempfile.TemporaryDirectory() as folder:
            units = Path(folder) / "etc/systemd/system"
            (units / "ssh.service.requires").mkdir(parents=True)
            (units / "ssh.service.requires/ssh.socket").symlink_to("/usr/lib/x/ssh.socket")
            self.assertEqual(bd.dead_units(Path(folder)), [])
            (units / "ssh.socket").symlink_to("/dev/null")
            self.assertEqual(bd.dead_units(Path(folder)),
                             ["ssh.service requires the masked ssh.socket"])


class TestDrive(unittest.TestCase):
    def test_size(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a"
            path.write_bytes(bytes(3 * bd.MIB))
            size = bd.drive_size([path])
            self.assertEqual(size % bd.MIB, 0)
            self.assertGreaterEqual(size, bd.FREE + 3 * bd.MIB)

    def test_command_line(self):
        self.assertEqual(bd.GRUB_CFG.count("module_blacklist=nvme"), 2)
        self.assertIn("devicetree /a14.dtb", bd.GRUB_CFG)


if __name__ == "__main__":
    unittest.main()
