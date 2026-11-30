#!/usr/bin/env python3
"""Unit tests for a14-setup.py, with made-up data only.

Every package, firmware file, topology source and GRUB file here is invented by the tests. The
outside programs the script calls (dpkg, dpkg-query, dracut, lsinitrd, update-grub, m4, alsatplg,
7z) are replaced by stand-ins on PATH that act on a temporary root; only dpkg-deb is real. The
firmware installer is replaced by a stand-in too. urllib's urlopen is replaced by a guard that
fails any request to a host other than the local test server.

Needs dpkg-deb. Run: python3 -I setup/test_a14_setup.py -v
"""

import hashlib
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
if os.path.exists(os.path.join(root, "etc/dracut.conf.d/90-a14-cpu-cap.conf")) and \
        os.path.exists(os.path.join(root, "usr/lib/dracut/modules.d/90a14-cpu-cap/a14-cpu-cap-early.sh")):
    lines.append("-rwxr-xr-x 1 root root 1 Jan 1 00:00 var/lib/dracut/hooks/cmdline/00-a14-cpu-cap-early.sh")
with open(os.path.join(os.environ["A14_FAKE_LOG"]), "a") as log:
    log.write("dracut " + " ".join(sys.argv[1:]) + "\n")
open(image, "w").write("\n".join(lines) + "\n")
'''

FAKE_LSINITRD = '#!/bin/sh\ncat "$1"\n'

# update-grub: the default and a top-level entry as grub-mkconfig makes them, then the real
# 09_a14-kernel from the root, with a stub grub-mkconfig_lib.
FAKE_UPDATE_GRUB = r'''#!/bin/sh
set -e
R=$A14_FAKE_ROOT
export A14_GRUB_BOOT="$R/boot"
. "$R/etc/default/grub"
for x in "$R"/etc/default/grub.d/*.cfg; do [ -e "$x" ] && . "$x"; done
export GRUB_CMDLINE_LINUX GRUB_CMDLINE_LINUX_DEFAULT
export GRUB_DEVICE=/dev/fake-root pkgdatadir="$A14_FAKE_LIB" grub_probe="$A14_FAKE_LIB/grub-probe"
top=$(ls -d "$R"/boot/vmlinuz-* 2>/dev/null | sort -V -r | head -n 1)
top=/boot/${top#"$R"/boot/}
[ -n "$GRUB_TOP_LEVEL" ] && [ -e "$R$GRUB_TOP_LEVEL" ] && top=$GRUB_TOP_LEVEL
{
  for x in "$R"/etc/grub.d/0*; do [ -x "$x" ] && sh "$x"; done
  if [ "$GRUB_DEFAULT" = saved ]; then
    echo '   set default="${saved_entry}"'
  else
    echo "   set default=\"$GRUB_DEFAULT\""
  fi
  echo "menuentry 'Ubuntu' --class ubuntu \$menuentry_id_option 'gnulinux-simple-fake' {"
  echo "	linux	${top#/boot} root=/dev/fake-root ro $GRUB_CMDLINE_LINUX_DEFAULT"
  echo "}"
  for x in "$R"/etc/grub.d/[1-9]*; do [ -x "$x" ] && sh "$x"; done
} > "$R/boot/grub/grub.cfg"
echo "update-grub" >> "$A14_FAKE_LOG"
'''

STUB_GRUB_LIB = '''prepare_grub_to_access_device() { echo "search --no-floppy --fs-uuid --set=root fake"; }
make_system_path_relative_to_its_root() { echo "/"; }
'''

FAKE_M4 = '#!/bin/sh\n# m4 -I DIR FILE\necho "# built from"; cat "$3"\n'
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


def make_topology_archive(folder):
    """A made-up audioreach-topology source archive holding the A14 .m4 file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        data = b"made-up A14 topology source\n"
        info = tarfile.TarInfo(f"audioreach-topology-{setup.TOPOLOGY_COMMIT}/"
                               f"{setup.TOPOLOGY_SOURCE}")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    path = Path(folder) / "topology.tar.gz"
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
        bin_dir, lib = self.tmp / "bin", self.tmp / "lib"
        for name, text in (("dpkg", FAKE_DPKG), ("dpkg-query", FAKE_DPKG_QUERY),
                           ("dracut", FAKE_DRACUT), ("lsinitrd", FAKE_LSINITRD),
                           ("update-grub", FAKE_UPDATE_GRUB), ("m4", FAKE_M4),
                           ("alsatplg", FAKE_ALSATPLG), ("7z", "#!/bin/sh\nexit 0\n")):
            write(bin_dir / name, text, 0o755)
        write(lib / "grub-mkconfig_lib", STUB_GRUB_LIB)
        write(lib / "grub-probe", "#!/bin/sh\necho /dev/fake-boot\n", 0o755)
        self.firmware = write(self.tmp / "a14-firmware.py", FAKE_FIRMWARE, 0o755)
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "A14_FAKE_ROOT": str(self.root),
               "A14_FAKE_LOG": str(self.log), "A14_FAKE_LIB": str(lib)}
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

    def test_firmware_package_not_in_the_table_is_refused(self):
        package = write(self.tmp / "other.exe", b"not a tested package")
        code, out = self.install("--firmware-package", str(package))
        self.assertEqual(code, 1)
        self.assertIn("is not a firmware package a14-firmware.py has tested", out)


class GrubTests(Case):
    def boot_with(self, kernels):
        boot = self.tmp / "grubtest/boot"
        for release, complete in kernels:
            write(boot / f"vmlinuz-{release}", b"k")
            if complete:
                write(boot / f"initrd.img-{release}", b"i")
                write(boot / f"dtb-{release}", b"d")
        return boot

    def test_grub_script_lists_a14_kernels_newest_first_with_dtb_and_parameters(self):
        boot = self.boot_with([(CONCEPT, True), ("7.4.0-rc4-a14-main-3", True),
                               ("7.4.0-rc4-a14-main-12", True), ("7.4.0-rc4-a14-main-20", False),
                               ("7.4.0-rc2-a14", True)])
        env = dict(os.environ, A14_GRUB_BOOT=str(boot), pkgdatadir=os.environ["A14_FAKE_LIB"],
                   grub_probe=os.environ["A14_FAKE_LIB"] + "/grub-probe",
                   GRUB_DEVICE="/dev/fake-root",
                   GRUB_CMDLINE_LINUX="clk_ignore_unused pd_ignore_unused "
                                      "regulator_ignore_unused",
                   GRUB_CMDLINE_LINUX_DEFAULT="quiet splash console=tty0")
        result = subprocess.run(["sh", str(HERE / "grub/09_a14-kernel")], env=env,
                                capture_output=True, text=True, check=True)
        ids = setup.grub_entries(result.stdout)
        self.assertEqual(ids, ["a14-7.4.0-rc4-a14-main-12", "a14-7.4.0-rc4-a14-main-3",
                               "a14-7.4.0-rc2-a14"])
        self.assertIn("Skipping A14 kernel 7.4.0-rc4-a14-main-20", result.stderr)
        for release in ("7.4.0-rc4-a14-main-12", "7.4.0-rc4-a14-main-3", "7.4.0-rc2-a14"):
            self.assertIn(f"\tdevicetree\t/dtb-{release}\n", result.stdout)
            self.assertIn(f"\tinitrd\t/initrd.img-{release}\n", result.stdout)
        linux = [l for l in result.stdout.splitlines() if l.startswith("\tlinux\t")]
        self.assertEqual(len(linux), 3)
        for line in linux:
            words = line.split()
            for parameter in ("clk_ignore_unused", "pd_ignore_unused", "regulator_ignore_unused",
                              "arm64.nopauth", "quiet", "splash", "console=tty0"):
                self.assertEqual(words.count(parameter), 1, line)
            self.assertIn("root=/dev/fake-root", words)
        self.assertNotIn(CONCEPT, result.stdout)

    def test_grub_config_picks_the_newest_complete_a14_kernel_and_the_concept_top_level(self):
        boot = self.boot_with([(CONCEPT, True), ("7.2.0-1001-qcom-x1e", True),
                               ("7.4.0-rc4-a14-main-3", True), ("7.4.0-rc4-a14-main-12", True),
                               ("7.4.0-rc4-a14-main-20", False)])
        script = (f'GRUB_DEFAULT=0\n. "{HERE}/grub/90-a14.cfg"\n'
                  'echo "$GRUB_DEFAULT|$GRUB_TOP_LEVEL|$GRUB_TIMEOUT_STYLE|$GRUB_TIMEOUT"\n')
        out = subprocess.run(["sh", "-c", script], env=dict(os.environ, A14_GRUB_BOOT=str(boot)),
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, f"a14-7.4.0-rc4-a14-main-12|/boot/vmlinuz-{CONCEPT}|menu|3")
        script = (f'GRUB_DEFAULT=0\n. "{HERE}/grub/90-a14-kept.cfg"\n'
                  'echo "$GRUB_DEFAULT|$GRUB_TOP_LEVEL"\n')
        out = subprocess.run(["sh", "-c", script], env=dict(os.environ, A14_GRUB_BOOT=str(boot)),
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, f"0|/boot/vmlinuz-{CONCEPT}")


class InstallTests(Case):
    def test_dry_run_writes_nothing_under_the_root(self):
        before = snapshot(self.root)
        code, out = self.install("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot(self.root), before)
        self.assertIn(f"2 kernel: would install linux-image-{RELEASE} 7.4.0-rc4-3", out)
        self.assertIn("4 firmware: not installed; a14-firmware.py would install 5 files", out)
        self.assertIn(f"would write {setup.TOPOLOGY_TARGET} (missing)", out)
        self.assertIn(f"8 initramfs and GRUB: initrd.img-{RELEASE} lacks", out)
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
        self.assertEqual([l.split(":")[0] for l in lines[:9]],
                         [f"{n} {setup.STEPS[n]}" for n in range(1, 10)])
        self.assertEqual(lines[-1], f"done: reboot to start {RELEASE}")
        r = self.root
        self.assertEqual((r / f"boot/dtb-{RELEASE}").read_bytes(), self.dtb)
        self.assertEqual((r / f"boot/vmlinuz-{RELEASE}").read_bytes(), b"kernel " +
                         RELEASE.encode())
        self.assertEqual((r / "etc/modprobe.d/a14-regdom.conf").read_text().splitlines()[-1],
                         "options cfg80211 ieee80211_regdom=NO")
        self.assertTrue(os.access(r / "etc/grub.d/09_a14-kernel", os.X_OK))
        self.assertEqual(os.readlink(r / "etc/systemd/system/sysinit.target.wants/"
                                         "a14-cpu-cap.service"),
                         "/etc/systemd/system/a14-cpu-cap.service")
        self.assertEqual(os.readlink(r / f"usr/share/alsa/ucm2/conf.d/glymur/"
                                         f"{setup.UCM_LONG_NAME}.conf"),
                         f"../../Qualcomm/glymur/{setup.UCM_CARD}")
        self.assertTrue((r / setup.TOPOLOGY_TARGET.lstrip("/")).read_bytes().startswith(b"TPLG"))
        initrd = (r / f"boot/initrd.img-{RELEASE}").read_text()
        for name in DSP + ("00-a14-cpu-cap-early.sh",):
            self.assertIn(name, initrd)
        grub = (r / "boot/grub/grub.cfg").read_text()
        self.assertIn(f'set default="a14-{RELEASE}"', grub)
        self.assertIn(f"\tlinux\t/vmlinuz-{CONCEPT} ", grub)
        self.assertEqual(setup.grub_problems(RELEASE), [])

        manifest = json.loads((r / "var/lib/a14-setup/manifest.json").read_text())
        self.assertEqual(manifest["packages"], [{"name": f"linux-image-{RELEASE}",
                                                 "release": RELEASE, "before": None,
                                                 "version": "7.4.0-rc4-3"}])
        paths = {item["path"]: item for item in manifest["files"]}
        self.assertEqual(set(paths), {
            f"/boot/dtb-{RELEASE}", "/etc/grub.d/09_a14-kernel", "/etc/default/grub.d/90-a14.cfg",
            setup.TOPOLOGY_TARGET, f"{setup.UCM}/Qualcomm/glymur/{setup.UCM_CARD}",
            f"{setup.UCM}/Qualcomm/glymur/A14-UX3407NA-HiFi.conf",
            f"{setup.UCM}/conf.d/glymur/{setup.UCM_LONG_NAME}.conf",
            "/usr/local/sbin/a14-cpu-cap", "/etc/systemd/system/a14-cpu-cap.service",
            "/usr/lib/dracut/modules.d/90a14-cpu-cap/module-setup.sh",
            "/usr/lib/dracut/modules.d/90a14-cpu-cap/a14-cpu-cap-early.sh",
            "/etc/dracut.conf.d/90-a14-cpu-cap.conf",
            "/etc/systemd/system/sysinit.target.wants/a14-cpu-cap.service",
            "/etc/udev/rules.d/90-a14-charge-limit.rules", "/etc/modprobe.d/a14-regdom.conf"})
        regdom = paths["/etc/modprobe.d/a14-regdom.conf"]
        self.assertEqual(regdom["before"]["kind"], "file")
        self.assertEqual((r / regdom["before"]["backup"].lstrip("/")).read_text(),
                         "options cfg80211 ieee80211_regdom=DE\n")
        self.assertIsNone(paths["/usr/local/sbin/a14-cpu-cap"]["before"])
        self.assertIn("/usr/lib/dracut/modules.d/90a14-cpu-cap", manifest["dirs"])
        self.assertEqual(manifest["firmware"], {"before": "not installed",
                                                "package": "V1.1.0.0"})

        code, out = self.setup_cmd("status")
        self.assertEqual(code, 0, out)
        self.assertIn(f"kernel releases installed: {RELEASE}; running {CONCEPT}", out)
        self.assertEqual(out.count(": in place"), 6)

        # A second install changes nothing and says so per step.
        after_first = snapshot(r)
        commands = self.log.read_text()
        code, out = self.install()
        self.assertEqual(code, 0, out)
        for n in range(2, 9):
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
        write(self.root / "etc/udev/rules.d/90-a14-charge-limit.rules", "changed\n")
        code, out = self.setup_cmd("status")
        self.assertEqual(code, 1)
        self.assertIn("7 battery and Wi-Fi: /etc/udev/rules.d/90-a14-charge-limit.rules changed",
                      out)
        code, out = self.setup_cmd("uninstall")
        self.assertIn("90-a14-charge-limit.rules changed since install; left in place", out)

    def test_uninstall_keeps_the_running_a14_kernel_until_the_concept_kernel_runs(self):
        before = snapshot(self.root)
        self.assertEqual(self.install()[0], 0)
        self.running = RELEASE
        code, out = self.setup_cmd("uninstall")
        self.assertEqual(code, 0, out)
        self.assertIn(f"kept linux-image-{RELEASE}: it is the running kernel", out)
        r = self.root
        self.assertTrue((r / f"boot/vmlinuz-{RELEASE}").exists())
        self.assertTrue((r / f"boot/dtb-{RELEASE}").exists())
        self.assertFalse((r / "usr/local/sbin/a14-cpu-cap").exists())
        grub = (r / "boot/grub/grub.cfg").read_text()
        self.assertIn('set default="0"', grub)
        first = grub.split("menuentry ", 2)[1]
        self.assertIn(f"/vmlinuz-{CONCEPT} ", first)
        manifest = json.loads((r / "var/lib/a14-setup/manifest.json").read_text())
        self.assertEqual([p["release"] for p in manifest["packages"]], [RELEASE])
        # The Concept kernel's initramfs was rebuilt without the A14 files.
        rebuilt = (r / f"boot/initrd.img-{CONCEPT}").read_text()
        for name in DSP + ("a14-cpu-cap",):
            self.assertNotIn(name, rebuilt)
        self.running = CONCEPT
        code, out = self.setup_cmd("uninstall")
        self.assertEqual(code, 0, out)
        after = snapshot(r)
        initrd = f"boot/initrd.img-{CONCEPT}"
        self.assertNotEqual(after.pop(initrd), before.pop(initrd))
        self.assertEqual(after, before)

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

    def test_topology_source_with_another_hash_is_refused(self):
        other = write(self.tmp / "other.tar.gz", b"something else")
        before = snapshot(self.root)
        code, out = self.install("--topology-source", str(other))
        self.assertEqual(code, 1)
        self.assertIn("not the audioreach-topology", out)
        self.assertEqual(snapshot(self.root), before)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        print(f"network requests: {len(REQUESTS)}, all to 127.0.0.1", file=sys.stderr)
