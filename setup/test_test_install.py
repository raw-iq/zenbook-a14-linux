#!/usr/bin/env python3
"""Unit tests for the parts of test-install.py that touch no disk and no laptop: reading the
installer's recorded configuration (a YAML subset), reading the Pi's settings, the partition-table
check, the choice of the partitions to delete and the autoinstall configuration it builds.
All data here is made up.

Run: python3 -I setup/test_test_install.py -v
"""

import base64
import importlib.util
import json
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("test_install", HERE / "test-install.py")
ti = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ti)

MiB = 1 << 20
HASH = "$6$madeupsalt$" + "x" * 86
KEY_A = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519" + b"A" * 36).decode() + \
    " someone@example"
KEY_PI = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519" + b"P" * 36).decode() + \
    " a14-bench test install"
LINUX = ti.GPT_LINUX
ESP = ti.GPT_ESP
WINDOWS = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"

# (number, offset MiB, size MiB, type, name, uuid); 4 and 5 were made by the recorded install.
PARTITIONS = [(1, 1, 300, ESP, "EFI system partition", "11111111-0000-4000-8000-000000000001"),
              (2, 301, 16, "E3C9E316-0B5C-4DB8-817D-F92DF00215AE", "Microsoft reserved",
               "11111111-0000-4000-8000-000000000002"),
              (3, 317, 50000, WINDOWS, "Basic data partition",
               "11111111-0000-4000-8000-000000000003"),
              (4, 50317, 2048, LINUX, "", "11111111-0000-4000-8000-000000000004"),
              (5, 52365, 100000, LINUX, "", "11111111-0000-4000-8000-000000000005"),
              (6, 152365, 1000, "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC", "Basic data partition",
               "11111111-0000-4000-8000-000000000006")]

RECORDED = textwrap.dedent(f"""\
    #cloud-config
    # made-up recorded configuration in the installer's style
    autoinstall:
      apt:
        disable_components: []
        mirror-selection:
          primary:
          - country-mirror
          - arches:
            - arm64
            uri: http://ports.example/ubuntu-ports
      codecs:
        install: true
      drivers:
        install: false
      identity:
        hostname: made-up-host
        password: {HASH}
        realname: Someone
        username: olduser
      kernel:
        package: linux-made-up
      keyboard:
        layout: us
        toggle: null
        variant: ''
      locale: en_US.UTF-8
      network:
        ethernets:
          enx001122334455:
            dhcp4: true
        version: 2
      source:
        id: ubuntu-desktop-minimal
        search_drivers: true
      ssh:
        allow-pw: true
        authorized-keys: []
        install-server: false
      storage:
        config:
        - ptable: gpt
          path: /dev/nvme0n1
          preserve: true
          name: ''
          grub_device: false
          id: disk-nvme0n1
          type: disk
    """)
for number, offset, size, kind, name, uid in PARTITIONS:
    created = number in (4, 5)
    RECORDED += textwrap.indent(textwrap.dedent(f"""\
        - device: disk-nvme0n1
          size: {size * MiB}
          number: {number}
          preserve: {'false' if created else 'true'}
          grub_device: {'true' if kind == ESP else 'false'}
          offset: {offset * MiB}
        """), "    ")
    if number == 3:
        RECORDED += "      resize: true\n"
    if not created:
        RECORDED += f"      partition_type: {kind.lower()}\n      partition_name: {name}\n"
    RECORDED += (f"      path: /dev/nvme0n1p{number}\n      id: "
                 f"{'partition-' + str(number - 4) if created else 'partition-nvme0n1p' + str(number)}\n"
                 f"      type: partition\n")
RECORDED += textwrap.indent(textwrap.dedent("""\
    - fstype: ext4
      volume: partition-0
      preserve: false
      id: format-0
      type: format
    - volume: partition-1
      keyfile: /run/made-up.key
      recovery_keyfile: null
      path: /dev/mapper/dm_crypt-0
      preserve: false
      id: dm_crypt-0
      type: dm_crypt
    - name: ubuntu-vg
      devices:
      - dm_crypt-0
      preserve: false
      id: lvm_volgroup-0
      type: lvm_volgroup
    - name: ubuntu-lv
      volgroup: lvm_volgroup-0
      size: 100000B
      preserve: false
      id: lvm_partition-0
      type: lvm_partition
    - fstype: ext4
      volume: lvm_partition-0
      preserve: false
      id: format-1
      type: format
    - path: /
      device: format-1
      id: mount-2
      type: mount
    - fstype: vfat
      volume: partition-nvme0n1p1
      preserve: true
      id: format-partition-nvme0n1p1
      type: format
    - path: /boot
      device: format-0
      id: mount-1
      type: mount
    - path: /boot/efi
      device: format-partition-nvme0n1p1
      id: mount-0
      type: mount
    """), "    ")
RECORDED += "  timezone: Europe/Oslo\n  version: 1\n"


def table(partitions=PARTITIONS):
    return {"partitiontable": {
        "label": "gpt", "id": "22222222-0000-4000-8000-000000000000", "device": "/dev/nvme0n1",
        "unit": "sectors", "firstlba": 34, "lastlba": 400000000, "sectorsize": 512,
        "partitions": [{"node": f"/dev/nvme0n1p{n}", "start": o * MiB // 512,
                        "size": s * MiB // 512, "type": k, "uuid": u, "name": nm}
                       for n, o, s, k, nm, u in partitions]}}


LSBLK = {"blockdevices": [{"path": "/dev/nvme0n1", "fstype": None, "children": [
    {"path": "/dev/nvme0n1p1", "fstype": "vfat"}, {"path": "/dev/nvme0n1p2", "fstype": None},
    {"path": "/dev/nvme0n1p3", "fstype": "ntfs"}, {"path": "/dev/nvme0n1p4", "fstype": "ext4"},
    {"path": "/dev/nvme0n1p5", "fstype": "crypto_LUKS"},
    {"path": "/dev/nvme0n1p6", "fstype": "ntfs"}]}]}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-install-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.settings_dir = self.tmp / "settings"
        self.settings_dir.mkdir()
        (self.settings_dir / "settings.json").write_text(json.dumps(
            {"hostname": "bench", "user": "labuser", "ssh_keys": [KEY_A],
             "wifi_country": "DE"}))
        (self.settings_dir / "wifi.json").write_text(json.dumps(
            {"networks": [{"ssid": "Made Up", "psk": "ab" * 32}]}))
        self.key = self.tmp / "id_ed25519"
        Path(str(self.key) + ".pub").write_text(KEY_PI + "\n")
        self.recorded = ti.parse_yaml(RECORDED)

    def settings(self):
        return ti.read_settings(self.settings_dir, self.key)


class YamlTests(unittest.TestCase):
    def test_reads_the_installer_style(self):
        data = ti.parse_yaml(RECORDED)["autoinstall"]
        self.assertEqual(data["apt"]["disable_components"], [])
        self.assertEqual(data["apt"]["mirror-selection"]["primary"][0], "country-mirror")
        self.assertEqual(data["apt"]["mirror-selection"]["primary"][1],
                         {"arches": ["arm64"], "uri": "http://ports.example/ubuntu-ports"})
        self.assertEqual(data["identity"]["password"], HASH)
        self.assertEqual(data["keyboard"], {"layout": "us", "toggle": None, "variant": ""})
        self.assertIs(data["codecs"]["install"], True)
        storage = data["storage"]["config"]
        self.assertEqual(storage[0]["type"], "disk")
        self.assertEqual(storage[3]["resize"], True)
        self.assertEqual(storage[3]["size"], 50000 * MiB)
        self.assertEqual([a for a in storage if a["id"] == "lvm_volgroup-0"][0]["devices"],
                         ["dm_crypt-0"])
        self.assertEqual(data["version"], 1)

    def test_quoting_and_flow_sequences(self):
        self.assertEqual(ti.parse_yaml("a: 'it''s'\nb: \"x\\ty\"\nc: [one, two]\nd: ~\n"),
                         {"a": "it's", "b": "x\ty", "c": ["one", "two"], "d": None})

    def test_unsupported_yaml_is_refused(self):
        for text in ("a: |\n  block\n", "a: &anchor 1\n", "a: {b: 1}\n", "a: 1\n   b: 2\n"):
            with self.assertRaises(ti.YamlError, msg=text):
                ti.parse_yaml(text)


class SettingsTests(Case):
    def test_user_keys_and_networks(self):
        settings = self.settings()
        self.assertEqual(settings["user"], "labuser")
        self.assertEqual(settings["keys"], [KEY_A, KEY_PI])
        self.assertEqual(settings["networks"], [{"ssid": "Made Up", "psk": "ab" * 32}])

    def test_show_prints_no_psk(self):
        out = subprocess.run(["python3", "-I", str(HERE / "test-install.py"), "settings",
                              "--settings", str(self.settings_dir)], capture_output=True,
                             text=True, check=True).stdout
        self.assertIn("user: labuser", out)
        self.assertIn(ti.fingerprint(KEY_A), out)
        self.assertNotIn("abab", out)

    def test_bad_user_or_network_is_refused(self):
        (self.settings_dir / "settings.json").write_text(json.dumps({"user": "Root User"}))
        with self.assertRaises(ti.Failure):
            self.settings()
        (self.settings_dir / "settings.json").write_text(json.dumps({"user": "labuser"}))
        (self.settings_dir / "wifi.json").write_text(json.dumps(
            {"networks": [{"ssid": "a/b", "psk": "ab" * 32}]}))
        with self.assertRaises(ti.Failure):
            self.settings()


class TableTests(Case):
    def test_same_table_matches(self):
        self.assertEqual(ti.compare_tables(ti.table_of(table()), ti.table_of(table())), [])

    def test_changed_partition_is_named(self):
        changed = [list(p) for p in PARTITIONS]
        changed[2][2] = 49000
        differences = ti.compare_tables(ti.table_of(table()), ti.table_of(table(changed)))
        self.assertEqual(differences, [f"partition 3 size: recorded {50000 * MiB // 512}, now "
                                       f"{49000 * MiB // 512}"])

    def test_deleted_partitions_can_be_ignored(self):
        after = [p for p in PARTITIONS if p[0] not in (4, 5)]
        recorded, now = ti.table_of(table()), ti.table_of(table(after))
        self.assertEqual(ti.compare_tables(recorded, now),
                         ["partition 4 is gone", "partition 5 is gone"])
        self.assertEqual(ti.compare_tables(recorded, now, ignore=[4, 5]), [])

    def test_old_linux_partitions_are_the_recorded_install_s(self):
        self.assertEqual(ti.old_linux_partitions(self.recorded, ti.table_of(table()), LSBLK),
                         [4, 5])

    def test_partition_of_another_type_is_refused(self):
        changed = [list(p) for p in PARTITIONS]
        changed[4][3] = WINDOWS
        with self.assertRaisesRegex(ti.Failure, "not Linux filesystem"):
            ti.old_linux_partitions(self.recorded, ti.table_of(table(changed)))

    def test_moved_partition_is_refused(self):
        changed = [list(p) for p in PARTITIONS]
        changed[3][1] += 1
        with self.assertRaisesRegex(ti.Failure, "not where the recorded install put it"):
            ti.old_linux_partitions(self.recorded, ti.table_of(table(changed)))

    def test_other_file_systems_are_refused(self):
        lsblk = json.loads(json.dumps(LSBLK))
        lsblk["blockdevices"][0]["children"][4]["fstype"] = "ntfs"
        with self.assertRaisesRegex(ti.Failure, "not one LUKS volume and one ext4"):
            ti.old_linux_partitions(self.recorded, ti.table_of(table()), lsblk)


class ConfigTests(Case):
    def config(self):
        return ti.build_config(self.recorded, ti.table_of(table()), self.settings(), [4, 5])

    def test_one_ext4_root_in_the_freed_space_and_everything_else_kept(self):
        auto = self.config()["autoinstall"]
        storage = auto["storage"]["config"]
        types = [a["type"] for a in storage]
        self.assertNotIn("dm_crypt", types)
        self.assertNotIn("lvm_volgroup", types)
        self.assertNotIn("lvm_partition", types)
        partitions = [a for a in storage if a["type"] == "partition"]
        self.assertEqual([p["number"] for p in partitions], [1, 2, 3, 6, 4])
        for p in partitions[:-1]:
            self.assertIs(p["preserve"], True)
            self.assertNotIn("resize", p)
        root = partitions[-1]
        self.assertEqual((root["offset"], root["size"], root["preserve"]),
                         (50317 * MiB, (2048 + 100000) * MiB, False))
        formats = {a["volume"]: a for a in storage if a["type"] == "format"}
        self.assertEqual(formats["partition-nvme0n1p1"]["preserve"], True)
        self.assertEqual(formats["partition-a14-root"]["fstype"], "ext4")
        mounts = [(a["path"], a["device"]) for a in storage if a["type"] == "mount"]
        self.assertEqual(mounts, [("/", "format-a14-root"),
                                  ("/boot/efi", "format-partition-nvme0n1p1")])
        ids = {a["id"] for a in storage}
        for action in storage:
            for field in ("device", "volume"):
                if field in action:
                    self.assertIn(action[field], ids)

    def test_identity_ssh_and_network(self):
        auto = self.config()["autoinstall"]
        self.assertEqual(auto["identity"], {"realname": "Someone", "username": "labuser",
                                            "hostname": "made-up-host", "password": HASH})
        self.assertEqual(auto["ssh"], {"install-server": True, "allow-pw": False,
                                       "authorized-keys": [KEY_A, KEY_PI]})
        self.assertNotIn("network", auto)
        self.assertEqual(auto["timezone"], "Europe/Oslo")
        self.assertEqual(auto["kernel"], {"package": "linux-made-up"})

    def test_late_commands_put_back_the_lab_settings(self):
        commands = self.config()["autoinstall"]["late-commands"]
        decoded = {}
        for command in commands:
            if "base64 -d" in command:
                data = command.split("echo ", 1)[1].split(" ", 1)[0]
                target = command.split("> ", 1)[1].split(" ", 1)[0]
                decoded[target] = base64.b64decode(data).decode()
        self.assertEqual(decoded["/target/etc/sudoers.d/90-lab"],
                         "labuser ALL=(ALL) NOPASSWD: ALL\n")
        self.assertIn("RuntimeWatchdogSec=30", decoded[
            "/target/etc/systemd/system.conf.d/90-watchdog.conf"])
        self.assertIn("panic=10", decoded["/target/etc/default/grub.d/90-lab.cfg"])
        self.assertNotIn("GRUB_DEFAULT", decoded["/target/etc/default/grub.d/90-lab.cfg"])
        for target in ti.MASKED:
            self.assertIn(f"ln -sfn /dev/null /target/etc/systemd/system/{target}.target",
                          commands)

    def test_partition_that_moved_since_the_recording_is_refused(self):
        changed = [list(p) for p in PARTITIONS]
        changed[2][2] = 49000
        with self.assertRaisesRegex(ti.Failure, "partition 3 .* does not match"):
            ti.build_config(self.recorded, ti.table_of(table(changed)), self.settings(), [4, 5])

    def test_redacted_copy_holds_no_hash_or_key(self):
        text = json.dumps(ti.redacted(self.config()))
        self.assertNotIn(HASH, text)
        self.assertNotIn(KEY_A.split()[1], text)
        self.assertIn(ti.fingerprint(KEY_PI), text)

    def test_config_command_writes_a_private_file(self):
        recorded = self.tmp / "autoinstall-user-data"
        recorded.write_text(RECORDED)
        sfdisk = self.tmp / "table.json"
        sfdisk.write_text(json.dumps(table()))
        out = self.tmp / "out.json"
        result = subprocess.run(["python3", "-I", str(HERE / "test-install.py"), "config",
                                 str(recorded), str(sfdisk), str(out), "--settings",
                                 str(self.settings_dir)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(HASH, result.stdout)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(out.read_text())["autoinstall"]["identity"]["password"],
                         HASH)

    def test_wifi_profile(self):
        profile = ti.nm_profile({"ssid": "Made Up", "psk": "ab" * 32})
        self.assertIn("ssid=Made Up\n", profile)
        self.assertIn("key-mgmt=wpa-psk\npsk=" + "ab" * 32 + "\n", profile)


class BackupTests(Case):
    def test_bundle_prerequisites_are_read_from_its_header(self):
        repo = self.tmp / "repo"
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "base"], check=True)
        base = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "local"], check=True)
        bundle = self.tmp / "local.bundle"
        subprocess.run(git + ["bundle", "create", "-q", str(bundle), "HEAD", "^" + base],
                       check=True)
        self.assertEqual(ti.bundle_prerequisites(bundle), [base])
        (self.tmp / "not.bundle").write_bytes(b"PK\3\4")
        with self.assertRaises(ti.Failure):
            ti.bundle_prerequisites(self.tmp / "not.bundle")

    def test_restore_takes_only_the_given_paths(self):
        names = ["home/u/notes", "home/u/notes/log.md", "home/u/notes2/x", "home/u/a14/f",
                 "home/u/.config/y"]
        self.assertEqual(ti.restore_members(names, ["home/u/notes", "home/u/a14"]),
                         ["home/u/notes", "home/u/notes/log.md", "home/u/a14/f"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
