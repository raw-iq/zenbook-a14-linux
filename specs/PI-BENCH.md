# Pi bench image and USB gadget

## Goal

1. A Raspberry Pi Zero 2 W image, built by a GitHub Actions workflow in this repository, that
   turns the Pi into a test bench controller for the Zenbook A14.
2. On its one USB data port the Pi presents a composite USB device: a keyboard, a removable drive
   backed by a file, a network link and a serial line, all at once.
3. One command on the Pi, `bench`, drives all four. A host reaches it over SSH, through Wi-Fi or
   the USB network.

This spec covers the image and the gadget only. The test system the drive boots, the boot helper that
reboots the laptop into it, firmware handling and result reporting are later specs (see Later).

## Hardware

| Item | Use |
|---|---|
| [Raspberry Pi Zero 2 W](https://www.raspberrypi.com/products/raspberry-pi-zero-2-w/) | the bench controller |
| [Raspberry Pi 12.5W micro USB power supply](https://www.raspberrypi.com/products/micro-usb-power-supply/) (or any 5 V, 2 A charger with a short cable) | power into the **PWR IN** socket, so the Pi stays up when the laptop powers off |
| USB-A to micro-USB data cable with VBUS blocked (the VBUS pin of the A plug taped, or the red wire cut) | the laptop's USB-A port to the Pi's **USB** socket; the Pi's 5 V rail does not feed the laptop |
| microSD card, 32 GB, high endurance | Pi OS, plus test images and logs |

## Image

- **Base:** Raspberry Pi OS Lite, 64-bit, Debian trixie, built with
  [rpi-image-gen](https://github.com/raspberrypi/rpi-image-gen) (the Raspberry Pi tool that builds
  Raspberry Pi OS) and one layer of ours.
- **Build:** `.github/workflows/pi-image.yml` on `ubuntu-24.04-arm`, running rpi-image-gen in a
  Debian trixie arm64 container. Same branch rules as the kernel workflow: it runs on a push to any
  branch that changes `pi/` or the workflow, and by manual start. The artifact is the compressed
  image (`.img.xz`) and its SHA-256, kept 30 days, named `pi-bench-<branch>-<run number>`.
- **Layer** (`pi/layer/`): the packages it needs (`openssh-server`, `dnsmasq-base` or
  systemd-networkd's DHCP server, `python3`), the `bench` command, its systemd unit, and the
  network setup of the USB link. Nothing else from Raspberry Pi OS Desktop.
- **No secrets in the image.** Wi-Fi network and password, the SSH public key, the user and the host
  name are set at flash time with Raspberry Pi Imager's customisation settings. Password login over
  SSH is off.
- **Storage:** three partitions on the card: boot, root, and `/srv/bench` (ext4, the rest of the
  card). Root is mounted read-only with a RAM overlay, so a power cut cannot damage it. Drive
  images, logs and anything the bench keeps live under `/srv/bench`.
- **Size:** the compressed image stays under 600 MB.

## Gadget

`bench gadget up` (run at boot by `bench-gadget.service`) creates one composite device through
configfs (`libcomposite`) and binds it to the Pi's USB controller (`dwc2` in peripheral mode,
`dtoverlay=dwc2,dr_mode=peripheral`). Vendor and product ID: the Linux Foundation's multifunction
composite gadget, `1d6b:0104`; product string `A14 bench`, serial number from the Pi's serial.

| Function | configfs | Host sees | Pi side |
|---|---|---|---|
| Keyboard | `hid.usb0`, boot-protocol keyboard report descriptor (8-byte reports) | a USB keyboard, usable in UEFI setup and boot menus | `/dev/hidg0` |
| Drive | `mass_storage.usb0`, one LUN, `removable=1`, `ro=0` | a removable USB disk; no medium until a file is loaded | backing file under `/srv/bench/drives/` |
| Network | `ncm.usb0` | a USB network adapter (`cdc_ncm`) | `usb0`, address `10.42.0.1/24`; DHCP hands the host `10.42.0.2` with no gateway and no DNS, so the host's own routes are untouched |
| Serial | `acm.usb0` | `/dev/ttyACM0` | `/dev/ttyGS0` |

The gadget stays bound when the host reboots, sleeps or is switched off; the host enumerates it
again by itself when it comes back. `bench gadget down` unbinds and removes it.

## bench command

One Python 3 file (`pi/bench.py`, installed as `/usr/local/bin/bench`), standard library only.

| Command | Action |
|---|---|
| `bench gadget up` / `down` | create and bind, or unbind and remove, the gadget |
| `bench key <name>...` | press and release each named key in turn: letters, digits, `enter`, `esc`, `tab`, `space`, `backspace`, `up`, `down`, `left`, `right`, `f1` to `f12`, `del`, and chords written with `+` (`ctrl+alt+del`). `--hold <ms>` holds each key; `--gap <ms>` waits between keys (defaults 50 and 100 ms). |
| `bench type <text>` | type a text string (US layout) |
| `bench drive load <file>` | present `<file>` as the drive's medium (the host sees a media change) |
| `bench drive eject` | remove the medium |
| `bench drive status` | the loaded file or none |
| `bench serial send <text>` / `bench serial read [--timeout s]` | write a line to, or read lines from, `/dev/ttyGS0` |
| `bench status` | gadget bound or not, the USB host connected or not (UDC state), the loaded drive file, the host's DHCP lease, the Pi's undervoltage and throttling flags (`vcgencmd get_throttled`), free space on `/srv/bench` |

Exit code 0 on success, non-zero with one line of reason on failure (for example a key name it
does not know, or a write to `/dev/hidg0` with no host connected).

## Tests

The host is the Zenbook A14 itself, on its normal Linux, through its USB-A port, so the cable is
plugged once. Keyboard tests read the gadget's input device with `evtest --grab`, so no key reaches
the laptop's session.

Tests run in their numbered order. Each is marked **owner** (needs the owner's hands) or
**unattended**.

1. **Unattended.** The workflow builds the image on a push to the pull request branch; the run time
   and image size are in the PR. The image holds no Wi-Fi password, SSH private key or user
   password (checked by mounting it in the workflow and searching for them).
2. **Owner.** Flash the card with Raspberry Pi Imager from that image, with Wi-Fi, user and SSH
   public key set; put it in the Pi. Connect the supply to **PWR IN** and the VBUS-blocked data
   cable from the laptop's USB-A port to **USB**; power on.
3. **Unattended.** The Pi reaches SSH over Wi-Fi within 90 s of power-on. `/` is read-only,
   `/srv/bench` is writable, and a file written to `/` is gone after a reboot of the Pi.
4. **Unattended.** Within 60 s of power-on, the laptop's `lsusb -v` shows `1d6b:0104 A14 bench`
   with HID, mass storage, CDC NCM and CDC ACM interfaces.
5. **Unattended.** `bench type hello` and `bench key enter` arrive as those key events; `bench key
   ctrl+alt+f2` arrives as one chord.
6. **Unattended.** With no medium the laptop sees a removable disk with no medium. `bench drive
   load` of a 1 GB file with a known pattern: the laptop reads it back from the block device with
   the same SHA-256 at 25 MB/s or more. `bench drive eject` then `load` of a second file: the
   laptop sees the new content without replugging. A write from the laptop changes the backing
   file.
7. **Unattended.** The laptop gets `10.42.0.2` by DHCP, keeps its Wi-Fi default route and DNS,
   pings `10.42.0.1` and reaches the Pi's SSH over the USB link. The Pi pings the laptop.
8. **Unattended.** A line written on the laptop's `/dev/ttyACM0` arrives through `bench serial
   read`, and `bench serial send` arrives on the laptop.
9. **Unattended.** The laptop reboots (`systemctl reboot` over SSH): once it is up again, tests 4
   and 7 pass without any action on the Pi.

## Later

- **Booting the drive:** whether the A14's UEFI firmware lists and boots the gadget drive. The
  test cycle spec starts with this check (a UEFI-bootable image loaded on the drive, a one-time boot
  entry made with `efibootmgr --bootnext` on the laptop).
- **Test system:** a minimal arm64 root filesystem with the test suite and our kernel, built on
  GitHub (`mmdebstrap`) and smoke-tested in QEMU, assembled on the Pi into the drive image.
- **Boot helper and test cycle:** a small helper on the laptop's daily system that, when the bench asks, sets the
  one-time boot entry and reboots; runs only in a fixed night window and only on the charger; the
  watchdog recovers hangs; results come back over the USB network.
- **Firmware on the Pi:** the firmware installer runs on the Pi to download and extract the ASUS
  files into the test images; they never go to GitHub.
- **Camera:** a Pi camera module aimed at the screen for firmware menus, GRUB and hangs.
- **Reporting:** results posted to the GitHub commit or pull request they belong to.
- **Self-hosted runner:** a GitHub Actions runner on the Pi (Linux arm64), so a hardware test job
  follows the build job in the same workflow, fetches the build as an artifact and reports in the
  run, with no other host in between. On a public repository it accepts only jobs from pushes and
  manual starts on this repository, never from pull requests from forks, and runs in the night
  window like the rest of the bench. Memory (512 MB) is the open point on a Zero 2 W.
