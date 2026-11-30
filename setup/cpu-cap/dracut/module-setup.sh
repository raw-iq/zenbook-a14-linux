#!/bin/bash
# dracut module a14-cpu-cap (ASUS Zenbook A14, installed by setup/a14-setup.py): caps the CPU
# clock in the cmdline hook, before udev starts and before any disk unlock prompt.
check() { return 0; }
depends() { return 0; }
install() {
	inst_hook cmdline 00 "$moddir/a14-cpu-cap-early.sh"
}
