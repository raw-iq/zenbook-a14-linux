#!/usr/bin/env python3
"""bench: drives the A14 bench USB gadget on the Raspberry Pi.

The gadget is one composite USB device on the Pi's USB data port: a keyboard,
a removable drive backed by a file, a network link and a serial line.
Standard library only.
"""

import argparse
import base64
import errno
import getpass
import glob
import hashlib
import json
import lzma
import os
import re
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
# The loaded drive file, kept across reboots and updates; gadget up loads it
# again.
DRIVE_STATE = BENCH_DIR + "/drive-loaded"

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


WAKE_TIMEOUT = 10  # s for the host to resume the bus after a wakeup request
WAKE_HOLD = 1  # s the state must stay configured: an unanswered wakeup suspends again


def wake_host(clock=time.monotonic, sleep=time.sleep):
    """Wakes a host that has suspended the bus with USB remote wakeup: writing
    1 to the UDC's srp calls the controller's wakeup. Returns False when the
    host is awake (nothing is sent), True once it has woken."""
    state = udc_state()
    if state == "configured":
        return False
    if state != "suspended":
        raise BenchError("no USB host connected (UDC state: %s)" % state)
    write("%s/%s/srp" % (UDC_CLASS, udc_name()), "1")
    deadline = clock() + WAKE_TIMEOUT
    since = None
    while since is not None or clock() < deadline:
        if udc_state() == "configured":
            if since is None:
                since = clock()
            elif clock() - since >= WAKE_HOLD:
                return True
        else:
            since = None
        sleep(0.1)
    raise BenchError("the host did not wake within %d s: it has not armed the keyboard for wakeup, "
                     "or the controller cannot send it" % WAKE_TIMEOUT)


def wake():
    need_root()
    need_gadget()
    print("woke the host" if wake_host() else "the host is awake")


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
    # Self-powered (the Pi has its own supply) and remote wakeup, so the host
    # can arm the keyboard to wake it (see wake_host).
    write(CONFIG + "/bmAttributes", "0xe0")
    write(CONFIG + "/MaxPower", "2")

    hid = GADGET + "/functions/hid.usb0"
    os.mkdir(hid)
    write(hid + "/protocol", "1")
    write(hid + "/subclass", "1")
    write(hid + "/report_length", "8")
    # No interrupt OUT endpoint: the host sends LED reports on endpoint 0.
    write(hid + "/no_out_endpoint", "1")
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
    if os.path.isdir(BENCH_DIR):
        drive_restore()
    bind_udc()


def bind_udc():
    deadline = time.monotonic() + 15
    while True:
        udcs = sorted(os.listdir(UDC_CLASS)) if os.path.isdir(UDC_CLASS) else []
        if udcs:
            break
        if time.monotonic() > deadline:
            raise BenchError("no USB device controller in %s (dtoverlay=dwc2,dr_mode=peripheral?)" % UDC_CLASS)
        time.sleep(0.2)
    write(GADGET + "/UDC", udcs[0])
    # The serial holder must keep ttyGS0 read (see serial_hold).
    subprocess.run(["systemctl", "start", "--no-block", "bench-serial.service"], capture_output=True)


def gadget_down():
    """Unbinds and removes the gadget, whatever functions it holds."""
    need_root()
    if not os.path.isdir(GADGET):
        return
    # Removing the serial function waits until ttyGS0 is closed.
    subprocess.run(["systemctl", "stop", "bench-serial.service"], capture_output=True)
    if udc_name():
        write(GADGET + "/UDC", "")
    for config in glob.glob(GADGET + "/configs/*"):
        for link in os.listdir(config):
            if os.path.islink(os.path.join(config, link)):
                os.unlink(os.path.join(config, link))
        for strings in glob.glob(config + "/strings/*"):
            os.rmdir(strings)
        os.rmdir(config)
    for function in glob.glob(GADGET + "/functions/*"):
        os.rmdir(function)
    for strings in glob.glob(GADGET + "/strings/*"):
        os.rmdir(strings)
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
        wake_host()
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
    if os.path.exists(DRIVE_STATE):
        os.remove(DRIVE_STATE)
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
    write_atomic(DRIVE_STATE, path + "\n", 0o644)


def drive_restore():
    """Loads the drive file that was loaded before the reboot, if it is still there."""
    path = read(DRIVE_STATE)
    if path and os.path.isfile(path) and not drive_file():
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


SERIAL_LOG = "/run/bench-serial.log"
SERIAL_LOG_MAX = 1 << 20


def append_bounded(path, data, limit=SERIAL_LOG_MAX):
    """Appends data to path; past limit bytes, keeps only the newer half."""
    with open(path, "ab") as f:
        f.write(data)
        size = f.tell()
    if size > limit:
        with open(path, "rb") as f:
            f.seek(size - limit // 2)
            tail = f.read()
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(tail)
        os.replace(tmp, path)


def serial_hold():
    """Run by bench-serial.service: keeps /dev/ttyGS0 open and read, so the
    serial function's OUT endpoint always has requests queued. Without a
    reader, bytes the host writes (ModemManager probes a new ttyACM with AT
    commands) stall in the dwc2 controller's shared receive FIFO and hold up
    every OUT endpoint, the network's included. What arrives goes to
    SERIAL_LOG for bench serial read."""
    need_root()
    while True:
        try:
            fd = os.open(TTYGS, os.O_RDWR | os.O_NOCTTY)
        except OSError:
            time.sleep(1)  # no gadget yet, or it is being re-created
            continue
        try:
            tty.setraw(fd)
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                append_bounded(SERIAL_LOG, chunk)
        finally:
            # A hang-up (host reset, gadget re-created) ends the reads: open
            # the port again, so the new one has a reader too.
            os.close(fd)
        time.sleep(0.5)


def serial_read(timeout):
    """Prints the lines that arrive within timeout seconds, from the log
    bench-serial.service keeps."""
    need_root()
    need_gadget()
    if not os.path.exists(SERIAL_LOG):
        open(SERIAL_LOG, "ab").close()
    with open(SERIAL_LOG, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
    buf = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        size = os.path.getsize(SERIAL_LOG)
        if size < pos:  # the holder trimmed the log: continue from its new end
            pos = size
        if size > pos:
            with open(SERIAL_LOG, "rb") as f:
                f.seek(pos)
                chunk = f.read()
            pos += len(chunk)
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                print(line.rstrip(b"\r").decode(errors="replace"), flush=True)
        time.sleep(0.1)
    if buf:
        print(buf.rstrip(b"\r").decode(errors="replace"), flush=True)


# Settings
#
# The settings partition (label bench-settings, mounted read-only on
# /etc/bench-settings) holds settings.json (host name, user, SSH public keys,
# Wi-Fi country), wifi.json (networks: SSID and WPA2 PSK) and ssh/ (the host
# keys). flash.py writes the first two, bench-firstboot the host keys.

SETTINGS_DIR = "/etc/bench-settings"
SETTINGS_FILE = "settings.json"
WIFI_FILE = "wifi.json"
WPA_CONF = "/etc/wpa_supplicant/wpa_supplicant-wlan0.conf"
FIRST_USER_UID = 1000  # the image's user, renamed to the one in the settings
HOSTNAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
KEY_TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-")


def wpa_psk(ssid, password):
    """The WPA2 pre-shared key: PBKDF2-SHA1 of the passphrase over the SSID."""
    if not 8 <= len(password) <= 63:
        raise BenchError("a WPA2 password has 8 to 63 characters")
    return hashlib.pbkdf2_hmac("sha1", password.encode(), ssid.encode(), 4096, 32).hex()


def key_fingerprint(key):
    """SHA256:<base64> as ssh-keygen -l prints it."""
    try:
        blob = base64.b64decode(key.split()[1], validate=True)
    except (IndexError, ValueError):
        raise BenchError("not an SSH public key: %r" % key[:40])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def parse_public_key(text):
    if "PRIVATE KEY" in text:
        raise BenchError("that is a private key: give the .pub file")
    keys = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
    if len(keys) != 1 or not keys[0].startswith(KEY_TYPES):
        raise BenchError("expected one SSH public key")
    key_fingerprint(keys[0])
    return keys[0]


def write_atomic(path, text, mode=0o600):
    """Write a new file, fsync it, rename it over the old one, fsync the
    directory."""
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.rename(tmp, path)
    dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def remount_settings(writable):
    subprocess.run(["mount", "-o", "remount," + ("rw" if writable else "ro"), SETTINGS_DIR], check=True)


class Settings:
    def __init__(self, path=SETTINGS_DIR, remount=remount_settings):
        self.path = path
        self.remount = remount
        try:
            with open(os.path.join(path, SETTINGS_FILE)) as f:
                self.data = json.load(f)
        except (OSError, ValueError) as e:
            raise BenchError("cannot read %s: %s" % (os.path.join(path, SETTINGS_FILE), e))
        try:
            with open(os.path.join(path, WIFI_FILE)) as f:
                self.networks = json.load(f)["networks"]
        except FileNotFoundError:
            self.networks = []
        except (OSError, ValueError, KeyError) as e:
            raise BenchError("cannot read %s: %s" % (os.path.join(path, WIFI_FILE), e))

    def save(self):
        """Each file: remount read-write, write by rename, remount read-only."""
        self.remount(True)
        try:
            write_atomic(os.path.join(self.path, SETTINGS_FILE), json.dumps(self.data, indent=2) + "\n")
            write_atomic(os.path.join(self.path, WIFI_FILE), json.dumps({"networks": self.networks}, indent=2) + "\n")
        finally:
            os.sync()
            self.remount(False)

    def show(self, out=sys.stdout):
        print("hostname: %s" % self.data.get("hostname", ""), file=out)
        print("user: %s" % self.data.get("user", ""), file=out)
        for k in self.data.get("ssh_keys", []):
            parts = k.split()
            print("ssh key: %s %s %s" % (key_fingerprint(k), parts[0], " ".join(parts[2:])), file=out)
        print("wifi country: %s" % self.data.get("wifi_country", ""), file=out)
        for n in self.networks:
            print("wifi network: %s" % n["ssid"], file=out)

    def wifi_add(self, ssid, password):
        psk = wpa_psk(ssid, password)
        self.networks = [n for n in self.networks if n["ssid"] != ssid] + [{"ssid": ssid, "psk": psk}]
        self.save()

    def wifi_remove(self, ssid, in_use):
        if ssid not in [n["ssid"] for n in self.networks]:
            raise BenchError("no Wi-Fi network %r in the settings" % ssid)
        if ssid == in_use:
            raise BenchError("%r is the network in use: add and join another one first" % ssid)
        self.networks = [n for n in self.networks if n["ssid"] != ssid]
        self.save()

    def key_add(self, key):
        keys = self.data.setdefault("ssh_keys", [])
        if key_fingerprint(key) not in [key_fingerprint(k) for k in keys]:
            keys.append(key)
        self.save()

    def key_remove(self, fingerprint):
        keys = self.data.get("ssh_keys", [])
        left = [k for k in keys if key_fingerprint(k) != fingerprint]
        if len(left) == len(keys):
            raise BenchError("no SSH key with fingerprint %s" % fingerprint)
        if not left:
            raise BenchError("refusing to remove the last SSH key")
        self.data["ssh_keys"] = left
        self.save()

    def set_hostname(self, name):
        if not HOSTNAME_RE.fullmatch(name):
            raise BenchError("host name %r: use a-z, 0-9 and -" % name)
        self.data["hostname"] = name
        self.save()


def wifi_in_use():
    out = subprocess.run(["wpa_cli", "-i", "wlan0", "status"], capture_output=True, text=True).stdout
    m = re.search(r"^ssid=(.*)$", out, re.M)
    return m.group(1) if m and "wpa_state=COMPLETED" in out else None


def wpa_conf(country, networks):
    lines = ["ctrl_interface=DIR=/run/wpa_supplicant GROUP=netdev", "update_config=0", "country=" + country, ""]
    for n in networks:
        # SSID in hex and the PSK as 64 hex digits: nothing to escape.
        lines += ["network={", "\tssid=" + n["ssid"].encode().hex(), "\tscan_ssid=1", "\tkey_mgmt=WPA-PSK",
                  "\tpsk=" + n["psk"], "}", ""]
    return "\n".join(lines)


def apply_hostname(name):
    write_atomic("/etc/hostname", name + "\n", 0o644)
    with open("/etc/hosts") as f:
        hosts = [l for l in f.read().splitlines() if not l.startswith("127.0.1.1")]
    write_atomic("/etc/hosts", "\n".join(hosts + ["127.0.1.1\t" + name]) + "\n", 0o644)
    subprocess.run(["hostname", name], check=True)
    # avahi announces the name it read at start-up.
    subprocess.run(["systemctl", "try-restart", "--no-block", "avahi-daemon.service"], capture_output=True)


def apply_user(name, keys):
    import pwd

    if not USER_RE.fullmatch(name) or name == "root":
        raise BenchError("bad user name %r in the settings" % name)
    try:
        pwd.getpwnam(name)
    except KeyError:
        old = pwd.getpwuid(FIRST_USER_UID).pw_name
        subprocess.run(["usermod", "-l", name, "-d", "/home/" + name, "-m", old], check=True)
        subprocess.run(["groupmod", "-n", name, old], check=True)
    subprocess.run(["usermod", "-p", "*", "-aG", "sudo", name], check=True)
    user = pwd.getpwnam(name)
    ssh = os.path.join(user.pw_dir, ".ssh")
    os.makedirs(ssh, mode=0o700, exist_ok=True)
    os.chown(ssh, user.pw_uid, user.pw_gid)
    path = os.path.join(ssh, "authorized_keys")
    write_atomic(path, "".join(k + "\n" for k in keys), 0o600)
    os.chown(path, user.pw_uid, user.pw_gid)


def apply_host_keys(settings_dir):
    for src in sorted(glob.glob(os.path.join(settings_dir, "ssh", "ssh_host_*"))):
        dst = os.path.join("/etc/ssh", os.path.basename(src))
        with open(src) as f:
            write_atomic(dst, f.read(), 0o644 if src.endswith(".pub") else 0o600)


def apply_wifi(country, networks, live):
    write_atomic(WPA_CONF, wpa_conf(country, networks), 0o600)
    subprocess.run(["rfkill", "unblock", "wifi"], check=False)
    if live:
        subprocess.run(["wpa_cli", "-i", "wlan0", "reconfigure"], check=False, capture_output=True)


def settings_apply(s, live=False):
    d = s.data
    apply_hostname(d["hostname"])
    apply_user(d["user"], d.get("ssh_keys", []))
    apply_host_keys(s.path)
    apply_wifi(d.get("wifi_country", "00"), s.networks, live)


def settings_command(args):
    need_root()  # the settings files are root's, mode 0600
    s = Settings()
    if args.action == "show":
        s.show()
        return
    if args.action == "apply":
        settings_apply(s)
    elif args.action == "wifi":
        if args.op == "add":
            password = getpass.getpass("Wi-Fi password for %s (hidden): " % args.ssid)
            s.wifi_add(args.ssid, password)
            apply_wifi(s.data.get("wifi_country", "00"), s.networks, live=True)
        else:
            s.wifi_remove(args.ssid, wifi_in_use())
            apply_wifi(s.data.get("wifi_country", "00"), s.networks, live=True)
    elif args.action == "key":
        if args.op == "add":
            with open(args.arg) as f:
                s.key_add(parse_public_key(f.read()))
        else:
            s.key_remove(args.arg)
        apply_user(s.data["user"], s.data["ssh_keys"])
    elif args.action == "hostname":
        s.set_hostname(args.name)
        apply_hostname(args.name)


# Updates
#
# Two root slots: a (partition 5) and b (partition 6). The boot partition holds
# the shared firmware, config.txt (current slot) and, during an update,
# tryboot.txt (the other slot), and one directory per slot with its kernel,
# initramfs, device trees, overlays, cmdline.txt and bench-version.

BOOT = "/boot"
UPDATE_DIR = BENCH_DIR + "/update"
PENDING = UPDATE_DIR + "/pending.json"
LAST = UPDATE_DIR + "/last"
SLOT_PARTITION = {"a": 5, "b": 6}
TRYBOOT_FLAG = "/proc/device-tree/chosen/bootloader/tryboot"
HEALTH_TIMEOUT = 120
SECTOR = 512


def parse_mbr(sector):
    """The four primary entries of an MBR (or EBR) sector:
    [(type, start sector, size in sectors)]; empty entries are (0, 0, 0)."""
    if len(sector) < 512 or sector[510:512] != b"\x55\xaa":
        raise BenchError("no MBR signature")
    entries = []
    for i in range(4):
        e = sector[446 + 16 * i : 462 + 16 * i]
        entries.append((e[4], int.from_bytes(e[8:12], "little"), int.from_bytes(e[12:16], "little")))
    return entries


def image_layout(read_at):
    """Where an image keeps its boot partition and slot A root (partition 5):
    {"boot": (start, size), "root": (start, size)} in bytes. read_at(offset,
    n) returns n bytes of the uncompressed image."""
    primary = parse_mbr(read_at(0, SECTOR))
    boot = primary[0]
    ext = [e for e in primary if e[0] in (0x05, 0x0F)]
    if boot[0] not in (0x0B, 0x0C) or not ext:
        raise BenchError("not a bench image: no vfat partition 1 or no extended partition")
    ext_start = ext[0][1]
    logical = parse_mbr(read_at(ext_start * SECTOR, SECTOR))[0]
    if logical[0] != 0x83:
        raise BenchError("not a bench image: partition 5 is not Linux")
    return {
        "boot": (boot[1] * SECTOR, boot[2] * SECTOR),
        "root": ((ext_start + logical[1]) * SECTOR, logical[2] * SECTOR),
    }


def current_slot(cmdline):
    m = re.search(r"\broot=PARTUUID=([0-9a-f]{8})-0([56])\b", cmdline)
    if not m:
        raise BenchError("cannot tell the slot from the kernel command line")
    return {"5": "a", "6": "b"}[m.group(2)]


def other_slot(slot):
    return {"a": "b", "b": "a"}[slot]


def slot_config(config_text, slot):
    """config.txt (or tryboot.txt) for a slot: os_prefix=<slot>/."""
    line = "os_prefix=%s/" % slot
    if re.search(r"^os_prefix=.*$", config_text, re.M):
        return re.sub(r"^os_prefix=.*$", line, config_text, flags=re.M)
    return config_text.rstrip("\n") + "\n\n[all]\n" + line + "\n"


def slot_cmdline(cmdline, disk_id, slot):
    return re.sub(r"\broot=\S+", "root=PARTUUID=%s-%02d" % (disk_id, SLOT_PARTITION[slot]), cmdline.strip()) + "\n"


def commit(boot=BOOT):
    """config.txt becomes what tryboot.txt says (new file, fsync, rename)."""
    tryboot = os.path.join(boot, "tryboot.txt")
    with open(tryboot) as f:
        text = f.read()
    write_atomic(os.path.join(boot, "config.txt"), text, 0o644)
    os.remove(tryboot)


def health_decision(checks):
    """checks: [(name, ok, detail)] -> (ok, reason of the first failure)."""
    for name, ok, detail in checks:
        if not ok:
            return False, "%s: %s" % (name, detail)
    return True, "all checks passed"


def ipv4_address(ifname):
    """The interface's IPv4 address (SIOCGIFADDR), or None. The image has no
    ip command."""
    import fcntl
    import socket
    import struct

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            res = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", ifname.encode()[:15]))
        except OSError:
            return None
    return socket.inet_ntoa(res[20:24])


def sshd_listening():
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                for line in f.readlines()[1:]:
                    fields = line.split()
                    if fields[1].endswith(":0016") and fields[3] == "0A":
                        return True
        except OSError:
            pass
    return False


def health_checks():
    st = subprocess.run([sys.executable, os.path.abspath(__file__), "status"], capture_output=True, text=True)
    return [
        ("gadget", bool(udc_name()), "not bound to a USB controller"),
        ("wifi", ipv4_address("wlan0") is not None, "no IPv4 address on wlan0"),
        ("sshd", sshd_listening(), "nothing listening on port 22"),
        ("bench status", st.returncode == 0, "exit %d: %s" % (st.returncode, st.stderr.strip())),
    ]


def disk_id(disk):
    with open(disk, "rb") as f:
        mbr = f.read(SECTOR)
    return "%08x" % int.from_bytes(mbr[440:444], "little")


def boot_disk():
    src = subprocess.run(["findmnt", "-n", "-o", "SOURCE", BOOT], capture_output=True, text=True, check=True).stdout.strip()
    parent = subprocess.run(["lsblk", "-n", "-o", "PKNAME", src], capture_output=True, text=True, check=True).stdout.strip()
    return "/dev/" + parent


def partition_device(disk, number):
    return "%s%s%d" % (disk, "p" if disk[-1].isdigit() else "", number)


def check_sha256(image):
    sums = image + ".sha256"
    try:
        with open(sums) as f:
            want = f.read().split()[0].lower()
    except (OSError, IndexError):
        raise BenchError("no checksum file %s" % sums)
    h = hashlib.sha256()
    with open(image, "rb") as f:
        for chunk in iter(lambda: f.read(4 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != want:
        raise BenchError("%s does not match %s" % (image, sums))


def copy_range(src, start, size, dst_fd):
    src.seek(start)
    left = size
    while left:
        chunk = src.read(min(left, 4 << 20))
        if not chunk:
            raise BenchError("the image ends early")
        view = memoryview(chunk)
        while view:
            view = view[os.write(dst_fd, view) :]
        left -= len(chunk)
    os.fsync(dst_fd)


def step(text):
    print("bench update: " + text, flush=True)


def update_install(image):
    need_root()
    image = os.path.abspath(image)
    step("checking %s against its .sha256" % os.path.basename(image))
    check_sha256(image)
    with open("/proc/cmdline") as f:
        cur = current_slot(f.read())
    new = other_slot(cur)
    disk = boot_disk()
    target = partition_device(disk, SLOT_PARTITION[new])
    target_size = int(open("/sys/class/block/%s/size" % os.path.basename(target)).read()) * SECTOR
    os.makedirs(UPDATE_DIR, exist_ok=True)
    boot_img = os.path.join(UPDATE_DIR, "boot.vfat")
    with lzma.open(image, "rb") as src:
        def read_at(offset, n):
            src.seek(offset)
            return src.read(n)

        layout = image_layout(read_at)
        boot_start, boot_size = layout["boot"]
        root_start, root_size = layout["root"]
        if root_size > target_size:
            raise BenchError("the image's root (%d MiB) does not fit slot %s (%d MiB)" % (root_size >> 20, new, target_size >> 20))
        step("current slot %s; writing the new image into slot %s (%s)" % (cur, new, target))
        fd = os.open(boot_img, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            copy_range(src, boot_start, boot_size, fd)
        finally:
            os.close(fd)
        step("writing the root file system (%d MiB) to %s" % (root_size >> 20, target))
        fd = os.open(target, os.O_WRONLY | os.O_EXCL)
        try:
            copy_range(src, root_start, root_size, fd)
        finally:
            os.close(fd)
    step("growing it to fill the slot")
    subprocess.run(["e2fsck", "-f", "-y", target], check=False, capture_output=True)
    subprocess.run(["resize2fs", target], check=True, capture_output=True)
    r = subprocess.run(["e2fsck", "-n", "-f", target], capture_output=True, text=True)
    if r.returncode != 0:
        raise BenchError("e2fsck -n of %s: %s" % (target, (r.stdout + r.stderr).strip().splitlines()[-1:]))
    step("e2fsck -n of %s: clean" % target)

    mnt = "/run/bench-update-boot"
    os.makedirs(mnt, exist_ok=True)
    subprocess.run(["mount", "-o", "loop,ro", boot_img, mnt], check=True)
    try:
        src_slot = os.path.join(mnt, "a")
        dst = os.path.join(BOOT, new)
        staging = dst + ".new"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(src_slot, staging, copy_function=shutil.copyfile)
        with open(os.path.join(staging, "cmdline.txt")) as f:
            cmdline = slot_cmdline(f.read(), disk_id(disk), new)
        write_atomic(os.path.join(staging, "cmdline.txt"), cmdline, 0o644)
        shutil.rmtree(dst, ignore_errors=True)
        os.rename(staging, dst)
        step("slot %s boot files in %s/; cmdline.txt: %s" % (new, dst, cmdline.strip()))
        changed = []
        for name in sorted(os.listdir(mnt)):
            path = os.path.join(mnt, name)
            if not os.path.isfile(path) or name in ("config.txt", "tryboot.txt"):
                continue
            here = os.path.join(BOOT, name)
            with open(path, "rb") as f:
                data = f.read()
            if os.path.exists(here):
                with open(here, "rb") as f:
                    if f.read() == data:
                        continue
            fd = os.open(here + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.rename(here + ".new", here)
            changed.append(name)
        step("firmware files replaced (shared by both slots, not rolled back): %s" % ", ".join(changed) if changed else "firmware files unchanged")
        with open(os.path.join(mnt, "config.txt")) as f:
            write_atomic(os.path.join(BOOT, "tryboot.txt"), slot_config(f.read(), new), 0o644)
        step("tryboot.txt points at slot %s" % new)
        version = (open(os.path.join(dst, "bench-version")).read().strip() if os.path.exists(os.path.join(dst, "bench-version")) else "unknown")
    finally:
        subprocess.run(["umount", mnt], check=False)
        os.remove(boot_img)
    write_atomic(PENDING, json.dumps({"slot": new, "version": version, "image": os.path.basename(image)}) + "\n", 0o644)
    os.sync()
    step("installed %s in slot %s; run bench update try to boot it once" % (version, new))


def update_try():
    need_root()
    try:
        with open(PENDING) as f:
            pending = json.load(f)
    except (OSError, ValueError):
        raise BenchError("nothing installed: run bench update install first")
    with open("/proc/cmdline") as f:
        cur = current_slot(f.read())
    if pending.get("slot") == cur or not os.path.exists(os.path.join(BOOT, "tryboot.txt")):
        raise BenchError("no installed update for the other slot: run bench update install first")
    pending["tried"] = True
    write_atomic(PENDING, json.dumps(pending) + "\n", 0o644)
    os.sync()
    step("rebooting once into slot %s (tryboot)" % pending["slot"])
    subprocess.run(["systemctl", "reboot", "--reboot-argument=0 tryboot"], check=True)


def is_tryboot():
    try:
        with open(TRYBOOT_FLAG, "rb") as f:
            return int.from_bytes(f.read()[:4], "big") == 1
    except OSError:
        return False


def record(text):
    os.makedirs(UPDATE_DIR, exist_ok=True)
    write_atomic(LAST, "%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), text), 0o644)
    print("bench update: " + text, flush=True)


def update_check():
    """Run at every boot by bench-update-check.service."""
    need_root()
    with open("/proc/cmdline") as f:
        cur = current_slot(f.read())
    try:
        with open(PENDING) as f:
            pending = json.load(f)
    except (OSError, ValueError):
        pending = None
    if is_tryboot() and pending and pending.get("slot") == cur:
        deadline = time.monotonic() + HEALTH_TIMEOUT
        while True:
            ok, reason = health_decision(health_checks())
            if ok or time.monotonic() > deadline:
                break
            time.sleep(5)
        version = pending.get("version", "?")
        if ok:
            commit()
            record("committed: slot %s (%s) is current" % (cur, version))
            if os.path.exists(PENDING):
                os.remove(PENDING)
            os.sync()
            return
        record("failed: slot %s (%s): %s; back to slot %s" % (cur, version, reason, other_slot(cur)))
        pending["recorded"] = True
        write_atomic(PENDING, json.dumps(pending) + "\n", 0o644)
        os.sync()
        subprocess.run(["systemctl", "reboot"], check=False)
        return
    if pending and pending.get("tried") and pending.get("slot") != cur:
        # The new slot records a failed health check itself; a reset or a
        # panic leaves nothing, so it is recorded here.
        if not pending.get("recorded"):
            record("failed: slot %s (%s) did not finish booting (reset by the watchdog or a panic); slot %s is current"
                   % (pending["slot"], pending.get("version", "?"), cur))
        for path in (PENDING, os.path.join(BOOT, "tryboot.txt")):
            if os.path.exists(path):
                os.remove(path)
        os.sync()


def update_status():
    with open("/proc/cmdline") as f:
        cur = current_slot(f.read())
    print("current slot: %s" % cur)
    print("tryboot: %s" % ("yes" if is_tryboot() else "no"))
    for slot in ("a", "b"):
        path = os.path.join(BOOT, slot, "bench-version")
        version = open(path).read().strip() if os.path.exists(path) else "empty"
        print("slot %s: %s%s" % (slot, version, " (current)" if slot == cur else ""))
    if not os.path.ismount(BENCH_DIR):
        # The update state lives on /srv/bench; early in a boot it may not be
        # mounted yet.
        print("pending: unknown (%s not mounted)" % BENCH_DIR)
        print("last update: unknown (%s not mounted)" % BENCH_DIR)
        return
    if os.path.exists(PENDING):
        with open(PENDING) as f:
            p = json.load(f)
        print("pending: slot %s, %s%s" % (p["slot"], p.get("version", "?"), ", tried" if p.get("tried") else ", not tried yet"))
    else:
        print("pending: none")
    print("last update: %s" % (open(LAST).read().strip() if os.path.exists(LAST) else "none"))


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


# Network sharing
#
# With sharing on, the host on the USB link reaches the internet through the
# Pi: the DHCP server on usb0 offers the Pi as router and DNS server, the
# nftables table below forwards and masquerades usb0 traffic out of wlan0, and
# systemd-resolved answers DNS on the Pi's USB address. Every piece lives in
# /run or in the kernel, so sharing is off after every boot.

USB_ADDRESS = "10.42.0.1"
USB_SUBNET = "10.42.0.0/24"
SHARE_TABLE = "bench"  # the one nftables table bench owns (family inet)
SHARE_DHCP = "/run/systemd/network/10-usb0.network.d/50-bench-share.conf"
SHARE_DNS = "/run/systemd/resolved.conf.d/50-bench-share.conf"
IP_FORWARD = "/proc/sys/net/ipv4/ip_forward"

SHARE_DHCP_TEXT = """# bench net share on: offer this Pi as router and DNS server.
[DHCPServer]
EmitRouter=yes
EmitDNS=yes
DNS=%s
""" % USB_ADDRESS

SHARE_DNS_TEXT = """# bench net share on: the stub resolver also answers on the USB link.
[Resolve]
DNSStubListenerExtra=%s
""" % USB_ADDRESS

# Forward only from the USB link out through Wi-Fi, and the replies back.
SHARE_RULES = """table inet %(t)s {
    chain forward {
        type filter hook forward priority filter; policy drop;
        ct state established,related accept
        iifname "usb0" oifname "wlan0" accept
    }
    chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        ip saddr %(net)s oifname "wlan0" masquerade
    }
}
""" % {"t": SHARE_TABLE, "net": USB_SUBNET}


def run_checked(cmd, input=None):
    try:
        r = subprocess.run(cmd, input=input, capture_output=True, text=True)
    except OSError as e:
        raise BenchError("%s: %s" % (cmd[0], e.strerror))
    if r.returncode != 0:
        raise BenchError("%s: %s" % (" ".join(cmd), (r.stderr or r.stdout).strip() or "exit %d" % r.returncode))
    return r


def share_table_exists():
    try:
        r = subprocess.run(["nft", "list", "table", "inet", SHARE_TABLE], capture_output=True, text=True)
    except OSError:
        return False
    return r.returncode == 0


def share_parts():
    """Which parts of sharing are in place. Only root can list the nftables
    table; without root it is left out."""
    parts = {
        "forwarding": read(IP_FORWARD) == "1",
        "DHCP router and DNS": os.path.exists(SHARE_DHCP),
        "DNS on " + USB_ADDRESS: os.path.exists(SHARE_DNS),
    }
    if os.geteuid() == 0:
        parts["nftables table"] = share_table_exists()
    return parts


def share_state(parts=None):
    parts = share_parts() if parts is None else parts
    if all(parts.values()):
        return "on"
    if not any(parts.values()):
        return "off"
    return "partly on (%s; run bench net share on or off)" % ", ".join(
        "%s %s" % (name, "yes" if v else "no") for name, v in parts.items())


def share_apply():
    """Makes resolved and networkd take the drop-ins as they are now."""
    run_checked(["systemctl", "restart", "systemd-resolved.service"])
    run_checked(["networkctl", "reload"])


def share_on():
    need_root()
    if not os.path.isdir("/sys/class/net/usb0"):
        raise BenchError("no usb0: the gadget's network function is not up")
    # Replace the table in one transaction, whether it exists or not.
    run_checked(["nft", "-f", "-"], input="add table inet %s\ndelete table inet %s\n%s" % (
        SHARE_TABLE, SHARE_TABLE, SHARE_RULES))
    write(IP_FORWARD, "1")
    for path, text in ((SHARE_DHCP, SHARE_DHCP_TEXT), (SHARE_DNS, SHARE_DNS_TEXT)):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, text, 0o644)
    share_apply()
    print("sharing on: usb0 forwarded and masqueraded out through wlan0; DNS answers on %s" % USB_ADDRESS)
    print("a host on the USB link gets %s as router and DNS server when it renews its DHCP lease" % USB_ADDRESS)


def share_off():
    need_root()
    if share_table_exists():
        run_checked(["nft", "delete", "table", "inet", SHARE_TABLE])
    write(IP_FORWARD, "0")
    for path in (SHARE_DHCP, SHARE_DNS):
        if os.path.exists(path):
            os.remove(path)
    share_apply()
    print("sharing off: no forwarding; the DHCP server offers no router and no DNS")
    print("a host on the USB link drops the route through %s when it renews its DHCP lease" % USB_ADDRESS)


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
    print("sharing: " + share_state())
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

    sub.add_parser("wake", help="wake a sleeping host by USB remote wakeup")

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
    ssub.add_parser("hold", help="keep /dev/ttyGS0 open and log it (bench-serial.service)")

    n = sub.add_parser("net", help="the USB network link")
    nsub = n.add_subparsers(dest="action", metavar="action")
    nsub.required = True
    sh = nsub.add_parser("share", help="share the Pi's Wi-Fi with the USB host")
    sh.add_argument("state", choices=["on", "off", "status"])

    sub.add_parser("status", help="gadget, host, drive, lease, sharing, power and space")

    st = sub.add_parser("settings", help="host name, user, SSH keys, Wi-Fi (the settings partition)")
    stsub = st.add_subparsers(dest="action", metavar="action")
    stsub.required = True
    stsub.add_parser("show", help="the settings; never a password")
    stsub.add_parser("apply", help="apply the settings to the running system (at boot)")
    w = stsub.add_parser("wifi", help="add or remove a Wi-Fi network")
    w.add_argument("op", choices=["add", "remove"])
    w.add_argument("ssid")
    kk = stsub.add_parser("key", help="add an SSH public key file, or remove a key by fingerprint")
    kk.add_argument("op", choices=["add", "remove"])
    kk.add_argument("arg", metavar="file|fingerprint")
    h = stsub.add_parser("hostname", help="change the host name")
    h.add_argument("name")

    u = sub.add_parser("update", help="install a new image into the other slot and try it")
    usub = u.add_subparsers(dest="action", metavar="action")
    usub.required = True
    ui = usub.add_parser("install", help="write an .img.xz into the other slot")
    ui.add_argument("image")
    usub.add_parser("try", help="boot the other slot once (tryboot)")
    usub.add_parser("status", help="slots, versions and the last update")
    usub.add_parser("check", help="commit or abandon a tryboot (at boot)")

    args = p.parse_args(argv)
    if args.cmd == "gadget":
        gadget_up() if args.action == "up" else gadget_down()
    elif args.cmd == "key":
        key(args.keys, args.hold, args.gap)
    elif args.cmd == "type":
        type_text(" ".join(args.text), args.hold, args.gap)
    elif args.cmd == "wake":
        wake()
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
        elif args.action == "hold":
            serial_hold()
        else:
            serial_read(args.timeout)
    elif args.cmd == "net":
        if args.state == "on":
            share_on()
        elif args.state == "off":
            share_off()
        else:
            print("sharing: " + share_state())
    elif args.cmd == "settings":
        settings_command(args)
    elif args.cmd == "update":
        {"install": lambda: update_install(args.image), "try": update_try, "status": update_status,
         "check": update_check}[args.action]()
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
