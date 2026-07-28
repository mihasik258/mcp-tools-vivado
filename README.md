# mcp-tools-vivado

Two MCP servers used to drive a Syntacore SCR1 branch-predictor project on a
Digilent Nexys A7-100T from Claude Code — one for Vivado, one for the board's
serial console.

| Package | What it does |
|---|---|
| [`vivado_mcp/`](vivado_mcp/) | Persistent Vivado TCL session: synthesis, implementation, bitstream, timing/utilization reports, design queries, simulation, and hardware ILA/VIO access over JTAG. Fork of [coreyhahn/vivado_mcp](https://github.com/coreyhahn/vivado_mcp) (MIT) with SCR1-specific tools and Vivado 2019.1 fixes. |
| [`minicom_mcp/`](minicom_mcp/) | Drives `minicom` over UART to reach the SCR1-SDK bootloader and flash binaries into TCM via XMODEM, so a program can be loaded and run on the real board unattended. |

Each package has its own README with install steps, the full tool list, and its
MCP client config block.

## Vivado 2019.1 compatibility

Both the upstream project and most published examples target Vivado 2020.1+.
This fork is used with **2019.1**, where several hardware-manager calls differ.
Fixes that live here:

- **`LC_ALL=C` forced into Vivado's environment** so a `ru_RU.UTF-8` host cannot
  reintroduce the comma-decimal float bug (`Invalid long/float value '100,000'`,
  which silently breaks `clk_wiz`). This is the original reason for the fork.
- **`open_hw` vs `open_hw_manager`** — 2019.1 only has the former. The wrong one
  aborts with `invalid command name`, which leaves labtools uninitialised; every
  later `connect_hw_server` / `get_hw_devices` then returns nothing, silently so
  under `-quiet`. `TCL_OPEN_HW` picks the right command via `info commands`.
- **Debug cores are selected by `CELL_NAME`, not by the bare name pattern.**
  `get_hw_vios ... {*u_vio_reset}` matches the *object* name (`hw_vio_1`) and so
  never matches an RTL instance; the same trap applies to `get_hw_ilas` with
  `u_ila_0` vs `hw_ila_1`. Both `reset_board_vio` and `capture_ila` now filter on
  `CELL_NAME` and keep the pattern form as a fallback.
- **The `.ltx` probes file must be attached before `refresh_hw_device`**, or the
  cores come back with unnamed probes and a lookup by RTL signal name finds
  nothing.

## minicom_mcp: what the live board test fixed

The XMODEM flow was written from the SDK guide but never exercised against real
hardware until 2026-07-28. Driving it end-to-end (VIO reset -> bootloader menu ->
XMODEM -> run) surfaced five bugs, all fixed in `minicom_session.py`:

- **Locale.** `pexpect.spawn` inherited the host `LANG`, so on a `ru_RU` machine
  minicom drew its curses UI in Russian and every English `expect()` pattern
  timed out. The child env now forces `LC_ALL`/`LANG=C` (`MINICOM_MCP_LC_ALL`,
  set empty to opt out) — the same class of bug as the Vivado `LC_ALL=C` fix above.
- **False "port busy".** A bare `"Lockfile"` failure marker also matched
  minicom's benign `"Lockfile is stale. Overriding it.."`, killing the session on
  a success path. Narrowed to markers that really mean the port did not open.
- **Protocol menu navigation.** Selecting xmodem with two Down arrows is
  unreliable (VT102 may send `\x1bOB` in application cursor mode). Now types the
  initial letter `x`, which is unambiguous and order-independent.
- **File path entry.** minicom's selector opens on a *directory listing*, where
  typed characters jump around the list rather than entering a path — it answers
  `no such file!`. The path must be typed into the `No file selected - enter
  filename:` prompt that appears after pressing Enter with nothing tagged.
- **False failure report.** A completed transfer was still reported as failed,
  because the `Sending ..., N blocks` banner is interleaved with curses
  positioning codes and often does not match. Start detection is no longer fatal;
  the bootloader's own `Xmodem successfully received N bytes` line is the
  authoritative signal.

Verified by loading `scr1-sdk/images/nexys4ddr/scr1/dhry21-o2.bin` to `0xf0000000`
and running it at `0xf0000200` with no physical button press — the board returned
a complete, correct Dhrystone report.

Note that `pkill minicom` leaves `/run/lock/LCK..ttyUSB1` behind, and the
bootloader's XMODEM receiver times out, so arm it and send promptly.

## Layout note

These package directories are the working copies used by the live MCP client
config, which runs `python -m vivado_mcp` with `cwd` set to the parent of this
repository. If you relocate the repository, either update that `cwd` or leave a
symlink behind so the module still resolves.
