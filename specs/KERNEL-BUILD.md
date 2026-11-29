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
| `kernel/base` | One line: the base tree URL and commit, `https://github.com/linux-msm/laptops-kernel 8fba293b69…` (full 40-character hash). |
| `kernel/patches/series` | The patch file names in apply order, one per line. |
| `kernel/patches/*.patch` | `git format-patch` output, one file per commit. |
| `kernel/a14.config` | The config in `make savedefconfig` form. |
| `.github/workflows/kernel.yml` | The workflow. |

No scripts beside the workflow. Steps that need more than a few shell lines go in the workflow file
itself.

## Inputs

- **Base:** `qcom-laptops` at `8fba293b69` (7.4-rc4 plus the Qualcomm laptop patch stack).
- **Patches:** the 14 patches the hand-built `7.4.0-rc4.5-a14` kernel carries on that base:
  eDP link limit and bpp fix, the two INT2_GDSC patches, the WSA884x PA Volume ceiling, the HDMI
  bridge power domain, the keyboard backlight, the WCD9378 headset codec, the RGB and IR cameras,
  and the four jack-detection patches. They are numbered 0001 to 0014 in apply order; the
  subjects stay as they are. Their sources are in `private.md`.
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
  1. Install the build packages (`build-essential bc bison flex libssl-dev libelf-dev dwarves
     debhelper-compat rsync kmod cpio python3`, plus what `bindeb-pkg` asks for).
  2. Fetch only the base commit: `git init`, `git fetch --depth 1 <url> <commit>`, checkout.
  3. `git apply` each patch from `series` in order; the run fails on the first one that does not
     apply, naming it.
  4. Copy `a14.config` to `.config`, run `make olddefconfig`, and fail if `make olddefconfig`
     changes any symbol that `a14.config` sets explicitly (a renamed or dropped option).
  5. `make -j$(nproc) bindeb-pkg` with `LOCALVERSION=<suffix>` and
     `KDEB_PKGVERSION=<kernel version>-<run number>`.
  6. Upload the `linux-image` and `linux-headers` packages, the final `.config` and the build log
     as one artifact named after the release, kept 30 days.
- **Release name:** `<kernelversion>-a14-<branch>-<run number>`, for example
  `7.4.0-rc4-a14-main-3` or `7.4.0-rc4-a14-suspend-s1-4`. `<branch>` is the branch name lowercased,
  with every character outside `a-z0-9.` replaced by `-` and cut to 24 characters, so it is valid
  in a Debian package name. Each run gets its own name, so a new build installs beside the old ones
  and GRUB lists both. The artifact also records the branch and the commit of this repository.
- Disk on the hosted runner is about 14 GB free; a full build with debug info off fits. The
  workflow prints `df -h` after the build.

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
   `CONFIG_LOCALVERSION` and lines the compiler version changes (`CONFIG_CC_VERSION_TEXT`,
   `CONFIG_GCC_VERSION` and the `CONFIG_*_HAS_*`/`CONFIG_CC_*` capability symbols); any other
   difference is listed and explained.
3. The image package holds `glymur-asus-zenbook-a14-ux3407na.dtb` and the modules
   `snd-soc-wcd9378-sdca`, `hm1092`, `asus-glymur-ec` (or the names they build under) and
   `snd-soc-wsa884x`.
4. A run on a second branch (`main` plus one revert patch added to its `series`) builds without
   any change to the workflow, and its release name carries the branch name.
5. A patch that does not apply (one context line changed in a copy) fails the run at step 3 and
   names the patch. A config symbol renamed in `a14.config` fails it at step 4.
6. On the laptop, the package installs, boots once through `grub-reboot` and reaches SSH with
   `uname -r` equal to the release name. Wi-Fi, Bluetooth, both cameras, the sound card with the
   PA Volume ceiling of 6, the keyboard backlight and the watchdog work on it. The laptop returns to the saved default afterwards.

## Later

- A trimmed config (`make localmodconfig` from the laptop's loaded modules, plus USB storage and
  filesystem modules) for builds of about 10 to 15 minutes, with the full config kept on its own
  branch. To be specced separately.
