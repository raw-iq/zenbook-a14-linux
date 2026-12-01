# Zenbook A14 USB-C data test

## Goal

Find out whether USB data works on both USB-C ports of the ASUS Zenbook A14 (UX3407NA), at USB 2
and at USB 3 speed, with the plug either way round (#13). The result goes into #13 and the
README's status table: per port, orientation and speed, whether a device enumerates at the
expected speed and whether data copies intact.

## Hardware

Each USB-C port has its own dwc3 controller (`usb_0` for port 0, nearer the display; `usb_1` for
port 1), an eUSB2 PHY behind an SMB2370 repeater for USB 2, and a QMP combo PHY for USB 3 and
DisplayPort. Role and orientation come from UCSI. There is no USB4. The Pi bench is on the
USB-A port (`usb_mp`) and stays there; its gadget is USB 2 high speed only, so it cannot test
USB 3.

## Test

The test needs the owner, because every case needs a device plugged into a USB-C port, and no
tool on the bench can plug, move or turn over a USB-C plug. It runs in the owner session, after
the USB-C display tests (specs/USBC-DISPLAY.md), on the kernel the laptop boots by default.

Devices: a USB 3 SSD (or stick) with a USB-C plug or adapter, and a USB 2 stick.

For each port (0, then 1), each orientation (normal, then reversed) and each device, the owner
plugs it in; then the agent, over SSH and without further hands:

- reads the port's `orientation`, the device's `speed` under `/sys/bus/usb/devices/` (480 for
  USB 2; 5000 or 10000 for USB 3) and the controller it is on;
- writes a 1 GiB file of random data to the device, drops the page cache, reads it back and
  compares SHA-256 sums, and records the write and read rates;
- checks the kernel log for USB errors (resets, `over-current`, disconnects) since the plug.

The device is unmounted before the owner unplugs it. A port that resets the laptop gets the
same treatment as #10 (netconsole armed beforehand, per specs/USBC-DISPLAY.md).

Pass: every case enumerates at the device's own speed and the sums match. The results, one line
per case, go into #13 as a comment once the owner agrees.

## Not in this test

USB-C charging and DisplayPort have their own issues and specs.
