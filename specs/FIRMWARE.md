# Zenbook A14 firmware installer

## Goal

1. One Python 3 file, `firmware/a14-firmware.py`, that installs the ASUS Zenbook A14 (UX3407NA)
   firmware Linux needs and that linux-firmware does not carry: it downloads ASUS's public driver
   package, extracts the files, checks them, builds the two derived files, installs everything
   where the running kernel looks, and rebuilds the initramfs. Without it the laptop has no audio
   DSP, no compute DSP, no Wi-Fi board data and no Bluetooth board data.
2. It works on any distribution with a recent kernel for this laptop: the locations come from
   the kernel, not from the distribution.
3. The script is publishable: it contains no firmware and no bytes taken from ASUS files, only
   file names, versions, URLs and SHA-256 hashes. The firmware exists only on the machine that runs
   it.

## Interface

`firmware/a14-firmware.py` is the whole interface. No wrapper scripts, no helper files, no shell
code; anything that needs an outside program (`7z`, the initramfs tool) is called from the script
with `subprocess`. Python standard library only; no pip packages.

| Command | Action |
|---|---|
| `a14-firmware.py install` | Do everything below; needs root for the install steps. |
| `a14-firmware.py install --dry-run` | Download, check and build, then print what would be written where; write nothing outside its cache. |
| `a14-firmware.py status` | For each target file: installed or not, hash matches or not, which package version it came from. |
| `a14-firmware.py check` | Ask ASUS's driver list (the `GetPDDrivers` JSON for model `ux3407na`, Windows 11 ARM64) for the newest Qualcomm board support package; print the installed, newest tested and newest available versions. Exit 0 when the installed version is the newest tested and nothing newer is available, 1 when the installed version is missing or older than the newest tested, 2 when ASUS lists a newer untested version. Changes nothing. |
| `a14-firmware.py uninstall` | Remove only the files this script installed (from its manifest) and rebuild the initramfs. |

Options: `--cache DIR` (default `~/.cache/a14-firmware`, or `/var/cache/a14-firmware` as root) for
the downloaded package; `--package FILE` to use an already downloaded package instead of fetching,
for a machine that has no network until its Wi-Fi firmware is installed; `--version` to pick a
tested version other than the newest.

The package is downloaded once. A cached copy whose SHA-256 matches is used without contacting
ASUS; a partial download resumes (HTTP range request) and is checked when complete; a cached copy
that fails the check is deleted and fetched again. Extracted files are not kept in the cache; they
are unpacked into a temporary directory under the cache and removed after the run.

## Source

- The script holds a table of tested package versions (`PACKAGES`). Each entry has the version,
  the download URL, the package SHA-256 ASUS publishes, the minimum BIOS version, and the SHA-256
  of every file the script takes from it. `install` uses the newest tested version, unless
  `--version` names another tested one. A package not in the table is refused. A version is added
  to the table after it has passed the tests below on the laptop.
- If a newer package needs a newer BIOS (BIOS 315 changed the DSP image and the Wi-Fi board data),
  `install` refuses it on an older BIOS (read from `/sys/class/dmi/id/bios_version`).
- First table entry: ASUS Qualcomm board support package V1.315.4500.0 for the UX3407NA:
  `https://dlcdnets.asus.com/pub/ASUS/nb/Image/Driver/DriverPackage/51123/SOCPackage_forWebSite_Qualcomm_Z_V1.315.4500.0_51123.exe`,
  413 MB, checked against the SHA-256 ASUS publishes; minimum BIOS 315 (from "BIOS : 315" in ASUS's
  description of the package).
- The `.exe` holds a 7-Zip archive; `7z x` unpacks it. Only the needed INF packages are extracted.
- Where the package holds two files with the same name (`qcadsp8480.mbn` at the top level and under
  `ADSP/`), the hash table decides which one is used.

## Files

| Installed file | Built from |
|---|---|
| DSP firmware: `qcadsp8480.mbn`, `adsp_dtbs.elf`, `adspr.jsn`, `adsps.jsn`, `adspua.jsn`, `qccdsp8480.mbn`, `cdsp_dtbs.elf` | copied from the ADSP and NSP packages |
| `ath12k/QCC2072/hw1.0/board-2.bin` | the distribution's linux-firmware `board-2.bin` plus an entry for `bus=pci,vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e14f,qmi-chip-id=33,qmi-board-id=255` with and without `variant=UX3407Q`, holding `bdwlan_qcc2072_1p0_ncm820A.elf` from the Wi-Fi package |
| `qca/ornnv11.b17` | the distribution's linux-firmware `qca/ornnv11.bin` with the two board tags (tag 56 and one byte of tag 224) taken at run time from the Bluetooth package's `clnbtnv10.b17` |

Everything goes under `/lib/firmware/updates/` (which is `/usr/lib/firmware/updates/` on merged-usr
systems). The DSP paths are read from the running kernel's device tree (`firmware-name`
properties of the ADSP and CDSP remoteproc nodes under `/proc/device-tree`), so a kernel that
moves them still gets the right place. The Wi-Fi and Bluetooth paths are fixed by their drivers.

linux-firmware files may be compressed (`.zst`, `.xz`); the script reads them as they are (Python
`lzma`; `zstd` through `subprocess` if `.zst`) and checks that the base files are the versions it
knows. A `board-2.bin` that already holds the A14 entries is left as is.

## Initramfs

After installing, the script rebuilds the initramfs for the running kernel with the tool it
finds: `dracut --force`, `update-initramfs -u` or `mkinitcpio -P`. With dracut it checks that the
DSP files are in the new image (`lsinitrd`); if a distribution's dracut setup does not include them,
it adds a dracut config file naming them and says so. With other tools it prints a warning if it
cannot confirm the files are included.

## Manifest

The script writes `/lib/firmware/updates/a14-firmware.json`: each file it installed, its hash and
its source. `status` and `uninstall` use only that manifest; files not listed are never touched.
When an install of a newer version no longer installs a file the old manifest listed, that file
is removed (it was this script's); this applies once a second tested version exists.

## Output

Plain lines, one per action: what was downloaded, checked, built, installed, and the initramfs
result. Non-zero exit on any check failure, with the reason. No colours, no progress bars beyond
a download percentage.

## Tests

Tests run in their numbered order. Each is marked **owner** (needs the owner's hands) or
**unattended**. Tests 1 to 3 and 5 to 7 run on the A14; tests 4 and 8 run anywhere.

1. **Unattended.** `install --dry-run` on the A14 builds files whose hashes equal the hashes in the
   script's table (DSP files) and the hashes of the files the A14 currently runs with (the two
   derived files).
2. **Unattended.** `install` on the A14 leaves `/lib/firmware/updates` with every target file
   matching its hash and the manifest written, and the initramfs holds the DSP files. The laptop
   reboots and comes back with the ADSP and CDSP running and Wi-Fi up.
3. **Unattended.** `status` reports every file as installed and matching.
4. **Unattended.** A package with one changed byte fails the checksum and installs nothing. A
   package version not in the table is refused.
5. **Unattended.** `check` reports V1.315.4500.0 as installed and newest tested, and the newest
   version on ASUS's list; it exits 2 when that is newer, 0 otherwise.
6. **Unattended.** A second `install` uses the cached package without network access (run in a
   network namespace with no interfaces, `unshare -n`). `uninstall` followed by `install` restores
   the same state; after `uninstall` alone, only the manifest's files are gone.
7. **Unattended.** The script runs with the system `python3` on Ubuntu 26.10 with no extra Python
   packages.
8. **Unattended.** The repository contains no firmware file and no byte sequence copied from an
   ASUS file: a review of the source finds only names, paths, versions, URLs and hashes.
