# Zenbook A14 real-time clock

## Goal

The ASUS Zenbook A14 (UX3407NA) knows the time at boot without a network: the kernel sets the
system clock from the PMIC's real-time clock to the right date, so logs, file times and the
journal are right from the first line (#11). The RTC reads 1970 at every boot, and every boot's
journal starts at 2026-10-02 (systemd's saved clock) until network time corrects it.

## Cause

The PMK8850 RTC is a counter the firmware never sets; on Windows machines the offset to the real
time lives elsewhere. The A14 device tree gives `rtc-pm8xxx` no offset (`&pmk8850_rtc` has only
`qcom,no-alarm`), so the kernel reads the bare counter. The UEFI variable method
(`qcom,uefi-rtc-info`) does not work on the glymur ASUS machines: their firmware has no RTCInfo
variable, and it was removed from the A16 (37e8a61bf721) for that reason.

## Fix

A device tree patch in `kernel/patches/`, written in this project after the ThinkPad T14s
change already in the base ("mahua-t14s: store the RTC offset in SDAM", 6bc8bf95a5c5): the
last word of PMK8850 SDAM 2 (offset 0xbc, 4 bytes), which the firmware does not use, becomes an
nvmem cell `rtc_offset`, and `&pmk8850_rtc` uses it as its `offset` cell. `rtc-pm8xxx` adds the
stored offset when it reads the time and stores a new one when the time is set. The offset
belongs to Linux; Windows and UEFI do not read it, and Windows does not change the counter, so
it stays valid across dual boots. The RTC must set the clock before userspace starts. As modules, `rtc-pm8xxx` loads at about
1.2 s, after systemd has moved the clock to its built-in epoch at 0.8 s, so the first entries of
every journal still carry 2026-10-02. `kernel/a14.config` therefore builds into the kernel
`SPMI`, `SPMI_MSM_PMIC_ARB`, `MFD_SPMI_PMIC`, `NVMEM_SPMI_SDAM` and `RTC_DRV_PM8XXX` (and any
symbol they depend on), so `RTC_HCTOSYS` sets the clock at boot from the offset-corrected RTC.

## Tests

Tests run in their numbered order. All are unattended.

1. **Unattended.** The kernel workflow builds the branch with the patch, and its config check
   shows the five symbols as `=y`.
2. **Unattended.** On the laptop, booted once into the branch kernel with `grub-reboot`, with the
   network on: once `timedatectl` reports the clock synchronised (chrony's `rtcsync` then
   stores the offset), the RTC in `/sys/class/rtc/rtc0/` is within 2 s of the Pi's clock (the
   laptop has no `hwclock`).
3. **Unattended.** Without a network: Wi-Fi off with `nmcli radio wifi off` (NetworkManager
   undoes an `rfkill` block at boot) and network sharing off on the Pi (the bench USB link stays up for SSH), the laptop rebooted once more into the branch
   kernel with `grub-reboot`. On that boot, the kernel log's "setting system clock to" line
   shows the current date, `date +%s` is within 60 s of the Pi's, and the journal's first entry
   is not 2026-10-02. Wi-Fi is turned on again afterwards.
4. **Unattended.** Booted back into the released kernel: it has no offset cell, so it reads the
   bare counter again, and nothing else changes. The laptop stays on the released kernel.
