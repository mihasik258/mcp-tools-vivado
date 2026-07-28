"""
Minicom MCP Server - drive `minicom` over UART to flash SCR1-SDK binaries via XMODEM.

Installation (as an MCP client tool):
    {
        "mcpServers": {
            "minicom": {
                "command": "python",
                "args": ["-m", "minicom_mcp"]
            }
        }
    }

Usage:
    python -m minicom_mcp

Example workflow (from an AI assistant):
    1. start_session - Launch minicom on /dev/ttyUSB1 @ 115200
    2. (ask the user to push CPU_RESET/PROG on the board)
    3. wait_for_bootloader_menu - Confirm the SCR1 bootloader prompt is up
    4. select_xmodem_load - Arm XMODEM receive at the TCM base address
    5. xmodem_upload - Push the compiled .bin
    6. run_at_address - Jump to the entry point and capture UART output
    (or just call load_and_run to do 3-6 in one call)
    7. stop_session - Clean up

Author: Created with Claude (Anthropic)
License: MIT
"""

import asyncio
from .server import main as _async_main

__version__ = "0.1.0"


def main():
    """Entry point for the minicom-mcp console script."""
    asyncio.run(_async_main())


__all__ = ["main", "__version__"]
