#!/usr/bin/env python3
"""Boots the built test image in QEMU and runs image-test.py against it (tests 3 and 4 of
specs/TEST-IMAGE.md).

    boot-test.py IMAGE [--logs DIR]

Runs as root on arm64 with qemu-system-aarch64, the arm64 UEFI firmware and dnsmasq. The machine
has the image as a USB drive, a USB network adapter whose other end stands for the Pi (10.42.0.1)
and an NVMe disk that the image must not see. It is slow without /dev/kvm, so every wait is long;
the program under test sets the limits that matter.
"""

import argparse
import csv
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("image_test", HERE / "image-test.py")
it = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(it)

TAP = "a14pi"
LAPTOP_MAC = "02:a1:00:00:00:01"
FIRMWARE = "/usr/share/AAVMF/AAVMF_CODE.no-secboot.fd"
VARIABLES = "/usr/share/AAVMF/AAVMF_VARS.fd"
CPUS = 3                # one of the runner's four stays free for the program under test
BOOT_LIMIT = 900


class Failure(Exception):
    pass


def say(text):
    print(f"boot-test: {text}", flush=True)


def run(*argv, **options):
    return subprocess.run([str(a) for a in argv], check=True, **options)


def expect(condition, text):
    if not condition:
        raise Failure(text)
    say(f"ok: {text}")


def wait(test, seconds, what):
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        if answer := test():
            return answer
        time.sleep(2)
    raise Failure(f"{what}: not within {seconds} s")


class Network:
    """The Pi's end of the USB link: 10.42.0.1 and a DHCP server with one address. Two drivers
    fit QEMU's USB network adapter, and one of them makes up a MAC address, so the address must be
    free again before the next start asks for it: the lease is the shortest one."""

    def __init__(self, logs):
        self.logs = logs

    def __enter__(self):
        run("ip", "tuntap", "add", TAP, "mode", "tap")
        run("ip", "addr", "add", f"{it.PI}/24", "dev", TAP)
        run("ip", "link", "set", TAP, "up")
        self.dhcp = subprocess.Popen(["dnsmasq", "--keep-in-foreground", "--conf-file=/dev/null",
                                      "--port=0", f"--interface={TAP}", "--bind-interfaces",
                                      f"--dhcp-range={it.LAPTOP},{it.LAPTOP},2m",
                                      "--dhcp-option=3", "--dhcp-leasefile=/dev/null", "--log-dhcp",
                                      f"--log-facility={self.logs / 'dhcp.log'}"])
        return self

    def __exit__(self, *_):
        self.dhcp.terminate()
        self.dhcp.wait()
        run("ip", "link", "del", TAP)


class Machine:
    def __init__(self, drive, work, logs):
        self.drive, self.logs, self.process, self.starts = drive, logs, None, 0
        self.variables, self.disk = work / "variables.fd", work / "disk.img"
        shutil.copyfile(VARIABLES, self.variables)
        with open(self.disk, "wb") as disk:
            disk.truncate(64 << 20)
        self.kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)

    def on(self):
        self.starts += 1
        argv = ["qemu-system-aarch64", "-M", "virt,acpi=off", "-smp", CPUS, "-m", "6G",
                *(["-accel", "kvm", "-cpu", "host"] if self.kvm else
                  ["-accel", "tcg,thread=multi", "-cpu", "cortex-a76"]),
                "-drive", f"if=pflash,unit=0,format=raw,readonly=on,file={FIRMWARE}",
                "-drive", f"if=pflash,unit=1,format=raw,file={self.variables}",
                "-device", "qemu-xhci",
                "-drive", f"if=none,id=stick,format=raw,file={self.drive}",
                "-device", "usb-storage,drive=stick,removable=on",
                "-drive", f"if=none,id=disk,format=raw,file={self.disk}",
                "-device", "nvme,drive=disk,serial=a14",
                "-netdev", f"tap,id=pi,ifname={TAP},script=no,downscript=no",
                "-device", f"usb-net,netdev=pi,mac={LAPTOP_MAC}",
                "-display", "none", "-monitor", "none", "-nodefaults",
                "-serial", f"file:{self.logs / f'console-{self.starts}.log'}"]
        self.process = subprocess.Popen([str(a) for a in argv])
        say(f"machine on (start {self.starts}, {'KVM' if self.kvm else 'no KVM, emulated'})")

    def off(self):
        """A power cut."""
        if self.process:
            self.process.kill()
            self.process.wait()
            self.process = None
            say("machine off")


class Bench:
    """image-test.py as its user runs it, with the tap for the Pi's end."""

    def __init__(self, base):
        self.base = base
        self.laptop = it.Laptop(base)

    def argv(self, *command):
        return ["/usr/bin/python3", "-I", str(HERE / "image-test.py"), "--dir", str(self.base),
                "--iface", TAP, *command]

    def call(self, *command):
        run(*self.argv(*command))

    def spawn(self, *command):
        return subprocess.Popen(self.argv(*command))

    def state(self):
        return json.loads((it.last_run(self.base) / "state.json").read_text())

    def step(self, name):
        return next(s for s in self.state()["steps"] if s["name"] == name)

    def beats(self):
        with open(it.last_run(self.base) / "heartbeat.csv", newline="") as stream:
            return list(csv.DictReader(stream))

    def boot(self, old=None):
        """Wait for the image to answer with a boot ID other than old."""
        def answers():
            boot = self.laptop.boot_id()
            return boot if boot != old else None
        return wait(answers, BOOT_LIMIT, "SSH with the run's host key")


def in_time(process, seconds, what):
    try:
        code = process.wait(seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        raise Failure(f"{what}: not done in {seconds} s")
    expect(code == 0, f"{what} ended with exit code {code}")


def test_boot(machine, bench, image):
    """Test 3, except the lines on the network, which the first run receives."""
    bench.call("prepare", "--image", str(image))
    machine.drive = bench.base / it.IMAGE
    start = time.monotonic()
    machine.on()
    bench.boot()
    say(f"SSH answers with the run's host key {time.monotonic() - start:.0f} s after power-on")
    laptop = bench.laptop
    state = laptop.run("systemctl is-system-running --wait", timeout=600, check=False).strip()
    failed = laptop.run("systemctl list-units --failed --plain --no-legend").strip()
    if failed:
        print(laptop.run("journalctl -b -p warning --no-pager | tail -n 60"))
    expect(not failed, f"no failed unit (system {state}) {failed}")
    expect("0x010802" in laptop.run("cat /sys/bus/pci/devices/*/class"),
           "the machine has an NVMe disk")
    expect("nvme" not in laptop.run("lsmod; ls /dev"), "no NVMe driver and no NVMe device")
    mounts = laptop.run("findmnt -rno SOURCE,TARGET")
    expect("/dev/sd" not in mounts, "nothing of the drive is mounted")
    rearm = laptop.run("journalctl -b -u a14-test-rearm -o cat --no-pager")
    expect("no entry to set" in rearm, "a14-test-rearm finds no entry to set")
    expect(laptop.run("cat /proc/sys/kernel/panic_on_rcu_stall").strip() == "1",
           "an RCU stall is a panic")
    say(laptop.run("systemd-analyze; free -m; df -h / | tail -n 1").strip())


def test_resume(machine, bench):
    """Test 4, first part: a power cut in light, and a stop of the program in idle."""
    program = bench.spawn("start", "--attached", "--only", "boot,log,light,idle", "--light", "1",
                          "--idle", "1")
    try:
        wait(lambda: it.last_run(bench.base) and bench.step("light")["status"] == "started", 600,
             "the light step")
        time.sleep(20)
        beats = bench.beats()
        expect(len(beats) > 10 and beats[-1]["watchdog"] == "none",
               f"heartbeats arrive ({len(beats)})")
        machine.off()
        time.sleep(10)
        machine.on()
        wait(lambda: bench.step("idle")["status"] == "started", BOOT_LIMIT, "the idle step")
        time.sleep(10)
        program.kill()
        program.wait()
        say("image-test.py killed in the idle step; resume")
        program = bench.spawn("resume")
        in_time(program, 600, "the run")
    finally:
        program.kill()
    folder = it.last_run(bench.base)
    print((folder / "summary.txt").read_text())
    results = {s["name"]: s["result"] for s in bench.state()["steps"]}
    expect(results == {"boot": "pass", "log": "pass", "light": "reset", "idle": "pass"},
           f"results {results}")
    expect(bench.step("light")["tail"]["heartbeat"], "light has the end of the heartbeat")
    expect(bench.step("light")["charger"] == "not known", "no charger is made up")
    kernel = (folder / "kernel.log").read_text()
    expect("netconsole.py: armed" in kernel, "netconsole lines arrive")
    expect(len(bench.state()["boots"]) == 2, "the run saw two boots")


def test_stuck(machine, bench, image):
    """Test 4, second part: one CPU stops reporting; the power cut stands for the watchdog."""
    machine.off()
    bench.call("prepare", "--image", str(image), "--hold-cpu", "1")
    machine.on()
    bench.boot()
    program = bench.spawn("start", "--attached", "--only", "light,boot", "--light", "3")
    try:
        wait(lambda: it.last_run(bench.base) and not bench.state()["ended"] and any(
            b["stuck"] == "1" for b in bench.beats()), 600, "the heartbeat naming CPU 1")
        time.sleep(5)
        last = bench.beats()[-1]
        expect(last["watchdog"] == "stopped", "the heartbeat goes on and does not pet any more")
        kernel = (it.last_run(bench.base) / "kernel.log").read_text()
        expect("no report from CPU 1 " in kernel, "the kernel log names CPU 1")
        machine.off()
        machine.on()
        in_time(program, BOOT_LIMIT + 300, "the run")
    finally:
        program.kill()
    print((it.last_run(bench.base) / "summary.txt").read_text())
    light = bench.step("light")
    expect(light["result"] == "froze" and light["stuck_cpus"] == [1], "light froze with CPU 1 stuck")


def test_entry(machine, bench):
    """Test 4, third part: the boot entry, made and removed by the program's own functions."""
    laptop = bench.laptop
    boot = bench.boot()
    listing = laptop.run("efibootmgr")
    say("boot entries before:\n" + listing)
    before = it.entries(laptop.run)
    order = [line for line in listing.splitlines() if line.startswith("BootOrder")]
    disk = laptop.run("lsblk -dno PATH,TRAN | awk '$2 == \"usb\" {print $1}'").strip()
    number = it.make_entry(laptop.run, disk, 1)
    laptop.run("systemctl reboot", check=False)
    boot = bench.boot(boot)

    def rearmed():
        text = laptop.run("journalctl -b -u a14-test-rearm -o cat --no-pager; efibootmgr")
        return f"BootCurrent: {number}" in text and f"BootNext: {number}" in text
    expect(rearmed(), f"started from entry {number}, a14-test-rearm sets BootNext")
    machine.off()
    machine.on()
    boot = bench.boot(boot)
    expect(rearmed(), "after a power cut the image starts from the entry again")
    say(it.remove_entry(laptop.run, number))
    listing = laptop.run("efibootmgr")
    expect(it.entries(laptop.run) == before and "BootNext" not in listing and
           [line for line in listing.splitlines() if line.startswith("BootOrder")] == order,
           "the boot entries and their order are as before")


def main():
    parser = argparse.ArgumentParser(description="Boots the test image in QEMU and runs "
                                                 "image-test.py against it.")
    parser.add_argument("image", type=Path)
    parser.add_argument("--logs", type=Path, default=Path("boot-test-logs"))
    args = parser.parse_args()
    args.logs.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="a14-boot-test-", dir="/var/tmp") as work, \
            Network(args.logs):
        work = Path(work)
        machine, bench = Machine(None, work, args.logs), Bench(work / "image-test")
        try:
            test_boot(machine, bench, args.image)
            test_resume(machine, bench)
            test_stuck(machine, bench, args.image)
            test_entry(machine, bench)
        except (Failure, it.Lost, it.Problem, it.Failure, subprocess.CalledProcessError) as error:
            print(f"::error::boot-test: {error}")
            logs = sorted(args.logs.glob("console-*.log"))
            if logs:
                print("\n".join(logs[-1].read_text(errors="replace").splitlines()[-80:]))
            return 1
        finally:
            machine.off()
            for folder in bench.base.glob("20*"):
                shutil.copytree(folder, args.logs / folder.name)
    say(f"passed in {time.monotonic() - start:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
