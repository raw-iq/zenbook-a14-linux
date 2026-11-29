#!/usr/bin/env python3
"""bench: drives the A14 bench USB gadget on the Raspberry Pi.

The gadget is one composite USB device on the Pi's USB data port: a keyboard,
a removable drive backed by a file, a network link and a serial line.
Standard library only.
"""

import argparse
import errno
import glob
import json
import os
import select
import shutil
import subprocess
import sys
import termios
import time
import tty

CONFIGFS = "/sys/kernel/config/usb_gadget"
GADGET = CONFIGFS + "/bench"
CONFIG = GADGET + "/configs/c.1"
FUNCTIONS = ("hid.usb0", "mass_storage.usb0", "ncm.usb0", "acm.usb0")
LUN = GADGET + "/functions/mass_storage.usb0/lun.0"
UDC_CLASS = "/sys/class/udc"
HIDG = "/dev/hidg0"
TTYGS = "/dev/ttyGS0"
BENCH_DIR = "/srv/bench"
DRIVES = BENCH_DIR + "/drives"

VENDOR_ID = "0x1d6b"  # Linux Foundation
PRODUCT_ID = "0x0104"  # Multifunction Composite Gadget
MANUFACTURER = "Raspberry Pi"
PRODUCT = "A14 bench"

# HID short items (HID 1.11, section 6.2.2.2): one prefix byte (tag, type,
# data size) and one data byte. Main items: Input, Output, Collection, End
# Collection; global: Usage Page, Logical Minimum/Maximum, Report Size/Count;
# local: Usage, Usage Minimum/Maximum.
def _item(prefix, *data):
    return bytes([prefix | len(data)]) + bytes(data)


def usage_page(page):
    return _item(0x04, page)


def usage(u):
    return _item(0x08, u)


def usage_minimum(u):
    return _item(0x18, u)


def usage_maximum(u):
    return _item(0x28, u)


def logical_minimum(v):
    return _item(0x14, v)


def logical_maximum(v):
    return _item(0x24, v)


def report_size(bits):
    return _item(0x74, bits)


def report_count(n):
    return _item(0x94, n)


def collection(kind):
    return _item(0xA0, kind)


def end_collection():
    return _item(0xC0)


def input_item(flags):
    return _item(0x80, flags)


def output_item(flags):
    return _item(0x90, flags)


GENERIC_DESKTOP, KEYBOARD, KEY_CODES, LEDS = 0x01, 0x06, 0x07, 0x08
APPLICATION = 0x01
DATA_ARRAY, CONSTANT, DATA_VARIABLE = 0x00, 0x01, 0x02

# The boot-protocol keyboard report descriptor of Device Class Definition for
# HID 1.11, Appendix B.1 (63 bytes). The input report is 8 bytes: modifiers,
# reserved, 6 key codes; the output report is 1 byte of LED states.
KEYBOARD_REPORT_DESC = b"".join(
    [
        usage_page(GENERIC_DESKTOP),
        usage(KEYBOARD),
        collection(APPLICATION),
        # byte 0: modifier keys, one bit each (Left Control 0xE0 to Right GUI 0xE7)
        usage_page(KEY_CODES),
        usage_minimum(0xE0),
        usage_maximum(0xE7),
        logical_minimum(0),
        logical_maximum(1),
        report_size(1),
        report_count(8),
        input_item(DATA_VARIABLE),
        # byte 1: reserved
        report_count(1),
        report_size(8),
        input_item(CONSTANT),
        # output byte, bits 0 to 4: LEDs (Num Lock 1 to Kana 5)
        report_count(5),
        report_size(1),
        usage_page(LEDS),
        usage_minimum(1),
        usage_maximum(5),
        output_item(DATA_VARIABLE),
        # output byte, bits 5 to 7: padding
        report_count(1),
        report_size(3),
        output_item(CONSTANT),
        # bytes 2 to 7: up to 6 key codes pressed at once (0 to 101)
        report_count(6),
        report_size(8),
        logical_minimum(0),
        logical_maximum(101),
        usage_page(KEY_CODES),
        usage_minimum(0),
        usage_maximum(101),
        input_item(DATA_ARRAY),
        end_collection(),
    ]
)

MODIFIERS = {"ctrl": 0x01, "shift": 0x02, "alt": 0x04, "super": 0x08}
SHIFT = MODIFIERS["shift"]

KEYS = {}
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    KEYS[_c] = 0x04 + _i
for _i, _c in enumerate("1234567890"):
    KEYS[_c] = 0x1E + _i
KEYS.update(
    {
        "enter": 0x28,
        "esc": 0x29,
        "backspace": 0x2A,
        "tab": 0x2B,
        "space": 0x2C,
        "del": 0x4C,
        "right": 0x4F,
        "left": 0x50,
        "down": 0x51,
        "up": 0x52,
    }
)
for _i in range(12):
    KEYS["f%d" % (_i + 1)] = 0x3A + _i

# US layout: character -> (modifiers, key code)
US_LAYOUT = {}
for _c in "abcdefghijklmnopqrstuvwxyz":
    US_LAYOUT[_c] = (0, KEYS[_c])
    US_LAYOUT[_c.upper()] = (SHIFT, KEYS[_c])
for _plain, _shifted in zip("1234567890", "!@#$%^&*()"):
    US_LAYOUT[_plain] = (0, KEYS[_plain])
    US_LAYOUT[_shifted] = (SHIFT, KEYS[_plain])
for _plain, _shifted, _code in (
    ("-", "_", 0x2D),
    ("=", "+", 0x2E),
    ("[", "{", 0x2F),
    ("]", "}", 0x30),
    ("\\", "|", 0x31),
    (";", ":", 0x33),
    ("'", '"', 0x34),
    ("`", "~", 0x35),
    (",", "<", 0x36),
    (".", ">", 0x37),
    ("/", "?", 0x38),
):
    US_LAYOUT[_plain] = (0, _code)
    US_LAYOUT[_shifted] = (SHIFT, _code)
US_LAYOUT[" "] = (0, KEYS["space"])
US_LAYOUT["\n"] = (0, KEYS["enter"])
US_LAYOUT["\t"] = (0, KEYS["tab"])

THROTTLE_BITS = {
    0: "under-voltage now",
    1: "frequency capped now",
    2: "throttled now",
    3: "soft temperature limit now",
    16: "under-voltage has occurred",
    17: "frequency capping has occurred",
    18: "throttling has occurred",
    19: "soft temperature limit has occurred",
}


class BenchError(Exception):
    pass


def need_root():
    if os.geteuid() != 0:
        raise BenchError("needs root: run it with sudo")


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def write(path, value):
    try:
        with open(path, "w") as f:
            f.write(value + "\n")
    except OSError as e:
        raise BenchError("cannot write %r to %s: %s" % (value, path, e.strerror))


def pi_serial():
    for path in ("/sys/firmware/devicetree/base/serial-number", "/proc/device-tree/serial-number"):
        try:
            with open(path, "rb") as f:
                serial = f.read().strip(b"\0\n ").decode()
            if serial:
                return serial
        except OSError:
            pass
    for line in read("/proc/cpuinfo").splitlines():
        if line.startswith("Serial"):
            return line.split(":", 1)[1].strip()
    return "0000000000000000"


def mac(serial, role):
    """A stable locally administered MAC address for one end of the link."""
    digits = serial[-8:].rjust(8, "0")
    return "02:%s:%s:%s:%s:%s" % (role, digits[0:2], digits[2:4], digits[4:6], digits[6:8])


# Gadget


def udc_name():
    """The UDC the gadget is bound to, or ""."""
    return read(GADGET + "/UDC")


def udc_state():
    udc = udc_name()
    if not udc:
        return "gadget not bound"
    return read("%s/%s/state" % (UDC_CLASS, udc), "unknown")


def need_gadget():
    if not os.path.isdir(GADGET):
        raise BenchError("the gadget is not set up: run bench gadget up")


def need_host():
    state = udc_state()
    if state != "configured":
        raise BenchError("no USB host connected (UDC state: %s)" % state)


def gadget_create():
    serial = pi_serial()
    os.mkdir(GADGET)
    write(GADGET + "/idVendor", VENDOR_ID)
    write(GADGET + "/idProduct", PRODUCT_ID)
    write(GADGET + "/bcdDevice", "0x0100")
    write(GADGET + "/bcdUSB", "0x0200")
    # Interface association descriptors (NCM and ACM use two interfaces each)
    write(GADGET + "/bDeviceClass", "0xef")
    write(GADGET + "/bDeviceSubClass", "0x02")
    write(GADGET + "/bDeviceProtocol", "0x01")
    os.makedirs(GADGET + "/strings/0x409")
    write(GADGET + "/strings/0x409/serialnumber", serial)
    write(GADGET + "/strings/0x409/manufacturer", MANUFACTURER)
    write(GADGET + "/strings/0x409/product", PRODUCT)

    os.makedirs(CONFIG + "/strings/0x409")
    write(CONFIG + "/strings/0x409/configuration", "keyboard, drive, network, serial")
    write(CONFIG + "/bmAttributes", "0xc0")  # self-powered: the Pi has its own supply
    write(CONFIG + "/MaxPower", "2")

    hid = GADGET + "/functions/hid.usb0"
    os.mkdir(hid)
    write(hid + "/protocol", "1")
    write(hid + "/subclass", "1")
    write(hid + "/report_length", "8")
    with open(hid + "/report_desc", "wb") as f:
        f.write(KEYBOARD_REPORT_DESC)

    os.mkdir(GADGET + "/functions/mass_storage.usb0")
    write(LUN + "/removable", "1")
    write(LUN + "/ro", "0")
    write(LUN + "/cdrom", "0")

    ncm = GADGET + "/functions/ncm.usb0"
    os.mkdir(ncm)
    write(ncm + "/host_addr", mac(serial, "a1"))
    write(ncm + "/dev_addr", mac(serial, "a0"))

    os.mkdir(GADGET + "/functions/acm.usb0")

    for function in FUNCTIONS:
        os.symlink(GADGET + "/functions/" + function, CONFIG + "/" + function)


def gadget_up():
    need_root()
    if not os.path.isdir(CONFIGFS):
        subprocess.run(["modprobe", "libcomposite"], check=False)
    if not os.path.isdir(CONFIGFS):
        raise BenchError("%s is missing: libcomposite or configfs not available" % CONFIGFS)
    if not os.path.isdir(GADGET):
        gadget_create()
    if udc_name():
        return
    deadline = time.monotonic() + 15
    while True:
        udcs = sorted(os.listdir(UDC_CLASS)) if os.path.isdir(UDC_CLASS) else []
        if udcs:
            break
        if time.monotonic() > deadline:
            raise BenchError("no USB device controller in %s (dtoverlay=dwc2,dr_mode=peripheral?)" % UDC_CLASS)
        time.sleep(0.2)
    write(GADGET + "/UDC", udcs[0])


def gadget_down():
    need_root()
    if not os.path.isdir(GADGET):
        return
    if udc_name():
        write(GADGET + "/UDC", "")
    for function in FUNCTIONS:
        link = CONFIG + "/" + function
        if os.path.islink(link):
            os.unlink(link)
    for path in (CONFIG + "/strings/0x409", CONFIG):
        if os.path.isdir(path):
            os.rmdir(path)
    for function in FUNCTIONS:
        path = GADGET + "/functions/" + function
        if os.path.isdir(path):
            os.rmdir(path)
    if os.path.isdir(GADGET + "/strings/0x409"):
        os.rmdir(GADGET + "/strings/0x409")
    os.rmdir(GADGET)


# Keyboard


def parse_key(name):
    """'ctrl+alt+del' -> (modifier bits, [key codes])."""
    mods = 0
    codes = []
    for part in name.lower().split("+"):
        if part in MODIFIERS:
            mods |= MODIFIERS[part]
        elif part in KEYS:
            codes.append(KEYS[part])
        else:
            raise BenchError("unknown key: %r" % part)
    if len(codes) > 6:
        raise BenchError("more than 6 keys in one chord: %r" % name)
    return mods, codes


def report(mods, codes):
    return bytes([mods, 0] + codes + [0] * (6 - len(codes)))


class Keyboard:
    def __init__(self):
        need_root()
        need_gadget()
        need_host()
        try:
            self.fd = os.open(HIDG, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise BenchError("cannot open %s: %s" % (HIDG, e.strerror))

    def send(self, data, timeout=1.0):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BenchError("write to %s timed out: the host does not read the keyboard" % HIDG)
            _, writable, _ = select.select([], [self.fd], [], remaining)
            if not writable:
                continue
            try:
                os.write(self.fd, data)
                return
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise BenchError("write to %s failed: %s" % (HIDG, e.strerror))

    def press(self, mods, codes, hold_ms, gap_ms):
        self.send(report(mods, codes))
        time.sleep(hold_ms / 1000)
        self.send(report(0, []))
        time.sleep(gap_ms / 1000)

    def close(self):
        os.close(self.fd)


def key(names, hold_ms, gap_ms):
    chords = [parse_key(name) for name in names]
    keyboard = Keyboard()
    try:
        for mods, codes in chords:
            keyboard.press(mods, codes, hold_ms, gap_ms)
    finally:
        keyboard.close()


def type_text(text, hold_ms, gap_ms):
    strokes = []
    for c in text:
        if c not in US_LAYOUT:
            raise BenchError("cannot type %r (U+%04X) with the US layout" % (c, ord(c)))
        mods, code = US_LAYOUT[c]
        strokes.append((mods, [code]))
    keyboard = Keyboard()
    try:
        for mods, codes in strokes:
            keyboard.press(mods, codes, hold_ms, gap_ms)
    finally:
        keyboard.close()


# Drive


def drive_file():
    return read(LUN + "/file")


def drive_eject():
    need_root()
    need_gadget()
    if not drive_file():
        return
    if os.path.exists(LUN + "/forced_eject"):
        write(LUN + "/forced_eject", "1")
    else:
        write(LUN + "/file", "")


def drive_load(name):
    need_root()
    need_gadget()
    if os.path.isabs(name) or os.path.exists(name):
        path = os.path.abspath(name)
    else:
        path = os.path.join(DRIVES, name)
    if not os.path.isfile(path):
        raise BenchError("no such file: %s" % path)
    drive_eject()
    write(LUN + "/file", path)


# Serial


def serial_open(flags):
    try:
        fd = os.open(TTYGS, flags | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        raise BenchError("cannot open %s: %s" % (TTYGS, e.strerror))
    tty.setraw(fd)
    return fd


def serial_send(text):
    need_root()
    need_gadget()
    need_host()
    fd = serial_open(os.O_WRONLY)
    try:
        data = (text + "\n").encode()
        deadline = time.monotonic() + 5
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BenchError("write to %s timed out: the host does not read the serial line" % TTYGS)
            _, writable, _ = select.select([], [fd], [], remaining)
            if writable:
                try:
                    data = data[os.write(fd, data):]
                except BlockingIOError:
                    pass
        try:
            termios.tcdrain(fd)
        except termios.error:
            pass
    finally:
        os.close(fd)


def serial_read(timeout):
    need_root()
    need_gadget()
    fd = serial_open(os.O_RDONLY)
    buf = b""
    try:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError as e:
                if e.errno == errno.EIO:  # host side closed; keep waiting
                    time.sleep(0.1)
                    continue
                raise
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                print(line.rstrip(b"\r").decode(errors="replace"), flush=True)
    finally:
        os.close(fd)
    if buf:
        print(buf.rstrip(b"\r").decode(errors="replace"), flush=True)


# Status


def dhcp_leases():
    """Addresses the DHCP server on usb0 has handed out."""
    if not os.path.isdir("/sys/class/net/usb0"):
        return "none (no usb0)"
    out = subprocess.run(
        ["networkctl", "--json=short", "status", "usb0"], capture_output=True, text=True
    )
    leases = []
    if out.returncode == 0:
        try:
            data = json.loads(out.stdout)
            for lease in (data.get("DHCPServer") or {}).get("Leases") or []:
                address = lease.get("Address")
                if isinstance(address, list):
                    address = ".".join(str(b) for b in address)
                leases.append(str(address))
        except ValueError:
            pass
        return ", ".join(leases) if leases else "none"
    return "unknown (networkctl: %s)" % (out.stderr.strip() or out.returncode)


def throttled():
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True)
    except OSError as e:
        return "unknown (vcgencmd: %s)" % e.strerror
    text = out.stdout.strip()
    if out.returncode != 0 or "=" not in text:
        return "unknown (vcgencmd: %s)" % (out.stderr.strip() or text)
    value = int(text.split("=", 1)[1], 16)
    flags = [name for bit, name in sorted(THROTTLE_BITS.items()) if value & (1 << bit)]
    return "%#x (%s)" % (value, ", ".join(flags) if flags else "none")


def status():
    if not os.path.isdir(GADGET):
        gadget = "not set up"
    elif udc_name():
        gadget = "bound to " + udc_name()
    else:
        gadget = "set up, not bound"
    print("gadget: " + gadget)
    print("host: " + udc_state())
    print("drive: " + (drive_file() or "none"))
    print("lease: " + dhcp_leases())
    print("throttled: " + throttled())
    try:
        usage = shutil.disk_usage(BENCH_DIR)
        print("free on %s: %.1f GiB of %.1f GiB" % (BENCH_DIR, usage.free / 2**30, usage.total / 2**30))
    except OSError as e:
        print("free on %s: unknown (%s)" % (BENCH_DIR, e.strerror))


# Command line


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise BenchError(message)


def main(argv=None):
    p = Parser(prog="bench", description="Drive the A14 bench USB gadget.")
    sub = p.add_subparsers(dest="cmd", metavar="command")
    sub.required = True

    g = sub.add_parser("gadget", help="create and bind, or unbind and remove, the gadget")
    g.add_argument("action", choices=["up", "down"])

    for name, help_text in (("key", "press and release named keys"), ("type", "type a text (US layout)")):
        k = sub.add_parser(name, help=help_text)
        k.add_argument("--hold", type=int, default=50, metavar="MS", help="hold each key (default 50 ms)")
        k.add_argument("--gap", type=int, default=100, metavar="MS", help="wait between keys (default 100 ms)")
        k.add_argument("keys" if name == "key" else "text", nargs="+")

    d = sub.add_parser("drive", help="the drive's medium")
    dsub = d.add_subparsers(dest="action", metavar="action")
    dsub.required = True
    load = dsub.add_parser("load", help="present a file as the medium")
    load.add_argument("file")
    dsub.add_parser("eject", help="remove the medium")
    dsub.add_parser("status", help="the loaded file or none")

    s = sub.add_parser("serial", help="the serial line (/dev/ttyGS0)")
    ssub = s.add_subparsers(dest="action", metavar="action")
    ssub.required = True
    send = ssub.add_parser("send", help="write a line")
    send.add_argument("text", nargs="+")
    rd = ssub.add_parser("read", help="print lines until the timeout")
    rd.add_argument("--timeout", type=float, default=5.0, metavar="S", help="seconds (default 5)")

    sub.add_parser("status", help="gadget, host, drive, lease, power and space")

    args = p.parse_args(argv)
    if args.cmd == "gadget":
        gadget_up() if args.action == "up" else gadget_down()
    elif args.cmd == "key":
        key(args.keys, args.hold, args.gap)
    elif args.cmd == "type":
        type_text(" ".join(args.text), args.hold, args.gap)
    elif args.cmd == "drive":
        if args.action == "load":
            drive_load(args.file)
        elif args.action == "eject":
            drive_eject()
        else:
            print(drive_file() or "none")
    elif args.cmd == "serial":
        if args.action == "send":
            serial_send(" ".join(args.text))
        else:
            serial_read(args.timeout)
    else:
        status()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchError as e:
        print("bench: %s" % e, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
