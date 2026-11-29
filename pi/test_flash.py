#!/usr/bin/env python3
"""Unit tests of flash.py against a faked /sys/block and /proc/self/mounts:
the device checks, the bench-flash.json it writes, and the image copy."""

import hashlib
import json
import lzma
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import flash  # noqa: E402

GB = 10**9


class FakeSys:
    """A /sys/block with symlinks into a /sys/devices tree, and a mounts file."""

    def __init__(self, top):
        self.top = top
        self.block = os.path.join(top, "block")
        os.makedirs(self.block)
        self.mounts = os.path.join(top, "mounts")
        self.set_mounts([])

    def disk(self, name, size, removable, bus, model="Card Reader", parts=1):
        dev = os.path.join(self.top, "devices", bus, "block", name)
        os.makedirs(os.path.join(dev, "device"))
        for i in range(1, parts + 1):
            os.makedirs(os.path.join(dev, flash.partition_path(name, i)[5:]))
        with open(os.path.join(dev, "size"), "w") as f:
            f.write("%d\n" % (size // 512))
        with open(os.path.join(dev, "removable"), "w") as f:
            f.write("%d\n" % removable)
        with open(os.path.join(dev, "device", "model"), "w") as f:
            f.write(model + "\n")
        os.symlink(dev, os.path.join(self.block, name))

    def set_mounts(self, lines):
        with open(self.mounts, "w") as f:
            f.write("".join(l + "\n" for l in ["proc /proc proc rw 0 0"] + lines))

    def check(self, device):
        return flash.check_device(device, self.block, self.mounts)


class Devices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sys = FakeSys(self.tmp.name)
        self.sys.disk("sdb", 32 * GB, 1, "pci0000:00/usb1/1-2/1-2:1.0/host6/target6:0:0/6:0:0:0")
        self.sys.disk("sdc", 512 * GB, 1, "pci0000:00/usb1/1-3/1-3:1.0/host7/target7:0:0/7:0:0:0")
        self.sys.disk("sda", 32 * GB, 0, "pci0000:00/ata1/host0/target0:0:0/0:0:0:0", model="SSD")
        self.sys.disk("nvme0n1", 128 * GB, 0, "pci0000:00/nvme/nvme0", model="NVMe")
        self.sys.disk("mmcblk0", 32 * GB, 0, "platform/mmc0/mmc_host/mmc0/mmc0:aaaa")
        self.sys.disk("sdd", 0, 1, "pci0000:00/usb1/1-4/1-4:1.0/host8/target8:0:0/8:0:0:0")

    def tearDown(self):
        self.tmp.cleanup()

    def test_accepts_usb_reader_and_sd_slot(self):
        name, model, size = self.sys.check("/dev/sdb")
        self.assertEqual((name, model, size), ("sdb", "Card Reader", 32 * GB // 512 * 512))
        self.assertEqual(self.sys.check("/dev/mmcblk0")[0], "mmcblk0")

    def test_refuses_non_removable(self):
        for dev in ("/dev/sda", "/dev/nvme0n1"):
            with self.assertRaisesRegex(flash.FlashError, "not a removable USB or SD"):
                self.sys.check(dev)

    def test_refuses_over_256_gb(self):
        with self.assertRaisesRegex(flash.FlashError, "over 256 GB"):
            self.sys.check("/dev/sdc")

    def test_refuses_mounted_partition(self):
        self.sys.set_mounts(["/dev/sdb1 /media/card vfat rw 0 0"])
        with self.assertRaisesRegex(flash.FlashError, "mounted on /media/card"):
            self.sys.check("/dev/sdb")
        self.sys.set_mounts(["/dev/mmcblk0p1 /boot/efi vfat rw 0 0"])
        with self.assertRaisesRegex(flash.FlashError, "mounted"):
            self.sys.check("/dev/mmcblk0")

    def test_refuses_partition_and_empty_reader(self):
        with self.assertRaisesRegex(flash.FlashError, "not a whole disk"):
            self.sys.check("/dev/sdb1")
        with self.assertRaisesRegex(flash.FlashError, "no medium"):
            self.sys.check("/dev/sdd")

    def test_partition_names(self):
        self.assertEqual(flash.partition_path("sdb", 1), "/dev/sdb1")
        self.assertEqual(flash.partition_path("mmcblk0", 1), "/dev/mmcblk0p1")


class Config(unittest.TestCase):
    KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample bench@test"

    def test_holds_what_was_given(self):
        text = flash.config_json("a14-bench", "tester", self.KEY, "Lab net", 'pa"ss word!', "NO")
        self.assertEqual(
            json.loads(text),
            {
                "hostname": "a14-bench",
                "user": "tester",
                "ssh_key": self.KEY,
                "wifi": {"ssid": "Lab net", "password": 'pa"ss word!', "country": "NO"},
            },
        )

    def test_open_network(self):
        self.assertEqual(json.loads(flash.config_json("a14-bench", "tester", self.KEY, "Open", "", "NO"))["wifi"]["password"], "")

    def test_refuses_bad_values(self):
        for args in (
            ("A14_bench", "tester", self.KEY, "n", "password1", "NO"),
            ("a14-bench", "root", self.KEY, "n", "password1", "NO"),
            ("a14-bench", "1user", self.KEY, "n", "password1", "NO"),
            ("a14-bench", "tester", self.KEY, "n", "short", "NO"),
        ):
            with self.assertRaises(flash.FlashError):
                flash.config_json(*args)

    def test_key_file(self):
        with tempfile.TemporaryDirectory() as d:
            pub = os.path.join(d, "id.pub")
            with open(pub, "w") as f:
                f.write(self.KEY + "\n")
            self.assertEqual(flash.read_key(pub), self.KEY)
            with open(pub, "w") as f:
                f.write("-----BEGIN OPENSSH PRIVATE KEY-----\nxx\n")
            with self.assertRaisesRegex(flash.FlashError, "private key"):
                flash.read_key(pub)


class Image(unittest.TestCase):
    def test_write_and_checksum(self):
        data = os.urandom(3 << 20) + bytes(5 << 20)
        with tempfile.TemporaryDirectory() as d:
            image = os.path.join(d, "pi-bench-test-1.img.xz")
            with lzma.open(image, "wb") as f:
                f.write(data)
            with self.assertRaisesRegex(flash.FlashError, "no checksum file"):
                flash.check_sha256(image)
            with open(image, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            with open(image + ".sha256", "w") as f:
                f.write("%s  %s\n" % (digest, os.path.basename(image)))
            flash.check_sha256(image)
            target = os.path.join(d, "card")
            fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                self.assertEqual(flash.write_image(image, fd), len(data))
            finally:
                os.close(fd)
            with open(target, "rb") as f:
                self.assertEqual(f.read(), data)
            with open(image + ".sha256", "w") as f:
                f.write("0" * 64 + "  x\n")
            with self.assertRaisesRegex(flash.FlashError, "does not match"):
                flash.check_sha256(image)


if __name__ == "__main__":
    unittest.main()
