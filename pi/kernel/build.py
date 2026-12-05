#!/usr/bin/env python3
"""Builds the bench kernel as a Debian package: the Raspberry Pi kernel at the
commit in pi/kernel/base, with the patches in pi/kernel/ applied in name
order, configured with bcm2711_defconfig (CONFIG_LOCALVERSION "-v8") and built with
LOCALVERSION=-bench, so the release is <version>-v8-bench.
Runs on an arm64 Linux host with the kernel build packages installed.

    build.py --src <dir> --out <dir> [--build <n>]

Leaves linux-image-<release>_<version>_arm64.deb, the .config and the build
log in --out, and prints the release.
"""

import argparse
import glob
import hashlib
import os
import platform
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFCONFIG = "bcm2711_defconfig"
LOCALVERSION = "-bench"  # after the defconfig's CONFIG_LOCALVERSION "-v8"


def run(cmd, cwd, **kw):
    print("+ " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=cwd, check=True, **kw)


def output(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def read_base():
    with open(os.path.join(HERE, "base")) as f:
        fields = f.read().split()
    if len(fields) != 2 or len(fields[1]) != 40:
        sys.exit("pi/kernel/base must be one line: <url> <40-character commit>")
    return fields


def fetch(src, url, commit):
    os.makedirs(src)
    run(["git", "init", "-q"], src)
    run(["git", "fetch", "-q", "--depth", "1", url, commit], src)
    run(["git", "checkout", "-q", "FETCH_HEAD"], src)
    print(output(["git", "log", "-1", "--format=base: %H %s"], src))


def apply_patches(src):
    patches = sorted(glob.glob(os.path.join(HERE, "*.patch")))
    for patch in patches:
        run(["git", "apply", "--index", patch], src)
    return patches


def configure(src):
    run(["make", "-s", DEFCONFIG], src)
    # LOCALVERSION on the command line also keeps setlocalversion from adding
    # "+" for a tree that is not at a tag
    release = output(["make", "-s", "LOCALVERSION=" + LOCALVERSION, "kernelrelease"], src)
    if not release.endswith("-bench"):
        sys.exit("kernel release %s does not end in -bench" % release)
    return release


def build(src, out, release, number):
    version = output(["make", "-s", "kernelversion"], src)
    cmd = ["make", "-j%d" % os.cpu_count(), "LOCALVERSION=" + LOCALVERSION, "KDEB_PKGVERSION=%s-%s" % (version, number), "bindeb-pkg"]
    log = os.path.join(out, "build.log")
    print("+ " + " ".join(cmd) + " > " + log, flush=True)
    with open(log, "w") as f:
        done = subprocess.run(cmd, cwd=src, stdout=f, stderr=subprocess.STDOUT)
    with open(log, errors="replace") as f:
        lines = f.readlines()
    if done.returncode:
        sys.stdout.writelines(lines[-200:])
        sys.exit("make bindeb-pkg failed; the last 200 lines of %s are above" % log)
    sys.stdout.writelines(lines[-10:])
    debs = glob.glob(os.path.join(os.path.dirname(src), "linux-image-%s_*.deb" % release))
    debs = [d for d in debs if "-dbg_" not in d]
    if len(debs) != 1:
        sys.exit("expected one linux-image-%s package, found %s" % (release, debs))
    shutil.move(debs[0], out)
    shutil.copy(os.path.join(src, ".config"), os.path.join(out, "config-" + release))
    return os.path.join(out, os.path.basename(debs[0]))


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--src", required=True, help="new directory for the kernel tree")
    p.add_argument("--out", required=True, help="directory for the package, .config and build log")
    p.add_argument("--build", default="1", help="build number in the package version")
    args = p.parse_args()
    if platform.machine() != "aarch64":
        sys.exit("build.py builds natively and needs an arm64 host, not %s" % platform.machine())
    src, out = os.path.abspath(args.src), os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    url, commit = read_base()
    fetch(src, url, commit)
    for patch in apply_patches(src):
        print("applied %s (sha256 %s)" % (os.path.basename(patch), sha256(patch)[:12]))
    release = configure(src)
    print("release: " + release, flush=True)
    deb = build(src, out, release, args.build)
    print("package: %s (%d MiB)" % (deb, os.path.getsize(deb) >> 20))
    print(release)
    return 0


if __name__ == "__main__":
    sys.exit(main())
