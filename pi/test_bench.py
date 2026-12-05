#!/usr/bin/env python3
"""Unit tests of bench.py that need no gadget: the keyboard report descriptor,
the reports for key names, chords and typed text, the remote wakeup decision,
the update logic and the settings."""

import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import bench  # noqa: E402

# Device Class Definition for HID 1.11, Appendix B.1, Protocol 1 (Keyboard)
APPENDIX_B1 = bytes.fromhex(
    "05 01 09 06 a1 01 05 07 19 e0 29 e7 15 00 25 01 75 01 95 08 81 02"
    " 95 01 75 08 81 01 95 05 75 01 05 08 19 01 29 05 91 02 95 01 75 03"
    " 91 01 95 06 75 08 15 00 25 65 05 07 19 00 29 65 81 00 c0"
)


class Descriptor(unittest.TestCase):
    def test_equals_appendix_b1(self):
        self.assertEqual(len(APPENDIX_B1), 63)
        self.assertEqual(bench.KEYBOARD_REPORT_DESC, APPENDIX_B1)


class Keys(unittest.TestCase):
    def report(self, name):
        return bench.report(*bench.parse_key(name))

    def test_single_keys(self):
        self.assertEqual(self.report("a"), bytes([0, 0, 0x04, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("0"), bytes([0, 0, 0x27, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("enter"), bytes([0, 0, 0x28, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("f12"), bytes([0, 0, 0x45, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("del"), bytes([0, 0, 0x4C, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("up"), bytes([0, 0, 0x52, 0, 0, 0, 0, 0]))

    def test_chords(self):
        self.assertEqual(self.report("ctrl+alt+del"), bytes([0x05, 0, 0x4C, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("ctrl+alt+f2"), bytes([0x05, 0, 0x3B, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("shift+tab"), bytes([0x02, 0, 0x2B, 0, 0, 0, 0, 0]))
        self.assertEqual(self.report("CTRL+C"), bytes([0x01, 0, 0x06, 0, 0, 0, 0, 0]))

    def test_unknown_key(self):
        for name in ("bogus", "ctrl+", "f13", "ctrl+alt+nope"):
            with self.assertRaises(bench.BenchError):
                bench.parse_key(name)

    def test_release_report(self):
        self.assertEqual(bench.report(0, []), bytes(8))


class Typing(unittest.TestCase):
    def test_us_layout(self):
        self.assertEqual(bench.US_LAYOUT["h"], (0, 0x0B))
        self.assertEqual(bench.US_LAYOUT["H"], (0x02, 0x0B))
        self.assertEqual(bench.US_LAYOUT["!"], (0x02, 0x1E))
        self.assertEqual(bench.US_LAYOUT[" "], (0, 0x2C))
        self.assertEqual(bench.US_LAYOUT["\n"], (0, 0x28))
        self.assertEqual(bench.US_LAYOUT["?"], (0x02, 0x38))

    def test_untypeable(self):
        with self.assertRaises(bench.BenchError):
            bench.type_text("héllo", 50, 100)


# Updates and settings

KEY1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIK9bViOxeMOxEdPd+OOVVgaO+XAjMnsgXtd7HyhzAoIQ test@bench"
FP1 = "SHA256:L+2ajiP3QvAD4aI1uXEWxUEErWdEnc/4rT6A6LRvHAE"  # ssh-keygen -lf
KEY2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDJEZfIdEkuS+3FVrD90Bwvv3Y8VoKXh5m35bl0rNS+C second@bench"
FP2 = "SHA256:5IG79p3bzHjaG7Ef1Gg1HyEn0M5tKXIGzOYTGkcVCao"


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


class ImageLayout(unittest.TestCase):
    """The layout genimage writes for the bench image (pi-bench-image.d)."""

    def read_at(self, offset, n):
        mbr = sector([mbr_entry(0x0C, 8192, 1048576), mbr_entry(0x83, 1056768, 65536), mbr_entry(0x05, 1122304, 2048 + 1000000)])
        ebr = sector([mbr_entry(0x83, 2048, 1000000)])
        return {0: mbr, 1122304 * 512: ebr}[offset][:n]

    def test_reads_boot_and_slot_a_root(self):
        layout = bench.image_layout(self.read_at)
        self.assertEqual(layout["boot"], (8192 * 512, 1048576 * 512))
        self.assertEqual(layout["root"], ((1122304 + 2048) * 512, 1000000 * 512))
        self.assertEqual(layout["root"][0], 549 << 20)

    def test_refuses_other_images(self):
        with self.assertRaises(bench.BenchError):
            bench.image_layout(lambda o, n: bytes(512))
        plain = sector([mbr_entry(0x0C, 8192, 1000), mbr_entry(0x83, 9192, 1000)])
        with self.assertRaisesRegex(bench.BenchError, "extended"):
            bench.image_layout(lambda o, n: plain)


class Slots(unittest.TestCase):
    def test_current_and_other(self):
        self.assertEqual(bench.current_slot("console=tty1 root=PARTUUID=1a2b3c4d-05 ro"), "a")
        self.assertEqual(bench.current_slot("root=PARTUUID=1a2b3c4d-06 rootwait"), "b")
        self.assertEqual(bench.other_slot("a"), "b")
        self.assertEqual(bench.other_slot("b"), "a")
        with self.assertRaises(bench.BenchError):
            bench.current_slot("root=/dev/mmcblk0p2")

    def test_config_and_tryboot(self):
        config = "arm_boost=1\n[pi02]\nenable_uart=1\n[all]\n\n[all]\nos_prefix=a/\n"
        self.assertEqual(bench.slot_config(config, "b"), config.replace("os_prefix=a/", "os_prefix=b/"))
        self.assertTrue(bench.slot_config("arm_boost=1\n", "a").endswith("[all]\nos_prefix=a/\n"))

    def test_cmdline_names_own_root(self):
        line = "console=tty1 root=PARTUUID=deadbeef-05 rootwait ro init=/usr/local/sbin/bench-overlay-init\n"
        self.assertEqual(
            bench.slot_cmdline(line, "1a2b3c4d", "b"),
            "console=tty1 root=PARTUUID=1a2b3c4d-06 rootwait ro init=/usr/local/sbin/bench-overlay-init\n",
        )

    def test_commit_by_rename(self):
        with tempfile.TemporaryDirectory() as boot:
            with open(os.path.join(boot, "config.txt"), "w") as f:
                f.write("os_prefix=a/\n")
            with open(os.path.join(boot, "tryboot.txt"), "w") as f:
                f.write("os_prefix=b/\n")
            before = os.stat(os.path.join(boot, "config.txt")).st_ino
            bench.commit(boot)
            with open(os.path.join(boot, "config.txt")) as f:
                self.assertEqual(f.read(), "os_prefix=b/\n")
            self.assertNotEqual(os.stat(os.path.join(boot, "config.txt")).st_ino, before)
            self.assertFalse(os.path.exists(os.path.join(boot, "tryboot.txt")))
            self.assertEqual(sorted(os.listdir(boot)), ["config.txt"])

    def test_health_decision(self):
        good = [("gadget", True, ""), ("wifi", True, ""), ("sshd", True, ""), ("bench status", True, "")]
        self.assertEqual(bench.health_decision(good), (True, "all checks passed"))
        for i, name in enumerate(["gadget", "wifi", "sshd", "bench status"]):
            checks = list(good)
            checks[i] = (name, False, "broken")
            self.assertEqual(bench.health_decision(checks), (False, name + ": broken"))
        self.assertEqual(
            bench.health_decision([("gadget", False, "not bound"), ("wifi", False, "no address")])[1], "gadget: not bound"
        )


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.remounts = []
        with open(os.path.join(self.dir, "settings.json"), "w") as f:
            json.dump({"hostname": "a14-bench", "user": "tester", "ssh_keys": [KEY1], "wifi_country": "NO"}, f)
        with open(os.path.join(self.dir, "wifi.json"), "w") as f:
            json.dump({"networks": [{"ssid": "Lab", "psk": bench.wpa_psk("Lab", "lab-password")}]}, f)
        self.s = bench.Settings(self.dir, remount=self.remounts.append)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fingerprint_matches_ssh_keygen(self):
        self.assertEqual(bench.key_fingerprint(KEY1), FP1)
        self.assertEqual(bench.key_fingerprint(KEY2), FP2)

    def test_psk_ieee_vector(self):
        self.assertEqual(
            bench.wpa_psk("IEEE", "password"), "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e"
        )

    def test_change_written_by_rename(self):
        path = os.path.join(self.dir, "settings.json")
        before = os.stat(path).st_ino
        self.s.set_hostname("bench-two")
        self.assertNotEqual(os.stat(path).st_ino, before)
        with open(path) as f:
            self.assertEqual(json.load(f)["hostname"], "bench-two")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(self.remounts, [True, False])
        self.assertFalse([f for f in os.listdir(self.dir) if f.endswith(".new")])

    def test_show_prints_no_password(self):
        self.s.wifi_add("Second", "second-password")
        out = io.StringIO()
        bench.Settings(self.dir, remount=self.remounts.append).show(out)
        text = out.getvalue()
        for secret in ("lab-password", "second-password", bench.wpa_psk("Lab", "lab-password"), bench.wpa_psk("Second", "second-password")):
            self.assertNotIn(secret, text)
        self.assertIn("wifi network: Lab", text)
        self.assertIn("wifi network: Second", text)
        self.assertIn(FP1, text)

    def test_wifi_add_keeps_networks(self):
        self.s.wifi_add("Second", "second-password")
        self.assertEqual([n["ssid"] for n in self.s.networks], ["Lab", "Second"])
        conf = bench.wpa_conf("NO", self.s.networks)
        self.assertIn("country=NO", conf)
        self.assertEqual(conf.count("network={"), 2)
        self.assertNotIn("second-password", conf)
        with self.assertRaises(bench.BenchError):
            self.s.wifi_add("Short", "short")

    def test_refuses_removing_network_in_use(self):
        self.s.wifi_add("Second", "second-password")
        with self.assertRaisesRegex(bench.BenchError, "in use"):
            self.s.wifi_remove("Lab", in_use="Lab")
        self.s.wifi_remove("Second", in_use="Lab")
        self.assertEqual([n["ssid"] for n in self.s.networks], ["Lab"])

    def test_refuses_removing_last_key(self):
        with self.assertRaisesRegex(bench.BenchError, "last SSH key"):
            self.s.key_remove(FP1)
        self.s.key_add(KEY2)
        self.s.key_remove(FP1)
        self.assertEqual(self.s.data["ssh_keys"], [KEY2])

    def test_public_key_parsing(self):
        self.assertEqual(bench.parse_public_key(KEY1 + "\n"), KEY1)
        with self.assertRaises(bench.BenchError):
            bench.parse_public_key("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")


class SerialLog(unittest.TestCase):
    def test_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "serial.log")
            bench.append_bounded(log, b"first line\n", limit=1000)
            bench.append_bounded(log, b"x" * 300 + b"\n", limit=1000)
            self.assertEqual(os.path.getsize(log), 11 + 301)
            bench.append_bounded(log, b"y" * 800 + b"\nlast\n", limit=1000)
            with open(log, "rb") as f:
                data = f.read()
            self.assertEqual(len(data), 500)
            self.assertTrue(data.endswith(b"y\nlast\n"))
            self.assertNotIn(b"first line", data)
            self.assertEqual([f for f in os.listdir(d)], ["serial.log"])


class DriveState(unittest.TestCase):
    def test_restore_only_an_existing_file(self):
        with tempfile.TemporaryDirectory() as d:
            lun = os.path.join(d, "lun.0")
            os.mkdir(lun)
            with open(os.path.join(lun, "file"), "w") as f:
                f.write("\n")
            drive = os.path.join(d, "drive.img")
            state = os.path.join(d, "drive-loaded")
            saved = (bench.LUN, bench.DRIVE_STATE)
            bench.LUN, bench.DRIVE_STATE = lun, state
            try:
                bench.drive_restore()  # no state: nothing loaded
                self.assertEqual(bench.drive_file(), "")
                with open(state, "w") as f:
                    f.write(drive + "\n")
                bench.drive_restore()  # the file is gone: nothing loaded
                self.assertEqual(bench.drive_file(), "")
                open(drive, "w").close()
                bench.drive_restore()
                self.assertEqual(bench.drive_file(), drive)
            finally:
                bench.LUN, bench.DRIVE_STATE = saved


class Sharing(unittest.TestCase):
    def test_state(self):
        self.assertEqual(bench.share_state({"a": True, "b": True}), "on")
        self.assertEqual(bench.share_state({"a": False, "b": False}), "off")
        self.assertTrue(bench.share_state({"a": True, "b": False}).startswith("partly on (a yes, b no"))

    def test_offers_the_pi_as_router_and_dns(self):
        self.assertIn("EmitRouter=yes", bench.SHARE_DHCP_TEXT)
        self.assertIn("DNS=10.42.0.1", bench.SHARE_DHCP_TEXT)
        self.assertIn("DNSStubListenerExtra=10.42.0.1", bench.SHARE_DNS_TEXT)
        self.assertTrue(bench.SHARE_DHCP.startswith("/run/") and bench.SHARE_DNS.startswith("/run/"))

    def test_rules_forward_usb_to_wifi_only(self):
        rules = bench.SHARE_RULES
        self.assertIn("table inet bench", rules)
        self.assertIn("policy drop", rules)
        self.assertIn('iifname "usb0" oifname "wlan0" accept', rules)
        self.assertIn('ip saddr 10.42.0.0/24 oifname "wlan0" masquerade', rules)


class Wakeup(unittest.TestCase):
    """The remote wakeup decision against a faked /sys/class/udc and gadget
    directory. The fake kernel runs in sleep(): once srp holds 1 it moves the
    UDC state through the states the test gives."""

    UDC = "3f980000.usb"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.gadget = os.path.join(root, "gadget")
        self.udc = os.path.join(root, "udc", self.UDC)
        os.makedirs(self.gadget)
        os.makedirs(self.udc)
        for name, value in (("UDC", self.UDC), ("state", "suspended"), ("srp", "")):
            with open(os.path.join(self.gadget if name == "UDC" else self.udc, name), "w") as f:
                f.write(value + "\n")
        for name, value in (("GADGET", self.gadget), ("UDC_CLASS", os.path.dirname(self.udc))):
            old = getattr(bench, name)
            setattr(bench, name, value)
            self.addCleanup(setattr, bench, name, old)
        self.now = 0.0
        self.after_srp = []

    def set_state(self, state):
        with open(os.path.join(self.udc, "state"), "w") as f:
            f.write(state + "\n")

    def srp(self):
        with open(os.path.join(self.udc, "srp")) as f:
            return f.read().strip()

    def clock(self):
        return self.now

    def sleep(self, secs):
        self.now += secs
        if self.srp() == "1" and self.after_srp:
            self.set_state(self.after_srp.pop(0))

    def wake(self):
        return bench.wake_host(clock=self.clock, sleep=self.sleep)

    def test_awake_host_sends_nothing(self):
        self.set_state("configured")
        self.assertFalse(self.wake())
        self.assertEqual(self.srp(), "")

    def test_suspended_host_wakes(self):
        self.after_srp = ["suspended", "configured"]
        self.assertTrue(self.wake())
        self.assertEqual(self.srp(), "1")
        self.assertLess(self.now, bench.WAKE_TIMEOUT + bench.WAKE_HOLD + 1)

    def test_host_that_stays_asleep(self):
        with self.assertRaises(bench.BenchError) as e:
            self.wake()
        self.assertEqual(self.srp(), "1")
        self.assertIn("did not wake", str(e.exception))
        self.assertIn("not armed the keyboard for wakeup", str(e.exception))
        self.assertGreaterEqual(self.now, bench.WAKE_TIMEOUT)

    def test_unanswered_wakeup_suspends_again(self):
        # The controller resumes, the host does not, and the bus suspends again.
        self.after_srp = ["configured", "suspended"]
        with self.assertRaises(bench.BenchError):
            self.wake()

    def test_no_host(self):
        for state in ("not attached", "powered", "default"):
            self.set_state(state)
            with self.assertRaises(bench.BenchError) as e:
                self.wake()
            self.assertIn("no USB host connected", str(e.exception))
            self.assertEqual(self.srp(), "")

    def test_gadget_not_bound(self):
        with open(os.path.join(self.gadget, "UDC"), "w") as f:
            f.write("\n")
        with self.assertRaises(bench.BenchError) as e:
            self.wake()
        self.assertIn("gadget not bound", str(e.exception))
        self.assertEqual(self.srp(), "")



if __name__ == "__main__":
    unittest.main()
