# OctoPrint-SandTable

Turns a Sisyphus-style sand table (running [OctoPrint](https://octoprint.org/) on a
Raspberry pi 3 model A+) into an autonomous appliance.

While the machine is powered on, the plugin automatically runs **N rounds of
`ERASER → DRAW`** (default 2), picking patterns **round-robin** from two folders.
When the rounds finish it **cuts power to the whole machine** via a **local smart
plug**. An **external schedule** (the plug's own timer or a Google Home / Matter
routine) powers it back on later, and the plugin **auto-resumes** on boot —
continuing the round-robin where it left off.

```
[power on] → boot → OctoPrint → plugin auto-starts
   ERASER → DRAW   (round 1)
   ERASER → DRAW   (round 2)
   …N rounds…
   → smart plug OFF (after a safe delay) → clean Pi shutdown → power cut
        ⋯ external schedule powers back on later ⋯
[power on] → … repeat
```

## How it works

- **Pattern pools** are two OctoPrint upload folders, `eraser/` and `draw/` by default.
  Drop G-code files into them; the plugin lists each folder, sorts the files, and
  round-robins through them. The two pointers are persisted so the rotation survives
  the reboot between cycles.
- **The cycle** is a small state machine driven by OctoPrint's `PrintDone` event:
  `ERASER → DRAW`, repeated `rounds` times, then *power-off*. A failed/cancelled print
  **stops** the cycle and **does not** power off, so problems stay visible.
- **Safe shutdown:** because the plug also powers the Pi, the plugin tells the plug to
  switch off **after a delay** (default 60 s) and then issues a clean OS shutdown. The
  Pi halts well before power is cut, avoiding SD-card corruption. The delay lives *on
  the plug* (Shelly timer / Tasmota `Backlog Delay`) because the Pi is on its way down.

## Supported smart plugs (local LAN, no cloud)

| Type (`plug_type`) | Notes |
|--------------------|-------|
| `shelly1` | Shelly Gen1 (`/relay/0?turn=…`). Safe delayed-off via `timer`. |
| `shelly2` | Shelly Gen2 / Gen3 / **Gen4** / Plus (JSON-RPC `/rpc`). Safe delayed-off via `toggle_after`. Uses digest auth when a password is set. |
| `tasmota` | Tasmota (`/cmnd`). Safe delayed-off via `Backlog Delay …; Power Off`. |
| `kasa`   | TP-Link Kasa via `python-kasa`. **No safe delayed-off** — switches immediately. |

> If the plug also powers the Pi, prefer **Shelly or Tasmota** so the Pi can shut
> down cleanly. For **Kasa**, install the optional dependency: `pip install "python-kasa>=0.5.0"`.

## Installation

Install via OctoPrint's **Plugin Manager → Install from URL**, pointing at this repo's
archive, or manually into OctoPrint's Python environment:

```bash
pip install https://github.com/montateoo/OctoPrint-SandTable/archive/main.zip
# or, from a clone:
pip install .
```

Restart OctoPrint afterwards.

## Configuration (Settings → SandTable)

- **Enabled / Auto-start on boot** — master switch and whether to resume automatically.
- **Eraser folder / Draw folder** — the two pattern pools (OctoPrint upload folders).
- **Rounds per cycle** — how many `ERASER→DRAW` rounds before powering off.
- **Plug type / host / user / password** — your smart plug.
- **Dry run** — *ON by default.* The cycle runs but the machine never actually powers
  off or shuts down (it only logs what it would do). **Leave this on until you've
  tested everything.**
- **Power-off delay** — seconds the plug stays on after the cycle so the Pi can halt.
- **Shut down the Pi** — issue a clean OS shutdown before the plug cuts power.
- **Plug unreachable** — if the plug doesn't answer the power-off, keep retrying
  every 30 s for `poweroff_retry_minutes` (default 10). If it still fails, the Pi's own
  network is the likely culprit (an under-voltage can hang the Pi 3's Wi-Fi chip until
  a reboot, while the drawing carries on over USB): with `poweroff_reboot_on_failure`
  (default on) the plugin saves a `poweroff_pending.json` request, reboots once, and
  after the reboot homes and powers off instead of drawing. A request older than 30
  minutes is ignored, so a later manual power-on never switches itself off.

### Setting up the wake-up schedule (required)

The plugin only sends the **off** signal. Something external must power the machine
back **on**:

- **Shelly / Tasmota:** configure a daily *Timer/Schedule* on the device itself to turn
  on at, say, 08:00.
- **Google Home / Matter / Home Assistant:** add a routine/automation that turns the
  plug on at your chosen time.

When power returns, the Pi boots, OctoPrint starts, and (with *Enabled* + *Auto-start*)
the plugin begins the next cycle.

> OctoPrint must be configured to **auto-connect to the printer on startup**
> (Settings → Serial Connection → "Auto-connect on server startup"), otherwise the
> plugin will wait and then give up.

## Boot safety (blackout recovery)

Blackouts cut power without warning and GRBL forgets where the carriage is. If the
carriage is next to the frame, homing straight away can slam it into the edge.

With **Settings → SandTable → Boot safety → Enabled**:

- The work area (default 0–370 × 0–400 mm, G-code coordinates) is split into sectors,
  2×2 quadrants by default. Each time the carriage changes sector, the sector is
  written to the plugin's data folder on the SD card (`carriage_sector.json`). The
  write is atomic (tmp + fsync + rename), so a power cut leaves the old file or the new
  one, never a broken one. Writes happen only on a sector change, off the serial thread.
- After **every** controller reset (power-on after a blackout or a clean shutdown,
  or a reconnect by the auto-recovery), the plugin waits 20 s (*Settle after
  connect*), reads the saved sector and GRBL's settings (`$$`), sends `$X`, then makes
  a relative move towards the centre (a quarter of the table on each axis for a known
  quadrant), and only then runs `$H`.
- **GRBL limits during the sequence.** Before homing GRBL believes it is at 0,0, so
  with soft limits on (`$20=1`) it refuses any escape towards X/Y 0 with ALARM:2.
  The plugin therefore sets `$20=0` for the escape and `$20=1` again after homing.
  It also sets `$21=1` (hard limits) during escape + homing, so touching a limit
  switch stops the carriage at once, and `$21=0` afterwards, the same as the old
  Event Manager sequence. A setting is changed only if it differs, and only put back
  if it was changed. GRBL keeps settings in EEPROM, so the originals are saved to
  `grbl_restore.json` in the plugin's data folder *before* anything changes. A
  blackout in the middle is fixed at the next connect, even if boot safety has been
  turned off since.
- Until that is done, any motion from other plugins or OctoPrint scripts is held back,
  and so are dwells (`G4`) and writes to `$20`/`$21`/`$22`. A print that starts early
  is paused and resumed afterwards. The cycle waits for it too.

**Why a box, not a point.** GRBL says `ok` as soon as it has *queued* a line and keeps
about 16 moves queued, so the last line OctoPrint sent is ahead of the real carriage.
One eraser sweep can also cross the whole table. The tracker therefore keeps the
bounding box of every move that may still be running (the last 32 motion lines) and
saves that box rounded out to whole sectors. When the box is inside one quadrant you
get the behaviour described above. When it spans both halves of an axis (a blackout
mid-sweep), that axis gets no escape, so the move never goes towards an edge the
carriage might be next to. With 3×3 or 4×4 sectors the escape still works in more
of these cases.

**Who homes the table today.** OctoPrint's **Event Manager** (`config.yaml` →
`events.subscriptions`, on `Connected`): `homing1` `G04P20.` → `homing2` `$21=1` →
`homing3` `$H` → `homing4` `$21=0`. The "After serial connection" GCODE script is
empty. These subscriptions can stay: while boot safety runs, all four are held back
(the tab shows them), and with boot safety off they home the table as before.

**Before turning it on:**

1. Check GRBL `$22=1` (homing on).
2. **Position after homing X/Y** defaults to 0 / 0. This GRBL sets the origin at the
   home corner (MPos 0,0 and no work offset after `$H`).
3. Press **Escape + home now** in the SandTable tab (this works even while the automatic
   mode is off) and watch the first move. Then check `$20`/`$21` are back to their
   values (`$$` in the terminal).

## Park before power-off

Before a scheduled power-off (the end of a cycle, **Simulate cycle-complete**, the
`power_off_now` API, and F1 Sisyphus's own power-off through the
`park_for_power_off` plugin helper), the plugin checks where the carriage is. If it
is closer than **Park margin** (default 50 mm) to an edge, it moves inward just that
far, perpendicular to that edge. Every move draws in the sand, so an axis that is
already clear stays where it is. The plugin first sends `G4 P0`, whose `ok` means
GRBL has finished everything it was sent, and waits for the park move to finish the
same way. It writes the new sector to the SD card before the plug is told to switch
off. Parking needs a known position (homed since the last reset); otherwise it is
skipped and the power-off goes ahead. Boot safety still covers that case and
blackouts. **Park away from the edges now** in the tab runs it on demand.

## Recommended first-run / test workflow

1. **Plug only:** set the plug host, plug a **lamp** (not the Pi) into the smart plug,
   open the **SandTable** tab and press **Plug ON / Plug OFF**. Confirm it switches.
2. **Cycle, no power-off:** keep **Dry run ON**, create the `eraser/` and `draw/`
   folders, upload a couple of G-code files to each, press **Start cycle**. Watch it run
   `ERASER→DRAW` for N rounds; the power-off is only *logged*.
3. **Power-off path:** with **Dry run ON**, press **Simulate cycle-complete** — confirm
   the off command is logged/sent (test against the lamp).
4. **Go live:** move the Pi + table onto the smart plug, set the external wake schedule,
   turn **Dry run OFF**, enable **Auto-start on boot**, and run a full cycle.

## Development

```bash
python -m venv .venv
.venv/Scripts/python -m pip install pytest requests
.venv/Scripts/python -m pytest tests -q
```

The cycle logic (`cycle.py`) and plug drivers (`plug.py`) have no OctoPrint
dependencies and are covered by unit tests. The OctoPrint glue lives in
`octoprint_sandtable/__init__.py`.
```
octoprint_sandtable/
  __init__.py   # plugin: mixins, state machine glue, power-off, API, autostart
  cycle.py      # pure cycle transitions + round-robin (unit-tested)
  plug.py       # smart-plug drivers (unit-tested)
  safety.py     # boot safety: sector tracking, persistence, escape + homing sequence (unit-tested)
  templates/    # settings panel + status tab
  static/       # tab view model (JS) + CSS
tests/          # pytest suite (cycle, plug, safety + the plugin glue against a simulated GRBL)
```

## License

AGPLv3
