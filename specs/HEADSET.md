# Zenbook A14 headset jack

## Goal

Headphones and headsets plugged into the ASUS Zenbook A14 (UX3407NA) jack work like on any
laptop: plugging them in moves playback from the speakers to the headphones, a headset's
microphone becomes an input, and unplugging moves sound back to the speakers (#9).

The device tree and the machine driver already carry the headset: patch `rawiq/0004` adds the
`WCD Playback` (RX_CODEC_DMA_RX_0 to the WCD9378 on SoundWire) and `WCD Capture`
(TX_CODEC_DMA_TX_3) links, and jack detection works (`Headphone Jack` reads on with a plug in).
What is missing is the DSP graph and the UCM devices: the A14 topology in
[linux-msm/audioreach-topology](https://github.com/linux-msm/audioreach-topology) (at
`31eaaac08da3` and still at head) has only speaker playback and DMIC capture, and
`setup/ucm/A14-UX3407NA-HiFi.conf` has only `Speaker` and `Mic`.

## Topology

- `setup/topology/GLYMUR-ASUS-Zenbook-A14-UX3407NA.m4` is the A14 topology source: the upstream
  A14 file at the pinned commit plus two graphs copied from the A16's
  (`glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA.m4`, commits `2b798ad33683` and `31eaaac08da3`):
  - MultiMedia5 playback to `RX_CODEC_DMA_RX_0` (`LPAIF_INTF_TYPE_RXTX`, `CODEC_INTF_IDX_RX0`);
  - MultiMedia6 capture from `TX_CODEC_DMA_TX_3` (`CODEC_INTF_IDX_TX3`).
  The file keeps upstream's licence header and names the upstream commit it starts from.
- Setup step 5 builds this file instead of the upstream A14 file, with `m4 -I` pointing at the
  pinned upstream archive for the includes. The pinned commit and its SHA-256 stay as they are.
- With q6apm numbering PCMs by DAI ID, MultiMedia5 is `hw:<card>,4` and MultiMedia6 is
  `hw:<card>,5`.

## UCM

`setup/ucm/A14-UX3407NA-HiFi.conf` gains:

- in the verb, the mixer settings for the two new graphs
  (`RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia5`, `MultiMedia6 Mixer TX_CODEC_DMA_TX_3`);
- `SectionDevice."Headphones"`: playback on `hw:${CardId},4`, `JackControl "Headphone Jack"`,
  priority above `Speaker`, conflicting with nothing, with enable and disable sequences for the
  RX macro, the HPH power mode and the WCD9378 function units;
- `SectionDevice."Headset"`: capture on `hw:${CardId},5`, `JackControl "Mic Jack"`, priority
  above `Mic`, with the TX macro decimator path from the WCD9378 microphone.

The sequences follow the `Headphones` and `Headset` devices of the A16 and T14s in
alsa-ucm-conf pull request #930 (glymur), with control names checked against the A14's own
`amixer controls`: every control those sequences name, `SU 35` included, exists on the A14
card. `GE 35 Selected Mode` is the jack detection's own control and no sequence sets it.

## Kernel

The WCD9378 driver's static controls in `sound/soc/codecs/wcd9378-sdca.c` (the PDE 47 and PDE 34
`REQUESTED_PS` controls, and any other without it) give no `nbits`; `sdca_asoc.c` then builds
its mask with `GENMASK(-1, 0)`, which is the UBSAN shift-out-of-bounds at every boot, and the
same width sizes the regmap access and the control's maximum. Patch
`kernel/patches/rawiq/0011-...patch` gives every static control its register width (8 bits for the
`REQUESTED_PS` controls) and is written in this project.

## Tests

Tests run in their numbered order. Nothing plays sound on the laptop except in the owner's test.

1. **Unattended.** The setup unit tests cover building from `setup/topology/` with the upstream
   includes; with the pinned archive at hand (an environment variable names it) a test builds
   the real topology with `m4` and `alsatplg`. A test reads every `cset` control name in the UCM
   files and fails on a name that is neither in a list taken from the A14's `amixer controls`
   (stored in the test) nor one of the mixer controls the routes of `setup/topology/` add. The
   list predates the headset graphs, so their two mixer controls come from the routes.
2. **Unattended.** The kernel workflow builds the branch with patch `rawiq/0011`.
3. **Unattended.** On the laptop, the branch's `a14-setup.py install` (with the released
   kernel it already has) installs the new topology and UCM; booted once into the branch kernel
   with `grub-reboot`, and with no plug in the jack:
   - `/proc/asound/pcm` lists devices 4 and 5 beside 0 and 1;
   - the two mixer controls of the verb exist and are set when the verb is active;
   - `alsaucm -c <card> list _devices/HiFi` lists Headphones and Headset;
   - if a desktop session runs, PipeWire shows a headphone port marked not available;
   - the kernel log has no UBSAN;
   - speaker playback controls are unchanged (PA Volume max 6).
   No PCM is opened. The laptop returns to its released kernel afterwards; the topology and UCM
   from the branch stay installed until the owner's session (test 4) is over, then setup from
   `main` puts the released ones back.
4. **Owner.** Headphones and a headset are plugged into the jack, because no tool can insert a
   plug. An unattended check first confirms `Headphone Jack` (and for a headset `Mic Jack`)
   reads on and PipeWire has made the headphones the active output. Then the owner plays sound
   and listens, because agents never play sound on the laptop: sound in both earpieces and none
   from the speakers; unplugged, sound returns to the speakers; a headset microphone records.

## Later

- Offer the topology change to linux-msm/audioreach-topology and the UCM devices to
  alsa-ucm-conf, then build from upstream again. Sending them is the owner's decision.
