#!/usr/bin/env python3
"""Unit tests for a14-setup.py, with made-up data only.

Every package, firmware file, topology source and GRUB file here is invented by the tests. The
outside programs the script calls (dpkg, dpkg-query, dracut, lsinitrd, update-grub, m4, alsatplg,
7z) are replaced by stand-ins on PATH that act on a temporary root; only dpkg-deb is real. The
firmware installer is replaced by a stand-in too. urllib's urlopen is replaced by a guard that
fails any request to a host other than the local test server.

Needs dpkg-deb. Run: python3 -I setup/test_a14_setup.py -v

With A14_TOPOLOGY_ARCHIVE set to the pinned audioreach-topology source archive (and m4 and
alsatplg installed), one more test builds the real topology from setup/topology/ with it.
"""

import hashlib
import re
import shutil
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import unittest
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("a14_setup", HERE / "a14-setup.py")
setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup)

CONCEPT = "7.3.0-1008-qcom-x1e"
RELEASE = "7.4.0-rc4-a14-main-3"
DSP = ("qcadsp8480.mbn", "adsp_dtbs.elf", "qccdsp8480.mbn", "cdsp_dtbs.elf")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# Network guard, as in the firmware tests: every urlopen goes through here.

ALLOWED = set()
REQUESTS = []


def guarded_urlopen(request, *args, timeout=None, **kwargs):
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname, parts.port) not in ALLOWED:
        print(f"urlopen refused, no connection made: {url}", file=sys.stderr, flush=True)
        raise AssertionError(f"request to {url}: not the local test server")
    print(f"urlopen: {url}", file=sys.stderr, flush=True)
    REQUESTS.append(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


class Server:
    """A local HTTP server on 127.0.0.1 serving {path: bytes}."""

    def __init__(self, files):
        self.files = files
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                data = server.files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        ALLOWED.add(("127.0.0.1", self.port))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# Stand-ins for the outside programs. They act on $A14_FAKE_ROOT; the package database is
# $A14_FAKE_ROOT/var/lib/fake-dpkg.json.

FAKE_DPKG = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
root = os.environ["A14_FAKE_ROOT"]
db_path = os.path.join(root, "var/lib/fake-dpkg.json")
db = json.load(open(db_path))
args = sys.argv[1:]
if args[0] == "-i":
    deb = args[1]
    fields = subprocess.run(["dpkg-deb", "-f", deb, "Package", "Version"], capture_output=True,
                            text=True, check=True).stdout
    f = dict(l.split(": ", 1) for l in fields.splitlines())
    listing = subprocess.run(["dpkg-deb", "--fsys-tarfile", deb], capture_output=True,
                             check=True).stdout
    import io, tarfile
    files = [m.name.lstrip("./") for m in tarfile.open(fileobj=io.BytesIO(listing)) if m.isfile()]
    subprocess.run(["dpkg-deb", "-x", deb, root], check=True)
    db[f["Package"]] = {"version": f["Version"], "files": files}
elif args[0] == "--purge":
    entry = db.pop(args[1])
    for name in entry["files"]:
        os.unlink(os.path.join(root, name))
        d = os.path.dirname(os.path.join(root, name))
        while d != root and not os.listdir(d):
            os.rmdir(d)
            d = os.path.dirname(d)
    release = args[1][len("linux-image-"):]
    initrd = os.path.join(root, "boot/initrd.img-" + release)
    if os.path.exists(initrd):
        os.unlink(initrd)
else:
    sys.exit("fake dpkg: unknown arguments %r" % args)
json.dump(db, open(db_path, "w"), indent=1, sort_keys=True)
'''

FAKE_DPKG_QUERY = r'''#!/usr/bin/env python3
import json, os, sys
root = os.environ["A14_FAKE_ROOT"]
db = json.load(open(os.path.join(root, "var/lib/fake-dpkg.json")))
args = sys.argv[1:]
if args[0] == "-S":
    sys.exit(1)
if args[0] == "-W":
    entry = db.get(args[2])
    if entry is None:
        sys.exit(1)
    print("install ok installed\t" + entry["version"], end="")
'''

# dracut writes a text "image" listing what it would include; lsinitrd prints it.
FAKE_DRACUT = r'''#!/usr/bin/env python3
import os, sys
root = os.environ["A14_FAKE_ROOT"]
image = sys.argv[-1]
lines = []
updates = os.path.join(root, "lib/firmware/updates")
for d, _, names in os.walk(updates):
    for n in sorted(names):
        lines.append("-rw-r--r-- 1 root root 1 Jan 1 00:00 " +
                     os.path.relpath(os.path.join(d, n), root))
with open(os.path.join(os.environ["A14_FAKE_LOG"]), "a") as log:
    log.write("dracut " + " ".join(sys.argv[1:]) + "\n")
open(image, "w").write("\n".join(lines) + "\n")
'''

FAKE_LSINITRD = '#!/bin/sh\ncat "$1"\n'

# update-grub as Ubuntu's 10_linux makes the menu: the top-level "Ubuntu" entry boots the
# highest kernel version with the devicetree line of /boot/dtb-<release>, and "Advanced options"
# lists every kernel.
FAKE_UPDATE_GRUB = r'''#!/bin/sh
set -e
R=$A14_FAKE_ROOT
export A14_GRUB_BOOT="$R/boot"
. "$R/etc/default/grub"
for x in "$R"/etc/default/grub.d/*.cfg; do [ -e "$x" ] && . "$x"; done
entry() {
  v=${1#vmlinuz-}
  echo "$2menuentry '$3' --class ubuntu \$menuentry_id_option '$4' {"
  echo "$2	linux	/vmlinuz-$v root=/dev/fake-root ro $GRUB_CMDLINE_LINUX $GRUB_CMDLINE_LINUX_DEFAULT"
  echo "$2	initrd	/initrd.img-$v"
  [ -e "$R/boot/dtb-$v" ] && echo "$2	devicetree	/dtb-$v"
  echo "$2}"
}
top=$(cd "$R/boot" && ls -d vmlinuz-* 2>/dev/null | sort -V -r | head -n 1)
{
  if [ "$GRUB_DEFAULT" = saved ]; then
    echo '   set default="${saved_entry}"'
  else
    echo "   set default=\"$GRUB_DEFAULT\""
  fi
  entry "$top" "" "Ubuntu" "gnulinux-simple-fake"
  echo "submenu 'Advanced options for Ubuntu' \$menuentry_id_option 'gnulinux-advanced-fake' {"
  for k in $(cd "$R/boot" && ls -d vmlinuz-* | sort -V -r); do
    entry "$k" "	" "Ubuntu, with Linux ${k#vmlinuz-}" "gnulinux-${k#vmlinuz-}-advanced-fake"
  done
  echo "}"
} > "$R/boot/grub/grub.cfg"
echo "update-grub" >> "$A14_FAKE_LOG"
'''

# m4 -I DIR FILE: fails unless DIR holds the audioreach includes.
FAKE_M4 = ('#!/bin/sh\n# m4 -I DIR FILE\n'
           '[ -f "$2/audioreach/audioreach.m4" ] || { echo "no includes in $2"; exit 1; }\n'
           'echo "# built from"; cat "$3"\n')
FAKE_ALSATPLG = ('#!/bin/sh\n# alsatplg -c CONF -o OUT\n'
                 '{ printf "TPLG"; cat "$2"; } > "$4"\n')

# The firmware installer stand-in: the table and manifest setup reads, and install, status and
# uninstall acting on $A14_FAKE_ROOT.
FAKE_FIRMWARE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
PACKAGES = [{"version": "V1.1.0.0", "sha256": "11" * 32, "min_bios": 315},
            {"version": "V1.0.0.0", "sha256": "00" * 32, "min_bios": 300}]
DSP_FILES = {"qcadsp8480.mbn", "adsp_dtbs.elf", "qccdsp8480.mbn", "cdsp_dtbs.elf",
             "adspr.jsn"}
def set_root(root):
    global MANIFEST, DIR
    base = Path(root) if root else Path("/")
    MANIFEST = base / "lib/firmware/updates/a14-firmware.json"
    DIR = base / "lib/firmware/updates/qcom/glymur/ASUSTeK/UX3407NA"
if __name__ == "__main__":
    set_root(os.environ["A14_FAKE_ROOT"])
    with open(os.environ["A14_FAKE_LOG"], "a") as log:
        log.write("a14-firmware.py " + " ".join(sys.argv[1:]) + "\n")
    command = sys.argv[1]
    if command == "install":
        if "--dry-run" in sys.argv:
            for n in sorted(DSP_FILES):
                print("would install %s (SHA-256 %s, from fake)" % (DIR / n, "00" * 32))
            sys.exit(0)
        DIR.mkdir(parents=True, exist_ok=True)
        for n in sorted(DSP_FILES):
            (DIR / n).write_bytes(b"dsp " + n.encode())
        MANIFEST.write_text(json.dumps({"package": "V1.1.0.0",
                                        "files": [str(DIR / n) for n in sorted(DSP_FILES)]}))
    elif command == "status":
        m = json.loads(MANIFEST.read_text())
        sys.exit(0 if all(Path(p).exists() for p in m["files"]) else 1)
    elif command == "uninstall":
        m = json.loads(MANIFEST.read_text())
        for p in m["files"]:
            Path(p).unlink()
        d = DIR
        while d != MANIFEST.parent:
            d.rmdir()
            d = d.parent
        MANIFEST.unlink()
'''


def write(path, text, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    path.chmod(mode)
    return path


def make_deb(folder, release, version, dtb):
    """A tiny linux-image package with a kernel, a device tree and a module."""
    tree = Path(folder) / f"pkg-{release}"
    write(tree / "DEBIAN/control", textwrap.dedent(f"""\
        Package: linux-image-{release}
        Version: {version}
        Architecture: arm64
        Maintainer: Test <test@example.invalid>
        Description: made-up kernel {release}
        """))
    write(tree / f"boot/vmlinuz-{release}", b"kernel " + release.encode())
    write(tree / f"usr/lib/linux-image-{release}/qcom/{setup.DTB_NAME}", dtb)
    deb = Path(folder) / f"linux-image-{release}_{version}_arm64.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "-Zgzip", "--build", str(tree), str(deb)],
                   check=True, stdout=subprocess.DEVNULL)
    return deb


def make_topology_archive(folder, member=setup.TOPOLOGY_INCLUDE, name="topology.tar.gz"):
    """A made-up audioreach-topology source archive holding one include file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        data = b"made-up audioreach include\n"
        info = tarfile.TarInfo(f"audioreach-topology-{setup.TOPOLOGY_COMMIT}/{member}")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    path = Path(folder) / name
    path.write_bytes(buffer.getvalue())
    return path


def snapshot(root):
    """{relative path: (kind, content hash or link target, mode)} of everything under root."""
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                state[rel] = ("link", os.readlink(path), 0)
            elif path.is_dir():
                state[rel] = ("dir", "", path.stat().st_mode & 0o7777)
            else:
                state[rel] = ("file", sha256(path.read_bytes()), path.stat().st_mode & 0o7777)
    return state


class Case(unittest.TestCase):
    """A made-up A14 root with the Concept kernel, and stand-ins for the outside programs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="a14-setup-test-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.root = self.tmp / "root"
        self.cache = self.tmp / "cache"
        self.log = self.tmp / "commands.log"
        self.log.write_text("")
        bin_dir = self.tmp / "bin"
        for name, text in (("dpkg", FAKE_DPKG), ("dpkg-query", FAKE_DPKG_QUERY),
                           ("dracut", FAKE_DRACUT), ("lsinitrd", FAKE_LSINITRD),
                           ("update-grub", FAKE_UPDATE_GRUB), ("m4", FAKE_M4),
                           ("alsatplg", FAKE_ALSATPLG), ("7z", "#!/bin/sh\nexit 0\n")):
            write(bin_dir / name, text, 0o755)
        self.firmware = write(self.tmp / "a14-firmware.py", FAKE_FIRMWARE, 0o755)
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "A14_FAKE_ROOT": str(self.root),
               "A14_FAKE_LOG": str(self.log)}
        for patcher in (mock.patch.dict(os.environ, env),
                        mock.patch.object(setup, "FIRMWARE_SCRIPT", self.firmware),
                        mock.patch.object(setup, "machine", lambda: "aarch64"),
                        mock.patch.object(setup, "running_release", lambda: self.running),
                        mock.patch("urllib.request.urlopen", guarded_urlopen)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.running = CONCEPT
        self.make_root()
        setup.set_root(self.root)
        self.addCleanup(setup.set_root, None)
        self.topology = make_topology_archive(self.tmp)
        patcher = mock.patch.object(setup, "TOPOLOGY_SHA256", sha256(self.topology.read_bytes()))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dtb = b"made-up A14 device tree"
        self.deb = make_deb(self.tmp, RELEASE, "7.4.0-rc4-3", self.dtb)

    def make_root(self, product="Zenbook A14 UX3407NA", bios="UX3407NA.316",
                  version_id="26.10"):
        r = self.root
        write(r / "sys/class/dmi/id/product_name", product + "\n")
        write(r / "sys/class/dmi/id/bios_version", bios + "\n")
        write(r / "etc/os-release", f'ID=ubuntu\nVERSION_ID="{version_id}"\n'
                                    f'PRETTY_NAME="Ubuntu {version_id}"\n')
        write(r / "var/lib/fake-dpkg.json", "{}")
        write(r / f"boot/vmlinuz-{CONCEPT}", b"concept kernel")
        write(r / f"boot/initrd.img-{CONCEPT}", b"concept initrd")
        write(r / "etc/default/grub", 'GRUB_DEFAULT=0\nGRUB_TIMEOUT_STYLE=hidden\n'
                                      'GRUB_TIMEOUT=0\n'
                                      'GRUB_CMDLINE_LINUX_DEFAULT="quiet splash console=tty0"\n'
                                      'GRUB_CMDLINE_LINUX=""\n')
        write(r / "etc/default/grub.d/ubuntu-x2e-settings.cfg",
              'GRUB_CMDLINE_LINUX="${GRUB_CMDLINE_LINUX} clk_ignore_unused pd_ignore_unused '
              'regulator_ignore_unused"\n')
        write(r / "usr/share/alsa/ucm2/Qualcomm/glymur/GLYMUR-CRD.conf", "package file\n")
        (r / "usr/share/alsa/ucm2/conf.d/glymur").mkdir(parents=True)
        (r / "etc/systemd/system").mkdir(parents=True)
        (r / "etc/udev/rules.d").mkdir(parents=True)
        (r / "etc/modprobe.d").mkdir(parents=True)
        (r / "etc/dracut.conf.d").mkdir(parents=True)
        (r / "usr/lib/dracut/modules.d").mkdir(parents=True)
        (r / "usr/local/sbin").mkdir(parents=True)
        (r / "etc/grub.d").mkdir(parents=True)
        (r / "boot/grub").mkdir(parents=True)
        (r / "lib/firmware/updates").mkdir(parents=True)
        subprocess.run(["update-grub"], check=True)

    def setup_cmd(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = setup.main(list(argv))
        return code, out.getvalue()

    def install(self, *extra):
        return self.setup_cmd("install", "--kernel", str(self.deb), "--topology-source",
                              str(self.topology), "--wifi-country", "no", "--cache",
                              str(self.cache), *extra)


class CheckTests(Case):
    def refused(self, reason, **root):
        self.make_root_again(**root)
        before = snapshot(self.root)
        code, out = self.install()
        self.assertEqual(code, 1, out)
        self.assertIn(reason, out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("error:")]), 1)
        self.assertEqual(snapshot(self.root), before)

    def make_root_again(self, **root):
        subprocess.run(["rm", "-rf", str(self.root)], check=True)
        self.make_root(**root)

    def test_wrong_model_is_refused(self):
        self.refused("not a Zenbook A14 UX3407NA", product="Zenbook S 16 UM5606")

    def test_old_bios_is_refused(self):
        self.refused("BIOS UX3407NA.310 is older than 315", bios="UX3407NA.310")

    def test_wrong_distribution_is_refused(self):
        self.refused("not Ubuntu 26.10", version_id="24.04")

    def test_wrong_architecture_is_refused(self):
        with mock.patch.object(setup, "machine", lambda: "x86_64"):
            self.refused("this is x86_64, not arm64")

    def test_no_wifi_country_and_no_terminal_is_refused_before_anything_is_written(self):
        before = snapshot(self.root)
        with mock.patch("sys.stdin.isatty", lambda: False):
            code, out = self.setup_cmd("install", "--kernel", str(self.deb), "--topology-source",
                                       str(self.topology), "--cache", str(self.cache))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.strip().splitlines(),
                         ["error: no Wi-Fi country and no terminal to ask on: give "
                          "--wifi-country CC"])
        self.assertEqual(snapshot(self.root), before)
        self.assertNotIn("dpkg", self.log.read_text())

    def test_wifi_country_is_asked_on_a_terminal_in_step_1(self):
        with mock.patch("sys.stdin.isatty", lambda: True), \
                mock.patch("builtins.input", lambda prompt: "de"):
            code, out = self.setup_cmd("install", "--kernel", str(self.deb), "--topology-source",
                                       str(self.topology), "--cache", str(self.cache))
        self.assertEqual(code, 0, out)
        self.assertIn("Wi-Fi country DE", out.splitlines()[0])
        self.assertEqual((self.root / "etc/modprobe.d/a14-regdom.conf").read_text()
                         .splitlines()[-1], "options cfg80211 ieee80211_regdom=DE")

    def test_firmware_package_not_in_the_table_is_refused(self):
        package = write(self.tmp / "other.exe", b"not a tested package")
        code, out = self.install("--firmware-package", str(package))
        self.assertEqual(code, 1)
        self.assertIn("is not a firmware package a14-firmware.py has tested", out)


class InstallTests(Case):
    def test_dry_run_writes_nothing_under_the_root(self):
        before = snapshot(self.root)
        code, out = self.install("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot(self.root), before)
        self.assertIn(f"2 kernel: would install linux-image-{RELEASE} 7.4.0-rc4-3", out)
        self.assertIn("4 firmware: not installed; a14-firmware.py would install 5 files", out)
        self.assertIn(f"would write {setup.TOPOLOGY_TARGET} (missing)", out)
        self.assertIn(f"7 initramfs and GRUB: initrd.img-{RELEASE} lacks", out)
        self.assertIn("dry run: nothing written outside", out)
        self.assertNotIn("dpkg", self.log.read_text())
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), [])

    def test_install_status_second_install_and_uninstall(self):
        # Something of the admin's at a path the script writes, to see it restored.
        write(self.root / "etc/modprobe.d/a14-regdom.conf", "options cfg80211 ieee80211_regdom=DE\n")
        before = snapshot(self.root)

        code, out = self.install()
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertEqual([l.split(":")[0] for l in lines[:8]],
                         [f"{n} {setup.STEPS[n]}" for n in range(1, 9)])
        self.assertEqual(lines[-1], f"done: reboot to start {RELEASE}")
        r = self.root
        self.assertEqual((r / f"boot/dtb-{RELEASE}").read_bytes(), self.dtb)
        self.assertEqual((r / f"boot/vmlinuz-{RELEASE}").read_bytes(), b"kernel " +
                         RELEASE.encode())
        self.assertEqual((r / "etc/modprobe.d/a14-regdom.conf").read_text().splitlines()[-1],
                         "options cfg80211 ieee80211_regdom=NO")
        self.assertEqual(os.readlink(r / f"usr/share/alsa/ucm2/conf.d/glymur/"
                                         f"{setup.UCM_LONG_NAME}.conf"),
                         f"../../Qualcomm/glymur/{setup.UCM_CARD}")
        # Built from setup/topology/ (the stand-ins for m4 and alsatplg copy it through).
        self.assertEqual((r / setup.TOPOLOGY_TARGET.lstrip("/")).read_bytes(),
                         b"TPLG# built from\n" + (setup.HERE / setup.TOPOLOGY_SOURCE).read_bytes())
        initrd = (r / f"boot/initrd.img-{RELEASE}").read_text()
        for name in DSP:
            self.assertIn(name, initrd)
        grub = (r / "boot/grub/grub.cfg").read_text()
        first = grub.split("menuentry ", 2)[1]
        self.assertIn(f"\tlinux\t/vmlinuz-{RELEASE} ", first)
        self.assertIn(f"\tdevicetree\t/dtb-{RELEASE}\n", first)
        self.assertNotIn("arm64.nopauth", grub)
        self.assertIn(f"\tlinux\t/vmlinuz-{CONCEPT} ", grub)
        self.assertEqual(setup.grub_problems(RELEASE), [])

        manifest = json.loads((r / "var/lib/a14-setup/manifest.json").read_text())
        self.assertEqual(manifest["packages"], [{"name": f"linux-image-{RELEASE}",
                                                 "release": RELEASE, "before": None,
                                                 "version": "7.4.0-rc4-3"}])
        paths = {item["path"]: item for item in manifest["files"]}
        self.assertEqual(set(paths), {
            f"/boot/dtb-{RELEASE}",
            setup.TOPOLOGY_TARGET, f"{setup.UCM}/Qualcomm/glymur/{setup.UCM_CARD}",
            f"{setup.UCM}/Qualcomm/glymur/A14-UX3407NA-HiFi.conf",
            f"{setup.UCM}/conf.d/glymur/{setup.UCM_LONG_NAME}.conf",
            "/etc/modprobe.d/a14-regdom.conf"})
        regdom = paths["/etc/modprobe.d/a14-regdom.conf"]
        self.assertEqual(regdom["before"]["kind"], "file")
        self.assertEqual((r / regdom["before"]["backup"].lstrip("/")).read_text(),
                         "options cfg80211 ieee80211_regdom=DE\n")
        self.assertIsNone(paths[setup.TOPOLOGY_TARGET]["before"])
        self.assertEqual(manifest["firmware"], {"before": "not installed",
                                                "package": "V1.1.0.0"})

        code, out = self.setup_cmd("status")
        self.assertEqual(code, 0, out)
        self.assertIn(f"kernel releases installed: {RELEASE}; running {CONCEPT}", out)
        self.assertEqual(out.count(": in place"), 5)

        # A second install changes nothing and says so per step; without --wifi-country and
        # with no terminal it keeps the country of the first run.
        after_first = snapshot(r)
        commands = self.log.read_text()
        with mock.patch("sys.stdin.isatty", lambda: False):
            code, out = self.setup_cmd("install", "--kernel", str(self.deb), "--topology-source",
                                       str(self.topology), "--cache", str(self.cache))
        self.assertIn("6 Wi-Fi: in place (Wi-Fi country NO)", out)
        self.assertEqual(code, 0, out)
        for n in range(2, 8):
            self.assertIn(f"{n} {setup.STEPS[n]}: in place", out)
        self.assertEqual(out.splitlines()[-1], "done: everything was in place, nothing changed")
        self.assertEqual(snapshot(r), after_first)
        self.assertEqual(self.log.read_text(), commands + "a14-firmware.py status\n")

        # A changed file shows in status, and uninstall leaves it in place.
        code, out = self.setup_cmd("uninstall")
        self.assertEqual(code, 0, out)
        self.assertIn(f"removed linux-image-{RELEASE}", out)
        self.assertIn("restored /etc/modprobe.d/a14-regdom.conf", out)
        self.assertIn("a14-firmware.py uninstalled the firmware", out)
        self.assertEqual(snapshot(r), before)

    def test_status_names_a_changed_file(self):
        self.assertEqual(self.install()[0], 0)
        write(self.root / "etc/modprobe.d/a14-regdom.conf", "changed\n")
        code, out = self.setup_cmd("status")
        self.assertEqual(code, 1)
        self.assertIn("6 Wi-Fi: /etc/modprobe.d/a14-regdom.conf changed", out)
        code, out = self.setup_cmd("uninstall")
        self.assertIn("a14-regdom.conf changed since install; left in place", out)

    def test_uninstall_refuses_while_an_a14_kernel_runs(self):
        before = snapshot(self.root)
        self.assertEqual(self.install()[0], 0)
        installed = snapshot(self.root)
        self.running = RELEASE
        code, out = self.setup_cmd("uninstall")
        self.assertEqual(code, 1, out)
        self.assertIn(f"the running kernel {RELEASE} is an A14 kernel; boot the Concept kernel "
                      f"first", out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("error:")]), 1)
        self.assertEqual(snapshot(self.root), installed)
        self.running = CONCEPT
        code, out = self.setup_cmd("uninstall")
        self.assertEqual(code, 0, out)
        self.assertIn(f"removed linux-image-{RELEASE}", out)
        self.assertEqual(snapshot(self.root), before)

    def test_package_file_is_never_changed(self):
        target = setup.FILES[5][0][1]
        write(self.root / target.lstrip("/"), "owned by a package\n")
        query = Path(os.environ["PATH"].split(":")[0]) / "dpkg-query"
        query.write_text(query.read_text().replace(
            'if args[0] == "-S":\n    sys.exit(1)',
            'if args[0] == "-S":\n    print("alsa-ucm-conf: " + args[1]); sys.exit(0)'))
        code, out = self.install()
        self.assertEqual(code, 1)
        self.assertIn(f"{target} belongs to package alsa-ucm-conf; not changed", out)
        self.assertEqual((self.root / target.lstrip("/")).read_text(), "owned by a package\n")


class DownloadTests(Case):
    def serve_release(self, deb_data=None, dtb=None):
        deb_data = deb_data if deb_data is not None else self.deb.read_bytes()
        dtb = dtb if dtb is not None else self.dtb
        sums = (f"{sha256(self.deb.read_bytes())}  {self.deb.name}\n"
                f"{sha256(self.dtb)}  {setup.DTB_NAME}\n").encode()
        tag = RELEASE
        files = {f"/download/{self.deb.name}": deb_data, f"/download/{setup.DTB_NAME}": dtb,
                 "/download/SHA256SUMS": sums,
                 f"/archive/{setup.TOPOLOGY_COMMIT}.tar.gz": self.topology.read_bytes()}
        server = Server(files)
        self.addCleanup(server.stop)
        release = {"tag_name": tag, "assets": [
            {"name": n.split("/")[-1], "browser_download_url": server.url + n}
            for n in files if n.startswith("/download/")]}
        files["/releases/latest"] = json.dumps(release).encode()
        for name, value in (("RELEASES_URL", server.url + "/releases/latest"),
                            ("TOPOLOGY_URL", f"{server.url}/archive/"
                                             f"{setup.TOPOLOGY_COMMIT}.tar.gz")):
            patcher = mock.patch.object(setup, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return server

    def download_install(self, *extra):
        return self.setup_cmd("install", "--wifi-country", "NO", "--cache", str(self.cache),
                              *extra)

    def test_newest_release_is_downloaded_checked_and_installed(self):
        self.serve_release()
        code, out = self.download_install()
        self.assertEqual(code, 0, out)
        self.assertIn(f"from kernel release {RELEASE} (SHA-256 matches SHA256SUMS)", out)
        self.assertTrue((self.cache / "kernel" / RELEASE / self.deb.name).is_file())
        self.assertTrue((self.cache / "topology" / f"{setup.TOPOLOGY_COMMIT}.tar.gz").is_file())
        self.assertEqual((self.root / f"boot/dtb-{RELEASE}").read_bytes(), self.dtb)

    def test_package_that_fails_its_checksum_is_refused(self):
        self.serve_release(deb_data=self.deb.read_bytes() + b"x")
        before = snapshot(self.root)
        code, out = self.download_install()
        self.assertEqual(code, 1)
        self.assertIn(f"{self.deb.name} has SHA-256", out)
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.cache / "kernel" / RELEASE / self.deb.name).exists())

    def test_no_release_names_the_offline_option(self):
        server = Server({})
        self.addCleanup(server.stop)
        with mock.patch.object(setup, "RELEASES_URL", server.url + "/releases/latest"):
            code, out = self.download_install("--topology-source", str(self.topology))
        self.assertEqual(code, 1)
        self.assertIn("has published no kernel release yet; give --kernel FILE", out)

    def test_topology_source_without_the_includes_is_refused(self):
        other = make_topology_archive(self.tmp, "glymur/other.m4", "other.tar.gz")
        with mock.patch.object(setup, "TOPOLOGY_SHA256", sha256(other.read_bytes())):
            code, out = self.install("--topology-source", str(other))
        self.assertEqual(code, 1)
        self.assertIn(f"holds no {setup.TOPOLOGY_INCLUDE}", out)
        self.assertFalse((self.root / setup.TOPOLOGY_TARGET.lstrip("/")).exists())

    def test_topology_source_with_another_hash_is_refused(self):
        other = write(self.tmp / "other.tar.gz", b"something else")
        before = snapshot(self.root)
        code, out = self.install("--topology-source", str(other))
        self.assertEqual(code, 1)
        self.assertIn("not the audioreach-topology", out)
        self.assertEqual(snapshot(self.root), before)


@unittest.skipUnless(os.environ.get("A14_TOPOLOGY_ARCHIVE") and shutil.which("m4")
                     and shutil.which("alsatplg"),
                     "needs A14_TOPOLOGY_ARCHIVE (the pinned audioreach-topology archive), "
                     "m4 and alsatplg")
class RealTopologyTests(unittest.TestCase):
    """The real build: setup/topology/ with the pinned upstream includes, m4 and alsatplg."""

    def test_topology_builds_with_the_headset_graphs(self):
        archive = Path(os.environ["A14_TOPOLOGY_ARCHIVE"])
        self.assertEqual(sha256(archive.read_bytes()), setup.TOPOLOGY_SHA256)
        cache = Path(tempfile.mkdtemp(prefix="a14-topology-test-"))
        self.addCleanup(shutil.rmtree, cache)
        ctx = mock.Mock()
        ctx.args.topology_source = str(archive)
        ctx.cache = cache
        topology = setup.build_topology(ctx)
        for name in (b"MultiMedia1 Playback", b"MultiMedia2 Capture", b"MultiMedia5 Playback",
                     b"MultiMedia6 Capture", b"RX_CODEC_DMA_RX_0 Audio Mixer",
                     b"MultiMedia6 Mixer", b"TX_CODEC_DMA_TX_3"):
            self.assertIn(name, topology)


# The controls of the A14 card, from `amixer controls` on the A14 running 7.4.0-rc4-a14-main-17
# with the upstream A14 topology (before the headset graphs). ALSA cuts names at 43 characters.
A14_CONTROLS = {
    "Headphone Jack", "Mic Jack", "AUX_HPF Switch", "DEC0 MODE", "DEC0_BCS Switch", "DEC1 MODE",
    "DEC2 MODE", "DEC3 MODE", "DEC4 MODE", "DEC5 MODE", "DEC6 MODE", "DEC7 MODE",
    "FU 6 Channel Switch", "FU 6 Channel Volume", "GE 35 Detected Mode Switch",
    "GE 35 Selected Mode", "IIR0 Band1", "IIR0 Band2", "IIR0 Band3", "IIR0 Band4", "IIR0 Band5",
    "IIR0 INP0 MUX", "IIR0 INP0 Volume", "IIR0 INP1 MUX", "IIR0 INP1 Volume", "IIR0 INP2 MUX",
    "IIR0 INP2 Volume", "IIR0 INP3 MUX", "IIR0 INP3 Volume", "IIR1 Band1", "IIR1 Band1 Switch",
    "IIR1 Band2", "IIR1 Band2 Switch", "IIR1 Band3", "IIR1 Band3 Switch", "IIR1 Band4",
    "IIR1 Band4 Switch", "IIR1 Band5", "IIR1 Band5 Switch", "IIR1 INP0 MUX", "IIR1 INP0 Volume",
    "IIR1 INP1 MUX", "IIR1 INP1 Volume", "IIR1 INP2 MUX", "IIR1 INP2 Volume", "IIR1 INP3 MUX",
    "IIR1 INP3 Volume", "IIR2 Band1 Switch", "IIR2 Band2 Switch", "IIR2 Band3 Switch",
    "IIR2 Band4 Switch", "IIR2 Band5 Switch", "IT 33 Switch",
    "MultiMedia2 Mixer VA_CODEC_DMA_TX_0", "OT 43 Switch", "OT 45 Switch", "RX INT0 DEM MUX",
    "RX INT0 MIX2 INP", "RX INT0_1 INTERP", "RX INT0_1 MIX1 INP0", "RX INT0_1 MIX1 INP1",
    "RX INT0_1 MIX1 INP2", "RX INT0_2 INTERP", "RX INT0_2 MUX", "RX INT1 DEM MUX",
    "RX INT1 MIX2 INP", "RX INT1_1 INTERP", "RX INT1_1 MIX1 INP0", "RX INT1_1 MIX1 INP1",
    "RX INT1_1 MIX1 INP2", "RX INT1_2 INTERP", "RX INT1_2 MUX", "RX INT2 MIX2 INP",
    "RX INT2_1 INTERP", "RX INT2_1 MIX1 INP0", "RX INT2_1 MIX1 INP1", "RX INT2_1 MIX1 INP2",
    "RX INT2_2 INTERP", "RX INT2_2 MUX", "RX MIX TX0 MUX", "RX MIX TX1 MUX", "RX MIX TX2 MUX",
    "RX_COMP1 Switch", "RX_COMP2 Switch", "RX_EAR Mode Switch", "RX_HPH HD2 Mode Switch",
    "RX_HPH PWR Mode", "RX_MACRO RX0 MUX", "RX_MACRO RX1 MUX", "RX_MACRO RX2 MUX",
    "RX_MACRO RX3 MUX", "RX_MACRO RX4 MUX", "RX_MACRO RX5 MUX", "RX_RX0 Digital Volume",
    "RX_RX0 Mix Digital Volume", "RX_RX1 Digital Volume", "RX_RX1 Mix Digital Volume",
    "RX_RX2 Digital Volume", "RX_RX2 Mix Digital Volume", "RX_Softclip Switch", "SU 35",
    "Speaker Protection Calibration State", "Speaker Protection T0", "Speakers Volume",
    "SpkrLeft BOOST Switch", "SpkrLeft COMP Switch", "SpkrLeft CPS Switch", "SpkrLeft DAC Switch",
    "SpkrLeft PA Volume", "SpkrLeft PBR Switch", "SpkrLeft VISENSE Switch", "SpkrLeft WSA MODE",
    "SpkrRight BOOST Switch", "SpkrRight COMP Switch", "SpkrRight CPS Switch",
    "SpkrRight DAC Switch", "SpkrRight PA Volume", "SpkrRight PBR Switch",
    "SpkrRight VISENSE Switch", "SpkrRight WSA MODE", "TX DEC0 MUX", "TX DEC1 MUX", "TX DEC2 MUX",
    "TX DEC3 MUX", "TX DEC4 MUX", "TX DEC5 MUX", "TX DEC6 MUX", "TX DEC7 MUX", "TX DMIC MUX0",
    "TX DMIC MUX1", "TX DMIC MUX2", "TX DMIC MUX3", "TX DMIC MUX4", "TX DMIC MUX5", "TX DMIC MUX6",
    "TX DMIC MUX7", "TX SMIC MUX0", "TX SMIC MUX1", "TX SMIC MUX2", "TX SMIC MUX3", "TX SMIC MUX4",
    "TX SMIC MUX5", "TX SMIC MUX6", "TX SMIC MUX7", "TX_AIF1_CAP Mixer DEC0",
    "TX_AIF1_CAP Mixer DEC1", "TX_AIF1_CAP Mixer DEC2", "TX_AIF1_CAP Mixer DEC3",
    "TX_AIF1_CAP Mixer DEC4", "TX_AIF1_CAP Mixer DEC5", "TX_AIF1_CAP Mixer DEC6",
    "TX_AIF1_CAP Mixer DEC7", "TX_AIF2_CAP Mixer DEC0", "TX_AIF2_CAP Mixer DEC1",
    "TX_AIF2_CAP Mixer DEC2", "TX_AIF2_CAP Mixer DEC3", "TX_AIF2_CAP Mixer DEC4",
    "TX_AIF2_CAP Mixer DEC5", "TX_AIF2_CAP Mixer DEC6", "TX_AIF2_CAP Mixer DEC7",
    "TX_AIF3_CAP Mixer DEC0", "TX_AIF3_CAP Mixer DEC1", "TX_AIF3_CAP Mixer DEC2",
    "TX_AIF3_CAP Mixer DEC3", "TX_AIF3_CAP Mixer DEC4", "TX_AIF3_CAP Mixer DEC5",
    "TX_AIF3_CAP Mixer DEC6", "TX_AIF3_CAP Mixer DEC7", "TX_DEC0 Volume", "TX_DEC1 Volume",
    "TX_DEC2 Volume", "TX_DEC3 Volume", "TX_DEC4 Volume", "TX_DEC5 Volume", "TX_DEC6 Volume",
    "TX_DEC7 Volume", "VA DEC0 MUX", "VA DEC1 MUX", "VA DEC2 MUX", "VA DEC3 MUX", "VA DMIC MUX0",
    "VA DMIC MUX1", "VA DMIC MUX2", "VA DMIC MUX3", "VA_AIF1_CAP Mixer DEC0",
    "VA_AIF1_CAP Mixer DEC1", "VA_AIF1_CAP Mixer DEC2", "VA_AIF1_CAP Mixer DEC3",
    "VA_AIF2_CAP Mixer DEC0", "VA_AIF2_CAP Mixer DEC1", "VA_AIF2_CAP Mixer DEC2",
    "VA_AIF2_CAP Mixer DEC3", "VA_AIF3_CAP Mixer DEC0", "VA_AIF3_CAP Mixer DEC1",
    "VA_AIF3_CAP Mixer DEC2", "VA_AIF3_CAP Mixer DEC3", "VA_DEC0 MODE", "VA_DEC0 Volume",
    "VA_DEC1 MODE", "VA_DEC1 Volume", "VA_DEC2 MODE", "VA_DEC2 Volume", "VA_DEC3 MODE",
    "VA_DEC3 Volume", "WSA EAR SPKR PA Gain", "WSA WSA RX0 MUX", "WSA WSA RX1 MUX",
    "WSA WSA RX_MIX EC0_MUX", "WSA WSA RX_MIX EC1_MUX", "WSA WSA RX_MIX0 MUX",
    "WSA WSA RX_MIX1 MUX", "WSA WSA_AIF_VI Mixer WSA_SPKR_VI_1",
    "WSA WSA_AIF_VI Mixer WSA_SPKR_VI_2", "WSA WSA_COMP1 Switch", "WSA WSA_COMP2 Switch",
    "WSA WSA_RX0 Digital Mute", "WSA WSA_RX0 Digital Volume", "WSA WSA_RX0 EC_HQ Switch",
    "WSA WSA_RX0 INP0", "WSA WSA_RX0 INP1", "WSA WSA_RX0 INP2", "WSA WSA_RX0 INT0 SIDETONE MIX",
    "WSA WSA_RX0 MIX INP", "WSA WSA_RX0_MIX Digital Mute", "WSA WSA_RX0_MIX Digital Volume",
    "WSA WSA_RX1 Digital Mute", "WSA WSA_RX1 Digital Volume", "WSA WSA_RX1 EC_HQ Switch",
    "WSA WSA_RX1 INP0", "WSA WSA_RX1 INP1", "WSA WSA_RX1 INP2", "WSA WSA_RX1 MIX INP",
    "WSA WSA_RX1_MIX Digital Mute", "WSA WSA_RX1_MIX Digital Volume", "WSA WSA_Softclip0 Enable",
    "WSA WSA_Softclip1 Enable", "WSA_CODEC_DMA_RX_0 Audio Mixer MultiMedia1",
    "stream0.vol_ctrl0 MultiMedia1 Playback Volu"
}


def ucm_cset_controls():
    """{UCM file name: [control name of every cset]} for the files in setup/ucm/."""
    return {path.name: re.findall(r"cset \"name='([^']+)'", path.read_text())
            for path in sorted((setup.HERE / "ucm").glob("*.conf"))}


def topology_route_controls():
    """The mixer controls the routes of setup/topology/ add: mixer name plus input name."""
    text = (setup.HERE / setup.TOPOLOGY_SOURCE).read_text()
    names = set()
    for call in re.findall(r"^STREAM_DEVICE_(?:PLAYBACK|CAPTURE)_ROUTE\((.*)\)$", text, re.M):
        mixer, *routes = re.findall(r"``([^']*)''", call)
        names.update(f"{mixer} {route.split(',')[0].strip()}" for route in routes)
    return names


class UcmControlTests(unittest.TestCase):
    def test_every_cset_names_a_control_of_the_a14_card(self):
        known = A14_CONTROLS | topology_route_controls()
        for name, controls in ucm_cset_controls().items():
            with self.subTest(file=name):
                self.assertTrue(controls)
                self.assertEqual([c for c in controls if c not in known], [])

    def test_route_controls_are_the_speaker_and_dmic_mixers_and_the_headset_mixers(self):
        routes = topology_route_controls()
        self.assertEqual(routes, {"WSA_CODEC_DMA_RX_0 Audio Mixer MultiMedia1",
                                  "MultiMedia2 Mixer VA_CODEC_DMA_TX_0",
                                  "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia5",
                                  "MultiMedia6 Mixer TX_CODEC_DMA_TX_3"})
        # The two the upstream topology has are on the card under these names.
        self.assertEqual(len(routes & A14_CONTROLS), 2)

    def test_headset_devices_use_the_new_pcms_and_jacks(self):
        text = (setup.HERE / "ucm" / "A14-UX3407NA-HiFi.conf").read_text()
        for device, pcm, jack in (("Headphones", 'PlaybackPCM "hw:${CardId},4"',
                                   'JackControl "Headphone Jack"'),
                                  ("Headset", 'CapturePCM "hw:${CardId},5"',
                                   'JackControl "Mic Jack"')):
            with self.subTest(device=device):
                section = text.split(f'SectionDevice."{device}" {{', 1)[1].split("\n}", 1)[0]
                self.assertIn(pcm, section)
                self.assertIn(jack, section)
                self.assertIn("Priority 200", section)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        print(f"network requests: {len(REQUESTS)}, all to 127.0.0.1", file=sys.stderr)
