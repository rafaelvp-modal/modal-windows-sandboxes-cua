"""Build and publish the Windows desktop image: `uv run python scripts/build_image.py`."""

import argparse
import sys
import time
from pathlib import Path

import modal

sys.path.insert(0, str(Path(__file__).parents[1]))
from windows_cua import config

SETUP = Path(__file__).with_name("setup_desktop.ps1")
POWERSHELL = ("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--app", default="windows-cua-build", help="app that owns the build Sandbox"
    )
    parser.add_argument("--name", default=config.DESKTOP_IMAGE, help="name:tag to publish")
    args = parser.parse_args()

    started = time.monotonic()
    sb = modal.Sandbox.create(
        app=modal.App.lookup(args.app, create_if_missing=True),
        image=modal.Image.from_name(config.BASE_IMAGE),
        cpu=config.DESKTOP_CPU,
        memory=config.DESKTOP_MEMORY_MIB,
        timeout=30 * 60,
    )
    print(f"building in {sb.object_id}", flush=True)
    try:
        # The script is over the command-line limit once encoded, so it travels by stdin.
        save = sb.exec(
            *POWERSHELL,
            "-Command",
            r"[IO.File]::WriteAllText('C:\setup.ps1',[Console]::In.ReadToEnd())",
        )
        save.stdin.write(SETUP.read_text())
        save.stdin.write_eof()
        save.stdin.drain()
        if save.wait():
            sys.exit(f"could not copy the setup script: {save.stderr.read()}")
        setup = sb.exec(
            *POWERSHELL, "-File", r"C:\setup.ps1",
            "-CuaVersion", config.CUA_DRIVER_VERSION, "-ViewPort", str(config.VNC_PORT),
            timeout=20 * 60,
        )  # fmt: skip
        for line in setup.stdout:
            print(line, end="", flush=True)
        if setup.wait():
            sys.exit(f"setup failed:\n{setup.stderr.read()}")
        sb.exec("cmd", "/c", "del", r"C:\setup.ps1").wait()
        image = sb.snapshot_filesystem(timeout=15 * 60, ttl=None)
        image.publish(args.name)
        print(f"published {args.name} ({image.object_id}) in {time.monotonic() - started:.0f}s")
    finally:
        sb.terminate()


if __name__ == "__main__":
    main()
