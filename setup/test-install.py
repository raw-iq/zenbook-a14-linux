#!/usr/bin/env python3
"""Test install: a fresh Ubuntu Concept install on the lab Zenbook A14, run from the Pi bench.

Runs on the Pi from a copy of this repository under /srv/bench, as root. It replaces the laptop's
Linux and keeps Windows: it saves the laptop's notes and recorded installer configuration, boots
the Concept image from the bench drive, starts SSH in the live session by typing on the bench
keyboard, deletes the old Linux partitions, runs the installer with the recorded configuration
(one ext4 root in the freed space, no encryption) and checks the new install over SSH.

Every credential comes from what the Pi and the laptop already hold: the user name and SSH keys
from the Pi's settings, the password hash from the laptop's recorded installer configuration,
the Wi-Fi networks from the Pi's settings. Passwords and hashes go to the laptop on SSH's
standard input and are never printed or logged.

Commands:
  run [--from-step N] [--to-step N] [--via api|image] [--backup PATH]... [--bundle REPO]...
      [--restore PATH]...                 the test install (steps 1 to 7); step 1 backs the
                                          laptop up to /srv/bench/backup/<date>/, step 7 puts
                                          the --restore paths back
  key                                     make the Pi's SSH key and print its public key
  settings                                what the Pi's settings give, without secrets
  check-table RECORDED CURRENT [LSBLK]    compare two partition tables (sfdisk --json) and
                                          name the old Linux partitions step 4 would delete
  config RECORDED TABLE OUT               build the autoinstall configuration into OUT (mode
                                          0600) from a recorded autoinstall-user-data
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import sys
import time
import urllib.request
import uuid
from pathlib import Path

BENCH = Path("/srv/bench")
WORK = BENCH / "test-install"
DRIVES = BENCH / "drives"
BACKUP = BENCH / "backup"
SETTINGS = Path("/etc/bench-settings")
PI_KEY = WORK / "id_ed25519"
LAPTOP = "10.42.0.2"
LIVE_USER = "ubuntu"

# The Concept image the test install boots. The image directory publishes no checksums, so the
# pin comes from the first download and changes only with the image name.
IMAGE_NAME = "stonking-desktop-arm64+x1e-20261113.iso"
IMAGE_URL = "https://people.canonical.com/~platform/images/ubuntu-concept/" + IMAGE_NAME
IMAGE_SHA256 = "f80f9ab8a191e8c1947d372a4237ec40a8949798e03e4ebca92654c10a067618"
IMAGE_LOADER = r"\EFI\BOOT\BOOTAA64.EFI"

GPT_LINUX = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
GPT_ESP = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
OLD_LINUX_FSTYPES = ["crypto_LUKS", "ext4"]

SSH_WAIT_TYPED = 120      # seconds for SSH to answer after the commands are typed
TYPE_ATTEMPTS = 3
INSTALL_WAIT = 60 * 60    # seconds for the new install to answer SSH after the installer

# Lab settings of the test laptop, put back by the late commands (they are not part of setup).
WATCHDOG_CONF = "[Manager]\nRuntimeWatchdogSec=30\nRebootWatchdogSec=30\n"
QCOM_WDT_SERVICE = """[Unit]
Description=Load the Qualcomm hardware watchdog driver (Ubuntu deny-lists it)
DefaultDependencies=no
After=systemd-modules-load.service
Before=sysinit.target

[Service]
Type=oneshot
ExecStart=/usr/sbin/modprobe qcom_wdt
RemainAfterExit=yes

[Install]
WantedBy=sysinit.target
"""
# The panic parameters only: the lab's saved GRUB default is not put back, so the laptop boots
# setup's default, and test kernels boot once with grub-reboot.
LAB_GRUB = """# Lab setup: reboot after a soft lockup, a hung task or a panic.
GRUB_CMDLINE_LINUX="${GRUB_CMDLINE_LINUX} softlockup_panic=1 hung_task_panic=1 panic=10"
GRUB_CMDLINE_LINUX="${GRUB_CMDLINE_LINUX} mem_sleep_default=s2idle"
"""
MASKED = ("sleep", "suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate")
# The lab settings files saved in step 1 (those that exist).
LAB_FILES = (["/etc/systemd/system.conf.d/90-watchdog.conf",
              "/etc/systemd/system/qcom-wdt.service",
              "/etc/systemd/system/sysinit.target.wants/qcom-wdt.service",
              "/etc/default/grub.d/90-lab.cfg", "/etc/sudoers.d/90-lab"]
             + [f"/etc/systemd/system/{t}.target" for t in MASKED])


class Failure(Exception):
    """A step failed; the message is the reason."""


# The run's log, on the Pi under /srv/bench/backup/ so it outlives the laptop's own log.
LOG = None


def say(*parts):
    line = " ".join([time.strftime("%H:%M:%S")] + [str(p) for p in parts])
    print(line, flush=True)
    if LOG is not None:
        with open(LOG, "a") as log:
            log.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + line[9:] + "\n")


# A reader for the YAML subset the installer writes (PyYAML block style): block mappings and
# sequences, indentless sequences, plain and quoted scalars, empty flow collections and flow
# sequences of plain scalars. Anything else is refused.

class YamlError(Failure):
    pass


KEY = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*):(?:\s+(.*))?$")


def yaml_scalar(text, number):
    text = text.strip()
    if (text and text[0] in "|>&*!") or text.startswith(("{", "[")) and text not in ("{}", "[]") and \
            not re.fullmatch(r"\[[^\[\]{}'\"]*\]", text):
        raise YamlError(f"line {number}: unsupported YAML {text[:20]!r}")
    if text == "[]":
        return []
    if text == "{}":
        return {}
    if text.startswith("["):
        return [yaml_scalar(part, number) for part in text[1:-1].split(",") if part.strip()]
    if text.startswith("'"):
        if not text.endswith("'") or len(text) < 2:
            raise YamlError(f"line {number}: unterminated quoted string")
        return text[1:-1].replace("''", "'")
    if text.startswith('"'):
        return json.loads(text)
    if text in ("null", "~", ""):
        return None
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    return text


def parse_yaml(text):
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise YamlError(f"line {number}: tab in indentation")
        lines.append([len(raw) - len(raw.lstrip()), stripped, number])
    position = 0

    def block(indent):
        content = lines[position][1]
        return sequence(indent) if content == "-" or content.startswith("- ") else mapping(indent)

    def mapping(indent):
        nonlocal position
        result = {}
        while position < len(lines) and lines[position][0] == indent and \
                not (lines[position][1] == "-" or lines[position][1].startswith("- ")):
            _, content, number = lines[position]
            match = KEY.match(content)
            if not match:
                raise YamlError(f"line {number}: expected 'key: value'")
            key, rest = match.group(1), match.group(2)
            position += 1
            if rest is None or rest == "":
                follow = lines[position] if position < len(lines) else None
                if follow and (follow[0] > indent or follow[0] == indent and
                               (follow[1] == "-" or follow[1].startswith("- "))):
                    result[key] = block(follow[0])
                else:
                    result[key] = None
            else:
                result[key] = yaml_scalar(rest, number)
        if position < len(lines) and lines[position][0] > indent:
            raise YamlError(f"line {lines[position][2]}: unexpected indentation")
        return result

    def sequence(indent):
        nonlocal position
        items = []
        while position < len(lines) and lines[position][0] == indent and \
                (lines[position][1] == "-" or lines[position][1].startswith("- ")):
            _, content, number = lines[position]
            rest = content[1:].strip()
            if not rest:
                position += 1
                items.append(block(lines[position][0]))
            elif KEY.match(rest):
                lines[position] = [indent + 2, rest, number]
                items.append(mapping(indent + 2))
            else:
                items.append(yaml_scalar(rest, number))
                position += 1
        return items

    if not lines:
        return None
    result = block(lines[0][0])
    if position != len(lines):
        raise YamlError(f"line {lines[position][2]}: unexpected content")
    return result


# The Pi's settings

def read_settings(settings_dir=SETTINGS, key=PI_KEY):
    """User, SSH keys (the settings' keys plus the Pi's own), Wi-Fi networks and country."""
    try:
        data = json.loads((Path(settings_dir) / "settings.json").read_text())
    except (OSError, ValueError) as error:
        raise Failure(f"cannot read the Pi's settings.json: {error}")
    try:
        networks = json.loads((Path(settings_dir) / "wifi.json").read_text())["networks"]
    except FileNotFoundError:
        networks = []
    except (OSError, ValueError, KeyError) as error:
        raise Failure(f"cannot read the Pi's wifi.json: {error}")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", data.get("user", "")):
        raise Failure(f"the Pi's settings name no valid user ({data.get('user')!r})")
    keys = list(data.get("ssh_keys", []))
    pub = Path(str(key) + ".pub")
    if pub.is_file():
        keys.append(pub.read_text().strip())
    for network in networks:
        if not re.fullmatch(r"[0-9a-f]{64}", network.get("psk", "")):
            raise Failure(f"Wi-Fi network {network.get('ssid')!r} has no 64-digit PSK")
        if re.search(r"[\x00-\x1f;\\/]", network.get("ssid", "")) or not network.get("ssid"):
            raise Failure(f"Wi-Fi network name {network.get('ssid')!r} cannot be written as a "
                          f"NetworkManager profile name")
    return {"user": data["user"], "keys": keys, "networks": networks,
            "country": data.get("wifi_country", "")}


def fingerprint(key):
    blob = base64.b64decode(key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def ensure_pi_key():
    """The Pi's own SSH key, kept on /srv/bench (the Pi's root is a RAM overlay)."""
    if not PI_KEY.is_file():
        WORK.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                        "a14-bench test install", "-f", str(PI_KEY)], check=True)
        say(f"made the Pi's SSH key {PI_KEY} ({fingerprint(PI_KEY.with_suffix('.pub').read_text())})")


# Partition tables

def table_of(sfdisk_json):
    """The partitiontable of sfdisk --json output (text, bytes or parsed)."""
    if isinstance(sfdisk_json, (str, bytes)):
        sfdisk_json = json.loads(sfdisk_json)
    return sfdisk_json["partitiontable"]


PARTITION_FIELDS = ("start", "size", "type", "uuid", "name", "attrs")


def partition_number(partition):
    return int(re.search(r"(\d+)$", partition["node"]).group(1))


def compare_tables(recorded, current, ignore=()):
    """The differences between two sfdisk tables; partitions numbered in ignore are skipped."""
    differences = []
    for field in ("label", "id", "device", "sectorsize", "firstlba", "lastlba"):
        if recorded.get(field) != current.get(field):
            differences.append(f"{field}: recorded {recorded.get(field)}, now "
                               f"{current.get(field)}")
    old = {partition_number(p): p for p in recorded["partitions"]}
    new = {partition_number(p): p for p in current["partitions"]}
    for number in sorted(set(old) | set(new)):
        if number in ignore:
            continue
        if number not in new:
            differences.append(f"partition {number} is gone")
        elif number not in old:
            differences.append(f"partition {number} is new")
        else:
            for field in PARTITION_FIELDS:
                if old[number].get(field) != new[number].get(field):
                    differences.append(f"partition {number} {field}: recorded "
                                       f"{old[number].get(field)}, now {new[number].get(field)}")
    return differences


def old_linux_partitions(config, table, lsblk=None):
    """The partitions the recorded install created (/boot and the LUKS volume), checked against
    the partition table: Linux filesystem type, not the EFI system partition, and (with lsblk)
    one ext4 and one LUKS volume. Returns their numbers."""
    storage = config["autoinstall"]["storage"]["config"]
    created = [a for a in storage if a.get("type") == "partition" and not a.get("preserve")]
    by_number = {partition_number(p): p for p in table["partitions"]}
    numbers = sorted(a["number"] for a in created)
    if len(numbers) != 2:
        raise Failure(f"the recorded install created {len(numbers)} partitions, not two "
                      f"(/boot and the LUKS volume)")
    sector = table.get("sectorsize", 512)
    for action in created:
        partition = by_number.get(action["number"])
        if partition is None:
            raise Failure(f"partition {action['number']} of the recorded install is not in the "
                          f"partition table")
        if partition["start"] * sector != action["offset"] or \
                partition["size"] * sector != action["size"]:
            raise Failure(f"partition {action['number']} is not where the recorded install put it")
        if partition["type"].upper() != GPT_LINUX:
            raise Failure(f"partition {action['number']} has type {partition['type']}, not "
                          f"Linux filesystem")
        if action.get("grub_device") or partition["type"].upper() == GPT_ESP:
            raise Failure(f"partition {action['number']} is the EFI system partition")
    if lsblk is not None:
        fstypes = {}

        def walk(devices):
            for device in devices:
                fstypes[device.get("path")] = device.get("fstype")
                walk(device.get("children", []))
        walk(lsblk["blockdevices"])
        types = sorted(fstypes.get(by_number[n]["node"]) or "none" for n in numbers)
        if types != OLD_LINUX_FSTYPES:
            raise Failure(f"partitions {numbers} hold {types}, not one LUKS volume and one ext4 "
                          f"/boot")
    ordered = sorted(created, key=lambda a: a["offset"])
    for first, second in zip(ordered, ordered[1:]):
        if first["offset"] + first["size"] != second["offset"]:
            raise Failure("the old Linux partitions are not next to each other")
    return numbers


# The autoinstall configuration

def late_commands(user):
    """Shell commands run in the live session with the new system on /target: the lab settings
    of the test laptop."""
    def put(path, text, mode):
        data = base64.b64encode(text.encode()).decode()
        return (f"mkdir -p {shlex.quote(str(Path(path).parent))} && echo {data} | base64 -d > "
                f"{shlex.quote(path)} && chmod {mode:o} {shlex.quote(path)}")
    commands = [
        put("/target/etc/sudoers.d/90-lab", f"{user} ALL=(ALL) NOPASSWD: ALL\n", 0o440),
        put("/target/etc/systemd/system.conf.d/90-watchdog.conf", WATCHDOG_CONF, 0o644),
        put("/target/etc/systemd/system/qcom-wdt.service", QCOM_WDT_SERVICE, 0o644),
        "mkdir -p /target/etc/systemd/system/sysinit.target.wants && ln -sfn "
        "/etc/systemd/system/qcom-wdt.service "
        "/target/etc/systemd/system/sysinit.target.wants/qcom-wdt.service",
        put("/target/etc/default/grub.d/90-lab.cfg", LAB_GRUB, 0o644),
    ]
    commands += [f"ln -sfn /dev/null /target/etc/systemd/system/{t}.target" for t in MASKED]
    return commands


def build_config(recorded, table, settings, deleted):
    """The recorded configuration with one ext4 root in the space of the deleted partitions, no
    encryption, every other partition kept, and the Pi's user and keys."""
    auto = json.loads(json.dumps(recorded["autoinstall"]))
    storage = auto["storage"]["config"]
    sector = table.get("sectorsize", 512)
    by_number = {partition_number(p): p for p in table["partitions"]}
    removed_ids = {a["id"] for a in storage if a.get("type") == "partition"
                   and a.get("number") in deleted}
    # Everything built on the removed partitions goes too (formats, LUKS, LVM, mounts).
    def refers(action):
        found = set()
        for field in ("volume", "device", "devices", "volgroup"):
            value = action.get(field)
            found |= set(value) if isinstance(value, list) else {value} if value else set()
        return found

    while True:
        more = {a["id"] for a in storage if a["id"] not in removed_ids and
                refers(a) & removed_ids}
        if not more:
            break
        removed_ids |= more
    kept = []
    for action in storage:
        if action["id"] in removed_ids:
            continue
        action = dict(action)
        if action.get("type") == "partition":
            partition = by_number.get(action["number"])
            if partition is None or partition["start"] * sector != action["offset"] or \
                    partition["size"] * sector != action["size"]:
                raise Failure(f"partition {action['number']} of the recorded configuration does "
                              f"not match the partition table")
            action.pop("resize", None)
            action["preserve"] = True
        elif action.get("type") in ("disk", "format") and not action.get("preserve"):
            raise Failure(f"recorded action {action['id']} would change a kept "
                          f"{action['type']}")
        kept.append(action)
    gone = sorted((a for a in storage if a.get("type") == "partition"
                   and a.get("number") in deleted), key=lambda a: a["offset"])
    disk = gone[0]["device"]
    root_partition = {"type": "partition", "id": "partition-a14-root", "device": disk,
                      "number": gone[0]["number"], "offset": gone[0]["offset"],
                      "size": gone[-1]["offset"] + gone[-1]["size"] - gone[0]["offset"],
                      "preserve": False, "wipe": "superblock", "grub_device": False}
    kept += [root_partition,
             {"type": "format", "id": "format-a14-root", "volume": "partition-a14-root",
              "fstype": "ext4", "preserve": False},
             {"type": "mount", "id": "mount-a14-root", "device": "format-a14-root", "path": "/"}]
    mounts = sorted((a for a in kept if a.get("type") == "mount"),
                    key=lambda a: a["path"].count("/") - (a["path"] == "/"))
    auto["storage"] = {"config": [a for a in kept if a.get("type") != "mount"] + mounts}
    identity = auto.get("identity") or {}
    if not str(identity.get("password", "")).startswith("$"):
        raise Failure("the recorded configuration holds no password hash")
    auto["identity"] = {"realname": identity.get("realname") or settings["user"],
                        "username": settings["user"], "hostname": identity["hostname"],
                        "password": identity["password"]}
    auto["ssh"] = {"install-server": True, "allow-pw": False,
                   "authorized-keys": settings["keys"]}
    auto.pop("network", None)  # the recorded one names the network adapter of that install
    auto["late-commands"] = late_commands(settings["user"])
    return {"autoinstall": auto}


def redacted(config):
    """A copy safe to print: no password hash, keys as fingerprints."""
    copy = json.loads(json.dumps(config))
    auto = copy["autoinstall"]
    if "password" in auto.get("identity", {}):
        auto["identity"]["password"] = "<hash>"
    auto["ssh"]["authorized-keys"] = [fingerprint(k) for k in auto["ssh"]["authorized-keys"]]
    for action in auto["storage"]["config"]:
        for field in ("keyfile", "recovery_keyfile", "key"):
            if field in action:
                action[field] = "<secret>"
    return copy


# The laptop over SSH and the bench

def ssh_argv(user, command):
    return ["ssh", "-i", str(PI_KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", f"{user}@{LAPTOP}", command]


def ssh(user, command, data=None, check=True, timeout=600):
    """Run command on the laptop; data (bytes) goes to its standard input."""
    argv = ssh_argv(user, command)
    try:
        result = subprocess.run(argv, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Failure(f"ssh {user}@{LAPTOP} {command.split()[0]}: no answer in {timeout} s")
    if check and result.returncode != 0:
        raise Failure(f"ssh {user}@{LAPTOP} {command.split()[0]} failed (exit "
                      f"{result.returncode}): {result.stderr.decode(errors='replace').strip()}")
    return result


def ssh_answers(user):
    return ssh(user, "true", check=False, timeout=30).returncode == 0


def bench(*args):
    result = subprocess.run(["bench", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    if result.returncode != 0:
        raise Failure(f"bench {' '.join(args[:2])} failed: {result.stdout.strip()}")
    return result.stdout


def pings():
    return subprocess.run(["ping", "-c", "1", "-W", "2", LAPTOP], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def wait_for(test, seconds, what):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return
        time.sleep(5)
    raise Failure(f"{what}: not within {seconds} s")


def state():
    path = WORK / "state.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def save_state(**values):
    data = state()
    data.update(values)
    write_private(WORK / "state.json", json.dumps(data, indent=2) + "\n", 0o644)


def write_private(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(text.encode() if isinstance(text, str) else text)
    os.chmod(path, mode)


def recorded_paths(folder=None):
    folder = Path(folder or state()["backup"])
    return {"config": folder / "autoinstall-user-data", "table": folder / "table.json",
            "lsblk": folder / "lsblk.json", "efi": folder / "efibootmgr-before.txt"}


def disk_path(config):
    disks = [a for a in config["autoinstall"]["storage"]["config"] if a.get("type") == "disk"
             and a.get("ptable")]
    if len(disks) != 1 or not str(disks[0].get("path", "")).startswith("/dev/"):
        raise Failure("the recorded configuration names no single disk")
    return disks[0]["path"]


# Steps

def laptop_paths(user, paths):
    """Absolute laptop paths, relative to / for tar; ~/ is the laptop user's home."""
    home = ssh(user, 'printf %s "$HOME"').stdout.decode()
    result = []
    for path in paths:
        path = home + path[1:] if path.startswith("~/") else path
        if not path.startswith("/"):
            raise Failure(f"backup path {path!r}: give it as ~/... or /...")
        result.append(path.lstrip("/"))
    return result


def save_tar(user, folder, name, paths, sudo=False):
    """Archive laptop paths into folder/name (mode 0600); check it with tar -t."""
    target = folder / name
    quoted = " ".join(shlex.quote(p) for p in paths)
    command = f"{'sudo ' if sudo else ''}tar -C / -cf - {quoted}"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        argv = ssh_argv(user, command)
        result = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise Failure(f"tar of {', '.join(paths)} on the laptop failed: "
                      f"{result.stderr.decode(errors='replace').strip()[-300:]}")
    listing = subprocess.run(["tar", "-tf", str(target)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    if listing.returncode != 0:
        raise Failure(f"{target} does not read back: {listing.stderr.strip()}")
    names = listing.stdout.splitlines()
    missing = [p for p in paths if not any(n.rstrip("/") == p or n.startswith(p + "/")
                                           for n in names)]
    if missing:
        raise Failure(f"{target} lacks {', '.join(missing)}")
    say(f"1 saved {name}: {len(names)} entries, {target.stat().st_size} bytes, tar -t reads it")
    return names


# On the laptop: a bundle of the branches no remote has, verified in the repository it came
# from; it prints the bundle's SHA-256 and heads and leaves the bundle at $1.
BUNDLE_SCRIPT = r'''
set -e
cd "$2"
neg=""
for remote in $(git remote); do
  for sha in $(git ls-remote "$remote" | cut -f 1 | sort -u); do
    git cat-file -e "$sha^{commit}" 2>/dev/null && neg="$neg ^$sha"
  done
done
git bundle create -q "$1" --branches $neg
git bundle verify -q "$1" >&2
sha256sum "$1" | cut -d " " -f 1
git remote get-url "$(git remote | head -n 1)"
git bundle list-heads "$1"
'''


def save_bundle(user, folder, repo):
    """A git bundle of the branches of repo (on the laptop) that exist on none of its remotes,
    verified with git bundle verify in the repository, copied and checked by SHA-256."""
    name = Path(repo.rstrip("/")).name + ".bundle"
    remote_file = f"/tmp/a14-test-install-{name}"
    out = ssh(user, f"sh -s {shlex.quote(remote_file)} {shlex.quote(repo)}",
              BUNDLE_SCRIPT.encode()).stdout.decode().split("\n")
    digest, url = out[0].strip(), out[1].strip()
    heads = [l for l in out[2:] if l.strip()]
    target = folder / name
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(ssh(user, f"cat {remote_file} && rm -f {remote_file}").stdout)
    if sha256_file(target) != digest:
        raise Failure(f"{target} differs from the bundle verified on the laptop")
    prerequisites = verify_bundle_on_pi(target, url)
    say(f"1 saved {name}: {len(heads)} branches ({', '.join(h.split('/')[-1] for h in heads)}), "
        f"{target.stat().st_size} bytes; git bundle verify passed on the Pi with its "
        f"{len(prerequisites)} prerequisite commits fetched from {url}")


def bundle_prerequisites(path):
    """The commits a git bundle (v2 or v3) needs: its header's lines starting with '-'."""
    found = []
    with open(path, "rb") as stream:
        if not stream.readline().startswith(b"# v"):
            raise Failure(f"{path} is not a git bundle")
        for line in iter(stream.readline, b""):
            if line in (b"\n", b""):
                break
            if line.startswith(b"-"):
                found.append(line[1:].split()[0].decode())
    return found


def verify_bundle_on_pi(bundle, url):
    """git bundle verify on the Pi, in a scratch repository that holds the bundle's
    prerequisite commits, fetched without their trees from the repository's remote."""
    if not shutil.which("git"):
        raise Failure("git is not on the Pi (the bench image carries it, see PI-BENCH.md)")
    scratch = WORK / "bundle-check"
    shutil.rmtree(scratch, ignore_errors=True)
    prerequisites = bundle_prerequisites(bundle)
    try:
        subprocess.run(["git", "init", "-q", str(scratch)], check=True)
        for commit in prerequisites:
            # The commit only: a whole kernel tree does not fit in the Pi's memory.
            result = subprocess.run(["git", "-C", str(scratch), "fetch", "-q", "--depth", "1",
                                     "--filter=tree:0", url, commit], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode != 0:
                raise Failure(f"cannot fetch {commit} from {url} to check {bundle.name}: "
                              f"{result.stdout.strip()[-300:]}")
        result = subprocess.run(["git", "-C", str(scratch), "bundle", "verify", str(bundle)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode != 0:
            raise Failure(f"git bundle verify of {bundle} failed on the Pi: "
                          f"{result.stdout.strip()[-300:]}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return prerequisites


def step1_save(settings, backups, bundles):
    """Back up the laptop to /srv/bench/backup/<date>/, record its partition table and the
    firmware's boot entries; network sharing on."""
    user = settings["user"]
    folder = BACKUP / time.strftime("%Y-%m-%d", time.gmtime())
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    save_state(backup=str(folder))
    paths = recorded_paths(folder)
    if backups:
        save_tar(user, folder, "files.tar", laptop_paths(user, backups), sudo=True)
    for repo in bundles:
        save_bundle(user, folder, repo)
    keys = ssh(user, "ls /etc/ssh/ssh_host_*").stdout.decode().split()
    save_tar(user, folder, "ssh-host-keys.tar", [k.lstrip("/") for k in keys], sudo=True)
    save_state(backups=list(backups))
    present = ssh(user, " ".join(f"[ -e {p} ] || [ -L {p} ] && echo {p};" for p in LAB_FILES)
                  + " true").stdout.decode().split()
    save_tar(user, folder, "lab-settings.tar", [p.lstrip("/") for p in present], sudo=True)
    save_tar(user, folder, "installer.tar", ["var/log/installer"], sudo=True)
    write_private(paths["config"], ssh(user, "sudo cat /var/log/installer/autoinstall-user-data")
                  .stdout)
    config = parse_yaml(paths["config"].read_text())
    disk = disk_path(config)
    write_private(paths["table"], ssh(user, f"sudo sfdisk --json {disk}").stdout, 0o644)
    write_private(paths["lsblk"], ssh(user, f"lsblk --json --bytes -o PATH,FSTYPE,PARTUUID "
                                            f"{disk}").stdout, 0o644)
    write_private(paths["efi"], ssh(user, "sudo efibootmgr").stdout, 0o644)
    deleted = old_linux_partitions(config, table_of(paths["table"].read_text()),
                                   json.loads(paths["lsblk"].read_text()))
    save_state(disk=disk, deleted=deleted)
    bench("net", "share", "on")
    say(f"1 backup verified in {folder}; partition table of {disk} recorded; old Linux "
        f"partitions to delete: {deleted}; network sharing on")


def download_image():
    image = DRIVES / IMAGE_NAME
    if IMAGE_SHA256 is None:
        raise Failure(f"no SHA-256 pinned for {IMAGE_NAME}; pin it in IMAGE_SHA256 first")
    if image.is_file() and sha256_file(image) == IMAGE_SHA256:
        return image
    part = image.with_name(image.name + ".part")
    say(f"downloading {IMAGE_URL}")
    request = urllib.request.Request(IMAGE_URL, headers={"User-Agent": "a14-test-install"})
    with urllib.request.urlopen(request, timeout=60) as response, open(part, "wb") as out:
        for block in iter(lambda: response.read(1 << 20), b""):
            out.write(block)
    digest = sha256_file(part)
    if digest != IMAGE_SHA256:
        part.unlink()
        raise Failure(f"{IMAGE_NAME} has SHA-256 {digest}, not the pinned {IMAGE_SHA256}")
    part.rename(image)
    return image


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def bench_disk(user):
    """The laptop's device for the bench drive and the number of its EFI system partition."""
    devices = json.loads(ssh(user, "lsblk --json -d -o PATH,TRAN,MODEL").stdout)["blockdevices"]
    gadget = [d["path"] for d in devices if d.get("tran") == "usb" and
              "File-Stor" in (d.get("model") or "")]
    if len(gadget) != 1:
        raise Failure(f"the laptop sees {len(gadget)} bench drives, not one")
    table = table_of(ssh(user, f"sudo sfdisk --json {gadget[0]}").stdout)
    esp = [partition_number(p) for p in table["partitions"] if p["type"].upper() == GPT_ESP or
           p["type"].lower() in ("ef", "0xef")]
    if len(esp) != 1:
        raise Failure(f"the bench drive has {len(esp)} EFI system partitions, not one")
    return gadget[0], esp[0]


def boot_entries(user):
    out = ssh(user, "sudo efibootmgr").stdout.decode()
    return dict(re.findall(r"^Boot([0-9A-F]{4})\*?\s+(.*)$", out, re.M)), out


def step2_boot_image(settings, image):
    user = settings["user"]
    backups = state().get("backups")
    if backups:
        save_tar(user, Path(state()["backup"]), "files.tar", laptop_paths(user, backups),
                 sudo=True)
        say("2 made the --backup archive again: the laptop kept working after step 1")
    bench("drive", "load", str(image))
    time.sleep(5)
    disk, esp = bench_disk(user)
    before, _ = boot_entries(user)
    ssh(user, f"sudo efibootmgr --create-only --disk {disk} --part {esp} --label "
              f"'A14 bench drive' --loader '{IMAGE_LOADER}'")
    after, _ = boot_entries(user)
    new = sorted(set(after) - set(before))
    if len(new) != 1:
        raise Failure(f"efibootmgr made {len(new)} boot entries, not one")
    save_state(boot_entry=new[0])
    ssh(user, f"sudo efibootmgr --bootnext {new[0]}")
    ssh(user, "sudo systemctl reboot", check=False, timeout=30)
    say(f"2 loaded {image.name} as the bench drive, boot entry {new[0]} ({disk} partition "
        f"{esp}) set as BootNext; the laptop reboots")


def typed_commands():
    """Typed on the live session's text console. The image's sshd_config is locally modified,
    so the package keeps it without asking; the result goes back over the bench's serial line."""
    key = PI_KEY.with_suffix(".pub").read_text().strip()
    apt = "sudo DEBIAN_FRONTEND=noninteractive apt-get"
    return (f"{apt} update && {apt} install -y -o Dpkg::Options::=--force-confold "
            f"openssh-server && mkdir -p ~/.ssh && echo '{key}' >> ~/.ssh/authorized_keys && "
            "sudo systemctl start ssh; echo a14-test-install ssh $(systemctl is-active ssh) | "
            "sudo tee /dev/ttyACM0")


def step3_live_ssh(via):
    wait_for(lambda: not pings(), 300, "the laptop going down for the reboot")
    wait_for(pings, 900, "the live session taking its address on the USB link")
    say("3 the live session is on the USB link")
    if via == "image":
        wait_for(lambda: ssh_answers(LIVE_USER), SSH_WAIT_TYPED * TYPE_ATTEMPTS,
                 "SSH in the live session (started by the image's early commands)")
        say("3 SSH answers in the live session")
        return
    time.sleep(60)  # the desktop comes up after the network
    for attempt in range(1, TYPE_ATTEMPTS + 1):
        # A text console: keys typed into the desktop can land in the installer's window. The
        # live user has no password.
        bench("key", "ctrl+alt+f3")
        time.sleep(5)
        bench("type", LIVE_USER)
        bench("key", "enter")
        time.sleep(10)
        bench("type", typed_commands())
        bench("key", "enter")
        try:
            wait_for(lambda: ssh_answers(LIVE_USER), SSH_WAIT_TYPED, "SSH in the live session")
            say(f"3 SSH answers in the live session (typed {attempt} time(s))")
            return
        except Failure:
            say(f"3 no SSH {SSH_WAIT_TYPED} s after typing (attempt {attempt})")
    raise Failure(f"SSH did not answer after {TYPE_ATTEMPTS} attempts at typing the commands")


def step4_delete(settings):
    paths, saved = recorded_paths(), state()
    disk, deleted = saved["disk"], saved["deleted"]
    recorded = table_of(paths["table"].read_text())
    current = table_of(ssh(LIVE_USER, f"sudo sfdisk --json {disk}").stdout)
    differences = compare_tables(recorded, current)
    if differences:
        raise Failure("the partition table is not the recorded one: " + "; ".join(differences))
    lsblk = json.loads(ssh(LIVE_USER, f"lsblk --json --bytes -o PATH,FSTYPE,PARTUUID {disk}")
                       .stdout)
    config = parse_yaml(paths["config"].read_text())
    if old_linux_partitions(config, current, lsblk) != deleted:
        raise Failure("the old Linux partitions are not the recorded ones")
    ssh(LIVE_USER, f"sudo sfdisk --delete {disk} {' '.join(str(n) for n in deleted)} && "
                   f"sudo partprobe {disk} && sudo udevadm settle")
    after = table_of(ssh(LIVE_USER, f"sudo sfdisk --json {disk}").stdout)
    left = compare_tables(recorded, after, ignore=deleted)
    gone = [n for n in deleted if any(partition_number(p) == n for p in after["partitions"])]
    if left or gone:
        raise Failure("after the delete the partition table differs: " + "; ".join(
            left + [f"partition {n} still there" for n in gone]))
    say(f"4 the partition table matched the recording; deleted partitions {deleted} of {disk}")


# The installer's API (subiquity listens on /run/subiquity/socket in the live session). This
# client runs there as root; the configuration arrives as JSON on its standard input.
INSTALLER_CLIENT = r'''
import http.client, json, socket, sys, time
class Conn(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost")
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect("/run/subiquity/socket")
def call(method, path, body=None, **query):
    if query:
        path += "?" + "&".join(k + "=" + __import__("urllib.parse").parse.quote(json.dumps(v))
                               for k, v in query.items())
    c = Conn()
    c.request(method, path, None if body is None else json.dumps(body),
              {"Content-Type": "application/json"})
    r = c.getresponse()
    data = r.read().decode()
    if r.status != 200:
        sys.exit("%s %s: HTTP %d %s" % (method, path.split("?")[0], r.status, data[:300]))
    return json.loads(data) if data else None
data = json.load(sys.stdin)
auto, deleted = data["autoinstall"], set(data.get("deleted", []))
print("installer state:", call("GET", "/meta/status")["state"], flush=True)

call("POST", "/locale", auto["locale"])
if auto.get("keyboard"):
    call("POST", "/keyboard", {k: auto["keyboard"].get(k) or "" for k in ("layout", "variant")}
         | {"toggle": auto["keyboard"].get("toggle")})
if auto.get("timezone"):
    call("POST", "/timezone", tz=auto["timezone"])
# The source comes before the storage view: the installer examines the disks for it only once
# a source is chosen, and a waiting storage request never returns before that.
call("POST", "/source", source_id=auto["source"]["id"],
     search_drivers=bool(auto["source"].get("search_drivers")))
# The installer probes the disks again on udev events: wait until its view lacks the deleted
# partitions.
for attempt in range(60):
    view = call("GET", "/storage/v2", wait=True)
    numbers = {p.get("number") for d in view["disks"] for p in d.get("partitions", [])
               if p.get("$type") == "Partition"}
    if not numbers & deleted:
        break
    time.sleep(5)
else:
    sys.exit("the installer still sees partitions %s" % sorted(numbers & deleted))
print("installer probe: deleted partitions gone", flush=True)
call("POST", "/storage", auto["storage"]["config"])
i = auto["identity"]
call("POST", "/identity", {"realname": i["realname"], "username": i["username"],
                           "crypted_password": i["password"], "hostname": i["hostname"]})
s = auto["ssh"]
call("POST", "/ssh", {"install_server": s["install-server"], "allow_pw": s["allow-pw"],
                      "authorized_keys": s["authorized-keys"]})
call("POST", "/codecs", {"install": bool(auto.get("codecs", {}).get("install"))})
call("POST", "/drivers", {"install": bool(auto.get("drivers", {}).get("install"))})
if auto.get("updates"):
    call("POST", "/updates", auto["updates"])
call("POST", "/meta/mark_configured", endpoint_names=[
    "locale", "keyboard", "source", "network", "proxy", "mirror", "storage", "identity", "ssh",
    "snaplist", "timezone", "codecs", "drivers", "oem", "kernel", "updates", "ubuntu_pro", "ad",
    "integrity", "zdev", "refresh", "shutdown"])
call("POST", "/meta/confirm", tty="/dev/tty1")
print("installer confirmed", flush=True)
last = None
while True:
    status = call("GET", "/meta/status")
    if status["state"] != last:
        print("installer state:", status["state"], flush=True)
        last = status["state"]
    if status["state"] in ("DONE", "ERROR", "EXITED"):
        if status["state"] != "DONE":
            print("installer error:", json.dumps(status.get("error"))[:500], flush=True)
        break
    time.sleep(10)
sys.exit(0 if status["state"] == "DONE" else 1)
'''


def step5_install(settings, via):
    paths, saved = recorded_paths(), state()
    recorded = parse_yaml(paths["config"].read_text())
    table = table_of(paths["table"].read_text())
    config = build_config(recorded, table, settings, saved["deleted"])
    data = json.dumps(dict(config, deleted=saved["deleted"])).encode()
    if via == "image":
        ssh(LIVE_USER, "sudo touch /run/a14-test-install-go")
        say("5 the image's installer goes on with the configuration on the image")
        leave_live_session(INSTALL_WAIT)
        return
    ssh(LIVE_USER, "cat > /tmp/a14-installer-client.py", INSTALLER_CLIENT.encode())
    result = ssh(LIVE_USER, "sudo python3 /tmp/a14-installer-client.py", data, check=False,
                 timeout=INSTALL_WAIT)
    for line in result.stdout.decode(errors="replace").splitlines():
        say("  " + line)
    if result.returncode != 0:
        raise Failure("the installer did not finish: "
                      + result.stderr.decode(errors="replace").strip()[-500:])
    if ssh(LIVE_USER, "findmnt -n /target", check=False).returncode != 0:
        raise Failure("the installer is done but /target is not mounted; the late commands "
                      "cannot run")
    for command in config["autoinstall"]["late-commands"]:
        ssh(LIVE_USER, "sudo sh -c " + shlex.quote(command))
    say(f"5 installed; {len(config['autoinstall']['late-commands'])} late commands run")
    ssh(LIVE_USER, "sudo systemctl reboot", check=False, timeout=30)
    leave_live_session()


def leave_live_session(seconds=300):
    """A live session stops its reboot at "Please remove the installation medium, then press
    ENTER": once the laptop is off the network, eject the bench drive and press Enter."""
    wait_for(lambda: not pings(), seconds, "the live session shutting down")
    time.sleep(20)
    bench("drive", "eject")
    bench("key", "enter")
    say("5 the live session asked for the installation medium to be removed: bench drive "
        "ejected, Enter pressed")


def image_config(settings):
    """For --via image: the configuration with early commands that start SSH with the Pi's key
    and wait for step 5, written to OUT as autoinstall.yaml (JSON is YAML)."""
    paths, saved = recorded_paths(), state()
    config = build_config(parse_yaml(paths["config"].read_text()),
                          table_of(paths["table"].read_text()), settings, saved["deleted"])
    key = PI_KEY.with_suffix(".pub").read_text().strip()
    config["autoinstall"]["early-commands"] = [
        "apt-get install -y openssh-server || (apt-get update && apt-get install -y "
        "openssh-server)",
        f"mkdir -p /home/{LIVE_USER}/.ssh && echo '{key}' >> /home/{LIVE_USER}/.ssh/"
        f"authorized_keys && chown -R {LIVE_USER}: /home/{LIVE_USER}/.ssh",
        "systemctl start ssh",
        "while [ ! -e /run/a14-test-install-go ]; do sleep 5; done",
    ]
    return config


def make_image_copy(settings, image):
    """A copy of the image with autoinstall.yaml added (xorriso)."""
    config = WORK / "autoinstall.yaml"
    write_private(config, json.dumps(image_config(settings), indent=1) + "\n")
    copy = DRIVES / (image.stem + "-autoinstall.iso")
    copy.unlink(missing_ok=True)
    result = subprocess.run(["xorriso", "-indev", str(image), "-outdev", str(copy), "-map",
                             str(config), "/autoinstall.yaml", "-boot_image", "any", "replay"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        raise Failure("xorriso failed: " + result.stdout.strip()[-500:])
    say(f"made {copy.name} with autoinstall.yaml")
    return copy


def nm_profile(network):
    return (f"[connection]\nid={network['ssid']}\nuuid={uuid.uuid4()}\ntype=wifi\n"
            f"autoconnect=true\n\n[wifi]\nmode=infrastructure\nssid={network['ssid']}\n\n"
            f"[wifi-security]\nkey-mgmt=wpa-psk\npsk={network['psk']}\n\n[ipv4]\nmethod=auto\n\n"
            f"[ipv6]\nmethod=auto\n")


def step6_check(settings):
    user, paths, saved = settings["user"], recorded_paths(), state()
    wait_for(lambda: ssh_answers(user), INSTALL_WAIT, "SSH on the new install")
    keys = Path(saved["backup"]) / "ssh-host-keys.tar"
    ssh(user, "sudo tar -C / -xpf - && sudo systemctl restart ssh", keys.read_bytes())
    say("6 put back the SSH host keys from step 1")
    for network in settings["networks"]:
        name = shlex.quote(f"/etc/NetworkManager/system-connections/{network['ssid']}"
                           f".nmconnection")
        ssh(user, f"sudo install -m 600 -o root -g root /dev/stdin {name}",
            nm_profile(network).encode())
    if settings["networks"]:
        ssh(user, "sudo nmcli connection reload", check=False)
    bench("drive", "eject")
    entries, listing = boot_entries(user)
    entry = saved.get("boot_entry")
    if entry in entries:
        ssh(user, f"sudo efibootmgr --delete-bootnum --bootnum {entry}")
        entries, listing = boot_entries(user)
    release = ssh(user, "uname -r").stdout.decode().strip()
    problems = []
    if release.endswith("-a14") or "-a14-" in release:
        problems.append(f"the running kernel {release} is an A14 kernel, not the Concept kernel")
    if not any("Windows Boot Manager" in label for label in entries.values()):
        problems.append("no Windows Boot Manager in the firmware's boot list")
    recorded = table_of(paths["table"].read_text())
    now = table_of(ssh(user, f"sudo sfdisk --json {saved['disk']}").stdout)
    kept = {partition_number(p) for p in recorded["partitions"]} - set(saved["deleted"])
    problems += [d for d in compare_tables(recorded, now, ignore=saved["deleted"])
                 if any(d.startswith(f"partition {n} ") for n in kept)]
    if problems:
        raise Failure("; ".join(problems))
    say(f"6 the new install answers SSH on {release}; {len(settings['networks'])} Wi-Fi "
        f"profiles written; Windows Boot Manager listed; partitions {sorted(kept)} unchanged")


def restore_members(names, paths):
    """The archive members at or under the given paths (relative to /)."""
    return [n for n in names
            if any(n.rstrip("/") == p or n.startswith(p + "/") for p in paths)]


def step7_restore(settings, restores):
    """Put back --restore paths from the --backup archive, owned by the user."""
    user = settings["user"]
    if not restores:
        say("7 nothing to restore (no --restore)")
        return
    saved = state()
    wanted = laptop_paths(user, restores)
    backed = laptop_paths(user, saved.get("backups", []))
    stray = [p for p in wanted if not any(p == b or p.startswith(b + "/") for b in backed)]
    if stray:
        raise Failure(f"--restore {', '.join(stray)}: not among the --backup paths")
    archive = Path(saved["backup"]) / "files.tar"
    process = subprocess.Popen(ssh_argv(user, "sudo tar -C / -xpf -"), stdin=subprocess.PIPE)
    count = 0
    with tarfile.open(archive) as source, tarfile.open(fileobj=process.stdin, mode="w|") as out:
        members = {m.name: m for m in source.getmembers()}
        for name in restore_members(members, wanted):
            member = members[name]
            out.addfile(member, source.extractfile(member) if member.isfile() else None)
            count += 1
    process.stdin.close()
    if process.wait() != 0:
        raise Failure("tar on the new install failed while restoring")
    quoted = " ".join(shlex.quote("/" + p) for p in wanted)
    ssh(user, f"sudo chown -R {user}: {quoted}")
    say(f"7 restored {count} entries of {', '.join(restores)} from {archive}")


def cmd_run(args):
    if os.geteuid() != 0:
        raise Failure("run needs root (the bench and the Pi's settings); run it with sudo")
    global LOG
    BACKUP.mkdir(parents=True, exist_ok=True)
    LOG = BACKUP / "test-install.log"
    ensure_pi_key()
    settings = read_settings()
    step = args.from_step
    say(f"run: steps {step} to {args.to_step}, via {args.via}")
    def image():
        path = download_image()
        return make_image_copy(settings, path) if args.via == "image" else path

    steps = {1: lambda: step1_save(settings, args.backup, args.bundle),
             2: lambda: step2_boot_image(settings, image()),
             3: lambda: step3_live_ssh(args.via),
             4: lambda: step4_delete(settings),
             5: lambda: step5_install(settings, args.via),
             6: lambda: step6_check(settings),
             7: lambda: step7_restore(settings, args.restore)}
    for number in range(step, args.to_step + 1):
        steps[number]()
    if args.to_step < 7:
        say(f"stopped after step {args.to_step}; go on with --from-step {args.to_step + 1}")
    else:
        say("done: the laptop runs a fresh Concept install")
    return 0


def cmd_key(args):
    if os.geteuid() != 0:
        raise Failure("key needs root (/srv/bench/test-install); run it with sudo")
    ensure_pi_key()
    print(PI_KEY.with_suffix(".pub").read_text().strip())
    return 0


def cmd_settings(args):
    settings = read_settings(args.settings or SETTINGS)
    print(f"user: {settings['user']}")
    for key in settings["keys"]:
        print(f"ssh key: {fingerprint(key)} {key.split()[0]} {' '.join(key.split()[2:])}")
    if not Path(str(PI_KEY) + ".pub").is_file():
        print(f"the Pi's own key: none yet ({PI_KEY} is made by run)")
    print(f"wifi country: {settings['country']}")
    for network in settings["networks"]:
        print(f"wifi network: {network['ssid']} (PSK of 64 hex digits)")
    return 0


def cmd_check_table(args):
    recorded = table_of(Path(args.recorded).read_text())
    current = table_of(Path(args.current).read_text())
    differences = compare_tables(recorded, current)
    for line in differences:
        print("difference: " + line)
    if args.config:
        config = parse_yaml(Path(args.config).read_text())
        lsblk = json.loads(Path(args.lsblk).read_text()) if args.lsblk else None
        print(f"old Linux partitions: {old_linux_partitions(config, current, lsblk)}")
    print("tables match" if not differences else f"{len(differences)} differences")
    return 0 if not differences else 1


def cmd_config(args):
    recorded = parse_yaml(Path(args.recorded).read_text())
    table = table_of(Path(args.table).read_text())
    settings = read_settings(args.settings or SETTINGS)
    deleted = old_linux_partitions(recorded, table)
    config = build_config(recorded, table, settings, deleted)
    write_private(Path(args.out), json.dumps(config, indent=1) + "\n")
    print(json.dumps(redacted(config), indent=1))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Test install of Ubuntu Concept on the lab "
                                                 "Zenbook A14, run from the Pi bench.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="the whole test install; needs root")
    run.add_argument("--from-step", type=int, default=1, choices=range(1, 8),
                     help="resume at this step (the saved state in /srv/bench/test-install)")
    run.add_argument("--to-step", type=int, default=7, choices=range(1, 8),
                     help="stop after this step")
    run.add_argument("--backup", action="append", default=[], metavar="PATH",
                     help="a laptop path to back up in step 1 (~/... or /...); repeatable")
    run.add_argument("--restore", action="append", default=[], metavar="PATH",
                     help="a --backup path to put back on the new install in step 7; "
                          "repeatable")
    run.add_argument("--bundle", action="append", default=[], metavar="REPO",
                     help="a git repository on the laptop whose branches that no remote has "
                          "are saved as a bundle in step 1; repeatable")
    run.add_argument("--via", choices=("api", "image"), default="api",
                     help="give the configuration to the running installer (api) or add it to "
                          "a copy of the image (image)")
    run.set_defaults(run=cmd_run)
    commands.add_parser("key", help="make the Pi's SSH key if needed and print its public key; "
                                    "authorize it on the laptop before step 1"
                        ).set_defaults(run=cmd_key)
    settings = commands.add_parser("settings", help="what the Pi's settings give, no secrets")
    settings.add_argument("--settings", metavar="DIR", help="settings directory (default "
                                                            "/etc/bench-settings)")
    settings.set_defaults(run=cmd_settings)
    check = commands.add_parser("check-table", help="compare two sfdisk --json tables")
    check.add_argument("recorded")
    check.add_argument("current")
    check.add_argument("--config", help="recorded autoinstall-user-data: also name the old "
                                        "Linux partitions")
    check.add_argument("--lsblk", help="lsblk --json -o PATH,FSTYPE of the disk, with --config")
    check.set_defaults(run=cmd_check_table)
    config = commands.add_parser("config", help="build the autoinstall configuration")
    config.add_argument("recorded")
    config.add_argument("table")
    config.add_argument("out")
    config.add_argument("--settings", metavar="DIR", help="settings directory (default "
                                                          "/etc/bench-settings)")
    config.set_defaults(run=cmd_config)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except Failure as error:
        say(f"error: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
