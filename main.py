"""CLI entrypoint for launching Antigravity Studio."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
from pathlib import Path

import uvicorn

RESTART_EXIT_CODE = 42
REPO_ROOT = Path(__file__).resolve().parent


def _get_lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Antigravity Studio — Personal Web Workspace for Gemma 4 & Google Antigravity SDK"
    )
    parser.add_argument("--host", default=os.environ.get("ANTIGRAVITY_STUDIO_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("ANTIGRAVITY_STUDIO_PORT", "8765"))
    )
    parser.add_argument("--demo", action="store_true", help="Start in preview/demo mode")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload for development")
    args = parser.parse_args()

    os.environ["ANTIGRAVITY_STUDIO_PORT"] = str(args.port)
    if args.demo:
        os.environ["ANTIGRAVITY_STUDIO_DEMO"] = "1"

    lan_ip = _get_lan_ip()
    print("=" * 64)
    print("  Antigravity Studio  |  Gemma 4 + Google Antigravity SDK")
    print("=" * 64)
    print(f"  Local:        http://localhost:{args.port}")
    if args.host == "0.0.0.0" and lan_ip != "127.0.0.1":
        print(f"  LAN / Pixel:  http://{lan_ip}:{args.port}")
    print("=" * 64)

    if args.reload:
        uvicorn.run(
            "backend.server:app",
            host=args.host,
            port=args.port,
            reload=True,
            log_level="info",
        )
        return

    from backend import server as studio_server

    config = uvicorn.Config(
        studio_server.app,
        host=args.host,
        port=args.port,
        log_level="info",
    )
    uv_server = uvicorn.Server(config)

    reboot_requested = False

    def _request_reboot() -> None:
        nonlocal reboot_requested
        reboot_requested = True
        uv_server.should_exit = True

    studio_server.register_reboot_handler(_request_reboot)
    uv_server.run()

    if reboot_requested:
        supervised = os.environ.get("ANTIGRAVITY_STUDIO_SUPERVISED") == "1"
        if supervised:
            sys.exit(RESTART_EXIT_CODE)

        # Fallback when launched directly via `python main.py` without start.sh / start.ps1
        print("\n[Reboot] Pulling latest changes from GitHub and restarting...")
        if (REPO_ROOT / ".git").exists():
            try:
                subprocess.run(
                    ["git", "pull", "--ff-only"],
                    cwd=str(REPO_ROOT),
                    check=False,
                )
            except Exception as exc:
                print(f"[Reboot] git pull skipped: {exc}")

        if os.name == "nt":
            subprocess.Popen([sys.executable, *sys.argv], cwd=str(REPO_ROOT))
            sys.exit(0)
        else:
            os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    main()
