#!/usr/bin/env python3
"""Unit tests of image-test.py, checks.py and the programs in files/ with made-up data: no SSH, no
laptop, no root."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import math
import multiprocessing
import os
import shlex
import struct
import subprocess
import sys
import tempfile
import time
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

RUN = it.Run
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
        return "20.0 30.0" if "/proc/uptime" in command else ""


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
        entry = mock.patch.object(it, "make_entry", lambda run, disk, part, keep: keep("0007"))
        with made, entry:
            run.go()
        return run

    def test_own_install_is_sent_back(self):
        run = self.own(1)
        self.assertEqual(self.results(), {"log": "pass"})
        self.assertEqual((run.state["own_install"], run.state["boot_entry"]), (1, None))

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


class TestHeartbeatEnds(RunCase):
    LINE = b"<2>a14-heartbeat: the program ended: signal, killed KILL\n"

    def test_step_fails_and_the_run_goes_on(self):
        for between in (0, 28):     # the reset comes from the program's reboot, or later
            self.laptop = None
            run = self.new("log", "boots")

            def ends():
                self.laptop.beats()
                self.laptop.receiver.kernel_data(self.LINE)
                self.clock.now += between
                run.watch(self.laptop.boot)
            self.freeze_in("log", ends)
            run.go()
            step = run.state["steps"][0]
            self.assertEqual(step["result"], "fail")
            self.assertEqual(step["reason"],
                             "the heartbeat program ended: signal, killed KILL")
            self.assertEqual((step["tries"], step["stuck_cpus"], run.failures()), (1, [], 0))
            self.assertEqual(self.results()["boots"], "pass")

    def test_line_of_the_next_start(self):
        receiver = self.new("log").receiver
        receiver.heartbeat(beat(BOOTS[0]), 5.0)
        receiver.link(False, 6.0)
        receiver.kernel_data(self.LINE)
        self.assertIsNone(receiver.ended(BOOTS[0]))

    def test_from_the_files(self):
        receiver = self.new("log").receiver
        receiver.heartbeat(beat(BOOTS[0]), 5.0)
        receiver.kernel_data(self.LINE + b"another line\n")
        facts = self.program().receiver.recover(BOOTS[0])
        self.assertEqual(it.how_it_ended(facts)[0], "fail")
        self.assertEqual(it.how_it_ended({**facts, "stuck": [1]})[0], "froze")
        self.assertEqual(it.how_it_ended({**facts, "panic": True})[0], "froze")


class TestScreen(RunCase):
    def lines(self):
        """The lines written to the screen, without the time."""
        return [data.decode().split("  ", 1)[1].strip() for command, data in self.written
                if "/dev/tty1" in command]

    def shown(self, *steps, fails=None):
        run, self.written = self.new(*steps), []
        original = self.laptop.run

        def record(command, data=None, **more):
            self.written.append((command, data))
            if fails and "/dev/tty1" in command:
                raise fails
            return original(command, data=data, **more)
        self.laptop.run = record
        run.go()
        return run

    def test_start_and_result(self):
        self.shown("boot", "log")
        self.assertEqual(self.lines(), ["boot: started", "boot: pass", "log: started", "log: pass"])

    def test_nothing_during_idle(self):
        self.shown("idle")
        commands = [command for command, _ in self.written]
        first, last = (n for n, c in enumerate(commands) if "/dev/tty1" in c)
        self.assertTrue(self.lines()[0].startswith("idle: started, 1 min, ends at about "))
        self.assertFalse([c for c in commands[first + 1:last] if "/dev/tty" in c])

    def test_again_after_a_reboot(self):
        self.shown("boots")
        self.assertEqual(self.lines(), ["boots: started"] * 3 + ["boots: pass"])

    def test_failed_write(self):
        for error in (it.Lost("gone"), it.Problem("no tty1")):
            self.laptop = None
            self.shown("boot", "boots", fails=error)
            self.assertEqual(self.results(), {"boot": "pass", "boots": "pass"})

    def test_line(self):
        step = {"name": "light", "status": "started", "result": None, "reason": ""}
        with mock.patch.dict(os.environ, TZ="UTC"):
            time.tzset()
            line = it.screen_line(step, {"light": 90}, 3600 * 23)
            done = it.screen_line({**step, "status": "done", "result": "fail",
                                   "reason": "a\x1b[2Jb" + "x" * 300}, {}, 0)
        time.tzset()
        self.assertEqual(line, "23:00 UTC  light: started, 90 min, ends at about 00:30 UTC")
        self.assertEqual((done[:28], len(done)), ("00:00 UTC  light: fail: a [2", 160))


class TestCharge(RunCase):
    def test_read_from_the_own_install(self):
        for text, wanted in ((b"75\n80\n", [75, 80]), (b"", None), (b"80\n", None)):
            laptop = types.SimpleNamespace(
                own=lambda command, check: types.SimpleNamespace(stdout=text))
            self.assertEqual(it.charge_limit(laptop), wanted)
        laptop.own = mock.Mock(side_effect=it.install.Failure("no answer"))
        self.assertIsNone(it.charge_limit(laptop))

    def charged(self, charge, answer='{"set": true}'):
        self.laptop = None
        self.new("boots")
        state = json.loads((self.folder / "state.json").read_text())
        (self.folder / "state.json").write_text(json.dumps({**state, "charge": charge}))
        run, original = self.program(), self.laptop.run
        self.laptop.run = lambda command, **more: original(command, **more) or (
            answer if "charge-set" in command else "")
        run.go()
        self.assertEqual(self.results(), {"boots": "pass"})
        return [c.split("checks.py ")[1] for c in self.laptop.commands if "charge-set" in c]

    def test_set_at_every_boot(self):
        self.assertEqual(self.charged([75, 80]), ["charge-set 75 80"] * 3)
        self.assertEqual(self.charged(None), [])

    def test_failure_changes_nothing(self):
        self.assertEqual(len(self.charged([75, 80], '{"result": "fail", "reason": "I/O"}')), 3)

    def test_on_the_laptop(self):
        with tempfile.TemporaryDirectory() as name, \
                mock.patch.multiple(ck, BATTERY=Path(name), UPDATES=Path(name)):
            self.assertFalse(ck.charge_set(["75", "80"])["set"])
            for part in ("start", "end"):
                (Path(name) / f"charge_control_{part}_threshold").write_text("0")
            self.assertEqual(ck.charge_set(["75", "80"]), {"set": True, "start": 75, "end": 80})


class TestReboots(RunCase):
    def test_crash_on_the_way(self):
        """The boot after the requested one freezes before SSH answers; a third one does."""
        run = self.new("boots", "log")
        cycle = self.laptop.power_cycle

        def twice():
            self.laptop.power_cycle = cycle
            cycle()
            self.laptop.beats(stuck=[1], watchdog="stopped")
            cycle()
        self.laptop.power_cycle = twice
        run.go()
        self.assertEqual(self.results(), {"boots": "fail", "log": "pass"})
        self.assertIn("started 2 times for one reboot", run.state["steps"][0]["reason"])
        self.assertEqual([(b["result"], b["stuck_cpus"]) for b in run.state["between"]],
                         [("froze", [1])])

    def test_program_stopped_in_a_reboot_that_crashed(self):
        run = self.new("boots", "log")
        with mock.patch.object(it.Run, "new_boot", side_effect=Stopped), \
                self.assertRaises(Stopped):
            run.go()
        run.state["boots"] = [BOOTS[0]]
        run.state["steps"][0].update(status="started", boot=BOOTS[0], rebooting=True, crashed=None)
        run.save()
        self.laptop.power_cycle()
        self.laptop.power_cycle()
        run = self.program()
        run.go()
        self.assertEqual(self.results(), {"boots": "fail", "log": "pass"})

    def test_uptime_much_shorter_than_the_reboot(self):
        run = self.new("boots")
        cycle = self.laptop.power_cycle

        def slow():
            self.clock.now += 120       # a start with no heartbeat
            cycle()
        self.laptop.power_cycle = slow
        run.go()
        self.assertIn("started more than once", run.state["steps"][0]["reason"])

    def clock_step(self, off=0, late=0):
        run = self.new("clock")
        cycle = self.laptop.power_cycle

        def slow():
            self.clock.now += late
            cycle()
        self.laptop.power_cycle = slow
        now = it.time.time

        def read(command, *_, **__):
            return {"rtc": now(), "system": now() + (off if command == "clock-read" else 0)}
        run.read = read
        uptime = self.laptop.run
        self.laptop.run = lambda command, **more: str(20.0 + late) if "/proc/uptime" in command \
            else uptime(command, **more)
        with mock.patch.object(it.subprocess, "run", return_value=types.SimpleNamespace(
                stdout="yes\n")):
            run.go()
        return run.state["steps"][0]

    def test_clock(self):
        self.assertEqual(self.clock_step()["result"], "pass")
        self.assertIn("30", self.clock_step(off=30)["reason"])
        self.assertIn("the reboot took", self.clock_step(late=it.BOOT_WAIT)["reason"])


class TestAfterAPiRestart(RunCase):
    def test_freeze_the_program_did_not_see(self):
        """The Pi restarted while the laptop was frozen: the files tell what was stuck."""
        for named in (True, False):
            self.laptop = None
            run = self.new("log", "boot")
            run.state.update(boots=[BOOTS[0]])
            run.state["steps"][0].update(status="started", boot=BOOTS[0], tries=1, rebooting=False)
            self.laptop.beats(stuck=[1] if named else [], watchdog="stopped")
            if not named:
                run.state.update(stuck_boot=BOOTS[0], stuck_cpus=[1])
            run.save()
            self.laptop.number = 1
            with mock.patch.object(it, "PI_BOOT", "the Pi's next boot"):
                run = self.program()
                run.go()
            step = run.state["steps"][0]
            self.assertEqual((step["result"], step["stuck_cpus"]), ("froze", [1]))
            self.assertEqual(self.results()["boot"], "pass")


class Machine(FakeLaptop):
    """A laptop with its own install, EFI variables and the bench drive. The image makes the next
    start boot it again, as a14-test-rearm does. ssh: whether the image lets the program in."""

    def __init__(self, base, clock, receiver):
        super().__init__(base, clock, receiver)
        self.efi, self.drive, self.ssh, self.off = TestEntries.Efi(), False, True, False
        self.on_own, self.unit, self.log = 1, None, []

    def start(self):
        entry, self.efi.next = self.efi.next, None
        image = self.drive and self.efi.entries.get(entry) == it.LABEL
        self.on_own, self.off = 0 if image else 1, False
        self.receiver.link(False, self.clock())
        self.clock.now += 40
        self.receiver.link(True, self.clock())
        self.log.append("image" if image else "own")
        if image:
            self.efi.next = entry
            self.number += 1
            self.beats()

    def beats(self, **more):
        if not self.off:
            super().beats(**more)

    def boot_id(self):
        return self.boot if self.ssh and not self.off and not self.on_own else None

    def own_answers(self):
        return not self.off and self.on_own > 0

    def own(self, command, check=True):
        if not self.own_answers():
            raise it.install.Failure("ssh: no answer")
        if "reboot" in command:
            self.start()
        return types.SimpleNamespace(stdout=self.efi(command.removeprefix("sudo ")).encode())

    def run(self, command, data=None, timeout=60, check=True):
        if self.boot_id() is None:
            raise it.Lost("no answer")
        if "efibootmgr" in command:
            return self.efi(command)
        if "systemctl reboot" in command:
            self.start()
            return ""
        return super().run(command, data, timeout, check)

    def bench(self, *command):
        self.log.append(" ".join(command[:2]))
        self.drive = command[1] == "load"


class TestWholeRun(RunCase):
    """start, the unit and stop with a machine, its boot entries and the drive."""

    def setUp(self):
        super().setUp()
        (self.base / it.IMAGE).write_bytes(b"")
        idle = it.Receiver(self.base, "none", clock=self.clock)
        self.addCleanup(idle.kernel_file.close)
        self.addCleanup(idle.beats_file.close)
        self.fresh(idle)

        def sleep(seconds):
            self.clock.now += seconds
            self.slept += 1
            self.machine.beats()
            self.at.pop(self.slept, lambda: None)()
            if self.slept == self.killed:
                raise Stopped

        def receiver(folder, iface):
            made = original(folder, "none", clock=self.clock)
            made.start = lambda: None
            self.addCleanup(made.kernel_file.close)
            self.addCleanup(made.beats_file.close)
            self.machine.receiver = made
            return made
        original, run = it.Receiver, it.Run
        for target, name, new in (
                (it, "Laptop", lambda base, user=None: self.machine), (it, "Receiver", receiver),
                (it, "Run", lambda *a: run(*a, clock=self.clock, sleep=sleep)),
                (it, "set_unit", lambda text: setattr(self.machine, "unit", text)),
                (it.install, "read_settings", lambda: {"user": "user"}),
                (it.install, "bench", lambda *command: self.machine.bench(*command)),
                (it.install, "bench_disk", lambda user: ("/dev/sda", 1)),
                (it.time, "sleep", lambda seconds: None),
                (it.subprocess, "run", self.systemctl),
                (it, "SEND_FOR", 0), (it, "LEAVE_FOR", 0)):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def fresh(self, receiver):
        """A laptop on its own install, and no run in progress."""
        self.machine = Machine(self.base, self.clock, receiver)
        self.before = dict(self.machine.efi.entries)
        self.run_unit = True        # False: the command stops before the unit does anything
        self.killed = None          # the unit is killed when it has slept this often
        self.at = {}                # {sleeps of the unit: what happens to the laptop}
        self.slept = 0

    def systemctl(self, argv, **_):
        self.assertIn(argv[:2], (["systemctl", "start"], ["systemctl", "restart"]))
        self.assertIsNotNone(self.machine.unit)
        if self.run_unit:
            self.unit()

    def unit(self):
        """One life of the unit; False when it was killed."""
        self.slept = 0
        try:
            it.cmd_resume(self.args(dir=self.base))
        except Stopped:
            return False
        return True

    def start(self, only="boot,log"):
        return it.cmd_start(self.args(dir=self.base, only=only, attached=False))

    def stop(self):
        return it.cmd_stop(self.args(dir=self.base))

    def state(self):
        return json.loads((it.last_run(self.base) / "state.json").read_text())

    def assertHome(self):
        """The laptop is on its own install and nothing of the run is left."""
        self.assertTrue(self.machine.own_answers())
        self.assertEqual((self.machine.efi.entries, self.machine.efi.next), (self.before, None))
        self.assertEqual((self.machine.drive, self.machine.unit), (False, None))
        self.assertIsNone(it.run_in_progress(self.base))

    def test_start_to_end(self):
        with self.assertRaisesRegex(it.Failure, "the steps are done"):
            self.start()            # the unit's whole life passes inside systemctl start
        self.assertEqual([s["result"] for s in self.state()["steps"]], ["pass", "pass"])
        self.assertEqual(self.machine.log, ["drive load", "image", "drive eject", "own"])
        self.assertHome()

    def test_command_lost_before_the_unit_works(self):
        """start does not reboot the laptop: the unit does, whenever it runs."""
        self.run_unit = False
        self.start()
        self.assertEqual(self.machine.log, ["drive load"])
        self.assertIsNotNone(self.machine.unit)
        self.assertTrue(self.unit())
        self.assertHome()

    def test_unit_killed_anywhere(self):
        for killed in range(1, 60):
            with self.subTest(killed=killed):
                self.fresh(self.machine.receiver)
                self.killed = killed
                self.run_unit = False
                self.start()
                if self.unit():
                    break
                self.assertTrue(self.machine.unit or self.machine.own_answers())
                self.killed = None
                self.assertTrue(self.unit())
                self.assertHome()
        self.assertGreater(killed, 2)

    def test_unit_killed_at_every_write(self):
        real = it.write_atomic
        for stop_at in range(1, 60):
            with self.subTest(stop_at=stop_at):
                self.fresh(self.machine.receiver)
                self.run_unit = False
                self.start()
                count = 0

                def write(path, text, mode=0o644):
                    nonlocal count
                    count += 1
                    if count == stop_at:
                        raise Stopped
                    real(path, text, mode)
                with mock.patch.object(it, "write_atomic", write):
                    if self.unit():
                        break
                self.assertTrue(self.unit())
                self.assertHome()
        self.assertGreater(stop_at, 8)

    def test_laptop_cannot_be_sent(self):
        with mock.patch.object(it.install, "bench_disk", side_effect=it.install.Failure("no")), \
                self.assertRaisesRegex(it.Failure, "could not be sent to the image: no"):
            self.start()
        self.assertHome()

    def test_error_after_the_entry_was_made(self):
        real, failed = self.machine.efi, []

        def efi(command):
            if "--bootnext" in command and not failed:
                failed.append(command)
                self.machine.off = True         # and nothing answers for a while
                raise it.install.Failure("efibootmgr failed")
            return real(command)
        efi.entries, efi.next = real.entries, None
        self.machine.efi = efi
        self.at[20] = lambda: self.assertIsNone(self.state()["ended"])
        self.at[21] = lambda: setattr(self.machine, "off", False)
        with self.assertRaisesRegex(it.Failure, "could not be sent"):
            self.start()
        self.assertEqual(real.entries, self.before)
        self.assertGreater(self.slept, 20)
        self.assertIsNone(it.run_in_progress(self.base))

    def test_unit_cannot_be_made(self):
        def broken(text):
            if text:
                raise OSError("read-only")
        with mock.patch.object(it, "set_unit", broken), self.assertRaises(OSError):
            self.start()
        self.assertHome()

    def frozen(self):
        """A run whose laptop froze in the middle and whose unit was killed."""
        self.run_unit = False
        self.start("boot,idle")
        self.at[8] = lambda: setattr(self.machine, "off", True)
        self.killed = 60
        self.assertFalse(self.unit())
        self.assertTrue(self.machine.off)

    def test_stop_with_a_laptop_that_does_not_answer(self):
        self.frozen()
        self.run_unit = True
        for _ in range(2):          # stop can be given again
            self.killed = 30        # stands for the time after which stop looks at the state
            with self.assertRaisesRegex(it.Failure, "The drive is ejected"):
                self.stop()
            self.assertFalse(self.machine.drive)
            self.assertIsNotNone(self.machine.unit)
            self.assertIsNotNone(it.run_in_progress(self.base))
        self.killed = None
        self.at[5] = self.machine.start         # the power cycle
        self.assertTrue(self.unit())
        self.assertEqual(self.machine.log[-1], "own")
        self.assertEqual([s["result"] for s in self.state()["steps"]][1], "not run")
        self.assertHome()

    def test_stop_while_the_image_runs(self):
        self.run_unit = False
        self.start("boot,idle")
        self.killed = 10
        self.assertFalse(self.unit())
        self.killed, self.run_unit = None, True
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.state()["why_ended"], "stopped")
        self.assertHome()

    def test_image_that_never_answers(self):
        """Every start is a crash before SSH answers. The entry goes when the own install is up."""
        self.machine.ssh = False
        for at in range(10, 200, 10):
            self.at[at] = self.machine.start
        with self.assertRaisesRegex(it.Failure, "5 starts in a row never answered"):
            self.start()
        self.assertEqual(self.machine.log, ["drive load"] + ["image"] * 6 +
                         ["drive eject", "own"])
        self.assertEqual({s["result"] for s in self.state()["steps"]}, {"not run"})
        self.assertHome()

    def test_image_that_never_gets_ready(self):
        with mock.patch.object(RUN, "make_ready", lambda run, boot: False), \
                self.assertRaisesRegex(it.Failure, "not ready after 600 s"):
            self.start()
        self.assertHome()


class TestSuspendSteps(RunCase):
    READY = {"mac": "02:00:00:00:00:01", "associated": True, "magic_packet": True,
             "address": "192.0.2.7"}

    def test_no_full_suspend(self):
        self.assertIsNone(it.no_full_suspend(self.READY))
        for change, word in (({"mac": None}, "no Wi-Fi device"),
                             ({"associated": False}, "not on a Wi-Fi network"),
                             ({"address": None}, "not on a Wi-Fi network"),
                             ({"magic_packet": False}, "magic packet")):
            self.assertIn(word, it.no_full_suspend({**self.READY, **change}))

    def run_step(self, name, ready, woke="magic packet", join=None, ping=0, before=None):
        run = self.new(name, "suspend")
        run.state["steps"][1]["result"] = before
        slept = []

        def full(run, mac, usb):
            slept.append(usb)
            return woke, 12, 1
        with mock.patch.multiple(it.Run, platform_suspends=lambda run: 6, full_suspend=full,
                                 join_wifi=lambda run, reset=False: join,
                                 read=lambda run, command: ready), \
                mock.patch.object(it.subprocess, "run", return_value=types.SimpleNamespace(
                    stdout="gadget key type wake drive", returncode=ping)):
            return getattr(run, "step_" + name)(run.state["steps"][0])[:2], slept

    def test_not_put_to_sleep_without_a_way_back(self):
        for name in ("suspend", "usb_wake"):
            for change in ({"associated": False}, {"magic_packet": False}, {"mac": None}):
                (result, reason), slept = self.run_step(name, {**self.READY, **change})
                self.assertEqual((result, slept), ("skip", []))
                self.assertIn("no full suspend", reason)

    def test_no_answer_over_wifi(self):
        for name in ("suspend", "usb_wake"):
            (result, reason), slept = self.run_step(name, self.READY, ping=1)
            self.assertEqual((result, slept), ("skip", []))
            self.assertIn("does not answer the Pi's Wi-Fi", reason)
            (result, reason), slept = self.run_step(name, {**self.READY, "associated": False},
                                                    join="the laptop did not join")
            self.assertEqual((result, slept), ("skip", []))
            self.assertIn("the laptop did not join", reason)

    def wifi(self, joins, associated=(False, False), platform=lambda run: 6):
        """The suspend step with the association before and after the platform suspends and the
        answers of the joins in turn: (step, what happened in order)."""
        run, log, seen = self.new("suspend"), [], list(associated)
        joins = list(joins)

        def join(run, reset=False):
            log.append("join, reset" if reset else "join")
            answer = joins.pop(0)
            if isinstance(answer, Exception):
                raise answer
            if answer is None:
                seen.insert(0, True)
            return answer

        def read(run, command):
            log.append(command)
            return {**self.READY, "associated": seen.pop(0)}

        def suspends(run):
            log.append("platform")
            seen[:] = associated[-1:]
            return platform(run)
        with mock.patch.multiple(it.Run, join_wifi=join, read=read, platform_suspends=suspends,
                                 full_suspend=lambda run, mac, usb: ("magic packet", 12, 1)), \
                mock.patch.object(it, "wifi_reaches", lambda address: True):
            run.go()
        return run.state["steps"][0], log

    def test_joins_before_the_platform_suspends(self):
        step, log = self.wifi([None], (False, True))
        self.assertEqual(log, ["wake-ready", "join", "platform", "wake-ready"])
        self.assertEqual(step["result"], "pass")
        self.assertEqual((step["numbers"]["joined_before"], step["numbers"]["joined_after"]),
                         (True, True))
        self.assertNotIn("joined_again", step["numbers"])

    def test_joins_again_after_the_suspends(self):
        step, log = self.wifi([None], (True, False))
        self.assertEqual(log, ["wake-ready", "platform", "wake-ready", "join", "wake-ready"])
        self.assertEqual((step["result"], step["numbers"]["joined_before"],
                          step["numbers"]["joined_after"], step["numbers"]["joined_again"]),
                         ("pass", True, False, "yes"))

    def test_failed_joins(self):
        """They stop no platform suspend; after them there is one more try with a reset."""
        for error in ("no", it.Problem("no"), it.install.Failure("no")):
            step, log = self.wifi([error, error, error])
            self.assertEqual(log[1:], ["join", "platform", "wake-ready", "join", "join, reset"])
            self.assertEqual((step["result"], step["numbers"]["joined_before"],
                              step["numbers"]["joined_again"]), ("skip", False, "no"))
        step, log = self.wifi(["no", "no", None])
        self.assertEqual((step["result"], step["numbers"]["joined_again"]),
                         ("pass", "after the interface was set down and up"))
        self.assertEqual(self.wifi([it.NO_WIFI] * 2)[1][-1], "join", "nothing to try again with")

    def test_interface_down_and_up_before_a_join(self):
        for args, wanted in (([], []), (["reset"], ["down", "up"])):
            calls = []
            with tempfile.TemporaryDirectory() as folder, mock.patch.multiple(
                    ck, RUN=Path(folder), interface=lambda: "wlan0", associated=lambda wlan: True,
                    wifi_address=lambda wlan: "192.0.2.7",
                    call=lambda *argv, **_: calls.append(argv)), \
                    mock.patch.object(ck.time, "sleep", lambda seconds: None), \
                    mock.patch.object(ck.sys, "stdin", io.StringIO("")):
                self.assertTrue(ck.wifi_join(args)["joined"])
            self.assertEqual([argv[-1] for argv in calls if argv[0] == "ip"], wanted)
            self.assertIn("a14-wpa.service", calls[0])
            self.assertEqual(calls[-1][0], "systemd-run")

    def test_joined_before_is_kept_when_the_suspends_fail(self):
        def broken(run):
            raise it.Problem("3 of 6")
        step, _ = self.wifi([None], platform=broken)
        self.assertEqual((step["result"], step["numbers"]), ("fail", {"joined_before": True}))

    def test_no_usb_wake_after_a_freeze_in_suspend(self):
        (result, reason), slept = self.run_step("usb_wake", self.READY, "usb", before="froze")
        self.assertEqual((result, slept), ("skip", []))
        self.assertIn("suspend step", reason)

    def test_what_counts_as_a_usb_wake(self):
        for code, text, wanted in (
                (0, "woke the host\n", "usb"), (0, "the host is awake\n", "magic packet"),
                (1, "bench: the host did not wake within 10 s", "magic packet")):
            run = self.new("usb-wake")
            run.start_suspend = lambda mode, count: setattr(self.laptop, "answers", False)
            run.suspend_result = lambda seconds: {"before": 0, "after": 1}

            def wake(*argv, **more):
                self.laptop.answers = True
                return types.SimpleNamespace(returncode=code, stdout=text)
            with mock.patch.object(it.subprocess, "run", wake), \
                    mock.patch.object(it, "send_magic", lambda mac: None):
                self.assertEqual(run.full_suspend("02:00:00:00:00:01", usb=True)[0], wanted)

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
        for change, wanted in (({}, "reset"), ({"link_down": None}, "reset"),
                               ({"link_down": None, "stuck": [3]}, "froze"),
                               ({"link_down": 300.0}, "reset")):
            outcome, cause = it.how_it_ended({**facts, "recovered": "same", **change})
            self.assertEqual((outcome, "not known" in cause), (wanted, change != {}))

    def test_facts_from_the_files(self):
        receiver = self.new("log").receiver
        receiver.heartbeat(beat(BOOTS[0]), 5.0)
        receiver.heartbeat(beat(BOOTS[0], stuck=[0, 1], watchdog="stopped", ac=0), 8.0)
        receiver.kernel_data(b"---[ end Kernel panic - not syncing: RCU Stall ]---\n")
        receiver.heartbeat(beat(BOOTS[1]), 90.0)
        facts = self.program().receiver.recover(BOOTS[0])
        self.assertEqual((facts["last_pet"], facts["last_beat"], facts["stuck"], facts["panic"],
                          facts["sensors"], facts["recovered"]),
                         (5.0, 8.0, [0, 1], True, {"ac": 0}, "same"))
        with mock.patch.object(it, "PI_BOOT", "another"):
            self.assertEqual(receiver.recover(BOOTS[1])["recovered"], "restarted")
        self.assertIsNone(receiver.recover(BOOTS[2]))
        with open(self.folder / "heartbeat.csv", "a") as stream:
            stream.write(f"2026-01-01T00:00:00Z,99,{BOOTS[2]},1")      # the Pi stopped here
        self.assertIsNone(receiver.recover(BOOTS[2]))
        self.assertEqual(receiver.boots_after(BOOTS[0]), [BOOTS[1]])

    def test_starts_that_ended(self):
        receiver = self.new("log").receiver
        receiver.link(True, 0)
        receiver.link(False, 5)             # the link of the firmware or a driver: too short
        receiver.link(True, 10)
        receiver.link(False, 30)            # no heartbeat
        receiver.link(True, 40)
        receiver.heartbeat(beat(BOOTS[0]), 41)
        receiver.heartbeat(beat(BOOTS[1]), 90)      # the end of the link was not seen
        receiver.link(False, 100)
        self.assertEqual(receiver.take_lost(), [None, BOOTS[0], BOOTS[1]])
        self.assertEqual(receiver.take_lost(), [])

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
        kept = []
        it.make_entry(efi, "/dev/sda", 1, lambda number: kept.append((number, efi.next)))
        self.assertEqual(kept, [("0005", None)], "the number is kept before BootNext is set")
        self.assertEqual(efi.next, "0005")
        self.assertIn("0005 removed", it.remove_entries(efi))
        self.assertEqual((efi.entries, efi.next), (before, None))

    def test_only_its_own_entry(self):
        efi = self.Efi()
        efi.next = "0002"
        self.assertIn("no boot entry", it.remove_entries(efi, "0004"))
        self.assertEqual((efi.deleted, efi.next), ([], "0002"))
        efi.next = "0009"       # the program's, deleted before
        it.remove_entries(efi, "0009")
        self.assertIsNone(efi.next)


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
        low, lit, noise = (7.7, 0.2), (243.7, 1139.3), (8.4, 31.4)
        for rgb, ir, high, wanted, word in (
                (seen, seen, lit, "pass", ""), (seen, (10.8, 3.8), lit, "pass", ""),
                (seen, dark, noise, "pass", ""), (seen, dark, low, "fail", "IR"),
                (dark, dark, noise, "skip", "both"), (dark, dark, low, "fail", "IR"),
                (dark, seen, lit, "fail", "RGB"), (bright_flat, dark, lit, "fail", "RGB")):
            judged = ck.judge_cameras({"RGB": rgb, "IR": ir, "IR_low": low, "IR_high": high})
            self.assertEqual(judged["result"], wanted)
            self.assertIn(word, judged["reason"])

    CONTROLS = "\nUser Controls\n\n" \
               "                       exposure 0x00980911 (int)    : min=2 max=729 step=1 " \
               "default=500 value=500 flags=has-min-max\n" \
               "                  analogue_gain 0x009e0903 (int)    : min=0 max=255 step=1 " \
               "default=0 value=3 flags=has-min-max\n"

    def test_ir_controls_are_set_back(self):
        for fails in (False, True):
            sets = []

            def call(*argv, **_):
                if "--set-ctrl" in argv:
                    sets.append(argv[-1])
                return self.CONTROLS if "--list-ctrls" in argv else "/dev/v4l-subdev1\n"

            def capture(*_):
                if fails:
                    raise ck.Problem("no frame")
                return sets[-1]
            with mock.patch.multiple(ck, call=call, capture=capture):
                try:
                    frames = ck.ir_range("/dev/media0", {}, "hm1092 20-0024")
                except ck.Problem:
                    self.assertTrue(fails)
                else:
                    self.assertEqual(frames, {"IR_low": "exposure=2,analogue_gain=0",
                                              "IR_high": "exposure=729,analogue_gain=255"})
            self.assertEqual(sets[-1], "exposure=500,analogue_gain=3")
        with self.assertRaises(ck.Problem):
            ck.control_limits("", ck.IR_CONTROLS)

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


def write_notes(notes, cpu):
    os.sched_setaffinity(0, {cpu})
    while True:
        notes.write(cpu, time.monotonic())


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

    def test_no_half_written_note(self):
        """A reader on another CPU sees the old note or the new one. A zero would give the
        time since the machine started."""
        cpus = os.sched_getaffinity(0)
        if len(cpus) < 2:
            self.skipTest("one CPU")
        writer_cpu, reader_cpu = min(cpus), max(cpus)
        start = time.monotonic()
        notes = hb.Notes([writer_cpu], 0.0)
        notes.write(writer_cpu, start)
        writer = multiprocessing.get_context("fork").Process(
            target=write_notes, args=(notes, writer_cpu), daemon=True)
        writer.start()
        self.addCleanup(writer.join)
        self.addCleanup(writer.kill)
        self.addCleanup(os.sched_setaffinity, 0, cpus)
        os.sched_setaffinity(0, {reader_cpu})
        reads = 0
        while (now := time.monotonic()) < start + 1.5:
            age = notes.ages(now)[writer_cpu]
            reads += 1
            self.assertLess(age, hb.OLD, f"read {reads}, {now - start:.3f} s after the start")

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

    def test_a_killed_note_process(self):
        """It is named as a program that ended, not as a stuck CPU."""
        clock = Clock()
        heart = self.heart(clock)
        heart.settings, cpu = {}, heart.notes.cpus[0]
        heart.notes.cpus = [cpu]
        with mock.patch.object(hb, "sensor_process", lambda out: None), \
                mock.patch.object(hb, "multiprocessing", multiprocessing.get_context("fork")):
            heart.children()
        process = heart.note_processes[cpu]
        self.addCleanup(process.kill)
        heart.sensor_process.join()
        self.assertEqual(heart.judge_and_pet(clock.now)[1], "petted")
        self.assertIn("error", heart.sensors, "without its sensors the heartbeat goes on")
        process.kill()
        process.join()
        with self.assertRaisesRegex(RuntimeError, f"note process of CPU {cpu} ended"):
            heart.judge_and_pet(clock.now + hb.OLD + 5)
        self.assertEqual(heart.judge.stuck, [])
        heart.judge.stuck = [cpu]
        self.assertEqual(heart.judge_and_pet(clock.now)[1], "stopped")

    def test_the_program_says_why_it_ended(self):
        said = []
        with mock.patch.object(hb.Heartbeat, "run", side_effect=RuntimeError("x broke")), \
                mock.patch.object(hb, "kernel_log", said.append), \
                mock.patch.object(hb.sys, "argv", ["a14-heartbeat"]), \
                mock.patch.object(hb.os, "_exit", side_effect=Stopped) as left, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(Stopped):
            hb.main()
        left.assert_called_once_with(1)
        self.assertEqual(it.ENDED.search(said[0]).group(1), "x broke")

    def test_the_service_says_that_the_program_ended(self):
        text = (HERE / "files/etc/systemd/system/a14-heartbeat.service").read_text()
        self.assertNotIn("\nRestart=", text)
        line = next(x for x in text.splitlines() if x.startswith("ExecStopPost="))
        script = shlex.split(line.split("=", 1)[1].replace("$$", "$"))
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log"
            script[-1] = script[-1].replace("/dev/kmsg", str(log))
            for outcome, wanted in (("success", None), ("signal", "signal, killed KILL")):
                subprocess.run(script, check=True, env={
                    "SERVICE_RESULT": outcome, "EXIT_CODE": "killed", "EXIT_STATUS": "KILL"})
                found = it.ENDED.search(log.read_text()) if log.exists() else None
                self.assertEqual(found and found.group(1), wanted)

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
            self.assertEqual(ra.rearm(folder, True), ("BootNext set to 0004", True))
            self.assertEqual((folder / f"BootNext-{ra.GLOBAL}").read_bytes(),
                             b"\x07\0\0\0\x04\0")

    def test_leaves_other_entries(self):
        for current, label in ((4, "ubuntu"), (9, ra.LABEL)):
            with tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.variables(folder, current, label)
                self.assertIn("no entry to set", ra.rearm(folder, True)[0])
                self.assertFalse((folder / f"BootNext-{ra.GLOBAL}").exists())

    def test_variables_that_appear_late(self):
        with tempfile.TemporaryDirectory() as name:
            folder, asked = Path(name), []

            def appear():
                asked.append(1)
                if len(asked) == 5:
                    self.variables(folder, 4, ra.LABEL)
            self.assertEqual(ra.rearm(folder, True, sleep=lambda _: None, appear=appear),
                             ("BootNext set to 0004", True))
            self.assertEqual(len(asked), 5)

    def test_no_variables(self):
        nowhere, slept = Path("/nonexistent"), []
        line, good = ra.rearm(nowhere, True, sleep=slept.append, appear=lambda: None)
        self.assertEqual((good, len(slept)), (False, ra.WAIT))
        self.assertIn("BootCurrent never appeared", line)
        self.assertTrue(ra.rearm(nowhere, False)[1], "no EFI firmware is no failure")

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
