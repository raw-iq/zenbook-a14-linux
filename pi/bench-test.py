#!/usr/bin/env python3
"""Runs bench tests 2 to 9 of specs/PI-BENCH.md (test 2 with the owner).

Run it on a third machine that reaches both the Pi and the laptop over SSH
with key login and passwordless sudo on both:

    python3 pi/bench-test.py --pi <user>@<pi host> --laptop <laptop host>

The Pi runs the bench image and is cabled to the laptop's USB-A port. Test 3
reboots the Pi; test 9 reboots the laptop (leave it out with --tests 3-8).

Test 2 (--tests 2-9) runs with the owner at the bench: the freshly flashed Pi
is cabled to the laptop with no supply on PWR IN; the script checks that the
laptop sees nothing, asks for the supply, checks that the Pi appears, then
waits for the first boot to finish before the other tests.
With --laptop-log, every step on the laptop is appended to that file there.
"""

import argparse
import getpass
import hashlib
import re
import shlex
import subprocess
import sys
import threading
import time

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new"]
GADGET = "1d6b:0104"
BOOTROM = "0a5c:2764"  # BCM2710 Boot: the Pi with no bootable card
MIB = 1 << 20
DRIVE_A = ("bench-test-a.img", b"A", 1024)  # name, pattern seed, size in MiB
DRIVE_B = ("bench-test-b.img", b"B", 64)
WRITE_SEED = b"W"

# Writes <size MiB> of the pattern for <seed> to stdout: block k (1 MiB) is the
# SHA-256 of seed + k, repeated. The same code runs here, on the Pi and on the
# laptop.
PATTERN = (
    "import hashlib, sys\n"
    "seed, size = sys.argv[1].encode(), int(sys.argv[2])\n"
    "out = sys.stdout.buffer\n"
    "for k in range(size):\n"
    "    out.write(hashlib.sha256(seed + str(k).encode()).digest() * 32768)\n"
)


def pattern_sha256(seed, size_mib):
    h = hashlib.sha256()
    for k in range(size_mib):
        h.update(hashlib.sha256(seed + str(k).encode()).digest() * 32768)
    return h.hexdigest()


class Failed(Exception):
    pass


class Bench:
    def __init__(self, args):
        self.pi = args.pi
        self.pi_user, _, self.pi_host = args.pi.rpartition("@")
        self.laptop = args.laptop
        self.laptop_log_file = args.laptop_log
        self.results = []

    # SSH

    def ssh(self, host, cmd, check=True, timeout=120):
        try:
            r = subprocess.run(SSH + [host, cmd], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            if check:
                raise Failed("%s: timed out after %d s: %s" % (host, timeout, cmd))
            return subprocess.CompletedProcess(cmd, 255, "", "timeout")
        if check and r.returncode != 0:
            raise Failed("%s: exit %d: %s: %s" % (host, r.returncode, cmd, (r.stderr or r.stdout).strip()))
        return r

    def on_pi(self, cmd, **kw):
        return self.ssh(self.pi, cmd, **kw)

    def on_laptop(self, cmd, **kw):
        return self.ssh(self.laptop, cmd, **kw)

    def laptop_log(self, text):
        if not self.laptop_log_file:
            return
        line = "%s pi bench test: %s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), text)
        self.on_laptop(
            "printf '%%s\\n' %s >> %s" % (shlex.quote(line), self.laptop_log_file), check=False
        )

    def reachable(self, host, timeout=4):
        r = subprocess.run(
            SSH[:3] + ["-o", "ConnectTimeout=%d" % timeout] + SSH[5:] + [host, "true"],
            capture_output=True,
            timeout=timeout + 10,
        )
        return r.returncode == 0

    # Results

    def result(self, number, ok, detail):
        self.results.append((number, ok, detail))
        print("test %s: %s: %s" % (number, "pass" if ok else "FAIL", detail), flush=True)

    def run(self, number, func):
        try:
            func()
        except Failed as e:
            self.result(number, False, str(e))

    # Laptop side lookups

    def gadget_present(self):
        return self.on_laptop("lsusb -d %s" % GADGET, check=False).returncode == 0

    def ncm_interface(self):
        out = self.on_laptop(
            "for d in /sys/class/net/*; do "
            '[ "$(basename "$(readlink -f "$d/device/driver")")" = cdc_ncm ] && basename "$d"; '
            "done; true"
        ).stdout.split()
        if len(out) != 1:
            raise Failed("expected one cdc_ncm interface on the laptop, found %r" % out)
        return out[0]

    def drive_device(self):
        serial = self.on_pi("cat /sys/kernel/config/usb_gadget/bench/strings/0x409/serialnumber").stdout.strip()
        out = self.on_laptop("lsblk -dn -o NAME,SERIAL,TRAN").stdout
        for line in out.splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[1] == serial and fields[2] == "usb":
                return "/dev/" + fields[0]
        raise Failed("no USB disk with serial %s on the laptop: %s" % (serial, out.strip()))

    def acm_tty(self):
        out = self.on_laptop(
            "for t in /dev/ttyACM*; do "
            "udevadm info -q property -n \"$t\" | grep -q '^ID_VENDOR_ID=1d6b' && "
            "udevadm info -q property -n \"$t\" | grep -q '^ID_MODEL_ID=0104' && echo \"$t\"; "
            "done; true"
        ).stdout.split()
        if len(out) != 1:
            raise Failed("expected one ttyACM of the gadget on the laptop, found %r" % out)
        return out[0]

    # Test 2: the cable check, then the first boot

    def usb_ids(self):
        out = self.on_laptop("lsusb").stdout
        return [i for i in (GADGET, BOOTROM) if " ID %s " % i in out]

    def test_2(self):
        seen = self.usb_ids()
        if seen:
            raise Failed(
                "the laptop sees %s with no supply on PWR IN: the cable's VBUS wire is still connected" % ", ".join(seen)
            )
        print("test 2: the laptop sees no Pi with no supply on PWR IN (VBUS cut)", flush=True)
        input("Plug the supply into PWR IN, then press Enter: ")
        self.laptop_log("watching lsusb for the Pi after the owner plugged in its supply")
        t0 = time.monotonic()
        while not self.usb_ids():
            if time.monotonic() - t0 > 120:
                raise Failed("the Pi did not appear on the laptop within 120 s of the supply: a data wire is cut")
            time.sleep(1)
        first = self.usb_ids()
        appeared = time.monotonic() - t0
        # First boot: bench-firstboot applies bench-flash.json, then the read-only root.
        while True:
            if time.monotonic() - t0 > 900:
                raise Failed("the Pi is not on SSH with the read-only root 900 s after the supply")
            if self.reachable(self.pi, timeout=3):
                if self.on_pi("findmnt -n -o FSTYPE /", check=False).stdout.strip() == "overlay":
                    break
            time.sleep(5)
        booted = time.monotonic() - t0
        if self.on_pi("test -e /boot/bench-flash.json", check=False).returncode == 0:
            raise Failed("/boot/bench-flash.json is still on the boot partition")
        # The password goes to grep on the Pi through stdin, never on a command line.
        password = getpass.getpass("Wi-Fi password, to check the boot partition does not hold it (hidden): ")
        leak = None
        if password:
            r = subprocess.run(
                SSH + [self.pi, "sudo grep -rlF -f /dev/stdin /boot; true"],
                input=password + "\n",
                capture_output=True,
                text=True,
                timeout=60,
            )
            leak = r.stdout.split()
        if leak:
            raise Failed("files on the boot partition hold the Wi-Fi password: %s" % leak)
        self.result(
            2,
            True,
            "no Pi on the laptop without the supply; %s after %.0f s with it; first boot done "
            "(read-only root, SSH) after %.0f s; bench-flash.json gone, no boot file holds the Wi-Fi password%s"
            % (", ".join(first), appeared, booted, "" if password else " (not checked: no password given)"),
        )

    # Test 3 and 4: one Pi reboot, timed from the reboot command

    def test_3_4(self):
        self.on_pi("sudo sh -c 'echo bench-test > /bench-test-marker'")
        self.on_pi("sudo systemctl reboot", check=False, timeout=15)
        t0 = time.monotonic()
        while self.gadget_present():
            if time.monotonic() - t0 > 60:
                raise Failed("the gadget stayed on the laptop's bus for 60 s after the Pi's reboot")
            time.sleep(0.5)
        ssh_up = usb_up = None
        while time.monotonic() - t0 < 300 and (ssh_up is None or usb_up is None):
            if usb_up is None and self.gadget_present():
                usb_up = time.monotonic() - t0
            if ssh_up is None and self.reachable(self.pi, timeout=3):
                ssh_up = time.monotonic() - t0
            time.sleep(0.5)
        if ssh_up is None:
            self.result(3, False, "no SSH to the Pi within 300 s of the reboot command")
        else:
            self.run(3, lambda: self.test_3_checks(ssh_up))
        if usb_up is None:
            self.result(4, False, "%s not on the laptop's bus within 300 s of the reboot command" % GADGET)
        else:
            self.run(4, lambda: self.test_4_checks(usb_up))

    def test_3_checks(self, ssh_up):
        problems = []
        if ssh_up > 90:
            problems.append("SSH after %.0f s, over 90 s" % ssh_up)
        root = self.on_pi("findmnt -n -o FSTYPE /").stdout.strip()
        lower = self.on_pi("findmnt -n -o FSTYPE,OPTIONS /media/root-ro", check=False).stdout.split()
        if root != "overlay":
            problems.append("/ is %s, not overlay" % root)
        if len(lower) != 2 or lower[0] != "ext4" or not lower[1].startswith("ro"):
            problems.append("root partition at /media/root-ro is %r, not ext4 ro" % lower)
        if self.on_pi("sudo sh -c 'echo x > /srv/bench/.bench-test && rm /srv/bench/.bench-test'", check=False).returncode:
            problems.append("/srv/bench is not writable")
        if self.on_pi("test -e /bench-test-marker", check=False).returncode == 0:
            problems.append("/bench-test-marker survived the reboot")
        size = self.on_pi("df -BM --output=size /srv/bench | tail -n 1").stdout.strip()
        detail = "SSH %.0f s after the reboot command; / overlay, /media/root-ro ext4 ro, /srv/bench writable (%s), marker gone" % (
            ssh_up,
            size,
        )
        self.result(3, not problems, "; ".join(problems) if problems else detail)

    def test_4_checks(self, usb_up=None):
        out = self.on_laptop("sudo lsusb -v -d %s" % GADGET).stdout
        problems = []
        if not re.search(r"iProduct\s+\d+\s+A14 bench\s*$", out, re.M):
            problems.append("iProduct is not 'A14 bench'")
        found = set(
            (int(c), int(s))
            for c, s in re.findall(r"bInterfaceClass\s+(\d+).*?\n\s*bInterfaceSubClass\s+(\d+)", out)
        )
        want = {(3, 1): "HID", (8, 6): "mass storage", (2, 13): "CDC NCM", (2, 2): "CDC ACM"}
        missing = [name for key, name in want.items() if key not in found]
        if missing:
            problems.append("no %s interface" % ", ".join(missing))
        if usb_up is not None and usb_up > 60:
            problems.append("on the bus after %.0f s, over 60 s" % usb_up)
        timing = "on the bus %.0f s after the reboot command; " % usb_up if usb_up is not None else ""
        self.result(
            4,
            not problems,
            "; ".join(problems) if problems else timing + "%s A14 bench with HID, mass storage, CDC NCM, CDC ACM" % GADGET,
        )

    # Test 5: keyboard

    def test_5(self):
        dev = self.on_laptop("ls /dev/input/by-id/ | grep -i 'A14_bench.*-event-kbd' | head -n 1").stdout.strip()
        if not dev:
            raise Failed("no A14 bench keyboard in /dev/input/by-id on the laptop")
        self.laptop_log("evtest --grab on /dev/input/by-id/%s for the bench keyboard test" % dev)
        proc = subprocess.Popen(
            SSH + [self.laptop, "sudo timeout 25 evtest --grab /dev/input/by-id/" + dev],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        lines = []
        grabbed = threading.Event()

        def reader():
            for line in proc.stdout:
                lines.append(line)
                if line.startswith("Testing"):
                    grabbed.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        if not grabbed.wait(10):
            proc.kill()
            raise Failed("evtest did not grab the keyboard: %s" % "".join(lines[-3:]).strip())
        self.on_pi("sudo bench type hello")
        self.on_pi("sudo bench key enter")
        self.on_pi("sudo bench key ctrl+alt+f2")
        time.sleep(1)
        self.on_laptop("sudo pkill -INT -x evtest", check=False)
        proc.wait(timeout=30)
        t.join(5)

        frames = [[]]
        for line in lines:
            if "SYN_REPORT" in line:
                frames.append([])
            m = re.search(r"type 1 \(EV_KEY\), code \d+ \((KEY_\w+)\), value (\d)", line)
            if m:
                frames[-1].append((m.group(1), int(m.group(2))))
        downs = [k for f in frames for k, v in f if v == 1]
        want = ["KEY_H", "KEY_E", "KEY_L", "KEY_L", "KEY_O", "KEY_ENTER", "KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_F2"]
        chord = {"KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_F2"}
        one_frame = any(chord <= {k for k, v in f if v == 1} for f in frames)
        if downs != want:
            raise Failed("key presses %s, expected %s" % (downs, want))
        if not one_frame:
            raise Failed("ctrl+alt+f2 did not arrive in one report")
        self.result(5, True, "presses %s; ctrl+alt+f2 in one report" % " ".join(k[4:] for k in downs))

    # Test 6: drive

    def laptop_size(self, dev):
        r = self.on_laptop("sudo blockdev --getsize64 %s" % dev, check=False)
        return int(r.stdout) if r.returncode == 0 else None

    def wait_size(self, dev, size, timeout=30):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.laptop_size(dev) == size:
                return time.monotonic() - t0
            time.sleep(0.5)
        raise Failed("%s is not %d bytes on the laptop after %d s (%s)" % (dev, size, timeout, self.laptop_size(dev)))

    def read_back(self, dev):
        """SHA-256 and MB/s of reading the whole device on the laptop."""
        out = self.on_laptop(
            "s=$(date +%%s.%%N); h=$(sudo dd if=%s bs=4M iflag=direct status=none | sha256sum | cut -d' ' -f1); "
            "e=$(date +%%s.%%N); echo \"$h $s $e\"" % dev,
            timeout=600,
        ).stdout.split()
        return out[0], float(out[2]) - float(out[1])

    def make_drive(self, name, seed, size):
        path = "/srv/bench/drives/" + name
        self.on_pi(
            "sudo python3 -c %s %s %d | sudo dd of=%s bs=1M status=none conv=fsync"
            % (shlex.quote(PATTERN), seed.decode(), size, path),
            timeout=900,
        )

    def test_6(self):
        self.on_pi("sudo bench drive eject")
        dev = self.drive_device()
        removable = self.on_laptop("cat /sys/block/%s/removable" % dev[5:]).stdout.strip()
        r = self.on_laptop("sudo blockdev --getsize64 %s" % dev, check=False)
        no_medium = r.returncode != 0 and "medium" in r.stderr.lower()
        if removable != "1" or not no_medium:
            raise Failed("with no medium: removable=%s, blockdev: %s" % (removable, (r.stdout + r.stderr).strip()))

        for name, seed, size in (DRIVE_A, DRIVE_B):
            self.make_drive(name, seed, size)
        a_name, a_seed, a_size = DRIVE_A
        self.on_pi("sudo bench drive load %s && sync && echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null" % a_name)
        self.laptop_log("reading the bench drive %s (%d MiB) for the drive test" % (dev, a_size))
        seen_a = self.wait_size(dev, a_size * MIB)
        h, secs = self.read_back(dev)
        rate = a_size * MIB / secs / 1e6
        if h != pattern_sha256(a_seed, a_size):
            raise Failed("%s read back with SHA-256 %s, not the pattern's" % (a_name, h))

        b_name, b_seed, b_size = DRIVE_B
        self.on_pi("sudo bench drive eject && sudo bench drive load %s" % b_name)
        seen_b = self.wait_size(dev, b_size * MIB)
        if self.drive_device() != dev:
            raise Failed("the drive moved from %s to %s" % (dev, self.drive_device()))
        h, _ = self.read_back(dev)
        if h != pattern_sha256(b_seed, b_size):
            raise Failed("%s read back with SHA-256 %s, not the pattern's" % (b_name, h))

        self.laptop_log("writing 1 MiB at offset 1 MiB of the bench drive %s" % dev)
        self.on_laptop(
            "python3 -c %s %s 1 | sudo dd of=%s bs=1M seek=1 count=1 oflag=direct conv=fsync status=none"
            % (shlex.quote(PATTERN), WRITE_SEED.decode(), dev)
        )
        got = self.on_pi(
            "sudo dd if=/srv/bench/drives/%s bs=1M skip=1 count=1 status=none | sha256sum | cut -d' ' -f1" % b_name
        ).stdout.strip()
        write_ok = got == pattern_sha256(WRITE_SEED, 1)

        self.on_pi("sudo bench drive eject && sudo rm -f /srv/bench/drives/%s /srv/bench/drives/%s" % (a_name, b_name))
        problems = []
        if rate < 20:
            problems.append("read at %.1f MB/s, under 20 MB/s" % rate)
        if not write_ok:
            problems.append("the laptop's write did not reach the backing file")
        detail = (
            "no medium before load; 1 GiB seen after %.1f s, read back %.1f MB/s (%.0f s), SHA-256 matches; "
            "second file seen after %.1f s on the same %s, SHA-256 matches; laptop write reached the backing file"
            % (seen_a, rate, secs, seen_b, dev)
        )
        self.result(6, not problems, "; ".join(problems) + " (" + detail + ")" if problems else detail)

    # Test 7: network

    def test_7(self):
        iface = self.ncm_interface()
        t0 = time.monotonic()
        while "10.42.0.2/24" not in self.on_laptop("ip -4 -o addr show dev %s" % iface).stdout:
            if time.monotonic() - t0 > 60:
                raise Failed("%s has no 10.42.0.2/24 after 60 s" % iface)
            time.sleep(1)
        problems = []
        routes = self.on_laptop("ip route show default").stdout.strip().splitlines()
        if not routes:
            problems.append("no default route")
        if any((" dev %s " % iface) in r + " " for r in routes):
            problems.append("a default route via %s: %s" % (iface, routes))
        dns = self.on_laptop("resolvectl dns %s" % iface, check=False).stdout.strip()
        if dns.split(":", 1)[-1].strip():
            problems.append("DNS servers on %s: %s" % (iface, dns))
        if self.on_laptop("getent hosts github.com", check=False).returncode:
            problems.append("name lookups fail on the laptop")
        if self.on_laptop("ping -c 3 -W 2 10.42.0.1", check=False).returncode:
            problems.append("the laptop cannot ping 10.42.0.1")
        if self.on_pi("ping -c 3 -W 2 10.42.0.2", check=False).returncode:
            problems.append("the Pi cannot ping 10.42.0.2")
        r = subprocess.run(
            SSH
            + ["-J", self.laptop, "-o", "HostKeyAlias=" + self.pi_host, "%s@10.42.0.1" % self.pi_user, "findmnt -n -o FSTYPE /"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if r.returncode:
            problems.append("no SSH to the Pi through the laptop over USB: %s" % r.stderr.strip())
        lease = [l for l in self.on_pi("bench status").stdout.splitlines() if l.startswith("lease:")]
        detail = "%s has 10.42.0.2/24 after %.0f s; default route %s; no DNS on %s; pings both ways; SSH over USB; Pi %s" % (
            iface,
            time.monotonic() - t0,
            routes[0] if routes else "none",
            iface,
            lease[0] if lease else "lease: ?",
        )
        self.result(7, not problems, "; ".join(problems) if problems else detail)

    # Test 8: serial

    def test_8(self):
        tty = self.acm_tty()
        self.on_laptop("sudo stty -F %s raw -echo" % tty)
        to_pi, to_laptop = "bench-test laptop to pi %d" % time.time(), "bench-test pi to laptop %d" % time.time()

        pi_read = subprocess.Popen(
            SSH + [self.pi, "sudo bench serial read --timeout 10"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        time.sleep(3)
        self.laptop_log("writing a line to %s for the serial test" % tty)
        self.on_laptop("printf '%%s\\n' %s | sudo tee %s > /dev/null" % (shlex.quote(to_pi), tty))
        out, _ = pi_read.communicate(timeout=60)
        # ModemManager may write AT commands while probing the new port; only
        # the test line counts.
        got_pi = to_pi in [l.rstrip("\r") for l in out.splitlines()]

        laptop_read = subprocess.Popen(
            SSH + [self.laptop, "sudo timeout 10 head -n 1 %s" % tty], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        time.sleep(3)
        self.on_pi("sudo bench serial send %s" % shlex.quote(to_laptop))
        out2, _ = laptop_read.communicate(timeout=60)
        got_laptop = to_laptop in [l.rstrip("\r") for l in out2.splitlines()]
        problems = []
        if not got_pi:
            problems.append("bench serial read got %r, not the laptop's line" % out)
        if not got_laptop:
            problems.append("%s got %r, not the Pi's line" % (tty, out2))
        self.result(8, not problems, "; ".join(problems) if problems else "lines arrive both ways over %s and /dev/ttyGS0" % tty)

    # Test 9: laptop reboot

    def test_9(self):
        self.laptop_log("rebooting the laptop for bench test 9 (systemctl reboot)")
        self.on_laptop("sudo systemctl reboot", check=False, timeout=15)
        t0 = time.monotonic()
        while self.reachable(self.laptop, timeout=3):
            if time.monotonic() - t0 > 120:
                raise Failed("the laptop still answers SSH 120 s after systemctl reboot")
            time.sleep(2)
        while not self.reachable(self.laptop, timeout=3):
            if time.monotonic() - t0 > 600:
                raise Failed("the laptop is not back on SSH within 600 s")
            time.sleep(3)
        back = time.monotonic() - t0
        self.laptop_log("back after %.0f s; checking the bench gadget and network" % back)
        before = len(self.results)
        self.run("9 (4)", self.test_4_checks)
        self.run("9 (7)", self.test_7)
        ok = all(r[1] for r in self.results[before:])
        self.results[before:] = [("9", ok, "laptop back on SSH after %.0f s; tests 4 and 7 %s" % (back, "pass" if ok else "fail"))]
        print("test 9: %s" % ("pass" if ok else "FAIL"), flush=True)


def parse_tests(text):
    tests = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        tests.update(range(int(a), int(b or a) + 1))
    bad = tests - set(range(2, 10))
    if bad:
        raise argparse.ArgumentTypeError("this script runs tests 2 to 9: %s" % sorted(bad))
    return tests


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pi", required=True, metavar="USER@HOST", help="the Pi on Wi-Fi")
    p.add_argument("--laptop", required=True, metavar="HOST", help="the laptop the Pi is cabled to")
    p.add_argument("--laptop-log", metavar="PATH", help="append each laptop step to this file on the laptop")
    p.add_argument("--tests", type=parse_tests, default=set(range(3, 10)), help="e.g. 2-9, 3-8 or 5,7 (default 3-9)")
    args = p.parse_args()
    if "@" not in args.pi:
        p.error("--pi needs USER@HOST")
    b = Bench(args)
    b.laptop_log("start, tests %s" % ",".join(str(t) for t in sorted(args.tests)))
    steps = []
    if 2 in args.tests:
        steps.append(("2", b.test_2))
    if args.tests & {3, 4}:
        steps.append(("3/4", b.test_3_4))
    for n in (5, 6, 7, 8, 9):
        if n in args.tests:
            steps.append((str(n), getattr(b, "test_%d" % n)))
    for name, step in steps:
        b.run(name, step)
    wanted = {str(t) for t in args.tests}
    b.results = [r for r in b.results if str(r[0]) in wanted or r[0] == "3/4"]
    failed = [r for r in b.results if not r[1]]
    b.laptop_log("done: %d pass, %d fail" % (len(b.results) - len(failed), len(failed)))
    print("%d pass, %d fail" % (len(b.results) - len(failed), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
