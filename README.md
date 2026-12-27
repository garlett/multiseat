# multiseat

Run several independent Wayland desktops on one Linux machine, without nesting
(Xephyr, Xpra and friends). Each seat gets its own monitor, keyboard, mouse and
audio device, its own Linux account and its own compositor instance.

This branch contains a **cross-distribution Python backend** and a **graphical
layout editor**. The original Arch-only shell script is still here as
`multiseat.sh` and is documented at the bottom as the legacy backend.

```
        ┌──────────────┐   ┌──────────────┐   ┌──────────────┐
        │   seat0      │   │   seat1      │   │   seat2      │
        │  your desktop│   │   weston     │   │   labwc      │
        └──────┬───────┘   └──────┬───────┘   └──────┬───────┘
               │                  │                  │
        ┌──────┴──────────────────┴──────────────────┴───────┐
        │ systemd-logind seats · udev ACLs · DRM/KMS · PipeWire │
        └──────────────────────────────────────────────────────┘
```

## Quick start

```sh
git clone https://github.com/slinkybuky/multiseat
cd multiseat

# Check that the machine can host seats, and see what hardware was found.
python -m multiseat doctor
python -m multiseat discover

# Open the graphical editor (needs PyQt6).
python multiseat_gui.py          # or: python -m multiseat gui
```

In the editor:

1. **Add seat**, or use the existing `seat0` card.
2. Drag a monitor and its keyboard/mouse from the device table onto the seat
   card (or pick the seat in the table's *Assigned seat* column).
3. Choose an account policy and a compositor. `Automatic` is a good default.
4. Press **Preview** to see the exact privileged commands, then **Apply**.

Applying asks for your password through `pkexec` (or `sudo`). The editor itself
never runs as root.

## How seats work

Each seat has a **display policy**. The window's *Default mode* applies to every
seat whose *Display* setting is *Same as default*; a seat can override it with
*One GPU per seat* or *DRM lease*. This means a layout can be **mixed**: seats
1 and 2 share one card through leases while seat 3 uses a dedicated GPU. The
planner shows `mixed modes` in the preview when that happens.

### One GPU per seat (`per_card`, the default)

Each managed seat gets its own DRM card. This works with **stock upstream
weston** and every other KMS compositor, on every distribution:

```sh
weston --seat=seat1 --drm-device=card1
```

The card and the seat's input/audio devices are attached to the logind seat with
`loginctl attach`. `seat0` (your existing desktop) keeps its own card, so nothing
about the current session changes. A card used this way is never assigned to
another per-card seat or to DRM leases.

### DRM lease (`lease`, advanced, several seats on one card)

[drm-lease-manager][dlm] carves one GPU into one lease per connector. Each
leased seat opens its own DRM lease node, so one card can drive several
independent seats. The planner starts one `multiseat-dlm-cardN` unit per card,
writes `/etc/multiseat/dlm-cardN.toml`, waits for the lease to appear, and only
then starts that seat's compositor. Two seats can even use different connectors
on the same card; the same connector cannot be leased twice.

This needs:

* [drm-lease-manager][dlm] running as root;
* a lease-capable compositor. wlroots compositors need the patch in
  [`multiseat.patch`](multiseat.patch) and read the lease name from
  `DRM_LEASE` (labwc/sway/cage). **weston only supports leases in AGL's patched
  fork (`--drm-lease`); stock upstream weston does not.** The backend probes for
  this at runtime (`weston --help`, `ldd` for `libdlmclient`) and the editor
  tells you honestly when it is unavailable.

**Important:** drm-lease-manager must be the *only* DRM master on a leased card.
A running desktop (`seat0`) or a per-card seat cannot share that card; the
planner reports an error instead of producing a broken setup. Use a spare GPU
for the leased seats, or make the desktop itself a leased/multiseat seat.

#### Single card, several seats — recipe

1. Install drm-lease-manager and a lease-capable compositor (patched weston is
   fine if that is what you want to stay with).
2. In the editor, set *Default mode* to *DRM lease* (or set it per seat).
3. Assign one distinct connected connector/monitor to each seat. All seats must
   point at connectors on the same card.
4. Leave `seat0` unmanaged only if its desktop runs on a **different** card.
5. Preview, then Apply. `journalctl -u multiseat-dlm-cardN` shows lease setup;
   each seat waits for `/var/run/drm-lease-manager/<seat>-<card>`.

`auto` mode picks `per_card` when there are enough GPUs for the enabled seats,
and falls back to `lease` only when leasing is actually ready. Per-seat overrides
always win over the default.

[dlm]: https://gerrit.automotivelinux.org/gerrit/src/drm-lease-manager

## Requirements

* Linux with systemd, systemd-logind and udev
* Python 3.10+
* `loginctl`, `systemctl`, `udevadm`
* a KMS compositor: **weston** (default, in every distro), or labwc / sway /
  cage
* PipeWire or PulseAudio for per-seat audio (optional but recommended)
* PyQt6 for the graphical editor (`pip install PyQt6`)

Tested distributions: Arch/CachyOS, Debian/Ubuntu, Fedora, openSUSE, Alpine,
Void, Gentoo. Package hints are generated for pacman, apt, dnf, zypper, apk,
xbps and emerge.

## Install

Run straight from a checkout:

```sh
python -m multiseat doctor
```

Or install it (which also gives you `multiseat`, `multiseat-gui` and
`multiseat-agent` on `PATH`):

```sh
python -m pip install -e '.[gui]'
multiseat-gui
```

## Graphical editor

The editor is a live view of the layout:

* Seat cards with account policy, compositor, kiosk mode, audio toggle and
  extra applications.
* A device table with EDID monitor names, grouped USB input devices
  (a gaming mouse that exposes several `event` nodes is one entry), grouped
  sound cards, search, and "show disconnected" for devices that keep their
  assignment while unplugged.
* Drag a device onto a seat card, or use the dropdown.
* Live validation banner and a *Details…* dialog listing every problem and note.
* **Preview / Review changes** dialog: the filtered plan, the copy-pasteable
  commands, and a button to apply.
* **Diagnostics** dialog: GPUs and drivers, connected outputs, compositor and
  DRM-lease support, audio server, missing tools and install commmand.
* The layout is auto-saved to `~/.config/multiseat/layout.json` after every
  change.

`multiseat_gui.py` is a thin compatibility shim; the real code lives in
[`multiseat/gui/`](multiseat/gui/).

## Command line

```sh
python -m multiseat status [--layout FILE]     # host, layout and seat overview
python -m multiseat doctor [--layout FILE]     # capability checks
python -m multiseat discover [--json]          # monitors, inputs, audio
python -m multiseat plan     [--layout FILE] [--json]
python -m multiseat preview  [--layout FILE]   # just the commands
python -m multiseat apply    [--layout FILE] [--yes]
python -m multiseat teardown [--layout FILE] [--yes]
python -m multiseat save-system-layout         # copy to /etc/multiseat/layout.json
python -m multiseat install-units              # boot service
python -m multiseat watch                      # root: re-apply on hot-plug
python -m multiseat gui
```

`apply` and `teardown` escalate to the privileged helper automatically. If
escalation is unavailable, they print the exact command you can paste into a
root shell.

### Boot service

```sh
python -m multiseat save-system-layout
python -m multiseat install-units
sudo systemctl daemon-reload
sudo systemctl enable --now multiseat.service
```

`multiseat.service` starts the seats from `/etc/multiseat/layout.json` and stops
them on shutdown. For kiosk/appliance machines, `sudo multiseat watch` keeps the
layout applied while devices are plugged and unplugged.

## Hot-swap

The backend never restarts a seat for a device that only moved between seats.
Seat signatures cover the session-defining parts (account, compositor, shell,
card/connectors, mode and command line); moving a keyboard, mouse or headset
only re-runs the logind attach actions, which is a live ACL change. Changing a
monitor, the compositor or the account changes the signature and restarts **only
that seat**.

The editor watches `udevadm monitor` and `pactl subscribe`, coalesces the burst of
events a USB device produces, rescans, and (optionally, with **Auto-apply on
hot-plug**) applies the diff. `multiseat watch` does the same from the CLI.

## Files

| Path | Purpose |
| --- | --- |
| `~/.config/multiseat/layout.json` | your draft layout (schema v3, v1/v2 migrated) |
| `/etc/multiseat/layout.json` | layout used by the boot service |
| `/var/lib/multiseat/applied.json` | what the privileged agent applied |
| `~/.cache/multiseat/applied.json` | unprivileged copy used for previews |
| `/etc/multiseat/71-multiseat-input-seat.rules` | lets each input device form its own seat |
| `/etc/multiseat/dlm-cardN.toml` | lease definitions (lease mode only) |

State is written atomically (temporary file + rename).

## Architecture

```
multiseat/
  model.py       layout schema, validation, JSON persistence
  discovery.py   EDID parsing, DRM/input/audio discovery, device merging
  host.py        distro, package manager, init/audio stack, GPUs, capability probes
  planner.py     layout + host -> typed actions, seat signatures, hot-plug diff
  backend.py     executes actions, renders commands, applied state
  escalate.py    runs the agent through pkexec/sudo
  agent.py       the only root code: apply / preview / boot / teardown / units
  hotplug.py     udev + pactl watchers with debouncing
  cli.py         `multiseat` command line
  gui/           the PyQt6 editor (theme, widgets, app)
tests/           stdlib unittest suite (no extra dependencies)
```

Everything except `agent.py` and `backend.py` is free of system side effects, so
planning and diffing are unit-tested against synthetic sysfs trees and fake
hosts. Run the tests with:

```sh
python -m unittest discover -s tests -t .
```

The GUI tests run the real Qt widgets with `QT_QPA_PLATFORM=offscreen` and are
skipped automatically when PyQt6 is not installed.

# Legacy shell backend

`multiseat.sh` is the original Arch-only implementation. It downloads, patches
and compiles tomcl, drm-lease-manager, wlroots, labwc and sfwbar, writes its own
`/etc/multiseat/*.conf` files, and starts one compositor per seat. It is kept for
reference and because it is what this hardware was originally tested with; new
setups should use the Python backend above.

what it does:
- download and install pacman packages
- download, patch and compiles: tomcl, drm-lease-manger, wlroots, labwc and sfwbar
- creates configuration for: keyboards, mouses and videos
- apply kmv config on the seats
- start compositor service for each seat with non-root user

Currently using with 4 seats on nvdia gf7300 and amd R5-230

***Need help on refering this repo on multi seat tutorials.***

![multiseat using single graphics card gpu](https://github.com/garlett/multiseat/raw/wlroots-0.19/docs/not%20nested%20multiseat%20using%20single%20graphics%20card%20gpu.jpg?raw=true)

# VGA adapters
The boards that I tested, can only work with two displays at the same time: gf6200 and gf7300: VGA, DVI-I ......... AMD R5 230: VGA, HDMI, DVI-D (it has the analog pins, but they are connected to the vga);

I guess that intermediary boards could accept 3 outputs and high end boards 4 or more.

[Sparkle Intel Arc A310 ELF](https://www.amazon.com/dp/B0CHN9R4P2?tag=pcpapi-20&linkCode=ogi&th=1) and [Asus GT710](https://pcpartpicker.com/product/P2CFf7/asus-geforce-gt-710-2-gb-video-card-gt710-4h-sl-2gd5) should take 4 displays. ? RX {570,580,590} ?

Did not tested usb3 to vga or hdmi (probably does not require drm lease)

Did not tested DisplayPort Multi-Stream Transport ([Daisy-chained monitors](https://www.displayninja.com/daisy-chain-monitor-list/) or DisplayPort MST splitter)

# VGA cables
AFIK, the wire nomenclature is CxD, where:
- C is the number of pairs( signal + ground, some cables shows this as coaxial shielded construction ) for colors, normaly 3; 
- D is non-color wires.
 
Commom cables:
- 3x2: RGB HV
- 3x5: RGB HV SCL SDA presence ? 
- 3x6: RGB HV SCL SDA presence 5V ? https://pt.aliexpress.com/item/1005005671127960.html https://pt.aliexpress.com/item/4000060507008.html
- 3x9: RGB HV this have all pins connected https://pt.aliexpress.com/item/1005002598233946.html
  
EDID requires SCL and SDA, its possible to provide EDID data manually https://wiki.archlinux.org/title/kernel_mode_setting;
```
echo 'GRUB_CMDLINE_LINUX_DEFAULT="loglevel=3 video=DVI-I-1:1600x900@60e video=DVI-I-2:1366x768@60e"' >> /etc/default/grub && grub-mkconfig -o /boot/grub/grub.cfg
```

# VGA over RJ45
 [This cheap adapter](https://pt.aliexpress.com/item/32813247399.html) comes configured as 3x2, and at 10 meters of cat5 gives me a little of ghost in 1024x768.

![multiseat using single graphics card gpu](https://github.com/garlett/multiseat/raw/wlroots-0.19/docs/vga_over_rj45.webp?raw=true)

There are some passive converters that have one balun( usualy a torroid transformer with some caps and resistors) per color at each side;

There is also powered converters.

# HDMI cable with VGA converter
Because power drop in the "9 metres of hmdi cable", the adapter only returns monitor edid data, and cannot convert to vga.

But if you have hdmi monitors, you could use only the cable, or "Laranja Pi Zero 3" could be another alternative ( headless weston with spice, then the SBC connects to the server ).


# USB 10 meter cable
The [cable](https://shopee.com.br/Cabo-Extensor-10-Metros-Usb-2.0-Ultra-Rapido-Ativo-Amplificado-Macho-F%C3%AAmea-Enivo-Rapido-i.296745639.23091334073) bellow works well with keyboard, mouse and smartcard reader

![USB 10 meter cable](https://github.com/garlett/multiseat/raw/wlroots-0.19/docs/usb-10meter-cable.webp?raw=true)



# USB over RJ45 extender (not recommended)

This https://www.aliexpress.com/item/1005002747560169.html extender, have an IC (cjs1037a) at each side that amplifies data lines. 

5v (2 wires) and ground (4 wires) are direct connected. 

The PCB have a place for an electrolytic capacitor, USB standard specifies a maximum of 10uF, but I am using 470uF_10v.

![multiseat using single graphics card gpu](https://github.com/garlett/multiseat/raw/wlroots-0.19/docs/usb_over_rj45.webp?raw=true)

USB voltage range is 4.75V .. 5.25V, in my tests the voltage drop of each device, at 10 meters was:
- 10 mV for a cheap 4-port hub;
- 35 .. 70 mV for mouse;
- 14mV for keyboard;
- 14mV for each keyboard led;

On average the USB port drops once per day because AC interference. Sometimes it requires wire replug or driver rebind.

Injecting 5v (from old smartphone power supply with A to A usb cable) does not improve stability, so, powered usb hub may yeld the same results.

# Wireless Mouse and Keyboard (not recommended)
- Krab KBKTM10 combo  U$ 7.50, working at 5 meters with obstacles (k=AAA m=AA).
- Mtek KM5239  combo U$ 13.00, working at 5 meters with obstacles (k=AA m=AAA+AAA).
- Satellite AK-726G combo U$ 11.00, working at 5 meters with obstacles, the mouse have a bug that lags after resume from idle and the keyborad eat characters (k=AA m=AA).
Those kits are recognize as "SHARKOON Technologies GmbH [Mediatrak Edge Mini keyboard]", because of this, sometimes they mispair with the dongle, maybe using only one would be recommended.
