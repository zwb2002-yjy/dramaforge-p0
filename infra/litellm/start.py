"""Run the unprivileged proxy, then provision restricted keys over loopback."""

import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import bootstrap_keys


def main():
    ready = Path("/tmp/dramaforge-proxy-ready")
    ready.unlink(missing_ok=True)
    process = subprocess.Popen(["/app/docker/prod_entrypoint.sh", *sys.argv[1:]])
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda signum, frame: process.send_signal(signum))
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        deadline = time.monotonic() + 180
        while process.poll() is None:
            try:
                with local.open("http://127.0.0.1:4000/health/liveliness", timeout=2):
                    break
            except (OSError, urllib.error.URLError):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Proxy startup timed out") from None
                time.sleep(1)
        if process.returncode is None:
            bootstrap_keys.main()
            ready.touch()
        exit_code = process.wait()
        return exit_code if exit_code >= 0 else 128 - exit_code
    finally:
        ready.unlink(missing_ok=True)
        if process.poll() is None:
            process.terminate()
            process.wait()


if __name__ == "__main__":
    sys.exit(main())
