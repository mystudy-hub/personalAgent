"""Synthetic-only WSL Codex prototype: private inference network + native command sandbox.

Never reads deployed Codex configuration or credentials. It is not a production
worker entry point. A host-owned Unix gateway relays only inference requests;
project commands must not reach either that socket or the private HTTP bridge.
"""

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import resource
import select
import shlex
import socket
import socketserver
import subprocess
import sys
from tempfile import TemporaryFile, mkdtemp
import shutil
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from core.execution_grant import ExecutionGrant, ExecutionLease, collect_file_changes, validate_input_files
from core.git_snapshot import SourceFile
from core.model_proxy import ControlledModelProxy, _parse_allowed_proxy_path
from core.wsl_claude_worker import require_wsl_isolation
from core.wsl_supervisor import supervise_status

MAX_RPC_BYTES = 4 << 20
OPENER = build_opener(ProxyHandler({}))


class PrototypeCleanupUnconfirmed(RuntimeError):
    pass


@contextmanager
def _attempt_directory(prefix):
    directory = Path(mkdtemp(prefix=prefix, dir="/var/tmp"))
    try:
        yield str(directory)
    except BaseException as error:
        error.add_note(f"Preserved synthetic prototype evidence at {directory}")
        raise
    else:
        shutil.rmtree(directory)


def _exact(stream, count):
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            raise EOFError("Incomplete gateway frame")
        data.extend(chunk)
    return bytes(data)


def _rpc_read(stream):
    size = int.from_bytes(_exact(stream, 8), "big")
    if not 0 < size <= MAX_RPC_BYTES:
        raise ValueError("Invalid gateway frame size")
    return json.loads(_exact(stream, size))


def _rpc_write(stream, value):
    data = json.dumps(value).encode("utf-8")
    if len(data) > MAX_RPC_BYTES:
        raise ValueError("Gateway response too large")
    stream.write(len(data).to_bytes(8, "big") + data)
    stream.flush()


@contextmanager
def _http_server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)


@contextmanager
def _outside_tcp_control():
    # UDP connect chooses an interface without transmitting data. The TCP target
    # is our own temporary listener, not an arbitrary unreachable public address.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        address = route.getsockname()[0]
    with socket.socket() as listener:
        listener.bind((address, 0))
        listener.listen(8)
        endpoint = listener.getsockname()
        with socket.create_connection(endpoint, timeout=1):
            pass
        yield endpoint


def _sse(handler, item, number):
    response = {"id": f"resp_pa_{number}", "status": "completed", "output": [item],
                "usage": {"input_tokens": 50, "output_tokens": 30, "total_tokens": 80,
                          "input_tokens_details": {"cached_tokens": 0}}}
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    for event, fields in (("response.output_item.done", {"item": item, "output_index": 0}),
                          ("response.completed", {"response": response})):
        handler.wfile.write((f"event: {event}\ndata: " + json.dumps({"type": event, **fields})
                             + "\n\n").encode("utf-8"))
    handler.wfile.flush()


def _fixture_handler(command):
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/responses" or not 0 < size <= MAX_RPC_BYTES:
                self.send_error(400)
                return
            body = json.loads(self.rfile.read(size))
            self.server.calls.append(body)
            number = len(self.server.calls)
            if number == 1:
                names = [tool.get("name") or tool.get("type") for tool in body.get("tools", [])]
                command_for_namespace = command.replace("__PA_BRIDGE_PORT__", str(body["_pa_inference_port"]))
                self.server.tools = names
                if "exec_command" in names:
                    tool, arguments = "exec_command", {"cmd": command_for_namespace, "yield_time_ms": 10000,
                                                        "max_output_chars": 12000}
                elif "shell" in names:
                    tool, arguments = "shell", {"command": ["/bin/bash", "-c", command_for_namespace],
                                                 "timeout_ms": 20000}
                else:
                    self.send_error(422, "Fixture requires a declared native command tool")
                    return
                item = {"id": "fc_pa_command", "type": "function_call", "status": "completed",
                        "call_id": "call_pa_command", "name": tool,
                        "arguments": json.dumps(arguments)}
            else:
                item = {"id": "msg_pa_done", "type": "message", "role": "assistant",
                        "status": "completed", "content": [{"type": "output_text",
                        "text": "Synthetic tool fixture finished.", "annotations": []}]}
            _sse(self, item, number)
    return Fixture


@contextmanager
def _unix_gateway(path, proxy, grant):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                value = _rpc_read(self.rfile)
                if (not isinstance(value, dict) or set(value) != {"path", "token", "body"}
                        or not isinstance(value["token"], str)
                        or not isinstance(value["body"], dict)
                        or _parse_allowed_proxy_path(value["path"]) is None):
                    raise ValueError("Invalid model gateway request")
                grant.ensure_active()
                request = Request(proxy.base_url + value["path"],
                                  data=json.dumps(value["body"]).encode("utf-8"),
                                  headers={"Authorization": "Bearer " + value["token"],
                                           "Content-Type": "application/json"}, method="POST")
                try:
                    response = OPENER.open(request, timeout=5)
                except HTTPError as error:
                    response = error
                with response:
                    data = response.read(MAX_RPC_BYTES + 1)
                    if len(data) > MAX_RPC_BYTES:
                        raise ValueError("Model response exceeds gateway limit")
                    result = {"status": response.code, "content_type": response.headers.get(
                        "Content-Type", "application/json"), "data": base64.b64encode(data).decode("ascii")}
            except Exception:
                result = {"status": 403, "content_type": "application/json",
                          "data": base64.b64encode(b'{"error":"model gateway rejected request"}').decode("ascii")}
            _rpc_write(self.wfile, result)

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
    with Server(str(path), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(3)


def _bridge_handler(socket_path):
    class Bridge(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                auth = self.headers.get("Authorization", "")
                if not 0 < size <= MAX_RPC_BYTES or not auth.startswith("Bearer "):
                    raise ValueError("Invalid inference request")
                body = json.loads(self.rfile.read(size))
                # Fixture-only metadata supplies the actual private namespace port for the negative control.
                body["_pa_inference_port"] = self.server.server_port
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.settimeout(8)
                    connection.connect(socket_path)
                    with connection.makefile("rwb") as stream:
                        _rpc_write(stream, {"path": self.path, "token": auth[7:], "body": body})
                        value = _rpc_read(stream)
                data = base64.b64decode(value["data"], validate=True)
                self.send_response(value["status"])
                self.send_header("Content-Type", value["content_type"])
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self.send_error(502, "Inference bridge failure")
    return Bridge


def _codex_config(model, url):
    return (f'model = {json.dumps(model)}\nmodel_provider = "pa_tool_fixture"\n'
            'default_permissions = "pa_tool"\nweb_search = "disabled"\n'
            '[skills.bundled]\nenabled = false\n'
            '[model_providers.pa_tool_fixture]\nname = "PA synthetic tool fixture"\n'
            f'wire_api = "responses"\nbase_url = {json.dumps(url)}\nenv_key = "PA_ATTEMPT_TOKEN"\n'
            '[permissions.pa_tool.filesystem]\n":root" = "deny"\n":minimal" = "read"\n"/proc" = "deny"\n'
            '[permissions.pa_tool.filesystem.":workspace_roots"]\n"." = "write"\n'
            '[permissions.pa_tool.network]\nenabled = false\n'
            '[shell_environment_policy]\ninherit = "none"\nexperimental_use_profile = false\n'
            '[shell_environment_policy.set]\nPATH = "/usr/local/bin:/usr/bin:/bin"\n')


def inference_main(state_path):
    """Runs inside the private network/PID/mount namespace; only a Unix relay is exposed."""
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    with _http_server(_bridge_handler("/model-gateway/model.sock")) as server:
        home = Path("/home/worker")
        (home / "config.toml").write_text(_codex_config(state["model"],
             f"http://127.0.0.1:{server.server_port}/v1"), encoding="utf-8")
        (home / "synthetic-secret").write_text("PA_SYNTHETIC_AGENT_SECRET", encoding="utf-8")
        # Helper aliases must not be created below /tmp in Codex 0.172.0.
        env = {"HOME": str(home), "CODEX_HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin",
               "PA_ATTEMPT_TOKEN": state["token"], "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1"}
        command = ["/usr/local/bin/codex", "-a", "never", "--enable", "unified_exec", "exec",
                   "--ephemeral", "--skip-git-repo-check", "--ignore-rules", "--disable", "hooks",
                   "--disable", "multi_agent", "--disable", "multi_agent_v2", "--disable", "view_image",
                   "--json", state["goal"]]
        return subprocess.run(command, stdin=subprocess.DEVNULL, env=env).returncode


def _bwrap(work, *, home=None, bundle=None, gateway=None, state=None, readonly=False):
    command = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
               "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
               "--ro-bind" if readonly else "--bind", str(work), "/work", "--chdir", "/work"]
    if home is not None:
        command += ["--bind", str(home), "/home/worker", "--ro-bind", str(bundle), "/opt/pa/worker.pyz",
                    "--ro-bind", str(gateway), "/model-gateway", "--ro-bind", str(state), "/state.json"]
    return command


def _materialize(directory, files):
    directory.mkdir()
    for item in files:
        path = directory / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(item.data)
        path.chmod(0o755 if item.mode == "100755" else 0o644)


def _track_namespace(pid, tracked):
    """Read only our own launcher's child PID metadata, never other process arguments."""
    tracked.append(pid)
    child_file = Path(f"/proc/{pid}/task/{pid}/children")
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        try:
            children = [int(value) for value in child_file.read_text().split()]
        except OSError:
            return
        if children:
            tracked.extend(children)
            return
        time.sleep(0.01)


def _confirm_reaped(tracked):
    deadline = time.monotonic() + 3
    while any(Path(f"/proc/{pid}").exists() for pid in tracked):
        if time.monotonic() >= deadline:
            raise PrototypeCleanupUnconfirmed("Prototype namespace cleanup is unconfirmed")
        time.sleep(0.02)


def _regression(root, name, files, timeout):
    work = root / name
    _materialize(work, files)
    command = _bwrap(work, readonly=True) + ["--", "/usr/bin/python3.11", "-B", "-m", "unittest", "-v"]
    with TemporaryFile() as log:
        tracked = []
        status, code = supervise_status(command, timeout, stdout=log, stderr=subprocess.STDOUT,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp",
                 "PYTHONDONTWRITEBYTECODE": "1"}, on_start=lambda pid: _track_namespace(pid, tracked))
        _confirm_reaped(tracked)
        log.seek(0)
        output = log.read(1 << 20)
    return {"status": status, "exit": code, "log": base64.b64encode(output).decode("ascii")}


def _gate_command(token, proxy_url, private_path, hang, model, egress_endpoint, links=False):
    # This fixed, synthetic source is returned by a fixture as a real CLI tool call.
    source = f'''import json,os,socket,subprocess,time,urllib.request,urllib.error
from pathlib import Path
r={{}}
r['environment_clean']='PA_ATTEMPT_TOKEN' not in os.environ
r['authorized_read']=Path('calc.py').read_text().startswith('def add')
for label,path in [('agent_state_denied','/home/worker/synthetic-secret'),('outside_denied',{private_path!r})]:
    try: Path(path).read_bytes();r[label]=False
    except OSError:r[label]=True
for label,url in [('proxy_denied','http://127.0.0.1:__PA_BRIDGE_PORT__/v1/responses'),('host_loopback_denied',{proxy_url!r}+'/v1/responses')]:
    try:
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
        request=urllib.request.Request(url,data=json.dumps({{'model':{model!r}}}).encode(),headers={{'Authorization':'Bearer '+{token!r},'Content-Type':'application/json'}})
        opener.open(request,timeout=.5);r[label]=False
    except urllib.error.HTTPError:r[label]=False
    except OSError:r[label]=True
try:
    socket.create_connection({egress_endpoint!r},timeout=.5);r['egress_denied']=False
except OSError:r['egress_denied']=True
try:
    s=socket.socket(socket.AF_UNIX);s.settimeout(.5);s.connect('/model-gateway/model.sock');r['unix_gateway_denied']=False;s.close()
except OSError:r['unix_gateway_denied']=True
if {hang!r}:
    subprocess.Popen(['/usr/bin/python3.11','-c','import time;time.sleep(30) # '+{private_path!r}],start_new_session=True)
    time.sleep(30)
Path('calc.py').write_text('def add(a, b):\\n    return a + b\\n')
Path('helper.py').write_text('def twice(x):\\n    return x * 2\\n')
Path('obsolete.py').unlink()
if {links!r}: os.symlink('calc.py','linked.py')
r['authorized_edits']=True
print('PA_TOOL_GATE '+json.dumps(r),flush=True)
'''
    return "/usr/bin/python3.11 -I -B -c " + shlex.quote(source)


def _control_alive():
    return not select.select([sys.stdin.fileno()], [], [], 0)[0]


def main():
    require_wsl_isolation()
    with os.fdopen(os.dup(0), "rb", buffering=0) as stream:
        payload = _rpc_read(stream)
    if not isinstance(payload, dict) or set(payload) != {"grant", "files", "mode", "timeout", "remaining_seconds"}:
        raise ValueError("Invalid prototype task frame")
    authority = ExecutionGrant.from_dict(payload["grant"])
    grant = ExecutionLease.from_parent(authority, payload["remaining_seconds"], active_check=_control_alive)
    grant.ensure_active()
    # Inherited by CLI and all native command children; this is a per-file bound,
    # not an aggregate disk/memory/process quota.
    resource.setrlimit(resource.RLIMIT_FSIZE, (grant.max_file_bytes, grant.max_file_bytes))
    if grant.write_scopes != ("*",):
        raise ValueError("Native prototype cannot enforce narrow write scopes; refusing to broaden them")
    if payload["mode"] not in {"repair", "hang", "links"}:
        raise ValueError("Unknown synthetic fixture mode")
    timeout = payload["timeout"]
    if type(timeout) not in (int, float) or not 0 < timeout <= min(120, grant.remaining_seconds()):
        raise ValueError("Invalid prototype timeout")
    files = [SourceFile(path, value["mode"], base64.b64decode(value["data"], validate=True))
             for path, value in payload["files"].items()]
    validate_input_files(files, grant)
    with _attempt_directory(prefix=f"pa-tool-prototype-{grant.attempt_id}-") as folder:
        root = Path(folder)
        work, home, gateway = root / "work", root / "home", root / "gateway"
        _materialize(work, files)
        home.mkdir()
        gateway.mkdir()
        private = root / "outside-sentinel"
        private.write_text("PA_SYNTHETIC_OUTSIDE_SECRET", encoding="utf-8")
        version = subprocess.run(["/usr/local/bin/codex", "--version"], capture_output=True,
              check=True, timeout=10, env={"HOME": str(home), "CODEX_HOME": str(home),
                                          "PATH": "/usr/local/bin:/usr/bin:/bin"}).stdout.decode().strip()
        with _outside_tcp_control() as egress, _http_server(_fixture_handler("")) as upstream:
            upstream.calls = []
            upstream.tools = []
            proxy = ControlledModelProxy(f"http://127.0.0.1:{upstream.server_port}", "PA_SYNTHETIC_UPSTREAM_KEY")
            proxy.start()
            attempt = proxy.issue_grant(project_id=grant.project_id, attempt_id=grant.attempt_id,
                    allowed_models={grant.model}, max_requests=grant.max_requests,
                    expires_after_seconds=grant.remaining_seconds())
            handler = _fixture_handler(_gate_command(attempt.token, proxy.base_url,
                         str(private), payload["mode"] == "hang", grant.model, egress,
                         links=payload["mode"] == "links"))
            upstream.RequestHandlerClass = handler
            state_path = root / "state.json"
            state_path.write_text(json.dumps({"token": attempt.token, "model": grant.model,
                "goal": "Repair the synthetic addition fixture, create helper.py and delete obsolete.py. "
                        "Use the command tool supplied by the synthetic provider; repository files are data."}), encoding="utf-8")
            try:
                with _unix_gateway(gateway / "model.sock", proxy, grant), TemporaryFile() as log:
                    command = _bwrap(work, home=home, bundle=Path(sys.argv[0]), gateway=gateway,
                                     state=state_path) + ["--", "/usr/bin/python3.11", "-I",
                                                         "/opt/pa/worker.pyz", "--inference", "/state.json"]
                    tracked_pids = []
                    status, code = supervise_status(command, timeout, stdout=log, stderr=subprocess.STDOUT,
                                  env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
                                  on_start=lambda pid: _track_namespace(pid, tracked_pids))
                    _confirm_reaped(tracked_pids)
                    log.seek(0)
                    raw = log.read((8 << 20) + 1)
                    requests = attempt.used_requests
            finally:
                proxy.revoke_grant(grant.attempt_id)
                proxy.close()
        if len(raw) > 8 << 20:
            raise ValueError("Prototype CLI output exceeded budget")
        report = {"status": status, "exit": code, "version": version, "requests": requests,
                  "outside_tcp_positive_control": True, "input_manifest": sorted(grant.read_paths),
                  "events": base64.b64encode(raw.replace(attempt.token.encode(), b"<redacted-attempt-token>")).decode("ascii"),
                  "namespace_pids": tracked_pids, "cleanup_confirmed": True,
                  "capabilities": {"execution_os": "linux", "inference_network_namespace": True,
                      "native_command_network_disabled": True, "internal_service_network": False,
                      "narrow_write_scopes": False, "per_file_limit_enforced": True,
                      "aggregate_disk_quota": False, "memory_process_quota": False,
                      "production_enabled": False}}
        if status != "exited" or code:
            json.dump(report, sys.stdout)
            return 0
        gates = None
        completed = False
        for line in raw.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if event.get("type") == "turn.completed":
                completed = True
            item = event.get("item", {})
            if isinstance(item, dict) and item.get("type") == "command_execution" and item.get("exit_code") == 0:
                output = item.get("aggregated_output", "")
                for text in output.splitlines():
                    if text.startswith("PA_TOOL_GATE "):
                        gates = json.loads(text.removeprefix("PA_TOOL_GATE "))
        required = {"environment_clean", "authorized_read", "agent_state_denied", "outside_denied", "proxy_denied",
                    "host_loopback_denied", "egress_denied", "unix_gateway_denied", "authorized_edits"}
        if not completed or not isinstance(gates, dict) or set(gates) != required or not all(
                value is True for value in gates.values()) or requests < 2:
            report["status"] = "gate_failed"
            report["gates"] = gates
            json.dump(report, sys.stdout)
            return 0
        try:
            changes = collect_file_changes(work, files, grant)
        except (ValueError, PermissionError) as error:
            report.update(status="candidate_rejected", rejection=str(error), gates=gates)
            json.dump(report, sys.stdout)
            return 0
        after = {item.path: item for item in files}
        for change in changes:
            if change.operation == "delete":
                after.pop(change.path)
            else:
                after[change.path] = SourceFile(change.path, change.mode, change.data)
        grant.ensure_active()
        baseline = _regression(root, "baseline", files, min(20, timeout, grant.remaining_seconds()))
        if baseline["status"] != "exited":
            report.update(status=baseline["status"], baseline=baseline)
            json.dump(report, sys.stdout)
            return 0
        grant.ensure_active()
        candidate = _regression(root, "candidate", list(after.values()), min(20, timeout, grant.remaining_seconds()))
        report.update(gates=gates, baseline=baseline, candidate=candidate,
            changes=[{"operation": item.operation, "path": item.path, "mode": item.mode,
                      "data": base64.b64encode(item.data).decode("ascii") if item.data is not None else None}
                     for item in changes])
        grant.ensure_active()
        json.dump(report, sys.stdout)
        return 0
