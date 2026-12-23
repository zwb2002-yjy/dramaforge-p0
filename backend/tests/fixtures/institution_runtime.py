"""Quality-only origin pinning; keep production host guards and defaults unchanged."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import sys
from urllib.parse import urlsplit

from institution_narration import SPEECH_FIXTURE_MODEL

_UPSTREAM = "institution-upstream-quality"
_PORT = 9000
_PRIVATE_V4 = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_ROLES = {
    "gateway": ("tests/fixtures/institution_bootstrap.py", "gateway"),
    "api": ("-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000",
            "--no-access-log", "--no-proxy-headers"),
    "worker": ("-m", "app.workers.supervisor"),
}


def pin_quality_speech_origin(run_id: str) -> str:
    matches = socket.getaddrinfo(_UPSTREAM, _PORT, socket.AF_INET, socket.SOCK_STREAM)
    addresses = {ipaddress.IPv4Address(str(item[4][0])) for item in matches}
    if len(addresses) != 1:
        raise RuntimeError("Quality speech requires one fixed internal IPv4 test destination")
    [address] = addresses
    if not any(address in network for network in _PRIVATE_V4):
        raise RuntimeError("Quality speech will not trust a non-private address")
    peer = http.client.HTTPConnection(str(address), _PORT, timeout=4)
    try:
        peer.request("GET", "/n13-narration/fixture-identity")
        response = peer.getresponse()
        if response.status != 200 or json.loads(response.read(512)) != {
            "run_id": run_id, "kind": "synthetic-institution-speech", "model": SPEECH_FIXTURE_MODEL,
        }:
            raise RuntimeError("Quality speech endpoint is not the companion of this Compose run")
    finally:
        peer.close()
    return str(address)


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in _ROLES:
        raise RuntimeError("Select an isolated gateway, api or worker role")
    target = urlsplit(os.environ.get("DATABASE_URL", ""))
    run_id = os.environ.get("INSTITUTION_QUALITY_RUN_ID", "")
    if (
        os.environ.get("INSTITUTION_QUALITY_FIXTURE") != "1"
        or os.environ.get("APP_ENV") != "development"
        or not re.fullmatch(r"df-quality-[a-z0-9-]+-institution-[1-9][0-9]*", run_id)
        or target.hostname != "postgres-quality" or target.path != "/dramaforge_institution"
        or target.username != "dramaforge_app"
        or os.environ.get("MINIO_BUCKET") != "quality-institution"
        or os.environ.get("LITELLM_GATEWAY_URL") != "http://institution-litellm-quality:4000"
        or "PROVIDER_BASE_URL_ALLOW_PRIVATE" in os.environ
        or "PROVIDER_TRUSTED_HTTP_NETWORKS" in os.environ
        or "INSTITUTION_SYNTHETIC_SPEECH_URL" in os.environ
    ):
        raise RuntimeError("Refusing to set any provider trust outside the exact quality runtime")
    address = pin_quality_speech_origin(run_id)
    os.environ["PROVIDER_BASE_URL_ALLOW_PRIVATE"] = "true"
    # Settings uses a comma-separated list, not JSON. Trust only this pinned peer.
    os.environ["PROVIDER_TRUSTED_HTTP_NETWORKS"] = f"{address}/32"
    os.environ["INSTITUTION_SYNTHETIC_SPEECH_URL"] = f"http://{address}:{_PORT}/n13-narration"
    os.execv(sys.executable, (sys.executable, *_ROLES[sys.argv[1]]))


if __name__ == "__main__":
    main()
