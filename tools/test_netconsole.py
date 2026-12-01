#!/usr/bin/env python3
"""Unit tests of netconsole.py with made-up packets; no network, no SSH and no laptop."""

import datetime
import importlib.util
import shutil
import socket
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("netconsole", HERE / "netconsole.py")
nc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nc)

UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 1, 23, 59, 59, 250000, tzinfo=UTC)
T1 = datetime.datetime(2026, 12, 1, 23, 59, 59, 500000, tzinfo=UTC)
T2 = datetime.datetime(2026, 12, 2, 0, 0, 1, tzinfo=UTC)

IP_OUTPUT = """1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
3: wlP4p1s0    inet 198.51.100.57/24 brd 198.51.100.255 scope global dynamic wlP4p1s0
5: enxc6a1b2c3d4e5    inet 10.42.0.2/24 brd 10.42.0.255 scope global dynamic enxc6a1b2c3d4e5
"""


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = HERE / "test-work" / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.dir, True)

    def log(self):
        log = nc.Log(self.dir / "logs")
        self.addCleanup(log.close)
        return log

    def read(self, date):
        return (self.dir / "logs" / f"{date}.log").read_text()


class Logging(Folder):
    def test_one_line_per_message_with_receive_time(self):
        log = self.log()
        log.feed(b"[  12.345678] usb 1-1: new device\n", T0)
        log.feed(b"second\r\nthird\n", T1)
        self.assertEqual(self.read("2026-12-01"),
                         "2026-12-01T23:59:59.250000Z [  12.345678] usb 1-1: new device\n"
                         "2026-12-01T23:59:59.500000Z second\n"
                         "2026-12-01T23:59:59.500000Z third\n")

    def test_new_file_at_utc_midnight(self):
        log = self.log()
        log.feed(b"before\n", T1)
        log.feed(b"after\n", T2)
        self.assertEqual(self.read("2026-12-01"), "2026-12-01T23:59:59.500000Z before\n")
        self.assertEqual(self.read("2026-12-02"), "2026-12-02T00:00:01.000000Z after\n")

    def test_line_split_across_datagrams(self):
        log = self.log()
        log.feed(b"Kernel panic - not syncing: ", T0)
        self.assertFalse((self.dir / "logs" / "2026-12-01.log").exists())
        log.feed(b"sysrq triggered crash\nnext", T1)
        log.flush()
        self.assertEqual(self.read("2026-12-01"),
                         "2026-12-01T23:59:59.250000Z Kernel panic - not syncing: "
                         "sysrq triggered crash\n"
                         "2026-12-01T23:59:59.500000Z next\n")

    def test_flush_with_nothing_pending_writes_nothing(self):
        log = self.log()
        log.flush()
        log.feed(b"", T0)
        self.assertFalse((self.dir / "logs").exists())

    def test_bad_utf8_is_kept_as_replacement(self):
        log = self.log()
        log.feed(b"bad \xff byte\n", T0)
        self.assertEqual(self.read("2026-12-01"), "2026-12-01T23:59:59.250000Z bad � byte\n")

    def test_appends_to_an_existing_file(self):
        (self.dir / "logs").mkdir()
        (self.dir / "logs" / "2026-12-01.log").write_text("earlier\n")
        self.log().feed(b"later\n", T0)
        self.assertEqual(self.read("2026-12-01"), "earlier\n2026-12-01T23:59:59.250000Z later\n")


class FakeSocket:
    """Gives the packets, a timeout where a packet is None, then stops the loop."""

    def __init__(self, packets):
        self.packets = list(packets)
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

    def recv(self, size):
        if not self.packets:
            raise KeyboardInterrupt
        packet = self.packets.pop(0)
        if packet is None:
            raise socket.timeout
        return packet


class Listening(Folder):
    def test_listen_writes_packets_and_flushes_on_idle(self):
        log = self.log()
        times = iter([T0, T1])
        sock = FakeSocket([b"one\ntw", b"o", None])
        with self.assertRaises(KeyboardInterrupt):
            nc.listen(sock, log, clock=lambda: next(times))
        self.assertEqual(sock.timeout, nc.IDLE)
        self.assertEqual(self.read("2026-12-01"),
                         "2026-12-01T23:59:59.250000Z one\n"
                         "2026-12-01T23:59:59.250000Z two\n")


class FakeRun:
    def __init__(self, configfs, make_netconsole=True):
        self.calls, self.configfs, self.make = [], configfs, make_netconsole

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[:2] == ["modprobe", "netconsole"] and self.make:
            (self.configfs / "netconsole").mkdir(exist_ok=True)
        out = IP_OUTPUT if argv[0] == "ip" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out)


class Arming(Folder):
    def paths(self):
        configfs = self.dir / "config"
        configfs.mkdir()
        proc = self.dir / "proc"
        proc.mkdir()
        return dict(configfs=configfs, printk=proc / "printk", dyndbg=proc / "control",
                    kmsg=self.dir / "kmsg")

    def target(self, paths, name):
        return (paths["configfs"] / "netconsole" / "bench" / name).read_text()

    def test_interface_of_the_bench_address(self):
        self.assertEqual(nc.interface_of(IP_OUTPUT, "10.42.0.2"), "enxc6a1b2c3d4e5")
        self.assertIsNone(nc.interface_of(IP_OUTPUT, "10.42.0.9"))

    def test_arm_writes_the_target_and_enables_it(self):
        paths = self.paths()
        run = FakeRun(paths["configfs"])
        report = nc.laptop_arm("10.42.0.1", "02:11:22:33:44:55", 6666, run=run, **paths)
        self.assertEqual(run.calls[1], ["modprobe", "netconsole"])
        self.assertEqual(self.target(paths, "dev_name"), "enxc6a1b2c3d4e5\n")
        self.assertEqual(self.target(paths, "remote_ip"), "10.42.0.1\n")
        self.assertEqual(self.target(paths, "remote_mac"), "02:11:22:33:44:55\n")
        self.assertEqual(self.target(paths, "remote_port"), "6666\n")
        self.assertEqual(self.target(paths, "enabled"), "1\n")
        self.assertEqual(paths["printk"].read_text(), "8\n")
        self.assertEqual(paths["dyndbg"].read_text(), "func qmp_combo_typec_switch_set +p\n")
        self.assertIn("armed, sending to 10.42.0.1:6666", paths["kmsg"].read_text())
        self.assertIn("dynamic debug: func qmp_combo_typec_switch_set +p", report)
        self.assertFalse(any(call[0] == "mount" for call in run.calls))

    def test_arm_again_disables_the_target_before_changing_it(self):
        paths = self.paths()
        target = paths["configfs"] / "netconsole" / "bench"
        target.mkdir(parents=True)
        writes = []
        original = nc.write

        def spy(path, value):
            writes.append((Path(path).name, value))
            original(path, value)

        (target / "enabled").write_text("1\n")
        nc.write = spy
        self.addCleanup(setattr, nc, "write", original)
        nc.laptop_arm("10.42.0.1", "02:11:22:33:44:55", 7000, run=FakeRun(paths["configfs"]),
                      **paths)
        self.assertEqual(writes[:2], [("enabled", "0"), ("dev_name", "enxc6a1b2c3d4e5")])
        self.assertEqual(writes[5], ("enabled", "1"))
        self.assertEqual(self.target(paths, "remote_port"), "7000\n")

    def test_arm_mounts_configfs_when_missing(self):
        paths = self.paths()
        run = FakeRun(paths["configfs"], make_netconsole=False)
        with self.assertRaises(nc.Failure):
            nc.laptop_arm("10.42.0.1", "02:11:22:33:44:55", 6666, run=run, **paths)
        self.assertIn(["mount", "-t", "configfs", "configfs", str(paths["configfs"])], run.calls)

    def test_arm_without_the_bench_address_fails(self):
        paths = self.paths()

        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout=IP_OUTPUT.replace("10.42.0.2",
                                                                                 "10.42.0.7"))
        with self.assertRaisesRegex(nc.Failure, "no interface holds 10.42.0.2"):
            nc.laptop_arm("10.42.0.1", "02:11:22:33:44:55", 6666, run=run, **paths)

    def test_arm_reports_a_kernel_without_the_debug_lines(self):
        paths = self.paths()
        paths["dyndbg"] = self.dir / "missing" / "control"
        report = nc.laptop_arm("10.42.0.1", "02:11:22:33:44:55", 6666,
                               run=FakeRun(paths["configfs"]), **paths)
        self.assertTrue(any("not set" in line for line in report))
        self.assertEqual(self.target(paths, "enabled"), "1\n")

    def test_failed_command_fails_the_arm(self):
        paths = self.paths()

        def run(argv, **kwargs):
            if argv[0] == "modprobe":
                return subprocess.CompletedProcess(argv, 1, stdout="module not found")
            return subprocess.CompletedProcess(argv, 0, stdout=IP_OUTPUT)
        with self.assertRaisesRegex(nc.Failure, "module not found"):
            nc.laptop_arm("10.42.0.1", "02:11:22:33:44:55", 6666, run=run, **paths)


class Commands(unittest.TestCase):
    def test_ssh_reaches_the_laptop_with_the_pi_key(self):
        argv = nc.ssh_argv("bench", nc.arm_command("02:11:22:33:44:55", 6666))
        self.assertEqual(argv[0], "ssh")
        self.assertEqual(argv[argv.index("-i") + 1], "/srv/bench/test-install/id_ed25519")
        self.assertEqual(argv[-2], "bench@10.42.0.2")
        self.assertEqual(argv[-1], "sudo python3 -I - _arm 10.42.0.1 02:11:22:33:44:55 6666")

    def test_default_port(self):
        seen = {}
        original = nc.cmd_listen
        nc.cmd_listen = lambda args: seen.setdefault("port", args.port) and 0
        self.addCleanup(setattr, nc, "cmd_listen", original)
        nc.main(["listen"])
        self.assertEqual(seen["port"], 6666)


def tearDownModule():
    shutil.rmtree(HERE / "test-work", ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
