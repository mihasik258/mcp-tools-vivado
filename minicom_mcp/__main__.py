"""
Entry point for running the Minicom MCP server as a module:
    python -m minicom_mcp

Communicates via stdin/stdout using the MCP protocol, so it's typically
launched by an MCP client rather than run directly.
"""

import asyncio
from .server import main

if __name__ == "__main__":
    asyncio.run(main())
