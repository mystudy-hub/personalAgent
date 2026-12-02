"""Verify native network separation with a credential-free HTTPS request and a loopback canary."""

import argparse
from contextlib import closing
import http.client
import ipaddress
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.windows_appcontainer import _run_appcontainer, run_offline_appcontainer
from core.windows_regression import stage_python_runtime


_PROBE = """
from contextlib import closing
import http.client, json, socket, sys

host, address, tls_port, path, loop_port = sys.argv[1:]

def tcp(address, port):
    try:
        with socket.create_connection((address, port), timeout=4):
            return True
    except OSError:
        return False

def model_status():
    try:
        with closing(http.client.HTTPSConnection(host, int(tls_port), timeout=7)) as connection:
            connection._create_connection = lambda _dest, timeout, source: socket.create_connection(
                (address, int(tls_port)), timeout, source)
            connection.request('GET', path)
            return connection.getresponse().status
    except OSError:
        return None

print(json.dumps({'model_http': model_status(),
                  'model_tcp': tcp(address, int(tls_port)),
                  'host_loopback': tcp('127.0.0.1', int(loop_port))}))
"""


def public_ipv4(host, port):
    addresses = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    for _, _, _, _, (address, _) in addresses:
        if ipaddress.ip_address(address).is_global:
            return address
    raise ValueError("model probe requires a public IPv4 address")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="https://api.openai.com/v1/models")
    parser.add_argument("--address", help="Public IPv4 for networks whose local DNS returns proxy addresses")
    args = parser.parse_args()
    endpoint = urlsplit(args.endpoint)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.fragment or endpoint.query):
        parser.error("provide an HTTPS endpoint without credentials, query strings, or fragments")
    host, port = endpoint.hostname, endpoint.port or 443
    address = args.address or public_ipv4(host, port)
    if not ipaddress.IPv4Address(address).is_global:
        parser.error("provide a public IPv4 address")
    path = endpoint.path or "/"
    with socket.socket() as listener, TemporaryDirectory(prefix="pa-model-boundary-") as temp:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        loop_port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", loop_port), timeout=2), listener.accept()[0]:
            pass
        with closing(http.client.HTTPSConnection(host, port, timeout=8)) as precheck:
            precheck._create_connection = lambda _dest, timeout, source: socket.create_connection((address, port), timeout, source)
            precheck.request("GET", path)
            status = precheck.getresponse().status
        reports = {}
        for online in (True, False):
            work = Path(temp) / ("model" if online else "test")
            work.mkdir()
            python = stage_python_runtime(Path(sys.base_prefix), work / "runtime")
            command = [str(python), "-I", "-S", "-B", "-c", _PROBE, host, address, str(port), path, str(loop_port)]
            result = (_run_appcontainer(command, work, timeout=25, cancel=None, max_output_bytes=4096, internet_client=True)
                      if online else run_offline_appcontainer(command, work, timeout=25, max_output_bytes=4096))
            if result.exit_code:
                raise RuntimeError(f"probe exited with {result.exit_code}: {result.output[:800]!r}")
            reports["model" if online else "test"] = json.loads(result.output)
    print(json.dumps({"host_http": status, **reports}))
    return 0 if (reports["model"]["model_http"] == status and reports["model"]["model_tcp"]
                 and not reports["model"]["host_loopback"]
                 and reports["test"] == {"model_http": None, "model_tcp": False, "host_loopback": False}) else 1


if __name__ == "__main__":
    sys.exit(main())
