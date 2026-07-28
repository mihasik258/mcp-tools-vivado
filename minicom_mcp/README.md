# minicom-mcp

MCP server that drives `minicom` over UART to talk to the SCR1-SDK bootloader
and flash compiled binaries into TCM via XMODEM - so Claude can flash and run
a program on the real FPGA board without a human clicking through minicom's
curses menus.

Targets the workflow documented in the Nexys4DDR SCR1 SDK guide
(`scr1-sdk/docs/nexys4ddr_scr1_guide_en.pdf`, Sec 5.1-5.3):

```
1: xmodem load @addr
g: start @addr
d: dump mem
m: modify mem
i: platform info
:
```

## Requirements

- Python 3.10+
- `minicom` and `lrzsz` (provides `sx`/`sb`/`sz`, which minicom's built-in
  XMODEM/YMODEM/ZMODEM protocols shell out to) installed and on PATH
- Your user in the `dialout` group (or otherwise has rw on the serial device)
- A Digilent/SCR1 board wired up, default device `/dev/ttyUSB1` @ 115200 8N1

## Installation

```bash
python3 -m venv ~/.venvs/minicom-mcp
~/.venvs/minicom-mcp/bin/pip install mcp pexpect
```

### MCP client config

```json
{
  "mcpServers": {
    "minicom": {
      "command": "/home/toast/.venvs/minicom-mcp/bin/python",
      "args": ["-m", "minicom_mcp"],
      "cwd": "/home/toast/scr1_sber",
      "env": {
        "MINICOM_MCP_DEVICE": "/dev/ttyUSB1",
        "MINICOM_MCP_BAUD": "115200"
      }
    }
  }
}
```

> `cwd` must be `/home/toast/scr1_sber` (the parent of the `minicom_mcp/`
> package dir) so `python -m minicom_mcp` finds the package.

## Tools

- **Session**: `start_session`, `stop_session`, `session_status`
- **Bootloader protocol**: `wait_for_bootloader_menu`, `select_xmodem_load`,
  `xmodem_upload`, `run_at_address`, and the composite `load_and_run`
  (menu -> arm XMODEM -> send file -> optionally `g` run)
- **Escape hatches**: `read_output`, `send_keys`, `wait_for` - drive minicom
  manually with raw keystrokes/regex waits if a board or minicom build
  deviates from the scripted flow

## Example workflow

1. `start_session` (device/baud default to `/dev/ttyUSB1` @ 115200)
2. Push the board's **CPU_RESET** or **PROG** button - there is no software
   reset over UART, this is a physical action
3. `load_and_run` with `file_path` (the `.bin`), `load_address` (default
   `f0000000`, the TCM base), and `start_address` (e.g. `f0000200`) to flash
   and boot in one call, capturing the program's UART output (e.g. dhrystone
   results)
4. `stop_session`

## Notes / known fragility

- The XMODEM upload step scripts minicom's curses upload dialog (Ctrl-A S,
  arrow to "xmodem", type the file path, Enter). The protocol list order
  (zmodem/ymodem/xmodem/kermit/ascii) and the "type a full path directly
  into the file selector" trick are standard minicom 2.9 behavior, but a
  different minicom build/config could need different keystrokes - use
  `send_keys`/`wait_for` to drive it by hand and compare against what
  `xmodem_upload` does in `minicom_session.py`.
- The bootloader's own `Xmodem successfully received N bytes` line is treated
  as the authoritative success signal, not minicom's local "transfer done"
  dialog (which only confirms `sx` exited, not that the target accepted the
  data).
- Board reset is **not** automated - no known software/DTR reset path for
  this board over the UART pins. `wait_for_bootloader_menu` just waits for
  the prompt after you push the button.
