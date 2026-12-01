#!/usr/bin/env python3
"""Kernel log capture: the Zenbook A14's kernel messages sent to the Pi bench as they are written.

Runs on the Pi from a copy of this repository under /srv/bench. The laptop's netconsole sends
each kernel message as UDP over the bench's USB network (the laptop's USB-A port), so the last
lines before a reset reach the Pi even when nothing is left on the laptop.

Commands:
  listen [--port N]   write each message from the laptop to /srv/bench/netconsole/<UTC date>.log,
                      every line prefixed with the Pi's receive time (port 6666 by default)
  arm [--port N]      set up netconsole on the laptop over SSH (10.42.0.2): a configfs target
                      sending to the Pi at console log level 8, and the dynamic debug lines of
                      the Type-C orientation switch in the QMP combo PHY; needs root (the Pi's
                      key). Nothing goes into the laptop's boot configuration; a reboot clears it.

The same file runs on the laptop (sent over SSH on standard input) to set up the target.
"""

import argparse
import datetime
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

BENCH = Path("/srv/bench")
LOGS = BENCH / "netconsole"
PI_KEY = BENCH / "test-install" / "id_ed25519"
SETTINGS = Path("/etc/bench-settings/settings.json")
LAPTOP = "10.42.0.2"
PI = "10.42.0.1"
PI_IFACE = "usb0"
PORT = 6666
TARGET = "bench"
CONSOLE_LEVEL = "8"
DYNDBG = "func qmp_combo_typec_switch_set +p"
IDLE = 1.0          # seconds without a datagram before a partial line is written


class Failure(Exception):
    pass


def stamp(when):
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def now():
    return datetime.datetime.now(datetime.timezone.utc)


# On the Pi: the log

class Log:
    """Lines from the laptop, one file per UTC date under root, each line with its receive time.

    Netconsole splits long output across datagrams, so a datagram that does not end in a
    newline leaves a partial line, which the next datagram completes; flush() writes it on its
    own when no more data comes."""

    def __init__(self, root):
        self.root = Path(root)
        self.date, self.file = None, None
        self.partial, self.partial_time = "", None

    def path(self, when):
        return self.root / f"{when.strftime('%Y-%m-%d')}.log"

    def write_line(self, text, when):
        date = when.strftime("%Y-%m-%d")
        if date != self.date:
            self.close()
            self.root.mkdir(parents=True, exist_ok=True)
            self.file = open(self.path(when), "a", encoding="utf-8", errors="replace")
            self.date = date
        self.file.write(f"{stamp(when)} {text.rstrip(chr(13))}\n")

    def feed(self, data, when):
        text = data.decode("utf-8", errors="replace")
        if not text:
            return
        if not self.partial:
            self.partial_time = when
        *lines, self.partial = (self.partial + text).split("\n")
        for line in lines:
            self.write_line(line, self.partial_time)
            self.partial_time = when
        if self.file:
            self.file.flush()

    def flush(self):
        if self.partial:
            self.write_line(self.partial, self.partial_time)
            self.partial = ""
            self.file.flush()

    def close(self):
        if self.file:
            self.file.close()
        self.date, self.file = None, None


def listen(sock, log, clock=now, idle=IDLE):
    """Receive datagrams until the socket raises something other than a timeout."""
    sock.settimeout(idle)
    while True:
        try:
            data = sock.recv(65535)
        except socket.timeout:
            log.flush()
            continue
        log.feed(data, clock())


def cmd_listen(args):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", args.port))
    log = Log(LOGS)
    print(f"netconsole: listening on UDP {args.port}, writing {LOGS}/<UTC date>.log", flush=True)
    try:
        listen(sock, log)
    except KeyboardInterrupt:
        return 0
    finally:
        log.flush()
        log.close()
        sock.close()


# On the laptop: the netconsole target

def interface_of(ip_output, address):
    """The interface holding address in `ip -o -4 addr show` output."""
    for line in ip_output.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] == "inet" and fields[3].split("/")[0] == address:
            return fields[1].rstrip(":")
    return None


def target_settings(dev, remote_ip, remote_mac, port):
    """The configfs attributes of the target, in the order they are written."""
    return [("dev_name", dev), ("remote_ip", remote_ip), ("remote_mac", remote_mac),
            ("remote_port", str(port))]


def write(path, value):
    Path(path).write_text(value + "\n")


def laptop_arm(remote_ip, remote_mac, port, run=subprocess.run, configfs=Path("/sys/kernel/config"),
               printk=Path("/proc/sys/kernel/printk"),
               dyndbg=Path("/proc/dynamic_debug/control"), kmsg=Path("/dev/kmsg")):
    """Set up the netconsole target on the laptop; returns the lines to report."""
    def call(argv):
        result = run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode != 0:
            raise Failure(f"{' '.join(argv)} failed: {result.stdout.strip()}")
        return result.stdout

    dev = interface_of(call(["ip", "-o", "-4", "addr", "show"]), LAPTOP)
    if dev is None:
        raise Failure(f"no interface holds {LAPTOP}; is the bench USB network up?")
    call(["modprobe", "netconsole"])
    root = Path(configfs) / "netconsole"
    if not root.is_dir():
        call(["mount", "-t", "configfs", "configfs", str(configfs)])
    if not root.is_dir():
        raise Failure(f"{root} is missing; the kernel has no dynamic netconsole")
    target = root / TARGET
    if not target.is_dir():
        target.mkdir()
    elif (target / "enabled").read_text().strip() == "1":
        write(target / "enabled", "0")
    settings = target_settings(dev, remote_ip, remote_mac, port)
    for name, value in settings:
        write(target / name, value)
    write(target / "enabled", "1")
    write(printk, CONSOLE_LEVEL)
    report = [f"target {target}: " + ", ".join(f"{name} {value}" for name, value in settings),
              f"console log level {CONSOLE_LEVEL}"]
    try:
        write(dyndbg, DYNDBG)
        report.append(f"dynamic debug: {DYNDBG}")
    except OSError as error:
        report.append(f"dynamic debug: '{DYNDBG}' not set ({error.strerror}); "
                      "the running kernel may not carry the orientation switch patch")
    write(kmsg, f"netconsole.py: armed, sending to {remote_ip}:{port}")
    return report


# On the Pi: arming over SSH

def ssh_argv(user, command):
    return ["ssh", "-i", str(PI_KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", f"{user}@{LAPTOP}", command]


def arm_command(remote_mac, port):
    return f"sudo python3 -I - _arm {PI} {remote_mac} {port}"


def cmd_arm(args):
    if os.geteuid() != 0:
        raise Failure("arm needs root (the Pi's key); run it with sudo")
    user = json.loads(SETTINGS.read_text())["user"]
    mac = Path(f"/sys/class/net/{PI_IFACE}/address").read_text().strip()
    with open(__file__, "rb") as script:
        result = subprocess.run(ssh_argv(user, arm_command(mac, args.port)), stdin=script,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                timeout=60)
    sys.stdout.write(result.stdout)
    if result.returncode != 0:
        raise Failure(f"arming the laptop at {LAPTOP} failed")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv[:1] == ["_arm"]:
            for line in laptop_arm(argv[1], argv[2], int(argv[3])):
                print(line)
            return 0
        parser = argparse.ArgumentParser(description="Kernel log capture of the Zenbook A14 "
                                                     "on the Pi bench.")
        commands = parser.add_subparsers(dest="command", required=True)
        for name, text in (("listen", "write the laptop's messages to the log"),
                           ("arm", "set up netconsole on the laptop over SSH; needs root")):
            command = commands.add_parser(name, help=text)
            command.add_argument("--port", type=int, default=PORT, help=f"UDP port ({PORT})")
        args = parser.parse_args(argv)
        return {"listen": cmd_listen, "arm": cmd_arm}[args.command](args)
    except (Failure, OSError, subprocess.TimeoutExpired) as error:
        print(f"netconsole: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
