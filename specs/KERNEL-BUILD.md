# Kernel build workflow

## Goal

1. A GitHub Actions workflow in this repository builds the Zenbook A14 (UX3407NA) kernel from
   three inputs kept in the repository: a pinned base commit, a series of patch files and a config.
2. Each run produces Debian packages that install on the laptop (Ubuntu, arm64) and boot it with
   the same hardware support as the hand-built `7.4.0-rc4.5-a14`.
3. Nothing is built on the laptop. The laptop only installs packages.

## Repository layout

| Path | Content |
|---|---|
| `kernel/base` | One line: the base tree URL and commit, `https://github.com/torvalds/linux 0c2bc7e77f…` (full 40-character hash). |
| `kernel/patches/series` | The patch files in apply order, one per line, each as its path under `kernel/patches/` (`rawiq/0001-….patch`). |
| `kernel/patches/qualcomm/*.patch` | The patches of Qualcomm's laptop stack (linux-msm's `qcom-laptops` branch) that the build applies, and patches Qualcomm has posted for mainline that the stack does not have yet. |
| `kernel/patches/qualcomm-dropped/<reason>/*.patch` | The patches of the stack that the build leaves out, in one folder per reason. They are not in `series`. |
| `kernel/patches/kernelzeroday/*.patch` | Patches from kernelzeroday's A14 kernel tree. |
| `kernel/patches/rawiq/*.patch` | Patches written in this project. |
| `kernel/a14.config` | The config in `make savedefconfig` form. |
| `.github/workflows/kernel.yml` | The workflow. |

No scripts beside the workflow. Steps that need more than a few shell lines go in the workflow file
itself.

## Inputs

- **Base:** mainline v7.4-rc7 (`0c2bc7e77f`) in
  [torvalds/linux](https://github.com/torvalds/linux).
- **Qualcomm's stack:** the commits of `qcom-laptops` in
  [linux-msm/laptops-kernel](https://github.com/linux-msm/laptops-kernel) (`bff2ab7410`, 357 commits on
  v7.4-rc6). A patch file's number is the commit's position in that stack, in both folders.
  The kept commits are replayed onto the base and exported to `qualcomm/`. The others are
  exported as they are in the stack to `qualcomm-dropped/<reason>/`:
  - `in-mainline`: the base already has the change;
  - `no-change`: changes nothing on the base with the kept patches below it;
  - `conflict`: does not apply to the base.
  The patches posted for mainline follow the stack as `qualcomm/0358` to
  `qualcomm/0360`.
- **Patches:** the 14 patches the hand-built `7.4.0-rc4.5-a14` kernel carries on that base:
  eDP link limit and bpp fix, the two INT2_GDSC patches, the WSA884x PA Volume ceiling, the HDMI
  bridge power domain, the keyboard backlight, the WCD9378 headset codec, the RGB and IR cameras,
  and the four jack-detection patches. The
  subjects stay as they are. `rawiq/0011` gives the WCD9378's static controls their widths.
  Their sources are in `private.md`.
- **Patch folders:** each patch file is `git format-patch` output, one file per commit, in the
  folder that names where it comes from: `qualcomm/`, `kernelzeroday/` or `rawiq/`. The numbers in
  a file name order the patches within a folder; `series` gives the
  apply order across the folders. A patch that
  the base picks up is deleted from its folder and from `series`.
- **Patch authors:** patches taken from others keep their authors. Patches written in this project
  carry the agent identity that wrote them (`Claude Opus 5.5 <claude-opus-5-5@raw-iq.com>`), and
  their messages refer to nothing outside this repository.
- **Config:** the config of `7.4.0-rc4.5-a14` (Ubuntu's 7.3 config plus the A14 changes, 8,471
  modules, debug info off, no signing keys), reduced with `make savedefconfig` on the base tree
  with the patches applied. `CONFIG_LOCALVERSION` is removed from it; the workflow
  sets the release name.

## Workflow

- **Branches:** the workflow is the same on every branch and builds whatever that branch's
  `kernel/` holds. A test kernel (a revert for the suspend sweep, the watchdog patch, another base
  such as `c9f81689`) is a branch with its own `base`, `series` or config; nothing in the workflow
  names a branch.
- **Triggers:** push to any branch that changes anything under `kernel/` or the workflow, and
  manual start (`workflow_dispatch`) on any branch. A new push to a branch cancels that branch's
  run in progress (`concurrency` group per branch).
- **Runner:** `ubuntu-24.04-arm` (GitHub-hosted arm64, free for public repositories), so the
  build is native. A cross-build of the headers package fails in its host-tool step; a native
  build avoids that.
- **Steps:**
  1. Install the build packages (`build-essential bc bison flex libssl-dev libelf-dev libdw-dev
     dwarves debhelper-compat rsync kmod cpio python3 zstd`, plus what `bindeb-pkg` asks for).
  2. Fetch only the base commit: `git init`, `git fetch --depth 1 <url> <commit>`, checkout.
  3. `git apply` each patch from `series` in order; the run fails on the first one that does not
     apply, naming it.
  4. Copy `a14.config` to `.config`, run `make olddefconfig`, and fail if `make olddefconfig`
     changes any symbol that `a14.config` sets explicitly (a renamed or dropped option). A symbol
     `a14.config` sets as not set that disappears from `.config` because a dependency is unmet
     (such as `CONFIG_RELR`, which needs a toolchain capability) is still off and counts as kept.
  5. `make -j$(nproc) bindeb-pkg` with `LOCALVERSION=<suffix>` and
     `KDEB_PKGVERSION=<kernel version>-<run number>`.
  6. Upload the `linux-image` and `linux-headers` packages, the final `.config` and the build log
     as one artifact named after the release, kept 30 days.
  7. On `main` only: publish a GitHub Release whose tag and title are the release name, with the
     `linux-image` package, the A14 device tree (`glymur-asus-zenbook-a14-ux3407na.dtb`) and a
     `SHA256SUMS` file as assets, so a laptop can download the kernel without a GitHub token
     (the setup script in [SETUP.md](SETUP.md) does). Other branches publish no release. The
     release notes give the tree hash of `kernel/` (`git rev-parse HEAD:kernel`); a run whose
     `kernel/` tree hash equals the newest release's publishes no release and says so in its
     summary, so a change to the workflow alone or a manual start with nothing changed adds no
     duplicate kernel.
- **Release name:** `<kernelversion>-a14-<branch>-<run number>`, for example
  `7.4.0-rc4-a14-main-3` or `7.4.0-rc4-a14-suspend-s1-4`. `<branch>` is the branch name lowercased,
  with every character outside `a-z0-9.` replaced by `-` and cut to 24 characters, so it is valid
  in a Debian package name. Each run gets its own name, so a new build installs beside the old ones
  and GRUB lists both. The artifact also records the branch and the commit of this repository.
  Run numbers count every run of the workflow, failed ones included, so release numbers have gaps.
- **Toolchain:** the runner's Ubuntu 24.04 gcc and binutils. Options that depend on a newer
  toolchain drop out; the one feature option lost against the laptop's build is `ARM64_LSUI`
  (Armv9.6 unprivileged load and store instructions, needs binutils 2.45), which the A14's CPU does
  not implement, so nothing on this laptop depends on it.
- Disk on the hosted runner is about 104 GB free of 145 GB; a full build with debug info off uses
  about 8 GB. The workflow prints `df -h` after the build.

## Laptop install

The workflow does not touch the laptop. Installing a build means downloading the artifact
(`gh run download`), `dpkg -i` of the image package, copying the DTB to `/boot` and adding the
GRUB entry, then booting it once with `grub-reboot`. The GRUB saved default does not change. An
install command in this repository is a later spec; until then the laptop's existing install
steps do it.

## Tests

1. A run triggered by a push of the pinned inputs succeeds and uploads the artifact; the run time
   and peak disk use are recorded in the run log. All tests except the manual start run on the
   pull request branch before it is merged; the manual start (`gh workflow run kernel.yml --ref
   main`) is checked once after the merge, because GitHub lists a workflow for manual starts only
   when it is on the default branch.
2. The `.config` the run produced equals the config of `7.4.0-rc4.5-a14` apart from
   `CONFIG_LOCALVERSION` and lines the toolchain version changes: `CONFIG_CC_VERSION_TEXT`,
   `CONFIG_GCC_VERSION`, the `CONFIG_*_HAS_*` and `CONFIG_CC_*` capability symbols, `CONFIG_AS_*`,
   `CONFIG_LD_VERSION`, `CONFIG_TOOLS_SUPPORT_RELR`, `CONFIG_PAHOLE_VERSION`, `CONFIG_RUSTC_*`,
   `CONFIG_OPENSSL_SUPPORTS_*`, and the options that depend on them, of which `CONFIG_ARM64_LSUI`
   is the one feature option; any other difference is listed and explained.
3. The image package holds `glymur-asus-zenbook-a14-ux3407na.dtb` and the modules
   `snd-soc-wcd9378` (built by `SND_SOC_WCD9378_SDCA`), `hm1092`, `asus-glymur-ec` and
   `snd-soc-wsa884x`.
4. A run on a second branch (one revert patch added to its `series`) builds without any change to
   the workflow, and its release name carries the branch name. Before the merge the second branch
   starts from the pull request branch, because `main` has no workflow until then.
5. A patch that does not apply (one context line changed in a copy) fails the run at step 3 and
   names the patch. A config symbol renamed in `a14.config` fails it at step 4.
6. On the laptop, the package installs, boots once through `grub-reboot` and reaches SSH with
   `uname -r` equal to the release name. Wi-Fi, Bluetooth, both cameras, the sound card with the
   PA Volume ceiling of 6, the keyboard backlight and the watchdog work on it. The laptop returns
   to the saved default afterwards.

7. **Unattended.** After a merge to `main`, the run publishes a release named after the build with
   the three assets; downloading them without authentication works and their hashes match
   `SHA256SUMS`. A run on another branch publishes none.

## Later

- **Laptop install spec:** the laptop's GRUB script lists release names ending in `-a14` and,
  for these builds, containing `-a14-`; the install spec names that pattern.
- A trimmed config (`make localmodconfig` from the laptop's loaded modules, plus USB storage and
  filesystem modules) for builds of about 10 to 15 minutes, with the full config kept on its own
  branch. To be specced separately.
