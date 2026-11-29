# Pi test bench for the Zenbook A14

## What the bench is

The bench lets kernels and test images be tested on the Zenbook A14 without anyone at the desk. A
Raspberry Pi Zero 2 W, cabled to the laptop, can boot the laptop from a drive it serves, type into
the firmware and boot menus, and stays reachable when the laptop's own network or disk is broken.
A test never touches the laptop's own disk or its daily system. The USB gadget and the `bench`
command work now; booting test images from the drive and the unattended test cycle come later.

To the laptop the Pi is one USB device with four parts, which is how it does all this:

- a **keyboard**, which works in the UEFI setup and boot menus as well as in Linux;
- a **removable drive**, whose content is a file on the Pi and can be swapped without unplugging;
- a **network adapter**, which gives the laptop the address `10.42.0.2` and the Pi `10.42.0.1`,
  without touching the laptop's Wi-Fi routes or DNS;
- a **serial line**, `/dev/ttyACM0` on the laptop.

One command on the Pi, `bench`, drives all four. You reach the Pi over SSH, on Wi-Fi or over the
USB network. The Pi has its own power supply, so it stays up while the laptop reboots, sleeps or is
off, and the laptop finds it again by itself.

## Parts

| Part | Link |
|---|---|
| Raspberry Pi Zero 2 W | [raspberrypi.com: Raspberry Pi Zero 2 W](https://www.raspberrypi.com/products/raspberry-pi-zero-2-w/) |
| 5 V micro USB supply, 2 A or more | [raspberrypi.com: Raspberry Pi 12.5W micro USB power supply](https://www.raspberrypi.com/products/micro-usb-power-supply/) |
| microSD card, 32 GB, high endurance | [raspberrypi.com: Raspberry Pi SD cards](https://www.raspberrypi.com/products/sd-cards/), or any 32 GB high-endurance card |
| USB-A to micro USB data cable | any cable that carries data (not a charge-only cable); its VBUS wire gets cut, see below |
| A Linux computer with a microSD card reader | to write the card, with `git`, `gh` (logged in to GitHub) and Python 3 |

## Making the cable

The data cable must carry the USB data and ground but not the 5 V line (VBUS). Otherwise the
laptop powers the Pi and the Pi's supply feeds the laptop's port.

![The cable with its VBUS wire cut, a few centimetres from the USB-A plug](images/cable-vbus-cut.jpg)

1. Open the cable's jacket a few centimetres from the **USB-A** plug (the end that goes into the
   laptop), over about 2 cm. Pull back any foil or braid.
2. Find the four wires. VBUS is usually red, GND black, D+ green and D- white. The drawing shows
   which contact of the plug each one belongs to; if the colours are unusual, a continuity meter
   from the VBUS contact finds the right wire.
3. Cut only the VBUS wire, and keep its two ends apart (tape each end). Leave the other three
   intact. Tape the jacket closed.

![USB-A plug face with the four contacts: GND, D+, D-, VBUS](images/usb-a-pinout.svg)

Check the cut, with the Pi (with or without a card) cabled to a Linux computer and run `lsusb`
there:

- **No supply on the Pi's PWR IN:** `lsusb` shows no Raspberry Pi. If it shows one, VBUS is still
  connected.
- **Supply plugged in:** the Pi appears, as `0a5c:2764 BCM2710 Boot` with no card, or as
  `1d6b:0104` (the bench gadget) with the bench card. If nothing appears, a data wire is cut.

## Flashing

`pi/flash.py` writes the image to the card from a terminal; there is no GUI application. It sets
the Pi's host name, your user and SSH key, and the Wi-Fi network. It asks for the Wi-Fi password
with a hidden prompt, and the password goes nowhere but the card. The Pi deletes it from the boot
partition on its first start.

1. Clone this repository (the URL is on its GitHub page, under **Code**), then, inside the
   clone, get the newest image built from the `pi-bench` branch (use the branch you are
   testing). `gh` finds the repository from the clone:

   ```
   cd zenbook-a14-linux
   git checkout pi-bench
   run=$(gh run list --workflow pi-image.yml --branch pi-bench --status success --limit 1 \
       --json databaseId --jq '.[0].databaseId')
   rm -rf ~/pi-bench-image
   gh run download "$run" --dir ~/pi-bench-image
   ls ~/pi-bench-image/*
   ```

   `ls` shows the artifact's folder, `pi-bench-pi-bench-<run number>`, holding
   `pi-bench-pi-bench-<run number>.img.xz` and its `.sha256`.

2. Put the microSD card in the reader and find its device:

   ```
   lsblk -d -o NAME,TRAN,RM,SIZE,MODEL
   ```

   The card is the line with `RM` 1 (or a name starting with `mmcblk`) and the card's size, for
   example `sdb  usb  1  29.7G  Card Reader`. Unmount it if your desktop mounted it
   (`sudo umount /dev/sdb?*`).

3. Write the card, with your own user name, key file and Wi-Fi network name, and the device from
   step 2:

   ```
   sudo python3 pi/flash.py --image ~/pi-bench-image/*/pi-bench-*.img.xz --device /dev/sdb \
       --hostname a14-bench --user <your user name> --ssh-key ~/.ssh/id_ed25519.pub \
       --wifi-ssid '<Wi-Fi network name>'
   ```

   It checks the image against its `.sha256`, takes the Wi-Fi country from the computer
   (`iw reg get`; `--wifi-country NO` sets it), and asks for the Wi-Fi password. It refuses a
   device that is not a removable USB or SD card reader, is larger than 256 GB, or has a mounted
   partition. Before writing it shows the reader's model and size and asks you to type the device
   name again. Use the public key of the computer you will run the tests from. The user on the Pi
   has no password: you log in with that key, and `sudo` needs no password.

4. When it prints `done`, put the card in the Pi.

The first start takes a few minutes and reboots once. The Pi applies the settings and deletes
`bench-flash.json` from the boot partition. It then makes its SSH host keys, grows `/srv/bench`
to the rest of the card, and switches to the read-only root. After that, `/` is a RAM overlay:
changes to it are gone at the next boot, and only `/srv/bench` keeps files. The Pi answers SSH at
`a14-bench.local`.

## Wiring

![Supply to PWR IN; the laptop's USB-A port to USB through the VBUS-cut cable](images/wiring.svg)

- The supply goes into **PWR IN**, the micro USB socket at the corner of the board.
- The cut cable goes from the laptop's USB-A port into **USB**, the micro USB socket next to it.

## The bench command

Run on the Pi, with `sudo` (it needs root); `bench --help` lists everything.

| Command | Example |
|---|---|
| `bench gadget up` / `down` | `sudo bench gadget up` (runs at boot) |
| `bench key <name>...` | `sudo bench key f2 down down enter`, `sudo bench key ctrl+alt+del` |
| `bench type <text>` | `sudo bench type 'hello world'` |
| `bench drive load <file>` | `sudo bench drive load test.img` (a file in `/srv/bench/drives/`) |
| `bench drive eject` | `sudo bench drive eject` |
| `bench drive status` | `bench drive status` |
| `bench serial send <text>` | `sudo bench serial send hello` |
| `bench serial read [--timeout s]` | `sudo bench serial read --timeout 30` |
| `bench status` | `bench status` |

Key names: letters, digits, `enter`, `esc`, `tab`, `space`, `backspace`, `up`, `down`, `left`,
`right`, `f1` to `f12`, `del`, and `ctrl`, `shift`, `alt`, `super` in chords joined with `+`.
`--hold` and `--gap` set how long each key is held and the pause between keys, in milliseconds.

## Running the tests

The tests run from a computer (not the laptop or the Pi) that reaches the Pi and the laptop over SSH, with key login and
passwordless sudo on both. From a checkout of this repository:

```
python3 pi/bench-test.py --pi <user>@a14-bench.local --laptop <laptop host> --tests 2-9
```

Test 1 (the image build) and test 10 (this guide) run on GitHub. What the script needs from you:

- **Test 2** is the only one with hands on the bench. Before starting the script: flash the card
  as above, put it in the Pi, cable the laptop's USB-A port to **USB**, and leave **PWR IN**
  empty. The script checks that the laptop sees nothing, then asks you to plug in the supply and
  press Enter. It then checks that the Pi appears on the laptop and waits for the first start to
  finish (up to 15 minutes). Last, it asks for the Wi-Fi password again (hidden) and checks that
  `bench-flash.json` is gone and no file on the Pi's boot partition holds the password.
- **Tests 3 to 8** run by themselves: the Pi reboots once (test 3), the laptop briefly shows a
  keyboard, a disk and a network adapter in use. No key reaches the laptop's desktop: the keyboard
  test grabs the device.
- **Test 9** reboots the laptop. Leave it out with `--tests 2-8` when the laptop is in use.

If a step in this guide is unclear or wrong, report it so the guide gets fixed.
