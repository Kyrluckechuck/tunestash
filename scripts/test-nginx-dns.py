#!/usr/bin/env python3
"""Isolated Docker regression: proxy URIs survive backend IP replacement."""

import ipaddress
import json
from pathlib import Path
import subprocess
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "nginx:alpine"


def docker(*args, check=True):
    return subprocess.run(
        ["docker", *args], check=check, text=True, capture_output=True, timeout=40
    )


def exercise(config, alias, health):
    name = "nginx-dns-test-" + uuid.uuid4().hex[:10]
    network = name + "-net"
    backend = name + "-backend"
    frontend = name + "-frontend"
    try:
        docker("network", "create", network)
        info = json.loads(docker("network", "inspect", network).stdout)[0]
        subnet = ipaddress.ip_network(info["IPAM"]["Config"][0]["Subnet"])
        with tempfile.TemporaryDirectory(prefix="nginx-dns-") as directory:
            fixture = Path(directory) / "backend.conf"
            fixture.write_text(
                "server { listen 5000; location / { "
                'return 200 "$request_method $request_uri"; } }\n'
            )

            def start_backend(offset):
                docker(
                    "run", "-d", "--name", backend, "--network", network,
                    "--network-alias", alias, "--ip",
                    str(subnet.network_address + offset),
                    "-v", f"{fixture}:/etc/nginx/conf.d/default.conf:ro", IMAGE,
                )

            def assert_routes():
                for method, uri in [
                    ("GET", health + "?probe=1"),
                    ("GET", "/graphql?query=%7B__typename%7D"),
                    ("POST", "/graphql?operationName=Probe"),
                    ("GET", "/graphql/extra/?a=1&a=2"),
                    ("GET", "/auth/callback/?code=a%2Fb&state=x"),
                    ("GET", "/auth/"),
                ]:
                    args = ["exec", frontend, "wget", "-T", "2", "-t", "1", "-qO-"]
                    if method == "POST":
                        args += ["--post-data", '{"query":"{__typename}"}']
                    result = docker(*args, "http://127.0.0.1" + uri, check=False)
                    expected = method + " " + uri
                    if result.returncode or result.stdout != expected:
                        raise AssertionError(
                            f"{config}: expected {expected!r}; "
                            f"got {result.stdout!r} {result.stderr!r}"
                        )

            start_backend(10)
            docker(
                "run", "-d", "--name", frontend, "--network", network,
                "-v", f"{ROOT / config}:/etc/nginx/conf.d/default.conf:ro", IMAGE,
            )
            docker("exec", frontend, "nginx", "-t")
            time.sleep(1)
            assert_routes()
            print(f"PASS {config}: all six HTTP routes before replacement", flush=True)
            docker("rm", "-f", backend)
            start_backend(11)
            deadline = time.monotonic() + 20
            while True:
                try:
                    assert_routes()
                    break
                except AssertionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1)
            print(
                f"PASS {config}: all six HTTP routes after IP .10 -> .11; no reload",
                flush=True,
            )
    finally:
        docker("rm", "-f", frontend, backend, check=False)
        docker("network", "rm", network, check=False)


if __name__ == "__main__":
    exercise("frontend/nginx.conf", "web", "/healthz")
    exercise("queuetip-frontend/nginx.conf", "queuetip", "/health")
