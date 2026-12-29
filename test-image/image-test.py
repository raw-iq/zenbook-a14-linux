#!/usr/bin/env python3
"""Runs the hardware checks and freeze watches of the Zenbook A14 test image, from the Pi bench.

Runs on the Pi as root, from a copy of this repository under /srv/bench. The laptop boots the
test image from the bench drive; this program runs the steps in it over SSH, keeps the kernel log
and the heartbeat, and goes on after a freeze and a power cycle.

Commands:
  prepare --image FILE [--firmware DIR]     make the drive file from a built image
  start [--only NAMES] [--boots N] [--light MIN] [--idle MIN]
                                            boot the laptop into the image and run the steps
  resume                                    go on with the run in progress (the systemd unit)
  status                                    the steps, their results and the step in progress
  report [RUN]                              print a run's summary
  stop                                      end the run; the laptop goes back to its own install

DIR is a copy of the laptop's /lib/firmware/updates, as firmware/a14-firmware.py installed it.
"""

import argparse
import collections
import csv
import datetime
import hashlib
import importlib.util
import json
import lzma
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True      # no __pycache__ in the copy of the repository


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, HERE.parent / path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


bench = module("bench", "pi/bench.py")
install = module("test_install", "setup/test-install.py")
load = module("load_test", "load/load-test.py")
netconsole = module("netconsole", "tools/netconsole.py")

BASE = Path("/srv/bench/image-test")
PI_BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
IFACE = "usb0"
WLAN = "wlan0"
IMAGE = "a14-test-image.img"
LABEL = "A14 test image"            # also in files/usr/local/sbin/a14-test-rearm
LOADER = r"\EFI\BOOT\BOOTAA64.EFI"
PI, LAPTOP = netconsole.PI, install.LAPTOP
HEARTBEAT_PORT = 6671
NETCONSOLE_PORT = 6670              # not 6666, where tools/netconsole.py listens
UNIT = "a14-image-test.service"
STOP = "stop"                       # a file in the run's folder: the unit ends the run
ROOT_RO = Path("/media/root-ro")    # the running slot's root under the RAM overlay

BOOT_WAIT = 180         # seconds a reboot may take in the boots step
MAX_FAILURES = 5        # freezes and resets in one run
MAX_UNREADY = 5         # starts in a row that end before the image is ready
READY_FOR = 600         # seconds a start that answers may take to get ready
LINK_FOR = 10           # seconds a link lasts at least that counts as a start without heartbeats
REBOOT_GAP = 100        # seconds of a reboot that the new kernel's uptime may lack
SEND_FOR = 180          # seconds start waits for the unit to send the laptop to the image
LEAVE_FOR = 600         # seconds stop waits for the laptop
MAX_OWN = 3             # times the laptop is sent back from its own install
MAX_TRIES = 3           # times a step begins in one boot
SILENCE = 15            # seconds without a heartbeat before the laptop counts as gone
WATCHDOG_REACH = 60     # seconds from the last pet to a reset by the watchdog
RESET_GAP = 10          # seconds between the last heartbeat and a reset with no freeze before it
MAGIC_EVERY = 10
MAGIC_FOR = 300
USB_WAKE_FOR = 60
SLEEP_FOR = 20          # seconds the laptop sleeps before it is woken
WIFI_SECONDS, WIFI_MBIT = 10, 20
CLOCK_SLACK = 5
PLATFORM_SUSPENDS = 6
ENDED = re.compile(r"a14-heartbeat: the program ended: (.*)")
CHARGE = "/sys/class/power_supply/qcom-battmgr-bat/charge_control_{}_threshold"
SCREEN = "timeout 5 sh -c 'cat > /dev/tty1'"
NO_WIFI = "the Pi has no Wi-Fi settings for the network it is on"
GPU_SCENES = ("vertex", "texture", "shading")   # 10 s each
GPU_FAULT = re.compile(r"gpu fault|hangcheck|gmu.*(error|timeout|fault)|\*ERROR\*.*(gpu|gmu|ring)|"
                       r"recover_worker|offending task", re.I)

STEPS = ("boot", "log", "wifi", "audio", "cameras", "gpu", "clock", "suspend", "usb-wake",
         "boots", "light", "idle")


class Failure(Exception):
    """The command cannot go on; the message is the reason."""


class Problem(Exception):
    """The step fails; the message is the reason."""


class Lost(Exception):
    """The laptop does not answer any more, or one of its CPUs is stuck."""


class NoWake(Exception):
    """The laptop did not come back from a suspend."""


def say(*parts):
    print(*parts, flush=True)


def utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_atomic(path, text, mode=0o644):
    bench.write_atomic(str(path), text, mode)


# The drive file

def cpio(entries):
    """A newc archive of (path, mode, data) entries, in the order given, with its trailer."""
    out = bytearray()
    for number, (path, mode, data) in enumerate(entries + [("TRAILER!!!", 0, b"")], 1):
        name = path.encode() + b"\0"
        links = 2 if mode & 0o170000 == 0o040000 else 1
        fields = (number, mode, 0, 0, links, 0, len(data), 0, 0, 0, 0, len(name), 0)
        out += b"070701" + b"".join(b"%08X" % f for f in fields) + name
        out += bytes(-len(out) % 4) + data
        out += bytes(-len(out) % 4)
    return bytes(out)


def with_parents(files):
    """cpio entries for {path: (mode, data)}, each directory before what it holds."""
    entries, made = [], set()
    for path, (mode, data) in sorted(files.items()):
        parents = path.split("/")[:-1]
        for depth in range(1, len(parents) + 1):
            folder = "/".join(parents[:depth])
            if folder not in made:
                made.add(folder)
                entries.append((folder, 0o040700 if folder in ("root", "root/.ssh") else 0o040755,
                                b""))
        entries.append((path, 0o100000 | mode, data))
    return entries


def run_archive(authorized, host_key, host_pub, settings):
    """run.cpio: who may log in, the image's host key for this run and the settings of its
    services."""
    return cpio(with_parents({
        "root/.ssh/authorized_keys": (0o600, authorized.encode()),
        "etc/ssh/ssh_host_ed25519_key": (0o600, host_key.encode()),
        "etc/ssh/ssh_host_ed25519_key.pub": (0o644, host_pub.encode()),
        "etc/a14-run.json": (0o600, json.dumps(settings).encode())}))


def firmware_files(folder):
    """{path in the image: (mode, data)} of the ASUS firmware in a copy of /lib/firmware/updates,
    each file checked against a14-firmware.py's manifest."""
    folder = Path(folder)
    try:
        listed = json.loads((folder / "a14-firmware.json").read_text())["files"]
    except (OSError, ValueError, KeyError) as error:
        raise Failure(f"{folder} holds no a14-firmware.json of a14-firmware.py: {error}")
    files = {}
    for item in listed:
        relative = item["path"].split("/firmware/updates/", 1)[-1]
        if relative.startswith("/") or ".." in relative.split("/"):
            raise Failure(f"{folder}/a14-firmware.json lists {item['path']}, which is not under "
                          f"/lib/firmware/updates")
        try:
            data = (folder / relative).read_bytes()
        except OSError as error:
            raise Failure(f"cannot read the firmware file: {error}")
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise Failure(f"{folder / relative} differs from a14-firmware.json")
        files["usr/lib/firmware/updates/" + relative] = (0o644, data)
    return files


def copy_image(source, target):
    """Copy an image (.img or .img.xz) block by block; returns its SHA-256."""
    digest = hashlib.sha256()
    opened = lzma.open(source) if str(source).endswith(".xz") else open(source, "rb")
    with opened as stream, open(target, "wb") as out:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
            out.write(block)
        out.flush()
        os.fsync(out.fileno())
    return digest.hexdigest()


def partition_offset(image):
    """The byte offset of the first partition, from the GPT."""
    with open(image, "rb") as stream:
        stream.seek(512)
        header = stream.read(92)
        if header[:8] != b"EFI PART":
            raise Failure(f"{image} has no GPT")
        stream.seek(int.from_bytes(header[72:80], "little") * 512)
        return int.from_bytes(stream.read(128)[32:40], "little") * 512


def put_archives(image, archives):
    """Replace files on the image's FAT file system."""
    mount = image.with_name("mnt")
    mount.mkdir(exist_ok=True)
    subprocess.run(["mount", "-o", f"loop,offset={partition_offset(image)}", image, mount],
                   check=True)
    try:
        for name, data in archives.items():
            if not (mount / name).is_file():
                raise Failure(f"{image} is not a test image: it has no {name}")
            (mount / name).write_bytes(data)
    finally:
        subprocess.run(["umount", mount], check=True)
        mount.rmdir()


def new_host_key(base):
    key = base / "host_key"
    for path in (key, key.with_suffix(".pub")):
        path.unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "a14-test-image", "-f",
                    key], check=True)
    public = key.with_suffix(".pub").read_text()
    write_atomic(base / "known_hosts", f"{LAPTOP} {public}")
    return key.read_text(), public


def cmd_prepare(args):
    if run_in_progress(args.dir):
        raise Failure("a run is in progress; stop it first")
    args.dir.mkdir(parents=True, exist_ok=True)
    source = Path(args.image)
    if source.with_name(source.name + ".sha256").is_file():
        bench.check_sha256(str(source))
        say(f"{source.name} matches its .sha256")
    firmware = with_parents(firmware_files(args.firmware)) if args.firmware else None
    install.ensure_pi_key()
    host_key, host_pub = new_host_key(args.dir)
    settings = {"pi": PI, "pi_mac": Path(f"/sys/class/net/{args.iface}/address").read_text().strip(),
                "netconsole_port": NETCONSOLE_PORT}
    if args.hold_cpu is not None:
        settings["hold_cpu"] = args.hold_cpu
    archives = {"run.cpio": run_archive(install.PI_KEY.with_suffix(".pub").read_text(), host_key,
                                        host_pub, settings)}
    if firmware:
        archives["firmware.cpio"] = cpio(firmware)
    target, new = args.dir / IMAGE, args.dir / (IMAGE + ".new")
    for path in (target, args.dir / "prepared.json"):
        path.unlink(missing_ok=True)
    built = copy_image(source, new)
    put_archives(new, archives)
    new.rename(target)
    prepared = {"image": source.name, "image_sha256": built,
                "prepared_sha256": install.sha256_file(target), "firmware": bool(firmware)}
    write_atomic(args.dir / "prepared.json", json.dumps(prepared, indent=1) + "\n")
    say(f"prepared {target}")
    say(f"  built image     {built}")
    say(f"  prepared copy   {prepared['prepared_sha256']}")
    say(f"  ASUS firmware   {len(firmware) if firmware else 'none'}"
        + (" files and folders" if firmware else ": no sound and no battery readings"))
    return 0


# What the laptop sends

BEATS = ("pi_time", "pi_uptime", "boot", "seq", "uptime", "oldest_note", "notes", "stuck",
         "watchdog", "charger", "battery", "power_w", "temp_c", "pi_boot")


class Receiver:
    """The heartbeat and the kernel log as they arrive, in a thread. Facts of each boot are kept
    with the Pi's monotonic time, because its clock can be wrong until its network is up."""

    def __init__(self, folder, iface, clock=time.monotonic):
        self.folder, self.iface, self.clock = Path(folder), iface, clock
        self.boot = None                    # the boot ID of the last heartbeat
        self.boots = {}                     # {boot ID: facts}
        self.numbers = lambda boot: None    # the number of a boot in the run
        self.address = None
        self.link_since = None              # when the USB link came up
        self.link_boot = None               # the boot whose heartbeats came over it
        self.lost = []                      # starts that ended: a boot ID, or None without one
        self.lock = threading.Lock()
        self.kernel_file = open(self.folder / "kernel.log", "a", encoding="utf-8")
        self.kernel = load.NetconsoleLog(self.kernel_file)
        self.beats_file = open(self.folder / "heartbeat.csv", "a", newline="")
        self.beats = csv.writer(self.beats_file)
        if not self.beats_file.tell():
            self.beats.writerow(BEATS)
            self.beats_file.flush()

    def heartbeat(self, data, now):
        try:
            beat = json.loads(data)
            boot, ages, sensors = beat["boot"], beat["ages"], beat["sensors"]
        except (ValueError, KeyError, TypeError):
            return
        with self.lock:
            if boot not in self.boots:
                self.boots[boot] = {"first_beat": now, "first_up": beat["up"], "last_pet": None,
                                    "stuck": [], "link_down": None, "panic": False, "max_age": 0}
                self.kernel_file.write(f"{utc()} === boot {boot}\n")
                self.kernel_file.flush()
            facts = self.boots[boot]
            self.boot = boot
            facts.update(last_beat=now, link_down=None, stuck=beat["stuck"], sensors=sensors,
                         watchdog=beat["watchdog"], cpus=len(ages),
                         max_age=max(facts["max_age"], *ages.values()))
            if beat["watchdog"] == "petted":
                facts["last_pet"] = now
            if self.link_boot not in (None, boot):      # the link's end was not seen
                self.lost.append(self.link_boot)
            self.link_boot = boot
        self.beats.writerow([utc(), round(now, 1), boot, beat["seq"], beat["up"],
                             max(ages.values()), " ".join(str(a) for a in ages.values()),
                             " ".join(str(c) for c in beat["stuck"]), beat["watchdog"],
                             sensors.get("ac"), sensors.get("battery"), sensors.get("power"),
                             sensors.get("temp"), PI_BOOT])
        self.beats_file.flush()

    def kernel_data(self, data):
        for text in self.kernel.feed(data, utc()):
            if "Kernel panic - not syncing" in text and self.boot:
                self.boots[self.boot]["panic"] = True
            facts, found = self.boots.get(self.boot), ENDED.search(text)
            if found and facts and facts["link_down"] is None:      # else it is of the next start
                facts.setdefault("ended", found.group(1).strip())

    def link(self, up, now):
        """The carrier of the USB link goes away when the laptop resets its USB ports."""
        facts = self.boots.get(self.boot)
        if not up and facts and facts["link_down"] is None:
            facts["link_down"] = now
        with self.lock:
            if up:
                self.link_since = now if self.link_since is None else self.link_since
            elif self.link_since is not None:
                if self.link_boot or now - self.link_since >= LINK_FOR:
                    self.lost.append(self.link_boot)
                self.link_since = self.link_boot = None

    def take_lost(self):
        """The starts that ended since the last call."""
        with self.lock:
            lost, self.lost = self.lost, []
        return lost

    def carrier(self):
        try:
            return Path(f"/sys/class/net/{self.iface}/carrier").read_text().strip() == "1"
        except OSError:
            return False

    def tick(self):
        """The datagram that wakes the laptop's heartbeat without its own timer."""
        return json.dumps({"boot_number": self.numbers(self.boot)}).encode()

    def listen(self):
        beats, kernel = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
        beats.bind(("", HEARTBEAT_PORT))
        kernel.bind(("", NETCONSOLE_PORT))
        due = self.clock()
        while True:
            ready, _, _ = select.select([beats, kernel], [], [], max(0.0, due - self.clock()))
            now = self.clock()
            if beats in ready:
                data, self.address = beats.recvfrom(65535)
                self.heartbeat(data, now)
            if kernel in ready:
                self.kernel_data(kernel.recv(65535))
            if now >= due:
                due = now + 1
                self.link(self.carrier(), now)
                if kernel not in ready:
                    self.kernel.flush()
                if self.address:
                    try:
                        beats.sendto(self.tick(), self.address)
                    except OSError:
                        pass        # the link is down

    def start(self):
        threading.Thread(target=self.listen, daemon=True).start()

    def silent(self, boot):
        """Seconds since the last heartbeat of a boot, or None before the first."""
        facts = self.boots.get(boot)
        return None if facts is None else self.clock() - facts["last_beat"]

    def stuck(self, boot):
        return self.boots.get(boot, {}).get("stuck") or []

    def ended(self, boot):
        """Why the heartbeat program of a boot ended by itself, or None."""
        return self.boots.get(boot, {}).get("ended")

    def tail(self, boot, beats=5, lines=20):
        """The end of a boot's heartbeat and kernel log, from the files."""
        rows, kernel, inside = collections.deque(maxlen=beats), collections.deque(maxlen=lines), False
        with open(self.folder / "heartbeat.csv", newline="") as stream:
            for row in csv.reader(stream):
                if len(row) > 2 and row[2] == boot:
                    rows.append(",".join(row))
        with open(self.folder / "kernel.log", errors="replace") as stream:
            for text in stream:
                if " === boot " in text:
                    inside = text.split(" === boot ")[1].strip() == boot
                elif inside:
                    kernel.append(text.rstrip("\n"))
        return {"heartbeat": list(rows), "kernel": list(kernel)}

    def rows(self):
        """The whole lines of heartbeat.csv; the Pi can have stopped in the middle of one."""
        with open(self.folder / "heartbeat.csv", newline="") as stream:
            for row in csv.DictReader(stream, BEATS):
                if row["pi_boot"] and row["pi_boot"] != "pi_boot":
                    yield row

    def recover(self, boot):
        """The facts of a boot from the files, for a program that started after its end; None
        when they have none. Its times count only if the Pi did not restart either."""
        facts = None
        for row in self.rows():
            if row["boot"] != boot:
                continue
            now = float(row["pi_uptime"])
            facts = facts or {"last_pet": None, "link_down": None, "panic": False}
            facts.update(last_beat=now, stuck=[int(cpu) for cpu in row["stuck"].split()],
                         sensors={"ac": int(row["charger"]) if row["charger"] else None},
                         recovered="same" if row["pi_boot"] == PI_BOOT else "restarted")
            if row["watchdog"] == "petted":
                facts["last_pet"] = now
        if facts:
            kernel = self.tail(boot)["kernel"]
            facts["panic"] = any("Kernel panic - not syncing" in text for text in kernel)
            facts["ended"] = next((found.group(1).strip() for text in kernel
                                   if (found := ENDED.search(text))), None)
        return facts

    def boots_after(self, old):
        """The boot IDs in heartbeat.csv after the last line of old, in order."""
        found = []
        for row in self.rows():
            if row["boot"] == old:
                found = []
            elif row["boot"] not in found:
                found.append(row["boot"])
        return found


def how_it_ended(facts):
    """(result, cause) of a boot that ended unasked, from what the Pi received of it."""
    if not facts:
        return "reset", "not known: the program did not run on the Pi then"
    stuck, down = facts["stuck"], facts["link_down"]
    if facts["panic"]:
        return "froze", "panic"
    if facts.get("ended") and not stuck:
        return "fail", f"the heartbeat program ended: {facts['ended']}"
    if facts.get("recovered") and (down is None or (
            not stuck and down - facts["last_beat"] > RESET_GAP)):
        return "froze" if stuck else "reset", "not known: the program did not see the end"
    if not stuck and (down is None or down - facts["last_beat"] <= RESET_GAP):
        return "reset", "the heartbeat went on to the reset"
    if down is not None and facts["last_pet"] is not None and \
            down - facts["last_pet"] <= WATCHDOG_REACH:
        return "froze", "watchdog"
    return "froze", "power cycle"


# The laptop over SSH

class Laptop:
    def __init__(self, base, user=None):
        self.base, self.user = Path(base), user

    def argv(self, command):
        """SSH to the image: only a machine with the run's host key is the image."""
        return ["ssh", "-i", str(install.PI_KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
                "-o", "StrictHostKeyChecking=yes", "-o",
                f"UserKnownHostsFile={self.base / 'known_hosts'}", "-o", "LogLevel=ERROR",
                f"root@{LAPTOP}", command]

    def run(self, command, data=None, timeout=60, check=True):
        try:
            done = subprocess.run(self.argv(command), input=data, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Lost(f"no answer to {command.split()[0]} in {timeout} s")
        if done.returncode == 255:
            raise Lost(done.stderr.decode(errors="replace").strip() or "SSH failed")
        if check and done.returncode != 0:
            raise Problem(f"{command.split()[0]} failed (exit {done.returncode}): "
                          f"{done.stderr.decode(errors='replace').strip()[-300:]}")
        return done.stdout.decode(errors="replace")

    def boot_id(self):
        """The image's boot ID, or None when it does not answer."""
        try:
            return self.run("cat /proc/sys/kernel/random/boot_id", timeout=20).strip()
        except (Lost, Problem):
            return None

    def own(self, command, check=True):
        """The laptop's own install, as test-install.py reaches it."""
        return install.ssh(self.user, command, check=check, timeout=60)

    def own_answers(self):
        """Whether the laptop's own install answers. The image refuses its user."""
        try:
            return self.user is not None and self.own("true", check=False).returncode == 0
        except install.Failure:
            return False


# Boot entries: every command is run by a function that is given, in the own install or the image

def entries(run):
    """{number: label} from efibootmgr; the device path after the label's tab is left out."""
    return {number: text.split("\t")[0].strip() for number, text in
            re.findall(r"^Boot([0-9A-F]{4})\*?\s+(.*)$", run("efibootmgr"), re.M)}


def make_entry(run, disk, partition, keep):
    """Create the image's entry outside BootOrder, give its number to keep(), and boot it next."""
    before = set(entries(run))
    run(f"efibootmgr --create-only --disk {disk} --part {partition} --label '{LABEL}' "
        f"--loader '{LOADER}'")
    new = sorted(set(entries(run)) - before)
    if len(new) != 1:
        raise Failure(f"efibootmgr made {len(new)} boot entries, not one")
    keep(new[0])
    run(f"efibootmgr --bootnext {new[0]}")


def remove_entries(run, number=None):
    """Delete the program's boot entries, which its label tells from all others, and a BootNext
    that names one of them or the number in the state. Returns what was done."""
    text = run("efibootmgr")
    ours = [n for n, label in entries(run).items() if label == LABEL]
    following = re.search(r"^BootNext: ([0-9A-F]{4})", text, re.M)
    if following and following.group(1) in [*ours, number]:
        run("efibootmgr --delete-bootnext")
    for entry in ours:
        run(f"efibootmgr --delete-bootnum --bootnum {entry}")
    return f"boot entry {', '.join(ours)} removed" if ours else "no boot entry to remove"


# Decisions of the steps

def known_patterns(text):
    """The regular expressions of known-log.txt; # starts a comment line."""
    return [re.compile(line) for line in text.splitlines() if line.strip() and
            not line.startswith("#")]


def unknown_lines(lines, patterns):
    return [line for line in lines if line.strip() and not any(p.search(line) for p in patterns)]


def magic_packet(mac):
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16


def no_full_suspend(ready):
    """Why the laptop must not be put to sleep: a full suspend has no way back without Wi-Fi.
    None when it can be woken."""
    if not ready.get("mac"):
        return "no Wi-Fi device to wake it"
    if not ready.get("associated") or not ready.get("address"):
        return "the laptop is not on a Wi-Fi network, so nothing could wake it"
    if not ready.get("magic_packet"):
        return "Wi-Fi wake does not list the magic packet, so nothing could wake it"
    return None


def on_wifi(ready):
    return bool(ready["associated"] and ready["address"])


def cluster_check(before, after, a14):
    """(reason or None, {cluster: {state: entries}}) from two readings of load-test.py _genpd."""
    counts, idle = {}, []
    for name, states in sorted(after.items()):
        if "cluster" not in name:
            continue
        old = before.get(name, {})
        counts[name] = {row["name"]: row["usage"] - old.get(state, {"usage": 0})["usage"]
                        for state, row in states.items()}
        idle += [f"{name} never entered {state}" for state, n in counts[name].items() if n <= 0]
    if not counts and a14:
        idle.append("the kernel lists no CPU clusters")
    return "; ".join(idle) or None, counts


def woke_the_host(done):
    """Whether bench wake woke the laptop: it also ends well when the laptop was awake."""
    return done.returncode == 0 and "woke the host" in done.stdout


def fps(output):
    return [int(n) for n in re.findall(r"FPS: (\d+)", output)]


def clock_text(seconds):
    return time.strftime("%H:%M %Z", time.localtime(seconds))


def screen_line(step, options, now):
    """The line on the laptop's screen for a step that starts or has ended. The time is the Pi's."""
    text = f"{clock_text(now)}  {step['name']}: "
    if step["status"] == "done":
        text += step["result"] + (f": {step['reason']}" if step["reason"] else "")
    elif step["name"] in ("light", "idle"):
        minutes = options[step["name"]]
        text += f"started, {minutes:g} min, ends at about {clock_text(now + minutes * 60)}"
    else:
        text += "started"
    return "".join(c if c.isprintable() else " " for c in text)[:160]


# The run

def run_in_progress(base):
    """The folder of the run in progress, or None."""
    folder = last_run(base)
    if folder is None:
        return None
    return None if json.loads((folder / "state.json").read_text())["ended"] else folder


def last_run(base):
    """The newest run. A file names it, because the folders' names come from the Pi's clock."""
    try:
        folder = Path(base) / (Path(base) / "last-run").read_text().strip()
    except OSError:
        return None
    return folder if (folder / "state.json").is_file() else None


def new_state(steps, args, seed, charge=None):
    return {"started": utc(), "ended": None, "why_ended": None, "boot_entry": None,
            "charge": charge, "attached": args.attached, "iface": args.iface,
            "options": {"boots": args.boots, "light": args.light, "idle": args.idle, "seed": seed},
            "sent": args.attached, "unready": [], "boots": [], "stuck_boot": None,
            "stuck_cpus": [], "own_install": 0, "between": [], "gpu": None,
            "steps": [{"name": name, "status": "waiting", "result": None, "reason": "",
                       "numbers": {}, "boot": None, "tries": 0} for name in steps]}


class Run:
    """The steps in order. Every change is on the card before the next thing happens, so the run
    goes on from the same place when the program, the Pi or the laptop stops."""

    def __init__(self, folder, laptop, receiver, clock=time.monotonic, sleep=time.sleep):
        self.folder, self.laptop, self.receiver = Path(folder), laptop, receiver
        self.clock, self.sleep = clock, sleep
        self.state = json.loads((self.folder / "state.json").read_text())
        self.options = self.state["options"]
        self.ready_boot = None      # the boot whose checks.py is in place
        self.answered = {}          # {boot ID: when it answered first}
        receiver.numbers = self.boot_number

    def save(self):
        write_atomic(self.folder / "state.json", json.dumps(self.state, indent=1) + "\n")

    def boot_number(self, boot):
        """1 for the run's first boot; a boot the program has not talked to yet is the next one."""
        boots = self.state["boots"]
        return boots.index(boot) + 1 if boot in boots else len(boots) + 1

    # Steps in the state

    def current(self):
        """The step in progress or the next one, or None at the end."""
        return next((s for s in self.state["steps"] if s["status"] != "done"), None)

    def begin(self, step, boot):
        step.update(status="started", boot=boot, tries=step["tries"] + 1, rebooting=False)
        step.setdefault("started", utc())
        self.save()
        say(f"{step['name']}: started" + (f" (try {step['tries']})" if step["tries"] > 1 else ""))

    def finish(self, step, outcome, reason="", numbers=None, **more):
        step["numbers"].update(numbers or {})
        step.update(status="done", result=outcome, reason=reason, ended=utc(), **more)
        self.save()
        say(f"{step['name']}: {outcome}" + (f": {reason}" if reason else ""))

    def failures(self):
        return sum(s["result"] in ("froze", "reset") for s in self.state["steps"]) + \
            len(self.state["between"])

    def facts(self, boot):
        """What the Pi received of a boot, from the files if the program was not there."""
        facts = self.receiver.boots.get(boot) or self.receiver.recover(boot)
        if facts and boot == self.state["stuck_boot"]:
            facts["stuck"] = facts["stuck"] or self.state["stuck_cpus"]
        return facts

    def evidence(self, boot, facts):
        """What the Pi has about the end of a boot."""
        outcome, cause = how_it_ended(facts)
        sensors = (facts or {}).get("sensors") or {}
        return outcome, {"cause": cause, "stuck_cpus": (facts or {}).get("stuck", []),
                         "charger": {1: "connected", 0: "not connected"}.get(sensors.get("ac"),
                                                                             "not known"),
                         "tail": self.receiver.tail(boot)}

    def record_end(self, boot, facts, step):
        """A boot ended unasked: the result of the step, or a line between the steps."""
        outcome, found = self.evidence(boot, facts)
        text = found["cause"] + (f", stuck CPUs {found['stuck_cpus']}" if found["stuck_cpus"]
                                 else "")
        if step:
            self.finish(step, outcome, text, **found)
        else:
            self.state["between"].append(dict(found, result=outcome, reason=text, time=utc()))

    def new_boot(self, boot):
        """The image answers with a boot ID the state does not have: say what ended the last one."""
        old = self.state["boots"][-1] if self.state["boots"] else None
        step = self.started()
        self.state["boots"].append(boot)
        facts, first = self.facts(old), self.receiver.boots.get(boot)
        self.state["stuck_boot"] = None
        if facts and first and facts["link_down"] is None and \
                facts.get("recovered") != "restarted":
            # The link's end was not seen; the new kernel started after it.
            facts["link_down"] = first["first_beat"] - first["first_up"]
        waiting = self.not_back()
        if old is None:
            pass
        elif waiting:
            _, found = self.evidence(old, facts)
            waiting.update(found)
        elif step and step.get("rebooting"):
            step["boot"] = boot     # the reboot the step asked for
            step["rebooting"] = False
            crashed = [b for b in self.receiver.boots_after(old) if b != boot]
            for other in crashed:
                self.record_end(other, self.facts(other), None)
            if crashed:
                step["crashed"] = f"the laptop started {len(crashed) + 1} times for one reboot: " \
                                  f"{self.state['between'][-1]['reason']}"
        else:
            self.record_end(old, facts, step)
        self.save()

    def started(self):
        """The step in progress, or None."""
        return next((s for s in self.state["steps"] if s["status"] == "started"), None)

    def not_back(self):
        """The step whose suspend the laptop has not come back from, or None."""
        return next((s for s in self.state["steps"] if s.get("cause") == "not back"), None)

    # The laptop

    def wait_image(self):
        """The boot ID of the image once it answers, however long that takes. A new one is
        recorded."""
        asked = self.clock()
        while True:
            boot = self.laptop.boot_id()
            self.count_unready()
            if boot and boot != self.state["stuck_boot"]:
                if boot not in self.state["boots"]:
                    self.new_boot(boot)
                elif step := self.not_back():
                    step["cause"] = "none: the laptop answered again later"
                    self.save()
                self.check_limits()
                if boot == self.ready_boot or self.make_ready(boot):
                    return boot
                if self.clock() - self.answered.setdefault(boot, self.clock()) > READY_FOR:
                    raise Failure(f"the image answers but is not ready after {READY_FOR} s")
            elif boot is None and self.clock() - asked > 20 and self.laptop.own_answers():
                self.own_install()
            self.sleep(3)

    def count_unready(self):
        """Count the starts that ended and never answered. A start that did answer has its end
        in the steps or between them."""
        for boot in self.receiver.take_lost():
            if boot not in self.state["boots"] and (boot is None or
                                                    boot not in self.state["unready"]):
                self.state["unready"].append(boot)
                self.save()
                say(f"a start ended with no answer over SSH ({len(self.state['unready'])}; "
                    f"heartbeats: {'yes' if boot else 'no'})")
        self.check_limits()

    def check_limits(self):
        """End the run after too many failures, with a result for the step in progress."""
        dark = f"{MAX_UNREADY} starts in a row never answered over SSH"
        step = self.started()
        if self.failures() >= MAX_FAILURES:
            if step and step.get("crashed"):
                self.finish(step, "fail", step["crashed"])
            raise Failure(f"{MAX_FAILURES} freezes or resets in the run")
        if len(self.state["unready"]) >= MAX_UNREADY:
            if step and step["rebooting"]:
                self.finish(step, "fail", f"after the reboot {dark}")
            elif step:
                old = self.state["boots"][-1]
                self.record_end(old, self.facts(old), step)
            raise Failure(dark)

    def make_ready(self, boot):
        """Wait for the image's start-up to end and put checks.py in place."""
        try:
            self.laptop.run("systemctl is-system-running --wait", timeout=180, check=False)
            self.laptop.run("mkdir -p /run/a14 && cat > /run/a14/checks.py",
                            data=(HERE / "checks.py").read_bytes())
            facts = self.check("facts")
        except (Lost, Problem) as error:
            say(f"the image is not ready yet: {error}")
            return False
        self.ready_boot = boot
        self.state["unready"] = []
        self.set_charge()
        if step := self.started() or self.last_done():
            self.screen(step)
        if not (self.folder / "versions.json").exists():
            write_atomic(self.folder / "versions.json", json.dumps(versions(
                self.laptop.base, facts), indent=1) + "\n")
        return True

    def last_done(self):
        return next((s for s in reversed(self.state["steps"]) if s["status"] == "done"), None)

    def screen(self, step):
        """One line about a step on the laptop's screen, over the login prompt. The run does not
        depend on it."""
        text = screen_line(step, self.options, time.time())
        try:
            self.laptop.run(SCREEN, data=f"\r\033[K{text}\r\n".encode(), timeout=20)
        except (Lost, Problem) as error:
            say(f"nothing written to the laptop's screen: {error}")

    def set_charge(self):
        """The charge limit of the laptop's own install. The run goes on without it."""
        if not self.state.get("charge"):
            return
        try:
            say(f"charge limit: {json.dumps(self.read('charge-set', *self.state['charge']))}")
        except (Lost, Problem) as error:
            say(f"charge limit not set: {error}")

    def own_install(self):
        """The laptop is on its own install: send it to the image again."""
        self.state["own_install"] += 1
        self.save()
        if self.state["own_install"] > MAX_OWN:
            raise Failure(f"the laptop started its own install {MAX_OWN + 1} times")
        say("the laptop's own install answers; it is sent back to the image")
        try:
            boot_image(self)
        except install.Failure as error:
            say(f"not sent back: {error}")

    def send(self):
        """The first way into the image."""
        try:
            boot_image(self)
        except (Failure, install.Failure) as error:
            raise Failure(f"the laptop could not be sent to the image: {error}")

    def check(self, *command, data=None, timeout=60):
        """The answer of a checks.py command on the laptop."""
        text = self.laptop.run("python3 -I /run/a14/checks.py " + " ".join(str(c) for c in command),
                               data=data, timeout=timeout)
        try:
            return json.loads(text)
        except ValueError:
            raise Problem(f"checks.py {command[0]} printed no result: {text[-200:]!r}")

    def read(self, *command, **more):
        """As check(), for the commands that only read or set something."""
        answer = self.check(*command, **more)
        if answer.get("result") == "fail":
            raise Problem(f"{command[0]}: {answer['reason']}")
        return answer

    def watch(self, boot):
        """Raise Lost when the boot's heartbeat stopped or names a stuck CPU."""
        if self.receiver.stuck(boot):
            self.state.update(stuck_boot=boot, stuck_cpus=self.receiver.stuck(boot))
            self.save()
            raise Lost(f"stuck CPUs {self.receiver.stuck(boot)}")
        if why := self.receiver.ended(boot):
            # Nothing watches this boot any more. The watchdog, if it is on, resets it too.
            self.state.update(stuck_boot=boot, stuck_cpus=[])
            self.save()
            try:
                self.laptop.run("systemctl reboot", timeout=30, check=False)
            except Lost:
                pass
            raise Lost(f"the heartbeat program ended: {why}")
        silent = self.receiver.silent(boot)
        if silent is not None and silent > SILENCE:
            raise Lost(f"no heartbeat for {silent:.0f} s")

    def reboot(self, step):
        """Reboot into the image as part of a step; returns the seconds to the new boot. A crash
        on the way is a Problem."""
        step.update(rebooting=True, crashed=None)
        self.save()
        start = self.clock()
        try:
            self.laptop.run("systemctl reboot", timeout=30, check=False)
        except Lost:
            pass
        while True:
            boot = self.wait_image()
            if step["crashed"]:
                raise Problem(step["crashed"])
            if not step["rebooting"]:
                seconds = self.clock() - start
                up = float(self.laptop.run("cat /proc/uptime").split()[0])
                if seconds - up > REBOOT_GAP:
                    raise Problem(f"the kernel has run for {up:.0f} s, {seconds:.0f} s after the "
                                  "reboot was asked for: the laptop started more than once")
                return seconds
            if self.clock() - start > MAGIC_FOR:
                raise Problem(f"the laptop did not reboot in {MAGIC_FOR} s (boot {boot})")
            self.sleep(3)

    # The loop

    def go(self):
        """The whole run. When why_ended is set, only the way out is left."""
        try:
            if self.state["why_ended"] is None:
                if (self.folder / STOP).exists():
                    raise Failure("stopped")
                if not self.state["sent"]:
                    self.send()
                self.steps()
                self.give_up("the steps are done")
        except Failure as error:
            self.give_up(str(error))
        self.leave()

    def steps(self):
        while (step := self.current()) is not None:
            boot = self.wait_image()
            if step["status"] == "done":
                continue        # a new boot ended it
            if step.get("crashed"):     # the program stopped in the reboot
                self.finish(step, "fail", step["crashed"])
                continue
            if step["tries"] >= MAX_TRIES:
                self.finish(step, "fail", f"interrupted {MAX_TRIES} times without a new boot")
                continue
            self.begin(step, boot)
            self.screen(step)
            self.one(step, boot)
            if step["status"] == "done" and step.get("cause") != "not back":
                self.screen(step)

    def one(self, step, boot):
        try:
            self.watch(boot)
            outcome = getattr(self, "step_" + step["name"].replace("-", "_"))(step)
            self.watch(step["boot"])
            self.finish(step, *outcome)
        except Lost as lost:
            say(f"{step['name']}: {lost}; waiting for the laptop")
        except Problem as problem:
            self.finish(step, "fail", str(problem))
        except NoWake as problem:
            self.finish(step, "froze", str(problem), cause="not back")
        except Failure:
            raise
        except Exception as error:      # the next steps still tell something about the laptop
            traceback.print_exc()
            self.finish(step, "fail", f"error in the program: {error!r}")

    def give_up(self, why):
        self.state["why_ended"] = why
        self.save()

    def leave(self):
        """Everything after the last step: the run is over once the boot entry is gone."""
        for step in self.state["steps"]:
            if step["status"] != "done":
                self.finish(step, "not run", self.state["why_ended"])
        leave_image(self)
        self.state["ended"] = utc()
        self.save()
        write_atomic(self.folder / "summary.txt", summary(self.folder))
        say((self.folder / "summary.txt").read_text())

    # The steps: each returns (result, reason, numbers)

    def step_boot(self, _):
        facts = self.check("facts")
        problems = []
        if facts["release"] != facts["image"]["kernel"]:
            problems.append(f"the kernel is {facts['release']}, not {facts['image']['kernel']}")
        if facts["failed"]:
            problems.append("failed units: " + ", ".join(facts["failed"]))
        if facts["online"] != facts["present"]:
            problems.append(f"CPUs {facts['online']} of {facts['present']} are online")
        return ("fail" if problems else "pass", "; ".join(problems),
                {"kernel": facts["release"], "cpus": facts["cpus"]})

    def errors(self):
        lines = self.laptop.run("journalctl -k -b -p err -o cat --no-pager").splitlines()
        return unknown_lines(lines, known_patterns((HERE / "known-log.txt").read_text()))

    def step_log(self, _):
        lines = self.errors()
        return ("fail" if lines else "pass", f"{len(lines)} unknown lines, first: {lines[0]}"
                if lines else "", {"unknown": lines[:50]})

    def join_wifi(self, reset=False):
        """None once the laptop is on the Pi's Wi-Fi network, else why it is not. reset sets the
        interface down and up first."""
        settings = install.read_settings()
        name = bench.wifi_in_use()
        network = [n for n in settings["networks"] if n["ssid"] == name]
        if not network:
            return NO_WIFI
        answer = self.read("wifi-join", *(["reset"] if reset else []), timeout=180,
                           data=bench.wpa_conf(settings["country"], network).encode())
        if not answer["joined"]:
            return "the laptop did not join the Pi's Wi-Fi network in 60 s"
        return None

    def step_wifi(self, _):
        scan = self.check("wifi-scan", timeout=120)
        if scan["result"] != "pass":
            return scan["result"], scan["reason"], scan["numbers"]
        if not install.read_settings()["networks"]:
            return "pass", "scan only: the Pi has no Wi-Fi settings", scan["numbers"]
        reason = self.join_wifi()
        if reason:
            return "fail", reason, scan["numbers"]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind((bench.ipv4_address(WLAN), 0))
            server.listen(1)
            server.settimeout(30)
            counted = {}
            thread = threading.Thread(target=count_bytes, args=(server, counted))
            thread.start()
            self.read("wifi-send", *server.getsockname(), WIFI_SECONDS, timeout=60)
            thread.join(60)
        numbers = dict(scan["numbers"], mbit_s=round(counted.get("mbit_s", 0), 1))
        if numbers["mbit_s"] <= WIFI_MBIT:
            return "fail", f"{numbers['mbit_s']} Mbit/s to the Pi, not above {WIFI_MBIT}", numbers
        return "pass", "", numbers

    def step_audio(self, _):
        answer = self.check("audio", timeout=180)
        return answer["result"], answer["reason"], answer["numbers"]

    def step_cameras(self, _):
        answer = self.check("cameras", timeout=180)
        return answer["result"], answer["reason"], answer["numbers"]

    def step_gpu(self, _):
        found = load.gpu_device(self.laptop.run("vkmark --winsys headless -L", check=False))
        if found is None:
            a14 = "UX3407NA" in self.check("facts")["model"]
            return ("fail" if a14 else "skip"), "only a software renderer", {}
        name, uuid = found
        before = self.laptop.run("journalctl -k -b -o cat --no-pager | wc -l").strip()
        output = self.laptop.run(f"vkmark --winsys headless -D {uuid} " + " ".join(
            f"-b {scene}:duration=10" for scene in GPU_SCENES), timeout=120)
        rates = fps(output)
        lines = self.laptop.run(f"journalctl -k -b -o cat --no-pager | tail -n +{int(before) + 1}")
        faults = [line for line in lines.splitlines() if GPU_FAULT.search(line)]
        numbers = {"device": name, "fps": rates}
        if faults:
            return "fail", f"GPU fault: {faults[0]}", numbers
        if len(rates) != len(GPU_SCENES) or not all(rates):
            return "fail", f"vkmark rendered {len(rates)} of {len(GPU_SCENES)} scenes", numbers
        self.state["gpu"] = uuid    # the light load renders on it
        return "pass", "", numbers

    def step_clock(self, step):
        synced = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                stdout=subprocess.PIPE, text=True).stdout.strip()
        if synced != "yes":
            return "skip", "the Pi's own clock is not set from the network", {}
        answer = self.read("clock-set", time.time())
        off = answer["rtc"] - answer["system"]
        if abs(off) > 2:
            return "fail", f"the hardware clock reads {off:.0f} s off after it was set", {}
        seconds = round(self.reboot(step))
        before = time.time()
        system = self.read("clock-read")["system"]
        off = round(system - (before + time.time()) / 2, 1)
        numbers = {"off_s": off, "reboot_s": seconds}
        if seconds > BOOT_WAIT:
            return "fail", f"the reboot took {seconds} s, not {BOOT_WAIT}", numbers
        if abs(off) > CLOCK_SLACK:
            return "fail", f"the clock is {off} s off after a reboot, not within {CLOCK_SLACK}", \
                numbers
        return "pass", "", numbers

    def start_suspend(self, mode, count):
        self.laptop.run("rm -f /run/a14/suspend.json; systemd-run --unit=a14-suspend --collect "
                        f"python3 -I /run/a14/checks.py suspend {mode} {count}")

    def suspend_result(self, seconds):
        """The unit's result once the laptop answers with it."""
        end = self.clock() + seconds
        while self.clock() < end:
            try:
                text = self.laptop.run("cat /run/a14/suspend.json", timeout=20, check=False)
            except Lost:
                text = ""
            if text:
                return json.loads(text)
            self.sleep(5)
        raise NoWake(f"no answer {seconds} s after the suspend began")

    def awake(self):
        return self.laptop.boot_id() is not None

    def platform_suspends(self):
        self.start_suspend("platform", PLATFORM_SUSPENDS)
        done = self.suspend_result(PLATFORM_SUSPENDS * 60)
        if "error" in done or done["returned"] != PLATFORM_SUSPENDS:
            raise Problem(f"{done['returned']} of {PLATFORM_SUSPENDS} suspends at pm_test=platform "
                          f"returned: {done.get('error', '')}")
        return done["after"] - done["before"]

    def full_suspend(self, mac, usb):
        """One full suspend; returns (what woke the laptop, seconds, successes)."""
        self.start_suspend("none", 1)
        end = self.clock() + 60
        while self.awake():
            if self.clock() > end:
                raise Problem("the laptop did not go to sleep in 60 s")
            self.sleep(2)
        self.sleep(SLEEP_FOR)
        if self.awake():
            raise Problem(f"the laptop woke by itself within {SLEEP_FOR} s")
        start, woke = self.clock(), None
        if usb:
            done = subprocess.run(["bench", "wake"], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True)
            say(f"bench wake: {done.stdout.strip()}")
            while woke_the_host(done) and woke is None and self.clock() - start < USB_WAKE_FOR:
                woke = "usb" if self.awake() else None
        magic = self.clock()
        while woke is None:
            if self.clock() - magic > MAGIC_FOR:
                raise NoWake(f"no answer to magic packets for {MAGIC_FOR} s")
            send_magic(mac)
            due = self.clock() + MAGIC_EVERY
            while woke is None and self.clock() < due:
                woke = "magic packet" if self.awake() else None
        seconds = round(self.clock() - start)
        done = self.suspend_result(120)
        if "error" in done:
            raise Problem(f"the full suspend failed: {done['error']}")
        return woke, seconds, done["after"] - done["before"]

    def try_wifi(self, reset=False):
        """As join_wifi(), with an error as the reason."""
        try:
            return self.join_wifi(reset)
        except (Problem, install.Failure) as problem:
            return str(problem)

    def join_before_suspend(self):
        """Whether the laptop is on Wi-Fi before the platform suspends; it joins if it can."""
        try:
            ready = self.read("wake-ready")
        except Problem as problem:
            say(f"Wi-Fi before the suspends: {problem}")
            return False
        if not ready["mac"] or on_wifi(ready):
            return on_wifi(ready)
        reason = self.try_wifi()
        if reason:
            say(f"Wi-Fi before the suspends: {reason}")
        return reason is None

    def wake_blocker(self, numbers):
        """(reason against a full suspend or None, the laptop's Wi-Fi hardware address). Joins again
        when the association did not last through the suspends; numbers gets how that went."""
        ready = self.read("wake-ready")
        numbers["joined_after"] = on_wifi(ready)
        if ready["mac"] and not on_wifi(ready):
            reason, how = self.try_wifi(), "yes"
            if reason and reason != NO_WIFI:
                say(f"Wi-Fi after the suspend: {reason}; again with the interface set down and up")
                reason, how = self.try_wifi(reset=True), "after the interface was set down and up"
            numbers["joined_again"] = "no" if reason else how
            if reason:
                return reason, ready["mac"]
            ready = self.read("wake-ready")
        blocker = no_full_suspend(ready)
        if blocker is None and not wifi_reaches(ready["address"]):
            blocker = "the laptop's Wi-Fi address does not answer the Pi's Wi-Fi, so a magic " \
                      "packet may not reach it"
        return blocker, ready["mac"]

    def step_suspend(self, step):
        numbers = step["numbers"]       # kept also when the laptop does not come back
        numbers["joined_before"] = self.join_before_suspend()
        self.save()
        count = self.platform_suspends()
        numbers.update(platform_suspends=PLATFORM_SUSPENDS, successes=count)
        blocker, mac = self.wake_blocker(numbers)
        if blocker:
            return "skip", f"{PLATFORM_SUSPENDS} platform suspends returned; no full suspend: " \
                           f"{blocker}", numbers
        woke, seconds, more = self.full_suspend(mac, usb=False)
        numbers.update(successes=count + more, woken_by=woke, wake_s=seconds)
        if count + more != PLATFORM_SUSPENDS + 1:
            return "fail", f"the kernel counts {count + more} successes, not " \
                           f"{PLATFORM_SUSPENDS + 1}", numbers
        return "pass", "", numbers

    def step_usb_wake(self, _):
        if any(s["name"] == "suspend" and s["result"] == "froze" for s in self.state["steps"]):
            return "skip", "the laptop did not survive the suspend step", {}
        helped = subprocess.run(["bench", "--help"], stdout=subprocess.PIPE, text=True).stdout
        if not re.search(r"\bwake\b", helped):
            return "skip", "this Pi has no bench wake", {}
        blocker, mac = self.wake_blocker({})
        if blocker:
            return "skip", f"no full suspend: {blocker}", {}
        woke, seconds, _ = self.full_suspend(mac, usb=True)
        numbers = {"woken_by": woke, "wake_s": seconds}
        if woke != "usb":
            return "fail", f"bench wake did not wake it in {USB_WAKE_FOR} s", numbers
        return "pass", "", numbers

    def step_boots(self, step):
        times = step["numbers"].setdefault("seconds", [])
        while len(times) < self.options["boots"]:
            seconds = round(self.reboot(step))
            times.append(seconds)
            step["tries"] = 1       # a finished reboot is progress
            self.save()
            failed = self.check("facts")["failed"]
            if failed:
                return "fail", f"reboot {len(times)}: failed units: {', '.join(failed)}", {}
            if seconds > BOOT_WAIT:
                return "fail", f"reboot {len(times)} took {seconds} s, not {BOOT_WAIT}", {}
        return "pass", "", {"reboots": len(times), "slowest_s": max(times, default=0)}

    def load_command(self, seconds):
        gpu = f" --gpu {self.state['gpu']}" if self.state["gpu"] else ""
        return ("systemctl stop a14-light.service; rm -f /run/a14/light.json; systemd-run "
                "--unit=a14-light --collect /usr/local/sbin/a14-light "
                f"--seconds {seconds:.0f} --seed {self.options['seed']}{gpu} "
                "--result /run/a14/light.json")

    def step_light(self, step):
        seconds = self.options["light"] * 60
        self.laptop.run(self.load_command(seconds))
        self.stay(step["boot"], seconds)
        end = self.clock() + 90
        while not (text := self.laptop.run("cat /run/a14/light.json", check=False)):
            if self.clock() > end:
                return "fail", "the light load gave no result", {}
            self.sleep(3)
        done = json.loads(text)
        numbers = dict(done, oldest_note_s=self.receiver.boots[step["boot"]]["max_age"])
        if done["failed_renders"]:
            return "fail", f"{done['failed_renders']} of {done['renders']} renders failed", numbers
        return "pass", "", numbers

    def stay(self, boot, seconds):
        """Watch the heartbeat, and nothing else, for some time."""
        end = self.clock() + seconds
        if self.receiver.silent(boot) is None:
            self.sleep(SILENCE)
            if self.receiver.silent(boot) is None:
                raise Problem("no heartbeat arrives")
        while self.clock() < end:
            self.watch(boot)
            self.sleep(1)

    def clusters(self):
        text = self.laptop.run("python3 -I /usr/lib/a14/load_test.py _genpd", check=False)
        return json.loads(text)["domains"] if text else {}

    def step_idle(self, step):
        a14 = "UX3407NA" in self.check("facts")["model"]
        before = self.clusters()
        self.stay(step["boot"], self.options["idle"] * 60)
        reason, counts = cluster_check(before, self.clusters(), a14)
        return "fail" if reason else "pass", reason or "", {
            "clusters": counts, "oldest_note_s": self.receiver.boots[step["boot"]]["max_age"]}


def count_bytes(server, out):
    """Take one connection's data; the speed goes to out."""
    try:
        link, _ = server.accept()
    except OSError:
        return
    with link:
        link.settimeout(30)
        start, count = time.monotonic(), 0
        while data := link.recv(1 << 16):
            count += len(data)
        out["mbit_s"] = count * 8 / 1e6 / (time.monotonic() - start)


def wifi_reaches(address):
    """Whether the laptop's Wi-Fi answers a ping from the Pi's Wi-Fi."""
    return subprocess.run(["ping", "-c", "3", "-W", "2", "-I", WLAN, address],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def send_magic(mac):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as link:
        link.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        link.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, WLAN.encode())
        try:
            link.sendto(magic_packet(mac), ("255.255.255.255", 9))
        except OSError as error:
            say(f"magic packet not sent: {error}")


def pi_image():
    """The name and commit of the Pi's bench image."""
    try:
        slot = bench.current_slot(Path("/proc/cmdline").read_text())
    except bench.BenchError:
        return "not a bench image"
    return bench.read(f"{bench.BOOT}/{slot}/bench-version", "unknown")


def versions(base, facts):
    prepared = json.loads((base / "prepared.json").read_text())
    return {"image_sha256": prepared["image_sha256"],
            "prepared_sha256": prepared["prepared_sha256"], "firmware": prepared["firmware"],
            "commit": facts["image"]["commit"], "kernel": facts["release"], "bios": facts["bios"],
            "pi_image": pi_image()}


def summary(folder):
    """One line per step, after a head that says what ran and before what ended the run."""
    state = json.loads((folder / "state.json").read_text())
    try:
        version = json.loads((folder / "versions.json").read_text())
    except OSError:
        version = {"kernel": "unknown", "commit": "unknown", "bios": "unknown"}
    lines = [f"run {folder.name}, kernel {version['kernel']}, image commit {version['commit']}, "
             f"BIOS {version['bios'] or 'unknown'}"]
    for step in state["steps"]:
        text = step["reason"]
        if step["result"] in ("froze", "reset"):
            text += f"; charger {step.get('charger', 'not known')}"
            if step.get("cause") and step["cause"] not in step["reason"]:
                text += f"; ended by: {step['cause']}"
        elif not text:
            text = ", ".join(f"{k} {v}" for k, v in step["numbers"].items()
                             if not isinstance(v, (dict, list)))
        lines.append(f"{step['name']:<9} {step['result'] or step['status']:<8} {text}".rstrip())
    for item in state["between"]:
        lines.append(f"{'(between)':<9} {item['result']:<8} {item['reason']}; charger "
                     f"{item['charger']}")
    lines.append(f"image starts: {len(state['boots'])}; own install starts: "
                 f"{state['own_install']}")
    text = state["why_ended"] or "in progress"
    if state["why_ended"] and not state["ended"]:
        text += "; waiting for the laptop to answer, to remove the boot entry"
    lines.append(f"ended {state['ended'] or 'not yet'}: {text}")
    return "\n".join(lines) + "\n"


# Into the image and out of it

def boot_image(run):
    """From the laptop's own install: make the boot entry (again) and reboot into the image."""
    def own(command):
        return run.laptop.own("sudo " + command).stdout.decode()

    def keep(number):
        run.state["boot_entry"] = number
        run.save()
    say(remove_entries(own, run.state["boot_entry"]))
    disk, partition = install.bench_disk(run.laptop.user)
    make_entry(own, disk, partition, keep)
    run.state["sent"] = True
    run.save()
    say(f"boot entry {run.state['boot_entry']} made; the laptop reboots into the image")
    run.laptop.own("sudo systemctl reboot", check=False)
    end = run.clock() + 120
    while run.laptop.own_answers():
        if run.clock() > end:
            raise Failure("the laptop does not reboot")
        run.sleep(3)
    run.sleep(3)
    run.receiver.take_lost()        # the end of the own install is not a start of the image


def leave_image(run):
    """Take the drive out, so no start gets into the image any more, and remove the boot entry
    from whichever system answers, however long that takes. Then see the laptop to its own
    install; it gets there without help too."""
    def own(command):
        return run.laptop.own("sudo " + command).stdout.decode()
    attached = run.state["attached"]
    ejected, gone, said = attached, False, None
    while not (ejected and gone):
        try:
            if not ejected:
                install.bench("drive", "eject")
                ejected = True
                say("the drive is ejected")
            system = run.laptop.run if run.laptop.boot_id() else \
                own if run.laptop.own_answers() else None
            if system and not gone:
                say(remove_entries(system, run.state["boot_entry"]))
                gone = True
        except (Lost, Problem, install.Failure) as error:
            if str(error) != said:
                said = str(error)
                say(f"not left yet: {said}")
        if not (ejected and gone):
            run.sleep(5)
    run.state["boot_entry"] = None
    run.save()
    end = run.clock() + LEAVE_FOR
    while not attached and not run.laptop.own_answers():
        if run.clock() > end:
            say(f"the laptop's own install does not answer after {LEAVE_FOR} s")
            break
        try:
            if run.laptop.boot_id():
                run.laptop.run("systemctl reboot", check=False, timeout=30)
        except Lost:
            pass
        run.sleep(5)


# The systemd unit on the Pi

def unit_text(base):
    return f"""[Unit]
Description=The test image run in progress on the laptop
RequiresMountsFor={base}
After=bench-gadget.service bench-settings.service network.target

[Service]
ExecStart=/usr/bin/python3 -I {HERE / 'image-test.py'} --dir {base} resume
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
"""


def write_unit(root, text):
    """Put the enabled unit under root, or remove it (text None)."""
    unit = Path(root) / "etc/systemd/system" / UNIT
    link = unit.parent / "multi-user.target.wants" / UNIT
    link.unlink(missing_ok=True)
    unit.unlink(missing_ok=True)
    if text is not None:
        link.parent.mkdir(exist_ok=True)
        write_atomic(unit, text)
        link.symlink_to(f"../{UNIT}")


def set_unit(text):
    """In the running system and, so a restarted Pi has it, in the slot's read-only root."""
    write_unit("/", text)
    if ROOT_RO.is_mount():
        subprocess.run(["mount", "-o", "remount,rw", ROOT_RO], check=True)
        try:
            write_unit(ROOT_RO, text)
        finally:
            os.sync()
            subprocess.run(["mount", "-o", "remount,ro", ROOT_RO], check=True)
    subprocess.run(["systemctl", "daemon-reload"], check=True)


# Commands

def pick_steps(only):
    names = [n.strip() for n in only.split(",")] if only else list(STEPS)
    unknown = [n for n in names if n not in STEPS]
    if unknown:
        raise Failure(f"no step {', '.join(unknown)}; the steps are {', '.join(STEPS)}")
    return [n for n in STEPS if n in names]


def refusal(base, answers):
    """Why a run cannot start, or None. answers says whether the laptop answers."""
    if not (base / IMAGE).is_file() or not (base / "prepared.json").is_file():
        return f"no drive file in {base}: run prepare first"
    if run_in_progress(base):
        return f"the run {run_in_progress(base).name} is in progress"
    if not answers():
        return "the laptop does not answer"
    return None


def make_run(base, steps, args, charge=None):
    """The folder of a new run, with its state on the card."""
    name = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    while (base / name).exists():       # the Pi's clock can go back
        name += "a"
    (base / name).mkdir()
    state = new_state(steps, args, int.from_bytes(os.urandom(4), "big"), charge)
    write_atomic(base / name / "state.json", json.dumps(state) + "\n")
    write_atomic(base / "last-run", name + "\n")
    return base / name


def charge_limit(laptop):
    """[start, end] in percent of the laptop's own install, or None when it has none."""
    try:
        text = laptop.own(f"cat {CHARGE.format('start')} {CHARGE.format('end')}",
                          check=False).stdout.decode()
    except install.Failure:
        return None
    found = re.fullmatch(r"(\d+)\n(\d+)\n", text)
    return [int(value) for value in found.groups()] if found else None


def cmd_start(args):
    steps = pick_steps(args.only)
    laptop = Laptop(args.dir, None if args.attached else install.read_settings()["user"])
    why = refusal(args.dir, (lambda: laptop.boot_id() is not None) if args.attached else
                  laptop.own_answers)
    if why:
        raise Failure(why)
    if args.attached:
        make_run(args.dir, steps, args)
        return cmd_resume(args)
    folder, charge = None, charge_limit(laptop)
    try:
        install.bench("drive", "load", str(args.dir / IMAGE))
        time.sleep(5)
        folder = make_run(args.dir, steps, args, charge)
        set_unit(unit_text(args.dir))
        subprocess.run(["systemctl", "start", UNIT], check=True)
    except Exception:       # no unit runs, and no boot entry was made
        if folder:
            state = json.loads((folder / "state.json").read_text())
            state.update(ended=utc(), why_ended="the run could not be started")
            write_atomic(folder / "state.json", json.dumps(state, indent=1) + "\n")
        install.bench("drive", "eject")
        set_unit(None)
        raise
    say(f"the run {folder.name} goes on by itself, also without this command")
    state = wait_state(folder, lambda state: state["sent"] or state["why_ended"], SEND_FOR)
    if state["why_ended"]:
        raise Failure(state["why_ended"])
    say("the laptop reboots into the image" if state["sent"] else
        "the laptop is not sent to the image yet")
    say("see the run with: image-test.py status")
    return 0


def wait_state(folder, test, seconds):
    """The state once test() holds for it, or as it is after some time."""
    end = time.monotonic() + seconds
    while True:
        state = json.loads((folder / "state.json").read_text())
        if test(state) or time.monotonic() > end:
            return state
        time.sleep(2)


def cmd_resume(args):
    folder = run_in_progress(args.dir)
    if folder is None:
        say("no run in progress")
        folder = last_run(args.dir)
        if folder and not json.loads((folder / "state.json").read_text())["attached"]:
            set_unit(None)      # the program stopped between the end of the run and this
        return 0
    state = json.loads((folder / "state.json").read_text())
    receiver = Receiver(folder, state["iface"])
    receiver.start()
    Run(folder, Laptop(args.dir, None if state["attached"] else install.read_settings()["user"]),
        receiver).go()
    if not state["attached"]:
        set_unit(None)
    return 0


def cmd_stop(args):
    """The unit ends the run, so it goes on when this command stops or gives up waiting."""
    folder = run_in_progress(args.dir)
    if folder is None:
        raise Failure("no run in progress")
    write_atomic(folder / STOP, "")
    if json.loads((folder / "state.json").read_text())["attached"]:
        return cmd_resume(args)
    set_unit(unit_text(args.dir))
    subprocess.run(["systemctl", "restart", UNIT], check=True)
    if not wait_state(folder, lambda state: state["ended"], LEAVE_FOR)["ended"]:
        raise Failure(f"the laptop does not answer after {LEAVE_FOR} s. The drive is ejected, so "
                      "its next start goes to its own install; the boot entry is removed once it "
                      "answers")
    say(summary(folder))
    return 0


def cmd_status(args):
    folder = last_run(args.dir)
    if folder is None:
        raise Failure("no run yet")
    print(summary(folder), end="")
    return 0


def cmd_report(args):
    folder = args.dir / args.run if args.run else last_run(args.dir)
    if folder is None or not (folder / "state.json").is_file():
        raise Failure(f"no run {args.run or 'yet'}")
    print(summary(folder), end="")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Hardware checks and freeze watches of the "
                                                 "Zenbook A14, run from the Pi bench.")
    parser.add_argument("--dir", type=Path, default=BASE, help=f"where runs are kept ({BASE})")
    parser.add_argument("--iface", default=IFACE, help=f"the Pi's end of the USB link ({IFACE})")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="make the drive file from a built image")
    prepare.add_argument("--image", required=True, metavar="FILE",
                         help="a14-test-image.img.xz, or the image itself")
    prepare.add_argument("--firmware", metavar="DIR",
                         help="a copy of the laptop's /lib/firmware/updates")
    prepare.add_argument("--hold-cpu", type=int, metavar="CPU",
                         help="test switch: this CPU stops reporting 60 s into the first boot")
    start = commands.add_parser("start", help="boot the laptop into the image and run the steps")
    start.add_argument("--only", metavar="NAMES", help=f"steps, separated by commas, of "
                                                       f"{', '.join(STEPS)}")
    start.add_argument("--boots", type=int, default=10, help="reboots in the boots step (10)")
    start.add_argument("--light", type=float, default=60, help="minutes of light load (60)")
    start.add_argument("--idle", type=float, default=60, help="minutes of doing nothing (60)")
    start.add_argument("--attached", action="store_true",
                       help="the image runs already and stays (boot-test.py): no drive, no boot "
                            "entry, no systemd unit")
    commands.add_parser("resume", help="go on with the run in progress")
    commands.add_parser("status", help="the run's steps and results")
    report = commands.add_parser("report", help="print a run's summary")
    report.add_argument("run", nargs="?", metavar="RUN")
    commands.add_parser("stop", help="end the run and go back to the own install")
    args = parser.parse_args(argv)
    if args.command not in ("status", "report") and os.geteuid() != 0:
        parser.error("needs root: run it with sudo")
    try:
        return {"prepare": cmd_prepare, "start": cmd_start, "resume": cmd_resume,
                "status": cmd_status, "report": cmd_report, "stop": cmd_stop}[args.command](args)
    except (Failure, install.Failure, bench.BenchError) as error:
        print(f"image-test: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
