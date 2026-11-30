#!/usr/bin/env python3
"""Unit tests of flash.py against a faked /sys/block and mount table: the
device checks, the unmount rules, the settings files, the image copy (nothing
but the image on the boot partition; the re-flash path never writes inside the
settings partition) and the detection of an existing bench card."""

import hashlib
import json
import lzma
import os
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import flash  # noqa: E402

GB = 10**9
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIK9bViOxeMOxEdPd+OOVVgaO+XAjMnsgXtd7HyhzAoIQ test@bench"


class FakeSys:
    """A /sys/block with symlinks into a /sys/devices tree, and a mounts file."""

    def __init__(self, top):
        self.top = top
        self.block = os.path.join(top, "block")
        os.makedirs(self.block)
        self.mounts = os.path.join(top, "mounts")
        self.set_mounts([])

    def disk(self, name, size, removable, bus, model="Card Reader"):
        dev = os.path.join(self.top, "devices", bus, "block", name)
        os.makedirs(os.path.join(dev, "device"))
        os.makedirs(os.path.join(dev, flash.partition_path(name, 1)[5:]))
        with open(os.path.join(dev, "size"), "w") as f:
            f.write("%d\n" % (size // 512))
        with open(os.path.join(dev, "removable"), "w") as f:
            f.write("%d\n" % removable)
        with open(os.path.join(dev, "device", "model"), "w") as f:
            f.write(model + "\n")
        os.symlink(dev, os.path.join(self.block, name))

    def set_mounts(self, lines):
        with open(self.mounts, "w") as f:
            f.write("".join(l + "\n" for l in ["proc /proc proc rw 0 0", "/dev/sda2 / ext4 rw 0 0"] + lines))

    def check(self, device):
        return flash.check_device(device, self.block)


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
        self.sys.disk("sde", 8 * GB, 1, "pci0000:00/usb1/1-5/1-5:1.0/host9/target9:0:0/9:0:0:0")

    def tearDown(self):
        self.tmp.cleanup()

    def test_accepts_usb_reader_and_sd_slot(self):
        self.assertEqual(self.sys.check("/dev/sdb"), ("sdb", "Card Reader", 32 * GB // 512 * 512))
        self.assertEqual(self.sys.check("/dev/mmcblk0")[0], "mmcblk0")

    def test_refuses_non_removable(self):
        for dev in ("/dev/sda", "/dev/nvme0n1"):
            with self.assertRaisesRegex(flash.FlashError, "not a removable USB or SD"):
                self.sys.check(dev)

    def test_refuses_over_256_gb_and_too_small(self):
        with self.assertRaisesRegex(flash.FlashError, "over 256 GB"):
            self.sys.check("/dev/sdc")
        with self.assertRaisesRegex(flash.FlashError, "needs"):
            self.sys.check("/dev/sde")

    def test_refuses_partition_and_empty_reader(self):
        with self.assertRaisesRegex(flash.FlashError, "not a whole disk"):
            self.sys.check("/dev/sdb1")
        with self.assertRaisesRegex(flash.FlashError, "no medium"):
            self.sys.check("/dev/sdd")

    def test_partition_names(self):
        self.assertEqual(flash.partition_path("sdb", 7), "/dev/sdb7")
        self.assertEqual(flash.partition_path("mmcblk0", 7), "/dev/mmcblk0p7")


class Unmount(unittest.TestCase):
    """unmount_all against a fake mount table and fake commands."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sys = FakeSys(self.tmp.name)
        self.calls = []
        self.asked = []

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, busy):
        def run(cmd, **kw):
            self.calls.append(cmd)
            fails = cmd[0] in ("udisksctl", "umount") and "-l" not in cmd and cmd[-1] in busy
            return subprocess.CompletedProcess(cmd, 1 if fails else 0, "", "target is busy" if fails else "")

        return run

    def unmount(self, busy):
        flash.unmount_all("sdb", self.sys.mounts, run=self.runner(busy), ask=self.asked.append, who=lambda t: ["nautilus (pid 42)"])

    def test_only_the_cards_partitions(self):
        self.sys.set_mounts(["/dev/sdb1 /media/u/BOOT vfat rw 0 0", "/dev/sdb2 /media/u/bench-settings ext4 rw 0 0"])
        self.unmount(busy=())
        self.assertEqual([c[-1] for c in self.calls], ["/dev/sdb1", "/dev/sdb2"])
        self.assertNotIn("/dev/sda2", [c[-1] for c in self.calls])

    def test_busy_read_only_is_detached(self):
        self.sys.set_mounts(["/dev/sdb1 /media/u/BOOT vfat ro,nosuid 0 0"])
        self.unmount(busy=("/dev/sdb1",))
        self.assertIn(["umount", "-l", "/dev/sdb1"], self.calls)
        self.assertEqual(self.asked, [])

    def test_busy_read_write_is_refused(self):
        self.sys.set_mounts(["/dev/sdb5 /media/u/bench-root ext4 rw,relatime 0 0"])
        with self.assertRaisesRegex(flash.FlashError, "read-write: refusing"):
            self.unmount(busy=("/dev/sdb5",))
        self.assertEqual(len(self.asked), 1)
        self.assertNotIn(["umount", "-l", "/dev/sdb5"], self.calls)


class Settings(unittest.TestCase):
    def files(self):
        return flash.settings_files("a14-bench", "tester", KEY, "Lab net", 'pa"ss word!', "NO")

    def test_hold_what_was_given(self):
        files = self.files()
        self.assertEqual(sorted(files), ["settings.json", "wifi.json"])
        self.assertEqual(
            json.loads(files["settings.json"]),
            {"hostname": "a14-bench", "user": "tester", "ssh_keys": [KEY], "wifi_country": "NO"},
        )
        psk = hashlib.pbkdf2_hmac("sha1", b'pa"ss word!', b"Lab net", 4096, 32).hex()
        self.assertEqual(json.loads(files["wifi.json"]), {"networks": [{"ssid": "Lab net", "psk": psk}]})
        self.assertNotIn('pa"ss word!', files["wifi.json"])

    def test_written_mode_0600(self):
        with tempfile.TemporaryDirectory() as d:
            flash.write_settings(d, self.files())
            self.assertEqual(sorted(os.listdir(d)), ["settings.json", "ssh", "wifi.json"])
            for name in ("settings.json", "wifi.json"):
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, name)).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, "ssh")).st_mode), 0o700)

    def test_refuses_bad_values(self):
        for args in (
            ("A14_bench", "tester", KEY, "n", "password1", "NO"),
            ("a14-bench", "root", KEY, "n", "password1", "NO"),
            ("a14-bench", "1user", KEY, "n", "password1", "NO"),
            ("a14-bench", "tester", KEY, "n", "short", "NO"),
            ("a14-bench", "tester", KEY, "n", "", "NO"),
        ):
            with self.assertRaises(flash.FlashError):
                flash.settings_files(*args)

    def test_key_file(self):
        with tempfile.TemporaryDirectory() as d:
            pub = os.path.join(d, "id.pub")
            with open(pub, "w") as f:
                f.write(KEY + "\n")
            self.assertEqual(flash.read_key(pub), KEY)
            with open(pub, "w") as f:
                f.write("-----BEGIN OPENSSH PRIVATE KEY-----\nxx\n")
            with self.assertRaisesRegex(flash.FlashError, "private key"):
                flash.read_key(pub)


def mbr_entry(ptype, start, size):
    e = bytearray(16)
    e[4] = ptype
    e[8:12] = start.to_bytes(4, "little")
    e[12:16] = size.to_bytes(4, "little")
    return bytes(e)


def sector(entries):
    s = bytearray(512)
    for i, e in enumerate(entries):
        s[446 + 16 * i : 462 + 16 * i] = e
    s[510:512] = b"\x55\xaa"
    return bytes(s)


def superblock(label):
    sb = bytearray(1024)
    sb[0x38:0x3A] = b"\x53\xef"
    sb[0x78 : 0x78 + len(label)] = label.encode()
    return bytes(sb)


class Card(unittest.TestCase):
    """card_state on a sparse card laid out like flash.py's sfdisk script."""

    def card(self, settings_label, bench_label):
        ext = flash.EXTENDED_START
        data = {
            0: sector([mbr_entry(0x0C, *flash.BOOT), mbr_entry(0x83, *flash.SETTINGS),
                       mbr_entry(0x05, ext, 60000000), bytes(16)]),
            flash.SETTINGS[0] * 512 + 1024: superblock(settings_label),
            ext * 512: sector([mbr_entry(0x83, flash.ROOT_A[0] - ext, flash.ROOT_A[1]),
                               mbr_entry(0x05, flash.ROOT_B[0] - 2048 - ext, flash.ROOT_B[1] + 2048)]),
            (flash.ROOT_B[0] - 2048) * 512: sector([mbr_entry(0x83, 2048, flash.ROOT_B[1]),
                                                    mbr_entry(0x05, flash.BENCH_START - 2048 - ext, 1000)]),
            (flash.BENCH_START - 2048) * 512: sector([mbr_entry(0x83, 2048, 1000)]),
            flash.BENCH_START * 512 + 1024: superblock(bench_label),
        }
        return lambda offset, n: data.get(offset, bytes(n))[:n]

    def test_existing_bench_card(self):
        self.assertEqual(flash.card_state(self.card("bench-settings", "bench")), {"settings": True, "bench": True})

    def test_other_cards(self):
        self.assertEqual(flash.card_state(self.card("rootfs", "data")), {"settings": False, "bench": False})
        self.assertEqual(flash.card_state(lambda o, n: bytes(n)), {"settings": False, "bench": False})


class Image(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # A small image: an MBR, a "boot" region, a "settings" region, then root bytes.
        self.data = sector([]) + os.urandom(3 << 20) + bytes(2 << 20) + os.urandom(1 << 20)
        self.image = os.path.join(self.tmp.name, "pi-bench-test-1.img.xz")
        with lzma.open(self.image, "wb") as f:
            f.write(self.data)
        self.card = os.path.join(self.tmp.name, "card")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, skip=None):
        with open(self.card, "wb") as f:
            f.write(b"\xaa" * (8 << 20))
        fd = os.open(self.card, os.O_RDWR)
        try:
            return flash.write_image(self.image, fd, skip)
        finally:
            os.close(fd)

    def read_card(self):
        with open(self.card, "rb") as f:
            return f.read()

    def test_new_card_gets_exactly_the_image(self):
        total, mbr = self.write()
        self.assertEqual(total, len(self.data))
        self.assertEqual(mbr, self.data[:512])
        card = self.read_card()
        self.assertEqual(card[: len(self.data)], self.data)
        self.assertEqual(card[len(self.data) :], b"\xaa" * ((8 << 20) - len(self.data)))

    def test_reflash_skips_settings_sectors(self):
        skip = ((3 << 20) + 512, (5 << 20) + 512)
        self.write(skip)
        card = self.read_card()
        self.assertEqual(card[: skip[0]], self.data[: skip[0]])
        self.assertEqual(card[skip[0] : skip[1]], b"\xaa" * (skip[1] - skip[0]))
        self.assertEqual(card[skip[1] : len(self.data)], self.data[skip[1] :])

    def test_checksum(self):
        with self.assertRaisesRegex(flash.FlashError, "no checksum file"):
            flash.check_sha256(self.image)
        with open(self.image, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        with open(self.image + ".sha256", "w") as f:
            f.write("%s  %s\n" % (digest, os.path.basename(self.image)))
        flash.check_sha256(self.image)
        with open(self.image + ".sha256", "w") as f:
            f.write("0" * 64 + "  x\n")
        with self.assertRaisesRegex(flash.FlashError, "does not match"):
            flash.check_sha256(self.image)


if __name__ == "__main__":
    unittest.main()
