# Autonomous kernel testing on the ASUS Zenbook A14

This repository regression-tests changes to the Linux kernel on real hardware with no one at the
desk. CI builds every kernel change; agents then install, boot and check it on an ASUS Zenbook A14
(UX3407NA, Snapdragon X2 Elite) through a Raspberry Pi cabled to the laptop. The Pi serves the
laptop a boot drive, types on its keyboard, gives it a network and stays reachable when the
laptop's own system is broken, so a test can even reinstall the laptop from scratch. A regression
in display, sound, Wi-Fi, cameras or USB-C shows up as a failed test instead of a surprise after
the next update.

What the tests run on is useful in its own right: a kernel built for the A14, a script that
fetches the firmware Linux lacks from ASUS's own driver download, and one setup command that puts
it all on a stock Ubuntu Concept 26.10 install next to Windows. If you own an A14, start with
[Setting up Linux on the Zenbook A14](docs/setup.md).

![The Zenbook A14 on the bench: a webcam on a tripod watches the screen, and the Raspberry Pi Zero 2 W on the right is cabled to the laptop](docs/images/rig.jpg)

## Status

On kernel release `7.4.0-rc4-a14-main-17`, installed by `setup/a14-setup.py`:

| Part | State |
|---|---|
| Display (internal panel), keyboard, keyboard backlight, touchpad | works |
| Wi-Fi, Bluetooth | works (board data added by setup, [#15](https://github.com/raw-iq/zenbook-a14-linux/issues/15)) |
| Speakers, built-in microphones | works, with the speaker gain held to a safe ceiling |
| Both cameras | detected |
| Headphones | no output ([#9](https://github.com/raw-iq/zenbook-a14-linux/issues/9)) |
| USB-C display | works in one plug orientation, resets the laptop in the other ([#10](https://github.com/raw-iq/zenbook-a14-linux/issues/10)) |
| USB-C data | not tested ([#13](https://github.com/raw-iq/zenbook-a14-linux/issues/13)) |
| HDMI | not tested |
| Clock | starts wrong after every boot until network time corrects it ([#11](https://github.com/raw-iq/zenbook-a14-linux/issues/11)) |
| Full load at full clocks | not tested yet ([#12](https://github.com/raw-iq/zenbook-a14-linux/issues/12)) |
| Battery charge limit | set in GNOME Settings, Power, "Preserve Battery Health" |

Secure Boot must be off: the kernel is not signed.

## Getting it

- **Set up a laptop:** [docs/setup.md](docs/setup.md). You install the Concept image next to
  Windows, then run `setup/a14-setup.py install`. `uninstall` takes it all off again.
- **Kernel only:** each merge to `main` that changes `kernel/` publishes a
  [release](https://github.com/raw-iq/zenbook-a14-linux/releases) with the `linux-image` package,
  the A14 device tree and `SHA256SUMS`.
- **Firmware only:** [docs/firmware.md](docs/firmware.md). The firmware comes from ASUS's driver
  package on your own machine; this repository never holds it.

## What is in the repository

| Folder | What it holds |
|---|---|
| `kernel/` | The base tree ([linux-msm/laptops-kernel](https://github.com/linux-msm/laptops-kernel) at a pinned commit), the A14 patches and the kernel config; the `kernel` workflow builds the package from them |
| `setup/` | `a14-setup.py`, which installs kernel, firmware, sound and Wi-Fi settings, and the test install that rebuilds the lab laptop from scratch |
| `firmware/` | `a14-firmware.py`, which extracts the firmware from ASUS's driver package |
| `pi/` | The Pi test bench: a Raspberry Pi Zero 2 W on the laptop's USB that boots it from a drive, types on its keyboard and gives it a network ([docs/pi-bench.md](docs/pi-bench.md)) |
| `test-image/` | A small Linux system the laptop boots from the Pi's drive, and the program on the Pi that runs hardware checks and freeze watches in it ([docs/test-image.md](docs/test-image.md)) |
| `specs/` | The specifications each part is built and tested against |

## FAQ

**Are you a kernel developer?**
No.

**Do you understand the patches?**
No.

**Do you feel guilty?**
A little bit.

**Did you consider not publishing this?**
Yes, but on balance it might be useful to somebody.

## License

GPL-2.0, see [LICENSE](LICENSE). The kernel patches follow the kernel's own licensing.
