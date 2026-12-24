#!/usr/bin/env python3
"""Unit tests of image-test.py, checks.py and the programs in files/ with made-up data: no SSH, no
laptop, no root."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import math
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True


def loaded(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(HERE / path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


it = loaded("image_test", "image-test.py")
ck = loaded("checks", "checks.py")
hb = loaded("heartbeat", "files/usr/local/sbin/a14-heartbeat")
ra = loaded("rearm", "files/usr/local/sbin/a14-test-rearm")
light = loaded("light", "files/usr/local/sbin/a14-light")

BOOTS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-000000000000" for n in range(1, 10)]
A14 = "Zenbook A14 UX3407NA"


def beat(boot, seq=1, up=30.0, age=1.0, stuck=(), watchdog="petted", ac=1):
    return hb.line(seq, boot, up, {0: 0.5, 1: age}, list(stuck), watchdog,
                   {"ac": ac, "battery": 80, "power": 5.0, "temp": 41.0})


class Stopped(BaseException):
    """The program is killed here."""


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeLaptop:
    """The laptop as Run sees it. plan: {step or 'reboot': event}, each event once."""

    def __init__(self, base, clock, receiver):
        self.base, self.clock, self.receiver = base, clock, receiver
        self.user, self.number, self.answers, self.seq = "user", 0, True, 0
        self.on_own, self.commands = 0, []

    @property
    def boot(self):
        return BOOTS[self.number]

    def beats(self, **more):
        if self.answers and not self.on_own:
            self.seq += 1
            self.receiver.heartbeat(beat(self.boot, self.seq, **more), self.clock())

    def power_cycle(self):
        self.receiver.link(False, self.clock())
        self.clock.now += 40
        self.number, self.answers = self.number + 1, True
        self.beats()

    def boot_id(self):
        if self.on_own or not self.answers:
            return None
        self.beats()
        return self.boot

    def own_answers(self):
        return self.on_own > 0

    def own(self, command, check=True):
        self.commands.append(command)
        if "reboot" in command:
            self.on_own -= 1
            if not self.on_own:
                self.number += 1
        return types.SimpleNamespace(stdout=b"")

    def run(self, command, data=None, timeout=60, check=True):
        if not self.answers or self.on_own:
            raise it.Lost("no answer")
        self.commands.append(command)
        if "checks.py facts" in command:
            return json.dumps({"image": {"kernel": "k", "commit": "c"}, "release": "k", "bios": "",
                               "model": "KVM", "failed": [], "present": "0-1", "online": "0-1",
                               "cpus": 2})
        if "systemctl reboot" in command:
            self.power_cycle()
        return ""


class RunCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        (self.base / "prepared.json").write_text(json.dumps(
            {"image_sha256": "a", "prepared_sha256": "b", "firmware": False}))
        self.clock = Clock()
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)
        self.laptop = None

    def args(self, **more):
        return types.SimpleNamespace(**{"attached": True, "iface": "none", "boots": 2, "light": 1,
                                        "idle": 1, **more})

    def new(self, *steps, **more):
        self.folder = it.make_run(self.base, list(steps), self.args(**more))
        return self.program()

    def program(self):
        """A fresh start of the program on the run's folder, with the same laptop."""
        receiver = it.Receiver(self.folder, "none", clock=self.clock)
        self.addCleanup(receiver.kernel_file.close)
        self.addCleanup(receiver.beats_file.close)
        if self.laptop is None:
            self.laptop = FakeLaptop(self.base, self.clock, receiver)
        self.laptop.receiver = receiver

        def sleep(seconds):
            self.clock.now += seconds
            self.laptop.beats()
        return it.Run(self.folder, self.laptop, receiver, clock=self.clock, sleep=sleep)

    def results(self):
        state = json.loads((self.folder / "state.json").read_text())
        return {s["name"]: s["result"] for s in state["steps"]}


class TestRun(RunCase):
    def test_all_pass(self):
        run = self.new("boot", "log", "boots")
        run.go()
        self.assertEqual(self.results(), {"boot": "pass", "log": "pass", "boots": "pass"})
        self.assertEqual(run.state["steps"][2]["numbers"]["reboots"], 2)
        text = (self.folder / "summary.txt").read_text()
        self.assertIn("the steps are done", text)
        self.assertEqual(sum(line.startswith(("boot ", "log ", "boots ")) for line in
                             text.splitlines()), 3)
        self.assertIsNone(it.run_in_progress(self.base))

    def test_program_stopped_at_every_save(self):
        """The program is killed at each write of the state, before and after it, and started
        again: every step still gets one result and the run ends."""
        real = it.write_atomic
        for after in (False, True):
            for stop_at in range(1, 100):
                self.laptop, count = None, 0
                self.new("boot", "log", "boots")

                def write(path, text, mode=0o644):
                    nonlocal count
                    count += 1
                    if count == stop_at and not after:
                        raise Stopped
                    real(path, text, mode)
                    if count == stop_at:
                        raise Stopped
                with mock.patch.object(it, "write_atomic", write):
                    try:
                        self.program().go()
                    except Stopped:
                        self.program().go()
                    else:
                        break
                with self.subTest(stop_at=stop_at, after=after):
                    self.assertEqual(self.results(), {"boot": "pass", "log": "pass",
                                                      "boots": "pass"})
            self.assertGreater(stop_at, 10)

    def freeze_in(self, step, freeze):
        """Run freeze() on the laptop when a step begins, once."""
        original, done = getattr(it.Run, "step_" + step), []

        def stepped(run, state):
            if not done:
                done.append(1)
                freeze()
                raise it.Lost("gone")
            return original(run, state)
        patch = mock.patch.object(it.Run, "step_" + step, stepped)
        patch.start()
        self.addCleanup(patch.stop)

    def test_reset_during_a_step(self):
        run = self.new("boot", "log", "boots")
        self.freeze_in("log", lambda: self.laptop.power_cycle())
        run.go()
        self.assertEqual(self.results(), {"boot": "pass", "log": "reset", "boots": "pass"})
        step = run.state["steps"][1]
        self.assertEqual(step["charger"], "connected")
        self.assertTrue(step["tail"]["heartbeat"])
        self.assertEqual(step["boot"], BOOTS[0])

    def test_freeze_with_a_stuck_cpu(self):
        run = self.new("log", "boots")

        def freeze():
            self.laptop.beats(stuck=[1], watchdog="stopped", age=11.0)
            self.clock.now += 28
            self.laptop.power_cycle()
        self.freeze_in("log", freeze)
        run.go()
        step = run.state["steps"][0]
        self.assertEqual((step["result"], step["cause"], step["stuck_cpus"]),
                         ("froze", "watchdog", [1]))
        self.assertEqual(self.results()["boots"], "pass")

    def test_link_lost_without_a_reboot(self):
        run = self.new("log")
        self.freeze_in("log", lambda: None)
        run.go()
        self.assertEqual(self.results(), {"log": "pass"})
        self.assertEqual(run.state["steps"][0]["tries"], 2)

    def test_too_many_failures(self):
        run = self.new("boot", "log", "gpu", "clock", "light", "idle")

        def always(run, state):
            self.laptop.power_cycle()
            raise it.Lost("gone")
        with contextlib.ExitStack() as stack:
            for name in ("boot", "log", "gpu", "clock", "light"):
                stack.enter_context(mock.patch.object(it.Run, "step_" + name, always))
            run.go()
        self.assertEqual(list(self.results().values()), ["reset"] * 5 + ["not run"])
        self.assertIn("5 freezes or resets", run.state["why_ended"])

    def own(self, times):
        run = self.new("log", attached=True)
        self.laptop.on_own = times
        made = mock.patch.multiple(it.install, bench_disk=lambda user: ("/dev/sda", 1))
        entry = mock.patch.object(it, "make_entry", lambda run, disk, part: "0007")
        with made, entry:
            run.go()
        return run

    def test_own_install_is_sent_back(self):
        run = self.own(1)
        self.assertEqual(self.results(), {"log": "pass"})
        self.assertEqual((run.state["own_install"], run.state["boot_entry"]), (1, "0007"))

    def test_own_install_too_often(self):
        run = self.new("log")
        self.laptop.on_own = 1
        with mock.patch.object(it, "boot_image", lambda run: None):
            run.go()
        self.assertEqual(self.results(), {"log": "not run"})
        self.assertEqual(run.state["own_install"], it.MAX_OWN + 1)

    def test_no_wake(self):
        run = self.new("suspend", "log")

        def never(run, state):
            self.laptop.answers = False
            raise it.NoWake("no answer to magic packets for 300 s")
        slept = []

        def sleep(seconds):
            self.clock.now += seconds
            slept.append(seconds)
            if len(slept) == 50:
                self.laptop.power_cycle()
        run.sleep = sleep
        with mock.patch.object(it.Run, "step_suspend", never):
            run.go()
        self.assertEqual(self.results(), {"suspend": "froze", "log": "pass"})
        self.assertNotEqual(run.state["steps"][0]["cause"], "not back")

    def test_error_in_a_step(self):
        def broken(run, state):
            raise KeyError("x")
        with mock.patch.object(it.Run, "step_boot", broken), \
                contextlib.redirect_stderr(io.StringIO()):
            self.new("boot", "log").go()
        self.assertEqual(self.results(), {"boot": "fail", "log": "pass"})


class TestSuspendSteps(RunCase):
    READY = {"mac": "02:00:00:00:00:01", "associated": True, "magic_packet": True}

    def test_no_full_suspend(self):
        self.assertIsNone(it.no_full_suspend(self.READY))
        for change, word in (({"mac": None}, "no Wi-Fi device"),
                             ({"associated": False}, "not associated"),
                             ({"magic_packet": False}, "magic packet")):
            self.assertIn(word, it.no_full_suspend({**self.READY, **change}))

    def run_step(self, name, ready, woke="magic packet"):
        run = self.new(name)
        slept = []

        def full(run, mac, usb):
            slept.append(usb)
            return woke, 12, 1
        with mock.patch.multiple(it.Run, platform_suspends=lambda run: 6, full_suspend=full,
                                 join_wifi=lambda run: None,
                                 read=lambda run, command: ready), \
                mock.patch.object(it.subprocess, "run", return_value=types.SimpleNamespace(
                    stdout="gadget key type wake drive")):
            return getattr(run, "step_" + name)(run.state["steps"][0])[:2], slept

    def test_not_put_to_sleep_without_a_way_back(self):
        for name in ("suspend", "usb_wake"):
            for change in ({"associated": False}, {"magic_packet": False}, {"mac": None}):
                (result, reason), slept = self.run_step(name, {**self.READY, **change})
                self.assertEqual((result, slept), ("skip", []))
                self.assertIn("no full suspend", reason)

    def test_full_suspend(self):
        self.assertEqual(self.run_step("suspend", self.READY), (("pass", ""), [False]))
        self.assertEqual(self.run_step("usb_wake", self.READY, "usb"), (("pass", ""), [True]))
        self.assertEqual(self.run_step("usb_wake", self.READY)[0][0], "fail")

    def test_magic_packets_repeat_then_give_up(self):
        run, sent = self.new("suspend"), []
        run.start_suspend = lambda mode, count: setattr(self.laptop, "answers", False)
        with mock.patch.object(it, "send_magic", sent.append):
            run.awake = lambda: (setattr(self.clock, "now", self.clock.now + 1) or
                                 self.laptop.boot_id() is not None)
            with self.assertRaises(it.NoWake):
                run.full_suspend("02:00:00:00:00:01", usb=False)
        self.assertIn(len(sent), range(29, 33))


class TestReceiver(RunCase):
    def test_how_it_ended(self):
        facts = {"stuck": [], "panic": False, "last_beat": 100.0, "last_pet": 100.0,
                 "link_down": 101.0}
        for change, wanted in (
                ({}, ("reset", "the heartbeat went on to the reset")),
                ({"panic": True}, ("froze", "panic")),
                ({"stuck": [3], "last_beat": 125.0, "link_down": 129.0}, ("froze", "watchdog")),
                ({"link_down": 131.0}, ("froze", "watchdog")),
                ({"stuck": [3], "link_down": 900.0}, ("froze", "power cycle")),
                ({"last_pet": None, "link_down": 900.0}, ("froze", "power cycle"))):
            self.assertEqual(it.how_it_ended({**facts, **change}), wanted)
        self.assertEqual(it.how_it_ended(None)[0], "reset")

    def test_files_and_panic(self):
        run = self.new("log")
        receiver = run.receiver
        receiver.heartbeat(beat(BOOTS[0]), 5.0)
        receiver.kernel_data(b"one\nKernel panic - not syncing: RCU Stall\n")
        receiver.heartbeat(beat(BOOTS[1]), 90.0)
        receiver.kernel_data(b"two\n")
        self.assertTrue(receiver.boots[BOOTS[0]]["panic"])
        self.assertFalse(receiver.boots[BOOTS[1]]["panic"])
        tail = receiver.tail(BOOTS[0])
        self.assertEqual(len(tail["heartbeat"]), 1)
        self.assertEqual([line.split(" ", 1)[1] for line in tail["kernel"]],
                         ["one", "Kernel panic - not syncing: RCU Stall"])
        self.assertTrue(receiver.tail(BOOTS[1])["kernel"][0].endswith("two"))

    def test_not_a_heartbeat(self):
        run = self.new("log")
        for data in (b"", b"x", b"{}", b"[1]"):
            run.receiver.heartbeat(data, 1.0)
        self.assertEqual(run.receiver.boots, {})

    def test_boot_number(self):
        run = self.new("log")
        self.assertEqual(run.boot_number(BOOTS[0]), 1)
        run.state["boots"] = BOOTS[:1]
        self.assertEqual([run.boot_number(b) for b in BOOTS[:2]], [1, 2])


class TestStart(RunCase):
    def refusal(self, answers=True):
        return it.refusal(self.base, lambda: answers)

    def test_refusals(self):
        self.assertIn("run prepare first", self.refusal())
        (self.base / it.IMAGE).write_bytes(b"")
        self.assertIsNone(self.refusal())
        self.assertIn("does not answer", self.refusal(answers=False))
        self.new("log")
        self.assertIn("in progress", self.refusal())

    def test_steps(self):
        self.assertEqual(it.pick_steps(None), list(it.STEPS))
        self.assertEqual(it.pick_steps("light, boot"), ["boot", "light"])
        with self.assertRaises(it.Failure):
            it.pick_steps("boot,nothing")

    def test_every_step_has_a_function(self):
        for name in it.STEPS:
            self.assertTrue(callable(getattr(it.Run, "step_" + name.replace("-", "_"))))

    def test_unit(self):
        root = self.base / "root"
        (root / "etc/systemd/system").mkdir(parents=True)
        it.write_unit(root, it.unit_text(self.base))
        link = root / "etc/systemd/system/multi-user.target.wants" / it.UNIT
        self.assertIn("image-test.py", link.read_text())
        it.write_unit(root, None)
        self.assertFalse(link.is_symlink() or link.exists())
        self.assertFalse((root / "etc/systemd/system" / it.UNIT).exists())


class TestEntries(unittest.TestCase):
    class Efi:
        def __init__(self):
            self.entries = {"0002": "Windows Boot Manager", "0004": "ubuntu"}
            self.next, self.deleted = None, []

        def __call__(self, command):
            words = command.split()
            if "--create-only" in words:
                self.entries["0005"] = it.LABEL
            elif "--bootnext" in words:
                self.next = words[-1]
            elif "--delete-bootnext" in words:
                self.next = None
            elif "--delete-bootnum" in words:
                self.deleted.append(words[-1])
                del self.entries[words[-1]]
            head = f"BootNext: {self.next}\n" if self.next else ""
            return head + "BootCurrent: 0004\nBootOrder: 0004,0002\n" + "".join(
                f"Boot{n}* {label}\tHD(1,GPT)/File(x)\n" for n, label in self.entries.items())

    def test_made_and_removed(self):
        efi = self.Efi()
        before = dict(efi.entries)
        self.assertEqual(it.make_entry(efi, "/dev/sda", 1), "0005")
        self.assertEqual(efi.next, "0005")
        self.assertIn("removed", it.remove_entry(efi, "0005"))
        self.assertEqual((efi.entries, efi.next), (before, None))

    def test_only_its_own_entry(self):
        efi = self.Efi()
        self.assertIn("left alone", it.remove_entry(efi, "0004"))
        self.assertIn("gone already", it.remove_entry(efi, "0009"))
        self.assertEqual(efi.deleted, [])


class TestArchives(unittest.TestCase):
    def test_run_archive(self):
        data = it.run_archive("ssh-ed25519 AAAA pi\n", "KEY\n", "PUB\n", {"pi": "10.42.0.1"})
        self.assertEqual(len(data) % 4, 0)
        with tempfile.TemporaryDirectory() as folder:
            listing = subprocess.run(["cpio", "-it", "--quiet"], input=data, stdout=subprocess.PIPE,
                                     check=True).stdout.decode().split()
            subprocess.run(["cpio", "-id", "--quiet"], input=data, cwd=folder, check=True)
            top = Path(folder)
            self.assertEqual(json.loads((top / "etc/a14-run.json").read_text()),
                             {"pi": "10.42.0.1"})
            self.assertEqual((top / "etc/ssh/ssh_host_ed25519_key").stat().st_mode & 0o777, 0o600)
            self.assertEqual((top / "root/.ssh").stat().st_mode & 0o777, 0o700)
        for path in listing:
            parent = path.rpartition("/")[0]
            self.assertTrue(not parent or listing.index(parent) < listing.index(path))

    def firmware(self, folder, path, digest):
        (folder / "qcom").mkdir()
        (folder / "qcom/a.mbn").write_bytes(b"firmware")
        (folder / "a14-firmware.json").write_text(json.dumps(
            {"package": "V1", "files": [{"path": path, "sha256": digest}]}))

    def test_firmware(self):
        good = it.hashlib.sha256(b"firmware").hexdigest()
        for path, digest, fails in (("/lib/firmware/updates/qcom/a.mbn", good, False),
                                    ("/lib/firmware/updates/qcom/a.mbn", "0" * 64, True),
                                    ("/lib/firmware/updates/../a.mbn", good, True),
                                    ("/etc/passwd", good, True)):
            with tempfile.TemporaryDirectory() as folder:
                self.firmware(Path(folder), path, digest)
                if fails:
                    with self.assertRaises(it.Failure):
                        it.firmware_files(folder)
                else:
                    self.assertEqual(it.firmware_files(folder), {
                        "usr/lib/firmware/updates/qcom/a.mbn": (0o644, b"firmware")})


class TestDecisions(unittest.TestCase):
    def test_known_log(self):
        patterns = it.known_patterns((HERE / "known-log.txt").read_text())
        lines = ["integrity: MODSIGN: Couldn't get UEFI db list", "",
                 "qcom_pmic_glink pmic-glink: Failed to create device link (0x180) with supplier "
                 "fd5000.phy for /pmic-glink/connector@0",
                 "ath12k_wifi7_pci 0004:01:00.0: failed to resume core: -110"]
        self.assertEqual(it.unknown_lines(lines, patterns), lines[-1:])

    def test_magic_packet(self):
        packet = it.magic_packet("02:a1:0b:0c:0d:0e")
        self.assertEqual(len(packet), 102)
        self.assertEqual(packet[:12], b"\xff" * 6 + b"\x02\xa1\x0b\x0c\x0d\x0e")

    def test_clusters(self):
        def reading(cl4, cl5):
            return {"power-domain-system": {"S0": {"name": "ss1", "usage": 0}},
                    "power-domain-cpu-cluster0": {"S0": {"name": "cl4", "usage": cl4},
                                                  "S1": {"name": "cl5", "usage": cl5}}}
        self.assertEqual(it.cluster_check(reading(5, 5), reading(9, 6), True),
                         (None, {"power-domain-cpu-cluster0": {"cl4": 4, "cl5": 1}}))
        self.assertIn("never entered cl5", it.cluster_check(reading(5, 5), reading(9, 5), True)[0])
        self.assertIsNone(it.cluster_check({}, {}, False)[0])
        self.assertIn("no CPU clusters", it.cluster_check({}, {}, True)[0])

    def test_gpu_output(self):
        self.assertEqual(it.fps("[vertex] duration=10: FPS: 4312 FrameTime: 0.232 ms\n"), [4312])
        self.assertTrue(it.GPU_FAULT.search("msm_dpu ae01000: [drm:a8xx_irq] *ERROR* gpu fault "
                                            "ring 0"))
        self.assertFalse(it.GPU_FAULT.search("[drm] Loaded GMU firmware v5.2.38"))


class TestChecks(unittest.TestCase):
    def test_tone_level(self):
        def samples(amplitude, hertz):
            return [round(amplitude * 2 ** 31 * math.sin(2 * math.pi * hertz * n / 48000))
                    for n in range(4800)]
        self.assertAlmostEqual(ck.tone_level(samples(0.1, 1000)), -20, delta=0.1)
        self.assertLess(ck.tone_level(samples(0.1, 3000)), -80)
        self.assertLess(ck.tone_level([0] * 4800), -150)

    def test_audio(self):
        quiet = [-80.0, -78.0]
        good = ck.judge_audio(quiet, {"left": [-45.0, -50.0], "right": [-52.0, -40.0]})
        self.assertEqual((good["result"], good["numbers"]["quiet_db"]), ("pass", quiet))
        bad = ck.judge_audio(quiet, {"left": [-45.0, -50.0], "right": [-79.0, -60.0]})
        self.assertEqual(bad["result"], "fail")
        self.assertIn("the right speaker", bad["reason"])
        self.assertEqual(ck.card_number(" 0 [GLYMURASUSZenbo]: glymur - GLYMUR-ASUS\n"), 0)
        self.assertIsNone(ck.card_number("--- no soundcards ---\n"))

    def test_tone_is_on_one_speaker(self):
        samples = ck.tone(1, seconds=1)
        self.assertEqual((max(samples[0::2]), max(samples[1::2])),
                         (0, round(ck.TONE_AMPLITUDE * 32767)))

    def test_frames(self):
        flat = bytes([8, 8, 8, 8, 0]) * 141 * 360
        stride = 705
        self.assertEqual(ck.frame_numbers(flat, stride, (560, 360)), (8, 0))
        with self.assertRaises(ck.Problem):
            ck.frame_numbers(flat[:-1], stride, (560, 360))

    def test_cameras(self):
        dark, seen, bright_flat = (8.0, 0.2), (60.0, 400.0), (90.0, 0.1)
        for rgb, ir, wanted in ((seen, seen, "pass"), (dark, dark, "skip"), (seen, dark, "fail"),
                                (dark, seen, "fail"), (bright_flat, bright_flat, "fail")):
            self.assertEqual(ck.judge_cameras({"RGB": rgb, "IR": ir})["result"], wanted)

    def test_camera_pipeline(self):
        topology = "- entity 1: msm_csiphy0 (2 pads, 5 links)\n- entity 95: ov02c10 23-0036 (1 pad)"
        entity = ck.sensor_entity(topology, "ov02c10")
        self.assertEqual(entity, "ov02c10 23-0036")
        self.assertIsNone(ck.sensor_entity(topology, "hm1092"))
        links, formats = ck.pipeline(ck.CAMERAS["RGB"], entity)
        self.assertEqual(links[1], '"msm_csiphy4":1->"msm_csid1":0[1],'
                                   '"msm_csid1":1->"msm_vfe1_rdi0":0[1]')
        self.assertTrue(formats[1].startswith(
            '"ov02c10 23-0036":0[fmt:SGRBG10_1X10/1928x1092 field:none],"msm_csiphy4":0['))

    def test_missing_device(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(ck, "UPDATES", Path(folder)):
            with mock.patch.object(ck, "read", return_value="KVM Virtual Machine"):
                self.assertEqual(ck.missing("sound card", "a.mbn")["result"], "skip")
            with mock.patch.object(ck, "read", return_value=A14):
                self.assertEqual(ck.missing("sound card", "a.mbn")["result"], "skip")
                (Path(folder) / "a.mbn").write_bytes(b"")
                self.assertEqual(ck.missing("sound card", "a.mbn")["result"], "fail")
                self.assertEqual(ck.missing("camera", None)["result"], "fail")


class TestHeartbeat(unittest.TestCase):
    def test_pets_only_with_every_note_fresh(self):
        notes, judge = hb.Notes([0, 1, 5], 100.0), hb.Judge()
        self.assertTrue(judge.pet(notes.ages(109.0)))       # nothing yet, but only 9 s old
        for cpu in (0, 1, 5):
            notes.write(cpu, 108.0)
        self.assertTrue(judge.pet(notes.ages(118.0)))
        notes.write(0, 118.0)
        notes.write(5, 118.0)
        self.assertFalse(judge.pet(notes.ages(118.5)))
        self.assertEqual(judge.stuck, [1])
        notes.write(1, 119.0)
        self.assertFalse(judge.pet(notes.ages(119.0)), "it never pets again")
        self.assertEqual(judge.stuck, [1])

    def test_a_cpu_that_never_reported(self):
        notes, judge = hb.Notes([0, 1], 100.0), hb.Judge()
        notes.write(0, 110.0)
        self.assertFalse(judge.pet(notes.ages(110.5)))
        self.assertEqual(judge.stuck, [1])

    def test_line(self):
        data = hb.line(7, BOOTS[0], 61.234, {0: 0.51, 11: 1.06}, [], "petted", {"ac": 1})
        self.assertEqual(json.loads(data), {
            "seq": 7, "boot": BOOTS[0], "up": 61.23, "ages": {"0": 0.5, "11": 1.1}, "stuck": [],
            "watchdog": "petted", "sensors": {"ac": 1}})

    def test_sensors(self):
        sample = {"ac": 0, "bat": {"capacity": 80, "power": 5.0}, "temp": {"a": 40.0, "b": 41.5}}
        self.assertEqual(hb.sensor_data(sample),
                         {"ac": 0, "battery": 80, "power": 5.0, "temp": 41.5})
        for bat in ({}, {"capacity": None, "power": None}):
            self.assertEqual(hb.sensor_data({"ac": 0, "bat": bat, "temp": {}}),
                             {"ac": None, "battery": None, "power": None, "temp": None})

    def watchdog(self, folder, nowayout):
        (folder / "dog").write_bytes(b"")
        (folder / "nowayout").write_text(nowayout)
        with contextlib.redirect_stdout(io.StringIO()):
            return hb.Watchdog(folder / "dog", folder / "nowayout")

    def test_magic_close(self):
        with tempfile.TemporaryDirectory() as folder:
            dog = self.watchdog(Path(folder), "0")
            dog.pet()
            dog.close()
            self.assertIsNone(dog.fd)
            self.assertEqual((Path(folder) / "dog").read_bytes(), b"\0V")

    def test_nowayout_stays_open(self):
        with tempfile.TemporaryDirectory() as folder:
            dog = self.watchdog(Path(folder), "1")
            dog.close()
            self.assertIsNotNone(dog.fd)
            self.assertEqual((Path(folder) / "dog").read_bytes(), b"\0")
            hb.os.close(dog.fd)

    def heart(self, clock):
        with contextlib.redirect_stdout(io.StringIO()):
            heart = hb.Heartbeat(clock)
        heart.watchdog = mock.Mock(fd=3)
        return heart

    def test_pause(self):
        clock = Clock()
        heart = self.heart(clock)
        self.assertEqual(heart.pause(), "paused")
        clock.now += 300        # every note is old, as after a suspend
        self.assertEqual(heart.judge_and_pet(clock.now)[1], "paused")
        self.assertEqual(heart.resume(), "running")
        self.assertEqual(heart.judge_and_pet(clock.now)[1], "petted")
        heart.pause()
        clock.now += hb.PAUSE_MAX + 1
        self.assertEqual(heart.judge_and_pet(clock.now)[1], "petted", "a pause ends by itself")

    def test_no_pause_with_a_stuck_cpu(self):
        heart = self.heart(Clock())
        heart.judge.stuck = [2]
        self.assertIn("refused", heart.pause())
        heart.watchdog.close.assert_not_called()

    def test_switch_only_in_the_first_boot(self):
        for number, held in ((1, True), (2, False)):
            clock = Clock()
            heart = self.heart(clock)
            data = json.dumps({"boot_number": number}).encode()
            heart.answer(data)
            self.assertFalse(heart.hold.is_set())
            clock.now += hb.HOLD_AFTER + 1
            heart.answer(data)
            self.assertEqual(heart.hold.is_set(), held)


class TestRearm(unittest.TestCase):
    def variables(self, folder, current, label):
        def write(name, data):
            (folder / f"{name}-{ra.GLOBAL}").write_bytes(struct.pack("<I", 7) + data)
        write("BootCurrent", struct.pack("<H", current))
        write("Boot0004", struct.pack("<IH", 1, 4) + (label + "\0").encode("utf-16-le") + b"path")

    def test_sets_its_own_entry(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.variables(folder, 4, ra.LABEL)
            self.assertEqual(ra.rearm(folder), ("BootNext set to 0004", True))
            self.assertEqual((folder / f"BootNext-{ra.GLOBAL}").read_bytes(),
                             b"\x07\0\0\0\x04\0")

    def test_leaves_other_entries(self):
        for current, label in ((4, "ubuntu"), (9, ra.LABEL)):
            with tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.variables(folder, current, label)
                self.assertIn("no entry to set", ra.rearm(folder)[0])
                self.assertFalse((folder / f"BootNext-{ra.GLOBAL}").exists())

    def test_no_variables(self):
        self.assertIn("no BootCurrent", ra.rearm(Path("/nonexistent"))[0])

    def test_label_is_the_programs(self):
        self.assertEqual(ra.LABEL, it.LABEL)


class TestLight(unittest.TestCase):
    def test_same_seed_same_load(self):
        cpus = list(range(18))
        first, again, other = (light.bursts(seed, 0, cpus) for seed in (5, 5, 6))
        taken = [next(first) for _ in range(20000)]
        self.assertEqual(taken[:50], [next(again) for _ in range(50)])
        self.assertNotEqual(taken[:50], [next(other) for _ in range(50)])
        self.assertEqual({cpu for cpu, _, _ in taken}, set(cpus))
        self.assertTrue(all(0.005 <= burst <= 0.050 for _, burst, _ in taken))
        busy, pause = sum(b for _, b, _ in taken), sum(p for _, _, p in taken)
        share = busy / (busy + pause) * light.workers(18) / 18
        self.assertAlmostEqual(share, light.SHARE, delta=0.005)


if __name__ == "__main__":
    unittest.main()
