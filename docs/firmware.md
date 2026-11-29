# Firmware for the Zenbook A14

Linux on the ASUS Zenbook A14 (UX3407NA) needs firmware that linux-firmware does not ship.
Without it you have no sound, no compute DSP, no Wi-Fi and no Bluetooth. The script
`firmware/a14-firmware.py` fetches this firmware from ASUS's own public driver download and
installs it on your laptop. This repository never holds the firmware.

## Installation

The script needs Python 3 (standard library only), 7-Zip and a recent kernel for the A14. Install
7-Zip first (on Debian and Ubuntu, the package is `7zip`):

```
sudo apt install 7zip
```

Then run the installer as root:

```
sudo python3 firmware/a14-firmware.py install
```

It prints one line per step:

- the BIOS check (the tested package needs BIOS 315 or newer; update the BIOS first if it is older),
- the download of ASUS's Qualcomm board support package (about 413 MB, with a percentage), checked
  against its SHA-256,
- each firmware file extracted from the package, checked against its SHA-256,
- the check of your distribution's linux-firmware Wi-Fi and Bluetooth board files, and the two files
  it builds from them (`ath12k/QCC2072/hw1.0/board-2.bin` and `qca/ornnv11.b17`),
- each file it installs under `/lib/firmware/updates/`, and the manifest
  `/lib/firmware/updates/a14-firmware.json`,
- the initramfs rebuild (`dracut`, `update-initramfs` or `mkinitcpio`),
- `done: package V1.315.4500.0 installed`.

Any failed check stops the script with `error:` and the reason, and a non-zero exit code. Reboot
when it is done.

To see what it would install without writing anything outside its cache, run
`python3 firmware/a14-firmware.py install --dry-run`. To see what is installed and whether each
file still matches, run `python3 firmware/a14-firmware.py status`.

The package is downloaded once, to `/var/cache/a14-firmware` when you run as root
(`~/.cache/a14-firmware` otherwise; `--cache DIR` picks another directory). A second `install`
uses the cached copy if its SHA-256 matches, and an interrupted download resumes.

## Installation without network

Your A14 has no Wi-Fi until this firmware is installed. If it has no other network connection,
download the package on another computer. The URL is in the `PACKAGES` table at the top of the
script:

```
https://dlcdnets.asus.com/pub/ASUS/nb/Image/Driver/DriverPackage/51123/SOCPackage_forWebSite_Qualcomm_Z_V1.315.4500.0_51123.exe
```

Copy the file to the A14 (on a USB stick, for example) and install from it:

```
sudo python3 firmware/a14-firmware.py install --package SOCPackage_forWebSite_Qualcomm_Z_V1.315.4500.0_51123.exe
```

The script refuses the file unless its SHA-256 matches a package in its table.

## Updates

```
python3 firmware/a14-firmware.py check
```

`check` asks ASUS's driver list for the newest Qualcomm board support package for the UX3407NA
and prints the installed, newest tested and newest available versions. It changes nothing. Its
exit code tells you what to do:

- `0`: you have the newest tested version and ASUS lists nothing newer.
- `1`: nothing is installed, or you have an older version than the newest tested one; run
  `install` (with an updated copy of this script).
- `2`: ASUS lists a newer version that this script has not been tested with. The script installs
  only tested versions; keep the one you have until the script's table lists the new one.

`install --version VERSION` installs a tested version other than the newest.

## Removal

```
sudo python3 firmware/a14-firmware.py uninstall
```

`uninstall` removes the files listed in the manifest and the manifest itself, then rebuilds the
initramfs. It never touches a file the manifest does not list, and it leaves a listed file in
place if it changed since the install.

## Contents of the script

The script holds no firmware and no bytes taken from ASUS files. It contains only file names,
paths, package versions, URLs and SHA-256 hashes. The firmware exists only on your machine: the
script downloads it from ASUS, checks every file against the hashes, and builds the Wi-Fi and
Bluetooth board files on your machine from your distribution's linux-firmware files and the
package's board data.

The unit tests in `firmware/test_a14_firmware.py` use made-up data only and never reach the
internet. They run the script with `--root DIR`, which treats `DIR` as the file system root and
does not rebuild the initramfs:

```
python3 firmware/test_a14_firmware.py
```
