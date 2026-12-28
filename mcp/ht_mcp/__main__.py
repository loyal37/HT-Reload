import argparse
import os
from pathlib import Path
import sys

from .mcp_stdio import serve
from .pipe_client import PipeClient
from .tools import Tools


def main():
    parser = argparse.ArgumentParser(description="HT Reload stdio MCP server")
    parser.add_argument("--game-dir", type=Path, default=os.environ.get("HTRELOAD_GAME_DIR", r"F:\Neverness To Everness\Client\WindowsNoEditor\HT"),
                        help="game root or Binaries/Win64 directory (default: HTRELOAD_GAME_DIR or local HT installation)")
    parser.add_argument("--pid", type=int, help="select one core process instead of discovering its pipe")
    args = parser.parse_args()
    if args.pid is not None and not 1 <= args.pid <= 0xFFFFFFFF:
        parser.error("--pid must be a positive Win32 process ID")
    client = PipeClient(args.pid)
    try:
        serve(Tools(args.game_dir, client), sys.stdin.buffer, sys.stdout.buffer)
    finally:
        client.close()


if __name__ == "__main__":
    main()
