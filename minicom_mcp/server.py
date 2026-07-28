#!/usr/bin/env python3
"""
Minicom MCP Server - drive `minicom` over a serial link to talk to the
SCR1-SDK UART bootloader and load binaries via XMODEM.

This implements a Model Context Protocol (MCP) server so an AI assistant can:
- Start/stop a persistent minicom session against a serial device
- Wait for / confirm the SCR1 bootloader's menu
- Push a compiled .bin over XMODEM (Ctrl-A S -> xmodem -> file path, scripted)
- Jump to and run the loaded binary, capturing its UART output
- Fall back to raw keystrokes / pattern waits for anything the scripted
  flow doesn't cover

See minicom_session.py's module docstring for the exact bootloader protocol
(menu text, prompts, XMODEM handshake) this automates, sourced from the
Nexys4DDR SCR1 SDK guide (Sec 5.1-5.3).

MCP Protocol:
    stdio transport, JSON-RPC. Tools exposed via @server.list_tools() /
    @server.call_tool().

Usage:
    python -m minicom_mcp

Author: Created with Claude (Anthropic)
License: MIT
"""

import json
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

from .minicom_session import get_session, DEFAULT_DEVICE, DEFAULT_BAUD

server = Server("minicom")


# =============================================================================
# TOOL DEFINITIONS
# =============================================================================

@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        # ---------------------------------------------------------------
        # SESSION MANAGEMENT
        # ---------------------------------------------------------------
        Tool(
            name="start_session",
            description=(
                "Start a persistent minicom session on a serial device. Must be "
                "called before other tools. Writes a minicom config "
                "(~/.minirc.<config_name>) with the given serial parameters."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": f"Serial device (default: {DEFAULT_DEVICE})"},
                    "baud": {"type": "integer", "description": f"Baud rate (default: {DEFAULT_BAUD})"},
                    "bits": {"type": "string", "description": "Data bits (default: 8)"},
                    "parity": {"type": "string", "description": "Parity: N/E/O (default: N)"},
                    "stopbits": {"type": "string", "description": "Stop bits: 1 or 2 (default: 1; some hosts need 2 for reliable XMODEM)"},
                    "rtscts": {"type": "boolean", "description": "Hardware flow control (default: false)"},
                },
                "required": [],
            },
        ),
        Tool(
            name="stop_session",
            description="Stop the minicom session (Ctrl-A X, accept default) and free the serial device.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="session_status",
            description="Get status of the current minicom session (device, baud, running state).",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),

        # ---------------------------------------------------------------
        # LOW-LEVEL I/O (escape hatches)
        # ---------------------------------------------------------------
        Tool(
            name="read_output",
            description="Drain and return whatever output is currently buffered, without sending anything.",
            inputSchema={
                "type": "object",
                "properties": {"timeout": {"type": "number", "description": "Seconds to collect output (default: 2)"}},
                "required": [],
            },
        ),
        Tool(
            name="send_keys",
            description=(
                "Type raw text/keys into the terminal (passed straight through to the serial "
                "port). Use ctrl_a=true to send a minicom command-key sequence (Ctrl-A + text), "
                "e.g. for menus this server doesn't have a dedicated tool for."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text/keys to send"},
                    "enter": {"type": "boolean", "description": "Append a carriage return (default: false)"},
                    "ctrl_a": {"type": "boolean", "description": "Prefix with Ctrl-A (minicom command key, default: false)"},
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="wait_for",
            description="Block until a regex pattern appears in the terminal output, or timeout.",
            inputSchema={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern to wait for"},
                    "timeout": {"type": "number", "description": "Seconds to wait (default: 30)"},
                },
                "required": ["pattern"],
            },
        ),

        # ---------------------------------------------------------------
        # SCR1 BOOTLOADER PROTOCOL
        # ---------------------------------------------------------------
        Tool(
            name="wait_for_bootloader_menu",
            description=(
                "Wait for the SCR1 bootloader menu ('1: xmodem load @addr ...'). There is no "
                "software reset over UART - push the board's CPU_RESET or PROG button first."
            ),
            inputSchema={
                "type": "object",
                "properties": {"timeout": {"type": "number", "description": "Seconds to wait (default: 30)"}},
                "required": [],
            },
        ),
        Tool(
            name="select_xmodem_load",
            description=(
                "From the bootloader menu, select '1: xmodem load @addr', enter the hex load "
                "address, and wait for the 'CCCC...' ready-to-receive flood. Call this before "
                "xmodem_upload."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": "string", "description": "Hex load address, e.g. 'f0000000' (TCM base)"},
                    "timeout": {"type": "number", "description": "Seconds to wait for the ready flood (default: 10)"},
                },
                "required": ["address"],
            },
        ),
        Tool(
            name="xmodem_upload",
            description=(
                "Drive minicom's upload dialog (Ctrl-A S -> xmodem -> file path) to push a file "
                "over an already-armed XMODEM receiver (call select_xmodem_load first), then wait "
                "for the bootloader's own 'Xmodem successfully received N bytes' confirmation."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Absolute path to the .bin file to send"},
                    "timeout": {"type": "number", "description": "Max seconds to wait for completion (default: 180; scale up for large files at 115200 baud)"},
                },
                "required": ["file_path"],
            },
        ),
        Tool(
            name="run_at_address",
            description=(
                "From the bootloader menu, select 'g: start @addr', enter the hex start address, "
                "and capture the program's UART output for capture_timeout seconds."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": "string", "description": "Hex start address, e.g. 'f0000200'"},
                    "capture_timeout": {"type": "number", "description": "Seconds to capture output (default: 15)"},
                },
                "required": ["address"],
            },
        ),
        Tool(
            name="load_and_run",
            description=(
                "Composite convenience tool: wait_for_bootloader_menu -> select_xmodem_load "
                "(load_address) -> xmodem_upload (file_path) -> optionally run_at_address "
                "(start_address). One call to flash + boot a binary on the real board."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Absolute path to the .bin file to send"},
                    "load_address": {"type": "string", "description": "Hex load address (default: 'f0000000', the TCM base)"},
                    "start_address": {"type": "string", "description": "Hex start address to 'g' run after loading. Omit to skip running."},
                    "wait_for_menu": {"type": "boolean", "description": "Wait for the bootloader menu first (default: true). Set false if already at the menu."},
                    "menu_timeout": {"type": "number", "description": "Seconds to wait for the bootloader menu (default: 30)"},
                    "upload_timeout": {"type": "number", "description": "Seconds to wait for the XMODEM transfer (default: 180)"},
                    "run_capture_timeout": {"type": "number", "description": "Seconds to capture run output (default: 15)"},
                },
                "required": ["file_path"],
            },
        ),
    ]


# =============================================================================
# TOOL IMPLEMENTATION
# =============================================================================

@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    session = get_session()

    def ok(payload: dict) -> list[TextContent]:
        return [TextContent(type="text", text=json.dumps(payload, indent=2))]

    # -------------------------------------------------------------------
    # SESSION MANAGEMENT
    # -------------------------------------------------------------------

    if name == "start_session":
        session.device = arguments.get("device", session.device)
        session.baud = arguments.get("baud", session.baud)
        session.bits = arguments.get("bits", session.bits)
        session.parity = arguments.get("parity", session.parity)
        session.stopbits = arguments.get("stopbits", session.stopbits)
        session.rtscts = arguments.get("rtscts", session.rtscts)
        result = session.start()
        return ok({"success": result.success, "message": result.output, "elapsed_ms": result.elapsed_ms})

    elif name == "stop_session":
        result = session.stop()
        return ok({"success": result.success, "message": result.output})

    elif name == "session_status":
        return ok(session.get_stats())

    # -------------------------------------------------------------------
    # SESSION CHECK - everything below requires a running session
    # -------------------------------------------------------------------

    if not session.is_running:
        return ok({"error": "minicom session not running. Call start_session first.", "success": False})

    if name == "read_output":
        result = session.read_output(timeout=arguments.get("timeout", 2.0))
        return ok({"output": result.output, "timestamp": result.timestamp})

    elif name == "send_keys":
        result = session.send_keys(
            arguments["text"],
            enter=arguments.get("enter", False),
            ctrl_a=arguments.get("ctrl_a", False),
        )
        return ok({"success": result.success, "message": result.output, "elapsed_ms": result.elapsed_ms})

    elif name == "wait_for":
        result = session.wait_for(arguments["pattern"], timeout=arguments.get("timeout", 30.0))
        return ok({"success": result.success, "output": result.output, "elapsed_ms": result.elapsed_ms})

    elif name == "wait_for_bootloader_menu":
        result = session.wait_for_bootloader_menu(timeout=arguments.get("timeout", 30.0))
        return ok({"success": result.success, "output": result.output, "elapsed_ms": result.elapsed_ms})

    elif name == "select_xmodem_load":
        result = session.select_xmodem_load(arguments["address"], timeout=arguments.get("timeout", 10.0))
        return ok({"success": result.success, "output": result.output, "elapsed_ms": result.elapsed_ms})

    elif name == "xmodem_upload":
        result = session.xmodem_upload(arguments["file_path"], timeout=arguments.get("timeout", 180.0))
        return ok({
            "success": result.success,
            "bytes_received": result.bytes_received,
            "output": result.output,
            "elapsed_ms": result.elapsed_ms,
        })

    elif name == "run_at_address":
        result = session.run_at_address(arguments["address"], capture_timeout=arguments.get("capture_timeout", 15.0))
        return ok({"output": result.output, "timestamp": result.timestamp})

    elif name == "load_and_run":
        file_path = arguments["file_path"]
        load_address = arguments.get("load_address", "f0000000")
        start_address = arguments.get("start_address")
        steps = {}

        if arguments.get("wait_for_menu", True):
            menu = session.wait_for_bootloader_menu(timeout=arguments.get("menu_timeout", 30.0))
            steps["wait_for_bootloader_menu"] = {"success": menu.success, "output": menu.output}
            if not menu.success:
                return ok({"success": False, "steps": steps})

        select = session.select_xmodem_load(load_address)
        steps["select_xmodem_load"] = {"success": select.success, "output": select.output}
        if not select.success:
            return ok({"success": False, "steps": steps})

        upload = session.xmodem_upload(file_path, timeout=arguments.get("upload_timeout", 180.0))
        steps["xmodem_upload"] = {
            "success": upload.success,
            "bytes_received": upload.bytes_received,
            "output": upload.output,
        }
        if not upload.success:
            return ok({"success": False, "steps": steps})

        if start_address:
            run = session.run_at_address(start_address, capture_timeout=arguments.get("run_capture_timeout", 15.0))
            steps["run_at_address"] = {"output": run.output}

        return ok({"success": True, "steps": steps})

    return ok({"error": f"Unknown tool: {name}", "success": False})


# =============================================================================
# SERVER ENTRY POINT
# =============================================================================

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
