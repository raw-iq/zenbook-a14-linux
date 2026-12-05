#!/usr/bin/env python3
"""Runs bench tests 2 to 16 and 18 of specs/PI-BENCH.md (2 and 18 with the
owner at the bench).

Run it on a machine that reaches both the Pi and the laptop over SSH with key
login and passwordless sudo on both (and sudo here, for test 11's image copy):

    python3 pi/bench-test.py --pi <user>@<pi host> --laptop <laptop host> \
        --images <second build>.img.xz <third build>.img.xz

The Pi runs the bench image and is cabled to the laptop's USB-A port. Test 3
reboots the Pi; test 9 reboots the laptop (leave it out with --tests
2-8,10-14). Tests 10 to 13 update the Pi to the two later builds given with
--images (each with its .sha256 beside it); test 11 makes a copy of the first
with bench-gadget.service disabled, in --work.

Test 2 (--tests 2-16) runs with the owner at the bench: the freshly flashed
Pi is cabled to the laptop with no supply on PWR IN; the script checks that
the laptop sees nothing, asks for the supply, checks that the Pi appears, then
waits for it on SSH. Test 15 switches the laptop's Wi-Fi off for a few
minutes and reaches the laptop through the Pi meanwhile; a timer on the
laptop switches it on again after 15 minutes whatever happens here. It reboots
the Pi at the end. Test 16 suspends the laptop twice and wakes it from the
Pi, once with a key and once with bench wake. Test 18 (--tests 18) runs after
the owner has re-flashed the card and compares the Pi's identity with the one
recorded before.
With --laptop-log, every step on the laptop is appended to that file there.
"""

import argparse
import getpass
import glob
import hashlib
import json
import os
import pty
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.request

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new"]
GADGET = "1d6b:0104"
PI_USB = "10.42.0.1"
LAPTOP_USB = "10.42.0.2"
# Test 15's download: a 100 MB file served for speed tests. Its SHA-256 is
# taken from a download on this machine, over its own network.
SHARE_URL = "https://fsn1-speed.hetzner.com/100MB.bin"
WIFI_TIMER = "bench-test-wifi-on"
BOOTROM = "0a5c:2764"  # BCM2710 Boot: the Pi with no bootable card
MIB = 1 << 20
DRIVE_A = ("bench-test-a.img", b"A", 1024)  # name, pattern seed, size in MiB
DRIVE_B = ("bench-test-b.img", b"B", 64)
WRITE_SEED = b"W"

# Run on the Pi: names the files on the boot partition that hold one of the
# stored WPA2 keys.
BOOT_KEY_SEARCH = """
import json, os
keys = [n["psk"].encode() for n in json.load(open("/etc/bench-settings/wifi.json"))["networks"]]
for d, _, names in os.walk("/boot"):
    for n in names:
        data = open(os.path.join(d, n), "rb").read()
        if any(k in data for k in keys):
            print(os.path.join(d, n))
"""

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
        self.wifi_password = None
        # Options for every SSH and SCP to the Pi: --host-key-alias checks the
        # Pi's own host key when it is reached by an address.
        self.host_key_alias = args.host_key_alias
        self.pi_opts = ["-o", "HostKeyAlias=" + args.host_key_alias] if args.host_key_alias else []
        self.slot_note = None
        self.boot_secret_checked = None
        self.images = args.images or []
        self.work = os.path.abspath(args.work)
        self.state_file = os.path.join(self.work, "state.json")
        self.pi = args.pi
        self.pi_user, _, self.pi_host = args.pi.rpartition("@")
        self.laptop = args.laptop
        self.laptop_log_file = args.laptop_log
        self.share_url = args.share_url
        # Test 15: while the laptop's Wi-Fi is off, SSH to the laptop goes
        # through the Pi and the USB link.
        self.laptop_via_pi = False
        self.results = []

    # SSH

    def ssh_base(self, host):
        if host == self.pi:
            return SSH + self.pi_opts
        if host == self.laptop and self.laptop_via_pi:
            return self.laptop_usb_ssh()
        return list(SSH)

    def laptop_usb_ssh(self):
        """SSH options that reach the laptop at its USB address through the
        Pi, checking the laptop's own host key."""
        name = [l.split(None, 1)[1] for l in subprocess.run(["ssh", "-G", self.laptop], capture_output=True, text=True,
                                                            check=True).stdout.splitlines() if l.startswith("hostname ")][0]
        proxy = " ".join(shlex.quote(a) for a in SSH + self.pi_opts + ["-W", "%h:%p", self.pi])
        return SSH + ["-o", "ProxyCommand=" + proxy, "-o", "HostKeyAlias=" + name, "-o", "HostName=" + LAPTOP_USB]

    def ssh(self, host, cmd, check=True, timeout=120):
        try:
            r = subprocess.run(self.ssh_base(host) + [host, cmd], capture_output=True,
                               text=True, timeout=timeout)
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
            SSH[:3] + ["-o", "ConnectTimeout=%d" % timeout] + self.ssh_base(host)[5:] + [host, "true"],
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

    def usb_net_interface(self):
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
        # First boot: host keys on the settings partition, /srv/bench grown; the
        # root is read-only from the start.
        while True:
            if time.monotonic() - t0 > 900:
                raise Failed("the Pi is not on SSH with the read-only root 900 s after the supply")
            if self.reachable(self.pi, timeout=3):
                if self.on_pi("findmnt -n -o FSTYPE /", check=False).stdout.strip() == "overlay":
                    break
            time.sleep(5)
        self.result(
            2,
            True,
            "no Pi on the laptop without the supply; %s after %.0f s with it; on SSH with the read-only root after %.0f s"
            % (", ".join(first), appeared, time.monotonic() - t0),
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
        problems = self.card_checks()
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
        detail = "no boot file holds %s; host keys on the settings partition; %s; " % (
            self.boot_secret_checked, self.slot_note or "slot A current, B empty") + \
            "settings partition ro, files 0600; SSH %.0f s after the reboot command; / overlay, /media/root-ro ext4 ro, " \
            "/srv/bench writable (%s), marker gone" % (
            ssh_up,
            size,
        )
        self.result(3, not problems, "; ".join(problems) if problems else detail)

    def card_checks(self):
        """Test 3's checks of the card: password, host keys, slots, settings."""
        problems = []
        # The password goes to grep on the Pi through stdin, never on a command
        # line. Without a terminal to ask on, the stored WPA2 keys are searched
        # for instead (flash.py writes only those).
        if sys.stdin.isatty():
            secret = self.wifi_password or getpass.getpass("Wi-Fi password, to check no boot file holds it (hidden): ")
            self.wifi_password = secret
            what = "the Wi-Fi password"
            r = subprocess.run(SSH + self.pi_opts + [self.pi, "sudo grep -rlF -f /dev/stdin /boot; true"], input=secret + "\n",
                               capture_output=True, text=True, timeout=60)
        else:
            what = "a stored Wi-Fi key"
            r = subprocess.run(SSH + self.pi_opts + [self.pi, "sudo python3 -"], input=BOOT_KEY_SEARCH, capture_output=True, text=True,
                               timeout=120)
        if r.stdout.split():
            problems.append("boot files hold %s: %s" % (what, r.stdout.split()))
        self.boot_secret_checked = what
        keys = self.on_pi("sudo sh -c 'ls /etc/bench-settings/ssh/ssh_host_*_key'", check=False).stdout.split()
        if len(keys) < 1:
            problems.append("no SSH host keys on the settings partition")
        status = self.update_status()
        if status.get("last update", "none") != "none":
            # Slot A current and B empty hold for a new card only.
            self.slot_note = "slots not checked: an update has run since flashing (current %s)" % status.get("current slot")
        elif status.get("current slot") != "a" or status.get("slot b") != "empty":
            problems.append("slots: current %s, slot b %s; expected a and empty" % (status.get("current slot"), status.get("slot b")))
        opts = self.on_pi("findmnt -n -o OPTIONS /etc/bench-settings", check=False).stdout.strip()
        if not opts.startswith("ro"):
            problems.append("the settings partition is mounted %r, not read-only" % opts)
        modes = self.on_pi("sudo find /etc/bench-settings -type f ! -path '*/lost+found/*' -printf '%m %p\\n'").stdout.split("\n")
        wrong = [m for m in modes if m.strip() and not m.startswith("600 ")]
        if wrong:
            problems.append("settings files not mode 0600: %s" % wrong)
        return problems

    def update_status(self):
        out = self.on_pi("bench update status", check=False).stdout
        return dict(l.split(": ", 1) for l in out.splitlines() if ": " in l)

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
        # /proc/bus/input/devices: the gadget's input device by vendor and
        # product (udev names no by-id link for it on every host).
        devices = self.on_laptop("cat /proc/bus/input/devices").stdout.split("\n\n")
        events = [re.search(r"\bevent\d+\b", d).group(0) for d in devices
                  if "Vendor=1d6b Product=0104" in d and re.search(r"Handlers=.*\bkbd\b.*\bevent\d+", d)]
        if len(events) != 1:
            raise Failed("expected one A14 bench keyboard in /proc/bus/input/devices on the laptop, found %r" % events)
        dev = "/dev/input/" + events[0]
        self.laptop_log("evtest --grab on %s (A14 bench keyboard) for the bench keyboard test" % dev)
        proc = subprocess.Popen(
            SSH + [self.laptop, "sudo timeout 25 evtest --grab " + dev],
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
            "python3 -c %s %s 1 | sudo dd of=%s bs=1M seek=1 count=1 iflag=fullblock oflag=direct conv=fsync status=none"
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
        iface = self.usb_net_interface()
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
            + ["-J", self.laptop, "-o", "HostKeyAlias=" + (self.host_key_alias or self.pi_host), "%s@10.42.0.1" % self.pi_user, "findmnt -n -o FSTYPE /"],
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
            SSH + self.pi_opts + [self.pi, "sudo bench serial read --timeout 10"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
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

    # Tests 10 to 14: updates

    def identity(self):
        show = self.on_pi("sudo bench settings show").stdout
        return {
            "host key": self.on_pi("ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub").stdout.split()[1],
            "hostname": self.on_pi("hostname").stdout.strip(),
            "user": self.on_pi("id -un").stdout.strip(),
            "wifi": sorted(l.split(": ", 1)[1] for l in show.splitlines() if l.startswith("wifi network: ")),
        }

    def save_state(self, **kw):
        state = self.load_state()
        state.update(kw)
        os.makedirs(self.work, exist_ok=True)
        with open(self.state_file, "w") as f:
            json.dump(state, f, indent=2)

    def load_state(self):
        try:
            with open(self.state_file) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def drives(self):
        return self.on_pi("sudo sh -c 'cd /srv/bench/drives && sha256sum * 2>/dev/null; bench drive status'").stdout

    def scp_image(self, image):
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes"] + self.pi_opts + [image, image + ".sha256", "%s:/srv/bench/update/" % self.pi],
                       check=True, timeout=1800)
        return "/srv/bench/update/" + os.path.basename(image)

    def update(self, image, before_try=None, limit=600):
        """install, an optional command on the Pi, try; then wait until the
        update is committed or abandoned. Returns (seconds from try, status)."""
        remote = self.scp_image(image)
        self.on_pi("sudo bench update install %s" % shlex.quote(remote), timeout=1800)
        if before_try:
            self.on_pi(before_try)
        self.on_pi("sudo bench update try", check=False, timeout=20)
        t0 = time.monotonic()
        while self.reachable(self.pi, timeout=3):
            if time.monotonic() - t0 > 60:
                raise Failed("the Pi still answers SSH 60 s after bench update try")
            time.sleep(1)
        down = time.monotonic() - t0
        seen = None
        while time.monotonic() - t0 < limit:
            if self.reachable(self.pi, timeout=3):
                if seen is None:
                    seen = time.monotonic() - t0
                    print("  update: Pi down %.0f s after try, on SSH again at %.0f s" % (down, seen), flush=True)
                # Committed: the Pi stays in the boot it tried (tryboot stays
                # yes); abandoned: it is back in the old slot. Either way
                # nothing is pending any more.
                status = self.update_status()
                # The state is on /srv/bench, and the check runs after SSH is
                # up: settled once this boot's check has exited.
                done = self.on_pi("findmnt -n /srv/bench > /dev/null && systemctl show -P "
                                  "ExecMainExitTimestampMonotonic bench-update-check.service", check=False).stdout.strip()
                if status.get("pending") == "none" and done not in ("", "0"):
                    return time.monotonic() - t0, status
            time.sleep(5)
        raise Failed("no committed or abandoned update %d s after bench update try" % limit)

    @staticmethod
    def build_name(image):
        return os.path.basename(image)[: -len(".img.xz")]

    def need_images(self):
        if len(self.images) != 2:
            raise Failed("--images needs two later builds of the branch (the second and the third)")

    def test_10(self):
        self.need_images()
        before = self.identity()
        self.on_pi("sudo dd if=/dev/urandom of=/srv/bench/drives/bench-test-keep.img bs=1M count=16 status=none"
                   " && sudo bench drive load bench-test-keep.img")
        self.save_state(identity=before, drives=self.drives())
        start = self.update_status().get("current slot")
        secs, status = self.update(self.images[0])
        new = bench_other(start)
        problems = []
        if status.get("current slot") != new or not status.get("slot %s" % new, "").startswith(self.build_name(self.images[0])):
            problems.append("status after the update: %s" % status)
        if "committed" not in status.get("last update", ""):
            problems.append("last update: %s" % status.get("last update"))
        after = self.identity()
        if after != before:
            problems.append("identity changed: %s -> %s" % (before, after))
        t0 = time.monotonic()
        while not self.gadget_present() and time.monotonic() - t0 < 60:
            time.sleep(1)
        if not self.gadget_present():
            problems.append("the laptop does not see the gadget after the update")
        self.result(10, not problems, "; ".join(problems) if problems else
                    "slot %s current with %s; committed %.0f s after try; host key %s, host name, user and Wi-Fi unchanged; "
                    "gadget back on the laptop" % (new, status.get("slot %s" % new), secs, after["host key"]))

    def no_gadget_copy(self, image):
        """A copy of image with bench-gadget.service disabled, made here."""
        os.makedirs(self.work, exist_ok=True)
        raw = os.path.join(self.work, "no-gadget.img")
        out = os.path.join(self.work, self.build_name(image) + "-no-gadget.img.xz")
        with open(raw, "wb") as f:
            subprocess.run(["xz", "-dc", image], stdout=f, check=True)
        table = json.loads(subprocess.run(["sfdisk", "-J", raw], capture_output=True, text=True, check=True).stdout)
        parts = {int(re.search(r"(\d+)$", p["node"]).group(1)): p for p in table["partitiontable"]["partitions"]}
        mnt = os.path.join(self.work, "mnt")
        os.makedirs(mnt, exist_ok=True)
        for n, edit in ((5, "rm -f %s/etc/systemd/system/sysinit.target.wants/bench-gadget.service"),
                        (1, "sed -i 's/$/+no-gadget/' %s/a/bench-version")):
            p = parts[n]
            subprocess.run(["sudo", "mount", "-o", "loop,offset=%d,sizelimit=%d" % (p["start"] * 512, p["size"] * 512), raw, mnt], check=True)
            try:
                subprocess.run(["sudo", "sh", "-c", edit % shlex.quote(mnt)], check=True)
            finally:
                # A desktop may probe a new mount for a moment.
                for _ in range(10):
                    if subprocess.run(["sudo", "umount", mnt], capture_output=True).returncode == 0:
                        break
                    time.sleep(1)
                else:
                    raise Failed("cannot unmount %s" % mnt)
        with open(out, "wb") as f:
            subprocess.run(["xz", "-T0", "-1", "-c", raw], stdout=f, check=True)
        os.remove(raw)
        digest = subprocess.run(["sha256sum", os.path.basename(out)], cwd=self.work, capture_output=True, text=True, check=True).stdout
        with open(out + ".sha256", "w") as f:
            f.write(digest)
        return out

    def test_11(self):
        self.need_images()
        start = self.update_status().get("current slot")
        image = self.no_gadget_copy(self.images[0])
        secs, status = self.update(image, limit=600)
        last = status.get("last update", "")
        problems = []
        if status.get("current slot") != start:
            problems.append("current slot %s, not the old slot %s" % (status.get("current slot"), start))
        if "failed" not in last or "gadget" not in last:
            problems.append("last update: %s" % last)
        if secs > 300:
            problems.append("back in the old slot after %.0f s, over 5 minutes" % secs)
        self.result(11, not problems, "; ".join(problems) if problems else
                    "back in slot %s %.0f s after try; %s" % (start, secs, last))

    def test_12(self):
        self.need_images()
        start = self.update_status().get("current slot")
        new = bench_other(start)
        # bench update install names the slot's own root; the test then points
        # the new slot's cmdline.txt at a partition that does not exist.
        edit = "sudo sed -i -E 's/root=PARTUUID=([0-9a-f]{8})-0[56]/root=PARTUUID=\\1-09/' /boot/%s/cmdline.txt" % new
        secs, status = self.update(self.images[0], before_try=edit, limit=600)
        last = status.get("last update", "")
        problems = []
        if status.get("current slot") != start:
            problems.append("current slot %s, not the old slot %s" % (status.get("current slot"), start))
        if "did not finish booting" not in last:
            problems.append("last update does not record the reset: %s" % last)
        if secs > 240:
            problems.append("back in the old slot after %.0f s, over 4 minutes" % secs)
        self.result(12, not problems, "; ".join(problems) if problems else
                    "no root for slot %s: back in slot %s %.0f s after try; %s" % (new, start, secs, last))

    def ssh_key_login(self, key):
        return subprocess.run(["ssh", "-i", key, "-o", "IdentitiesOnly=yes"] + SSH[1:] + self.pi_opts + [self.pi, "true"],
                              capture_output=True, timeout=60).returncode == 0

    def wifi_add_on_pty(self, ssid, password):
        """bench settings wifi add over ssh -t, answering the hidden prompt."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execvp("ssh", ["ssh", "-tt"] + SSH[1:] + self.pi_opts + [self.pi, "sudo bench settings wifi add %s" % shlex.quote(ssid)])
        out = b""
        deadline = time.monotonic() + 60
        sent = False
        while time.monotonic() < deadline:
            try:
                chunk = os.read(fd, 1024)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            if not sent and b"password" in out.lower():
                os.write(fd, (password + "\n").encode())
                sent = True
        _, code = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(code), out.decode(errors="replace")

    def test_13(self):
        self.need_images()
        problems = []
        key = os.path.join(self.work, "bench-test-key")
        os.makedirs(self.work, exist_ok=True)
        for f in (key, key + ".pub"):
            if os.path.exists(f):
                os.remove(f)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "bench-test", "-f", key], check=True)
        with open(key + ".pub") as f:
            pub = f.read().strip()
        fp = subprocess.run(["ssh-keygen", "-lf", key + ".pub"], capture_output=True, text=True, check=True).stdout.split()[1]
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes"] + self.pi_opts + [key + ".pub", "%s:bench-test-key.pub" % self.pi],
                       check=True)
        self.on_pi("sudo bench settings key add bench-test-key.pub")
        if not self.ssh_key_login(key):
            problems.append("the added key does not log in")
        test_net = "bench-test-%d" % (time.time() % 100000)
        code, out = self.wifi_add_on_pty(test_net, "bench-test-%d" % time.time())
        if code:
            problems.append("bench settings wifi add exit %d: %s" % (code, out.strip()))
        if test_net not in self.on_pi("sudo wpa_cli -i wlan0 list_networks").stdout:
            problems.append("wpa_cli list_networks does not show %s" % test_net)
        start = self.update_status().get("current slot")
        secs, status = self.update(self.images[1])
        new = bench_other(start)
        if status.get("current slot") != new or "committed" not in status.get("last update", ""):
            problems.append("update to %s: %s" % (self.build_name(self.images[1]), status))
        if not self.ssh_key_login(key):
            problems.append("the added key does not log in after the update")
        show = self.on_pi("sudo bench settings show").stdout
        if fp not in show or ("wifi network: " + test_net) not in show:
            problems.append("the added key or network is gone after the update")
        in_use = re.search(r"^ssid=(.*)$", self.on_pi("sudo wpa_cli -i wlan0 status").stdout, re.M)
        if not in_use or self.on_pi("sudo bench settings wifi remove %s" % shlex.quote(in_use.group(1)), check=False).returncode == 0:
            problems.append("removing the network in use was not refused")
        self.on_pi("sudo bench settings wifi remove %s" % shlex.quote(test_net))
        self.on_pi("sudo bench settings key remove %s" % fp)
        own = [l.split()[2] for l in self.on_pi("sudo bench settings show").stdout.splitlines() if l.startswith("ssh key: ")]
        r = self.on_pi("sudo bench settings key remove %s" % own[0], check=False) if len(own) == 1 else None
        if r is None or r.returncode == 0:
            problems.append("removing the last key was not refused (keys: %s)" % own)
        self.result(13, not problems, "; ".join(problems) if problems else
                    "key and network %s added without a reboot and kept across the update to slot %s (%.0f s); "
                    "removing the network in use and the last key refused; test key and network removed" % (test_net, new, secs))

    def test_14(self):
        before = self.load_state().get("drives")
        if before is None:
            raise Failed("no record from test 10 of the drives before the updates")
        after = self.drives()
        self.on_pi("sudo bench drive eject && sudo rm -f /srv/bench/drives/bench-test-keep.img")
        self.result(14, after == before, "drives and the loaded file unchanged across tests 10 to 13" if after == before
                    else "drives changed: %r -> %r" % (before, after))

    # Test 15: network sharing

    def routes(self):
        return sorted(self.on_laptop("ip -4 route show").stdout.strip().splitlines())

    def wait_laptop(self, what, cond, timeout=90):
        t0 = time.monotonic()
        while True:
            try:
                if cond():
                    return time.monotonic() - t0
            except Failed:
                pass
            if time.monotonic() - t0 > timeout:
                raise Failed("%s: not within %d s" % (what, timeout))
            time.sleep(2)

    def renew_lease(self, conn):
        """Activates the laptop's USB connection again, so it asks for a new
        lease. systemd-run keeps it going if the SSH session over that link
        drops meanwhile."""
        self.laptop_log("renewing the DHCP lease on the bench USB link (nmcli connection up)")
        self.on_laptop("sudo systemd-run --collect --quiet --unit=bench-test-renew-%d nmcli connection up %s"
                       % (time.time(), shlex.quote(conn)), timeout=60)

    def share_url_sha256(self):
        h = hashlib.sha256()
        with urllib.request.urlopen(self.share_url, timeout=60) as r:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def wifi_restore(self):
        """Wi-Fi on, through the Pi or by the direct way, whatever state the
        test left; then the dead man's timer is not needed any more. The
        direct way works again only once the Wi-Fi has reconnected."""
        for via in (True, False):
            self.laptop_via_pi = via
            if self.on_laptop("sudo nmcli radio wifi on && sudo systemctl stop %s.timer" % WIFI_TIMER,
                              check=False, timeout=60).returncode == 0:
                break
        self.laptop_via_pi = False

    def test_15(self):
        iface = self.usb_net_interface()
        conn = self.on_laptop("nmcli -g GENERAL.CONNECTION device show %s" % iface).stdout.strip()
        if not conn:
            raise Failed("no NetworkManager connection on %s" % iface)
        wifi = [l.split(":")[0] for l in self.on_laptop("nmcli -t -f DEVICE,TYPE,STATE device").stdout.splitlines()
                if l.split(":")[1:3] == ["wifi", "connected"]]
        if len(wifi) != 1:
            raise Failed("expected one connected Wi-Fi device on the laptop, found %r" % wifi)
        before = self.routes()
        if any(" dev %s" % iface in r and r.startswith("default") for r in before):
            raise Failed("the laptop already has a default route through the Pi: %s" % before)
        want = self.share_url_sha256()
        problems = []
        details = []
        self.laptop_log("bench test 15: Wi-Fi off for the network sharing test; timer %s switches it on after 15 min"
                        % WIFI_TIMER)
        self.on_laptop("sudo systemctl stop %s.timer %s.service 2>/dev/null; sudo systemctl reset-failed %s.timer "
                       "%s.service 2>/dev/null; sudo systemd-run --quiet --unit=%s --on-active=15min nmcli radio wifi on"
                       % ((WIFI_TIMER,) * 5))
        try:
            out = self.on_pi("sudo bench net share on").stdout
            if "renews" not in out:
                problems.append("share on does not say that the host must renew its lease: %r" % out)
            self.laptop_via_pi = True
            if not self.reachable(self.laptop, timeout=10):
                raise Failed("no SSH to the laptop through the Pi at %s" % LAPTOP_USB)
            self.on_laptop("sudo nmcli radio wifi off")
            self.wait_laptop("the laptop's Wi-Fi off", lambda: not any(
                r.startswith("default") and " dev %s " % wifi[0] in r + " " for r in self.routes()), 60)
            self.renew_lease(conn)
            secs = self.wait_laptop("default route via %s on %s" % (PI_USB, iface), lambda: any(
                r.startswith("default via %s dev %s " % (PI_USB, iface)) for r in self.routes()))
            dns = self.wait_laptop("DNS server %s on %s" % (PI_USB, iface), lambda: PI_USB in self.on_laptop(
                "resolvectl dns %s" % iface).stdout, 30)
            details.append("lease renewed: default via %s and DNS %s after %.0f s" % (PI_USB, PI_USB, secs + dns))
            self.laptop_log("downloading %s through the Pi" % self.share_url)
            out = self.on_laptop("s=$(date +%%s.%%N); h=$(wget -q -O - %s | sha256sum | cut -d' ' -f1); "
                                 "e=$(date +%%s.%%N); echo \"$h $s $e\"" % shlex.quote(self.share_url), timeout=900).stdout.split()
            if out[0] != want:
                problems.append("the download through the Pi has SHA-256 %s, not %s" % (out[0], want))
            else:
                details.append("100 MB downloaded through the Pi in %.0f s, SHA-256 matches" % (float(out[2]) - float(out[1])))
            self.on_pi("sudo bench net share off")
            self.renew_lease(conn)
            self.wait_laptop("no route through the Pi", lambda: not any(
                " via %s " % PI_USB in r + " " for r in self.routes()), 90)
            if PI_USB in self.on_laptop("resolvectl dns %s" % iface).stdout:
                problems.append("DNS %s still on %s with sharing off" % (PI_USB, iface))
            details.append("sharing off: no route through the Pi after the renewal")
        finally:
            self.on_pi("sudo bench net share off", check=False)
            self.wifi_restore()
        try:
            self.wait_laptop("the laptop's routes as before the test", lambda: self.routes() == before, 90)
            self.laptop_log("bench test 15: Wi-Fi on again, timer %s stopped" % WIFI_TIMER)
            details.append("Wi-Fi on: routes as before")
        except Failed as e:
            problems.append("%s (before %s, now %s)" % (e, before, self.routes()))
        # Sharing on, then a reboot of the Pi: it comes back off.
        self.on_pi("sudo bench net share on")
        self.on_pi("sudo systemctl reboot", check=False, timeout=15)
        t0 = time.monotonic()
        while self.reachable(self.pi, timeout=3) and time.monotonic() - t0 < 60:
            time.sleep(1)
        while not self.reachable(self.pi, timeout=3):
            if time.monotonic() - t0 > 300:
                raise Failed("the Pi is not back on SSH within 300 s of the reboot")
            time.sleep(2)
        state = self.on_pi("sudo bench net share status").stdout.strip()
        line = [l for l in self.on_pi("bench status").stdout.splitlines() if l.startswith("sharing:")]
        if state != "sharing: off" or line != ["sharing: off"]:
            problems.append("after a reboot of the Pi: %r, bench status %r" % (state, line))
        else:
            details.append("after a reboot of the Pi (shared before it) sharing is off")
        try:
            self.wait_laptop("the laptop's routes as before after the Pi's reboot", lambda: self.routes() == before, 120)
        except Failed as e:
            problems.append("%s (now %s)" % (e, self.routes()))
        self.result(15, not problems, "; ".join(problems) if problems else "; ".join(details))

    # Test 16: remote wakeup

    def host_state(self):
        lines = [l for l in self.on_pi("bench status").stdout.splitlines() if l.startswith("host: ")]
        return lines[0].split(": ", 1)[1] if lines else "?"

    def gadget_wakeup(self):
        """The laptop's power/wakeup for the gadget's USB device."""
        return self.on_laptop(
            "for d in /sys/bus/usb/devices/*; do "
            '[ "$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)" = %s ] && cat "$d/power/wakeup"; '
            "done; true" % GADGET
        ).stdout.split()

    def sleep_and_wake(self, wake_cmd):
        """Suspends the laptop, waits for the Pi to see the bus suspended,
        runs wake_cmd on the Pi and waits for the laptop on SSH. Returns a
        description; raises Failed."""
        boot_id = self.on_laptop("cat /proc/sys/kernel/random/boot_id").stdout.strip()
        since = self.on_laptop("date +%s").stdout.strip()
        self.laptop_log("bench test 16: suspending the laptop (systemctl suspend), to wake it with '%s'" % wake_cmd)
        # systemd-run, so the SSH session returns before the laptop sleeps
        self.on_laptop("sudo systemd-run --on-active=3 --unit=bench-test-suspend-%s systemctl suspend" % since)
        t0 = time.monotonic()
        while self.host_state() != "suspended":
            if time.monotonic() - t0 > 120:
                raise Failed("bench status does not show the host suspended within 120 s of systemctl suspend "
                             "(host: %s)" % self.host_state())
            time.sleep(2)
        if self.reachable(self.laptop, timeout=3):
            raise Failed("the laptop still answers SSH while the Pi sees the bus suspended")
        asleep = time.monotonic() - t0
        r = self.on_pi("sudo " + wake_cmd, check=False, timeout=60)
        if r.returncode != 0:
            raise Failed("%s: exit %d: %s" % (wake_cmd, r.returncode, (r.stderr or r.stdout).strip()))
        t1 = time.monotonic()
        while not self.reachable(self.laptop, timeout=3):
            if time.monotonic() - t1 > 60:
                raise Failed("%s exited 0 (%s) but the laptop does not answer SSH within 60 s"
                             % (wake_cmd, r.stdout.strip()))
            time.sleep(1)
        awake = time.monotonic() - t1
        self.laptop_log("bench test 16: awake %.0f s after '%s'" % (awake, wake_cmd))
        if self.on_laptop("cat /proc/sys/kernel/random/boot_id").stdout.strip() != boot_id:
            raise Failed("the laptop rebooted instead of resuming")
        journal = self.on_laptop("sudo journalctl -k --since @%s -o cat | grep -E 'PM: suspend (entry|exit)'; true"
                                 % since).stdout.split("\n")
        if not any("PM: suspend exit" in l for l in journal):
            raise Failed("no 'PM: suspend exit' in the laptop's kernel log since the suspend")
        return "asleep (bus suspended) after %.0f s, '%s' woke it, SSH after %.0f s" % (asleep, wake_cmd, awake)

    def test_16(self):
        lsusb = self.on_laptop("sudo lsusb -v -d %s 2>/dev/null" % GADGET, check=False).stdout
        attributes = [l.strip() for l in lsusb.splitlines() if l.strip() in ("Self Powered", "Remote Wakeup")]
        if "Remote Wakeup" not in attributes:
            raise Failed("the laptop's lsusb -v shows no Remote Wakeup in the gadget's configuration (%s)" % attributes)
        wakeup = self.gadget_wakeup()
        if wakeup != ["enabled"]:
            raise Failed("the gadget's power/wakeup on the laptop reads %s, not enabled" % wakeup)
        details = ["lsusb: %s; power/wakeup enabled" % ", ".join(attributes)]
        details.append(self.sleep_and_wake("bench key shift"))
        details.append(self.sleep_and_wake("bench wake"))
        r = self.on_pi("sudo bench wake", check=False)
        if r.returncode != 0 or r.stdout.strip() != "the host is awake":
            raise Failed("bench wake with the laptop awake: exit %d, %r" % (r.returncode, (r.stdout + r.stderr).strip()))
        details.append("awake: bench wake exits 0 (%s)" % r.stdout.strip())
        self.result(16, True, "; ".join(details))

    # Test 18: after a re-flash

    def test_18(self):
        before = self.load_state().get("identity")
        if before is None:
            raise Failed("no identity recorded before the re-flash (run the tests up to 16 first)")
        now = self.identity()
        status = self.update_status()
        ok = now == before
        self.result(18, ok, "after the re-flash: host key %s, host name %s, user %s, Wi-Fi %s as before; slot %s current"
                    % (now["host key"], now["hostname"], now["user"], ", ".join(now["wifi"]), status.get("current slot"))
                    if ok else "changed by the re-flash: %s -> %s" % (before, now))



def bench_other(slot):
    return {"a": "b", "b": "a"}.get(slot, "?")


def parse_tests(text):
    tests = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        tests.update(range(int(a), int(b or a) + 1))
    bad = tests - set(range(2, 17)) - {18}
    if bad:
        raise argparse.ArgumentTypeError("this script runs tests 2 to 16 and 18: %s" % sorted(bad))
    return tests


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pi", required=True, metavar="USER@HOST", help="the Pi on Wi-Fi")
    p.add_argument("--laptop", required=True, metavar="HOST", help="the laptop the Pi is cabled to")
    p.add_argument("--laptop-log", metavar="PATH", help="append each laptop step to this file on the laptop")
    p.add_argument("--tests", type=parse_tests, default=set(range(3, 17)), help="e.g. 2-16, 3-8 or 18 (default 3-16)")
    p.add_argument("--images", nargs=2, metavar="IMG", help="two later builds (.img.xz with .sha256) for tests 10 to 13")
    p.add_argument("--share-url", default=SHARE_URL, help="test 15's 100 MB download (default %(default)s)")
    p.add_argument("--work", default="bench-test-work", help="directory for test state and image copies")
    p.add_argument("--host-key-alias", metavar="NAME",
                   help="check the Pi's host key as NAME's (when --pi gives an address, e.g. a14-bench.local)")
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
    for n in (5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 18):
        if n in args.tests:
            steps.append((str(n), getattr(b, "test_%d" % n)))
    for name, step in steps:
        b.run(name, step)
    wanted = {str(t) for t in args.tests}
    b.results = [r for r in b.results if str(r[0]) in wanted or r[0] == "3/4"]
    failed = [r for r in b.results if not r[1]]
    if not failed and 18 not in args.tests and b.reachable(b.pi):
        try:
            b.save_state(identity=b.identity())
        except Failed:
            pass
    b.laptop_log("done: %d pass, %d fail" % (len(b.results) - len(failed), len(failed)))
    print("%d pass, %d fail" % (len(b.results) - len(failed), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
