"""
Minicom Session Manager - Drives a persistent `minicom` process via pexpect
to talk to the SCR1-SDK UART bootloader and push binaries with XMODEM.

Architecture:
    MinicomSession spawns `minicom` against a serial device (default
    /dev/ttyUSB1 @ 115200 8N1, matching the Nexys4DDR SCR1 guide). Minicom
    is a curses app, but pexpect matches against the raw byte stream it
    emits, so plain substrings ("Upload", "Xmodem successfully received",
    the bootloader's own menu text) are matched exactly like a plain-text
    protocol - no curses-awareness needed.

Bootloader protocol (SCR1-SDK, see nexys4ddr_scr1_guide_en.pdf Sec 5.1-5.3):
    Menu shown after board reset:
        1: xmodem load @addr
        g: start @addr
        d: dump mem
        m: modify mem
        i: platform info
    Press "1" -> prompted "addr:" -> type hex address + Enter -> bootloader
    floods "C" characters (XMODEM-CRC NAKs) until a sender responds.
    In minicom: Ctrl-A S opens the upload menu, select "xmodem", type the
    file path directly into the file-selector field, Enter starts the
    transfer. minicom shows its own "...press any key to continue" dialog
    when the local `sx` process exits; the AUTHORITATIVE success signal is
    the bootloader itself printing "Xmodem successfully received N bytes".
    Press "g" -> prompted "addr:" -> type hex address + Enter to jump to
    and execute the loaded binary.

Author: Created with Claude (Anthropic)
License: MIT
"""

import os
import time
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import pexpect

# =============================================================================
# CONFIGURATION (env-driven defaults, override from the MCP client "env" block)
# =============================================================================
# Matches the Digilent Nexys4DDR FTDI dual-UART layout: ttyUSB0 is JTAG,
# ttyUSB1 is the SCR1 bootloader/application UART.
DEFAULT_DEVICE = os.environ.get("MINICOM_MCP_DEVICE", "/dev/ttyUSB1")
DEFAULT_BAUD = int(os.environ.get("MINICOM_MCP_BAUD", "115200"))
DEFAULT_BITS = os.environ.get("MINICOM_MCP_BITS", "8")
DEFAULT_PARITY = os.environ.get("MINICOM_MCP_PARITY", "N")
# The SDK guide notes some hosts (esp. Windows terminals) need 2 stop bits
# for XMODEM to behave; Linux + minicom is normally fine with 1.
DEFAULT_STOPBITS = os.environ.get("MINICOM_MCP_STOPBITS", "1")
DEFAULT_CONFIG_NAME = os.environ.get("MINICOM_MCP_CONFIG_NAME", "scr1mcp")

# minicom is a curses app and localises its UI: on a ru_RU host the upload
# dialog reads "Выберите ... файлов для отправки" instead of "Select ... files
# to send", so every English expect() pattern below silently times out. Force a
# C locale for the child so the UI text is stable and matchable. Same reason the
# Vivado fork forces LC_ALL=C. Set MINICOM_MCP_LC_ALL="" to opt out.
DEFAULT_LC_ALL = os.environ.get("MINICOM_MCP_LC_ALL", "C")

CTRL_A = "\x01"
BOOTLOADER_MENU_RE = r"1:\s*xmodem load @addr"
XMODEM_READY_RE = r"C{3,}"
XMODEM_SUCCESS_RE = r"Xmodem successfully received (\d+) bytes"


@dataclass
class ReadResult:
    output: str
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class ActionResult:
    success: bool
    output: str
    elapsed_ms: float = 0.0


@dataclass
class TransferResult:
    success: bool
    bytes_received: Optional[int]
    output: str
    elapsed_ms: float


class MinicomSession:
    """
    Manages a persistent minicom process talking to the SCR1 bootloader.

    Thread Safety:
        A lock serializes interaction methods so overlapping tool calls from
        an MCP client can't interleave keystrokes into the same pty.
    """

    def __init__(
        self,
        device: str = DEFAULT_DEVICE,
        baud: int = DEFAULT_BAUD,
        bits: str = DEFAULT_BITS,
        parity: str = DEFAULT_PARITY,
        stopbits: str = DEFAULT_STOPBITS,
        rtscts: bool = False,
        config_name: str = DEFAULT_CONFIG_NAME,
        timeout: float = 30.0,
    ):
        self.device = device
        self.baud = baud
        self.bits = bits
        self.parity = parity
        self.stopbits = stopbits
        self.rtscts = rtscts
        self.config_name = config_name
        self.timeout = timeout

        self.child: Optional[pexpect.spawn] = None
        self.is_running = False
        self.session_start: Optional[str] = None

        self._lock = threading.Lock()

    # =========================================================================
    # CONFIG / LIFECYCLE
    # =========================================================================

    def _write_config(self) -> Path:
        """
        Write a minicom user config (~/.minirc.<name>) with the requested
        serial parameters, so `minicom <name>` picks them up without any
        interactive setup. Rewritten on every start() so param changes on
        the singleton (e.g. a different device) take effect.
        """
        path = Path.home() / f".minirc.{self.config_name}"
        content = (
            "# generated by minicom_mcp - do not edit by hand\n"
            f"pu port             {self.device}\n"
            f"pu baudrate         {self.baud}\n"
            f"pu bits             {self.bits}\n"
            f"pu parity           {self.parity}\n"
            f"pu stopbits         {self.stopbits}\n"
            f"pu rtscts           {'Yes' if self.rtscts else 'No'}\n"
            "pu xonxoff          No\n"
            "pu mautobaud        No\n"
        )
        path.write_text(content)
        return path

    def start(self) -> ActionResult:
        if self.is_running:
            return ActionResult(True, "Session already running", 0)

        start_time = time.time()
        try:
            self._write_config()
            # -w: wrap long lines instead of truncating (easier to match output)
            child_env = dict(os.environ)
            if DEFAULT_LC_ALL:
                child_env["LC_ALL"] = DEFAULT_LC_ALL
                child_env["LANG"] = DEFAULT_LC_ALL
                child_env["LANGUAGE"] = ""
            self.child = pexpect.spawn(
                f"minicom -w {self.config_name}",
                encoding="utf-8",
                timeout=self.timeout,
                echo=False,
                env=child_env,
            )
            # Let minicom finish drawing its opening banner, then drop it -
            # we don't need it and it can otherwise pollute the first expect().
            time.sleep(0.5)
            banner = self._drain(1.0)

            # minicom prints a lockfile/open error to the terminal and then just
            # sits there (or exits) rather than raising - pexpect.spawn() alone
            # can't tell us the device didn't actually open, so check the banner.
            # NB: a bare "Lockfile" match is WRONG - minicom prints
            # "Lockfile is stale. Overriding it.." and then opens the port
            # perfectly well, so that message is a success path, not a failure.
            # Match only the messages that mean the port really did not open.
            failure_markers = (
                "is locked",              # "Device /dev/ttyUSB1 is locked."
                "Cannot open",
                "Device or resource busy",
                "No such device",
                "No such file or directory",
                "Permission denied",
            )
            if any(marker in banner for marker in failure_markers):
                self.is_running = False
                try:
                    self.child.close(force=True)
                except Exception:
                    pass
                elapsed = (time.time() - start_time) * 1000
                return ActionResult(False, f"minicom failed to open {self.device}: {banner.strip()}", elapsed)

            self.is_running = True
            self.session_start = datetime.now().isoformat()
            elapsed = (time.time() - start_time) * 1000
            return ActionResult(
                True,
                f"minicom started on {self.device} @ {self.baud} "
                f"{self.bits}{self.parity}{self.stopbits}",
                elapsed,
            )
        except Exception as e:
            self.is_running = False
            elapsed = (time.time() - start_time) * 1000
            return ActionResult(False, f"Failed to start minicom: {e}", elapsed)

    def stop(self) -> ActionResult:
        if not self.is_running:
            return ActionResult(True, "Session not running", 0)

        start_time = time.time()
        try:
            # Ctrl-A X: "Leave without reset?" - accept the default answer.
            self.child.send(CTRL_A)
            time.sleep(0.1)
            self.child.send("X")
            try:
                self.child.expect("Leave", timeout=3)
                self.child.send("\r")
            except (pexpect.TIMEOUT, pexpect.EOF):
                pass
            self.child.expect(pexpect.EOF, timeout=5)
        except Exception:
            pass
        finally:
            try:
                self.child.close(force=True)
            except Exception:
                pass

        self.is_running = False
        elapsed = (time.time() - start_time) * 1000
        return ActionResult(True, "minicom session stopped", elapsed)

    def get_stats(self) -> dict:
        return {
            "is_running": self.is_running,
            "device": self.device,
            "baud": self.baud,
            "bits": self.bits,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "config_name": self.config_name,
            "session_start": self.session_start,
        }

    # =========================================================================
    # LOW-LEVEL I/O
    # =========================================================================

    def _drain(self, timeout: float = 1.0) -> str:
        """Non-blocking read loop; collects whatever output shows up within `timeout`s."""
        buf = ""
        end = time.time() + timeout
        while time.time() < end:
            try:
                buf += self.child.read_nonblocking(size=65536, timeout=0.2)
            except pexpect.TIMEOUT:
                continue
            except pexpect.EOF:
                break
        return buf

    def read_output(self, timeout: float = 2.0) -> ReadResult:
        """Drain and return whatever is currently buffered, without sending anything."""
        with self._lock:
            return ReadResult(output=self._drain(timeout))

    def send_keys(self, text: str, enter: bool = False, ctrl_a: bool = False) -> ActionResult:
        """
        Type raw text into the terminal (passed straight through to the serial
        port). Set ctrl_a=True to prefix a minicom command-key sequence
        (Ctrl-A <key>); set enter=True to append a carriage return.
        """
        if not self.is_running:
            return ActionResult(False, "Session not running. Call start_session first.", 0)
        with self._lock:
            start_time = time.time()
            if ctrl_a:
                self.child.send(CTRL_A)
                time.sleep(0.1)
            self.child.send(text)
            if enter:
                self.child.send("\r")
            elapsed = (time.time() - start_time) * 1000
            return ActionResult(True, f"Sent: {text!r}{' + Enter' if enter else ''}", elapsed)

    def wait_for(self, pattern: str, timeout: float = 30.0) -> ActionResult:
        """Block until `pattern` (regex) appears in the stream, or timeout."""
        if not self.is_running:
            return ActionResult(False, "Session not running. Call start_session first.", 0)
        with self._lock:
            start_time = time.time()
            try:
                self.child.expect(pattern, timeout=timeout)
                captured = (self.child.before or "") + (self.child.after or "")
                elapsed = (time.time() - start_time) * 1000
                return ActionResult(True, captured, elapsed)
            except (pexpect.TIMEOUT, pexpect.EOF) as e:
                elapsed = (time.time() - start_time) * 1000
                captured = self.child.before or ""
                kind = "timeout" if isinstance(e, pexpect.TIMEOUT) else "EOF"
                return ActionResult(
                    False,
                    f"Pattern not seen before {kind} ({timeout}s). Captured so far:\n{captured}",
                    elapsed,
                )

    # =========================================================================
    # BOOTLOADER PROTOCOL
    # =========================================================================

    def wait_for_bootloader_menu(self, timeout: float = 30.0) -> ActionResult:
        """
        Wait for the SCR1 bootloader's menu prompt. The board only prints this
        right after FPGA configuration or a CPU_RESET - there's no software
        reset path over UART, so the caller (human) must push the physical
        PROG/CPU_RESET button before/while this call is pending.
        """
        result = self.wait_for(BOOTLOADER_MENU_RE, timeout=timeout)
        if not result.success:
            result.output = (
                "Bootloader menu not seen. Push the board's CPU_RESET (or PROG) "
                "button and retry.\n" + result.output
            )
        return result

    def select_xmodem_load(self, address: str, timeout: float = 10.0) -> ActionResult:
        """
        From the bootloader menu, select "1: xmodem load @addr", enter the
        hex load address, and wait for the "CCCC..." ready-to-receive flood.
        """
        if not self.is_running:
            return ActionResult(False, "Session not running. Call start_session first.", 0)
        with self._lock:
            start_time = time.time()
            self._drain(0.2)
            self.child.send("1")
            try:
                self.child.expect("addr:", timeout=5)
            except (pexpect.TIMEOUT, pexpect.EOF):
                elapsed = (time.time() - start_time) * 1000
                return ActionResult(
                    False, "Did not see 'addr:' prompt after pressing '1'. Is the bootloader menu up?", elapsed
                )
            self.child.send(address)
            self.child.send("\r")
            try:
                self.child.expect(XMODEM_READY_RE, timeout=timeout)
                captured = (self.child.before or "") + (self.child.after or "")
                elapsed = (time.time() - start_time) * 1000
                return ActionResult(True, captured, elapsed)
            except (pexpect.TIMEOUT, pexpect.EOF):
                elapsed = (time.time() - start_time) * 1000
                return ActionResult(
                    False,
                    f"Bootloader did not start sending 'C' (ready) after address entry. "
                    f"Captured:\n{self.child.before or ''}",
                    elapsed,
                )

    def xmodem_upload(self, file_path: str, timeout: float = 180.0) -> TransferResult:
        """
        Drive minicom's upload dialog (Ctrl-A S -> xmodem -> file path) to
        push `file_path` over the already-armed XMODEM receiver, then wait
        for the bootloader's own success line as the authoritative signal.

        Assumes the bootloader is already flooding "C" (i.e. select_xmodem_load
        was called first, or the caller drove the menu manually).
        """
        file_path = str(Path(file_path).expanduser().resolve())
        if not self.is_running:
            return TransferResult(False, None, "Session not running. Call start_session first.", 0)
        if not Path(file_path).is_file():
            return TransferResult(False, None, f"File not found: {file_path}", 0)

        with self._lock:
            start_time = time.time()
            self._drain(0.2)

            # Ctrl-A S: open the upload protocol menu
            self.child.send(CTRL_A)
            time.sleep(0.1)
            self.child.send("S")
            try:
                self.child.expect("Upload", timeout=10)
            except (pexpect.TIMEOUT, pexpect.EOF):
                elapsed = (time.time() - start_time) * 1000
                return TransferResult(False, None, "Upload menu did not appear after Ctrl-A S", elapsed)

            # Select the protocol by its initial letter instead of arrow keys:
            # minicom's menu accepts the first letter, which is unambiguous here
            # (z/y/x/k/a all differ) and does not depend on the list order or on
            # how the terminal encodes Down (VT102 sends \x1bOB in application
            # cursor mode, so the old "\x1b[B" could be swallowed silently).
            time.sleep(0.3)          # let the menu finish drawing before typing
            self.child.send("x")     # -> xmodem
            time.sleep(0.2)
            self.child.send("\r")

            try:
                self.child.expect(r"Directory|file to send|mask|Escape to exit", timeout=10)
            except (pexpect.TIMEOUT, pexpect.EOF):
                elapsed = (time.time() - start_time) * 1000
                return TransferResult(False, None, "File selector did not appear after choosing xmodem", elapsed)

            # The selector opens on a DIRECTORY LISTING: characters typed there
            # jump around the list, they do not enter a path (minicom then says
            # "no such file!"). Press Enter with nothing tagged to bring up the
            # "No file selected - enter filename:" prompt, and type the path there.
            self.child.send("\r")
            try:
                self.child.expect(r"enter filename", timeout=5)
            except (pexpect.TIMEOUT, pexpect.EOF):
                pass  # some builds accept the path straight away
            time.sleep(0.2)
            self.child.send(file_path)
            time.sleep(0.2)
            self.child.send("\r")

            started = False
            try:
                self.child.expect(r"blocks|Bytes Sent|xmodem upload|Transfer complete|READY:", timeout=8)
                started = True
            except (pexpect.TIMEOUT, pexpect.EOF):
                # Some minicom builds need a second Enter to confirm the typed path.
                self.child.send("\r")
                try:
                    self.child.expect(r"blocks|Bytes Sent|xmodem upload|Transfer complete|READY:", timeout=10)
                    started = True
                except (pexpect.TIMEOUT, pexpect.EOF):
                    started = False

            # NB: do NOT bail out here. minicom draws the sx progress box with
            # curses positioning codes interleaved into the text, so the
            # "Sending ..., N blocks" banner is easy to miss even when the
            # transfer is running fine (observed: upload reported as failed
            # while the binary actually landed and ran). The authoritative
            # signal is the bootloader's own success line, waited for below.
            log = self.child.before or ""
            if not started:
                log += "\n[note] transfer-start banner not matched; " \
                       "relying on the bootloader's confirmation instead.\n"

            # minicom shows its own completion dialog when the local sx exits;
            # dismiss it, then wait for the bootloader's authoritative success line.
            try:
                idx = self.child.expect(
                    ["READY: press any key", XMODEM_SUCCESS_RE, pexpect.TIMEOUT, pexpect.EOF],
                    timeout=timeout,
                )
            except Exception as e:
                idx = 2

            log += self.child.before or ""

            if idx in (2, 3):
                elapsed = (time.time() - start_time) * 1000
                return TransferResult(False, None, f"Transfer timed out / EOF. Captured:\n{log}", elapsed)

            if idx == 0:
                log += self.child.after or ""
                self.child.send(" ")  # dismiss minicom's dialog
                try:
                    self.child.expect(XMODEM_SUCCESS_RE, timeout=30)
                    log += (self.child.before or "") + (self.child.after or "")
                    bytes_received = int(self.child.match.group(1))
                    elapsed = (time.time() - start_time) * 1000
                    return TransferResult(True, bytes_received, log, elapsed)
                except (pexpect.TIMEOUT, pexpect.EOF):
                    elapsed = (time.time() - start_time) * 1000
                    return TransferResult(
                        False, None,
                        f"minicom finished the transfer but the bootloader never confirmed "
                        f"receipt. Captured:\n{log}",
                        elapsed,
                    )
            else:  # idx == 1: bootloader confirmation matched directly
                log += self.child.after or ""
                bytes_received = int(self.child.match.group(1))
                self._drain(0.3)  # mop up any trailing minicom dialog text
                elapsed = (time.time() - start_time) * 1000
                return TransferResult(True, bytes_received, log, elapsed)

    def run_at_address(self, address: str, capture_timeout: float = 15.0) -> ReadResult:
        """
        From the bootloader menu, select "g: start @addr", enter the hex
        start address, and capture whatever the program prints for
        `capture_timeout` seconds (e.g. dhrystone results over UART).
        """
        with self._lock:
            self._drain(0.2)
            self.child.send("g")
            try:
                self.child.expect("addr:", timeout=5)
            except (pexpect.TIMEOUT, pexpect.EOF):
                pass  # best-effort: proceed even if the prompt text didn't match
            self.child.send(address)
            self.child.send("\r")
            return ReadResult(output=self._drain(capture_timeout))

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


# =============================================================================
# SINGLETON SESSION MANAGEMENT
# =============================================================================

_session: Optional[MinicomSession] = None


def get_session() -> MinicomSession:
    global _session
    if _session is None:
        _session = MinicomSession()
    return _session


def reset_session():
    global _session
    if _session is not None and _session.is_running:
        _session.stop()
    _session = None
