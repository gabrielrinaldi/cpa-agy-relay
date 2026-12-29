#!/usr/bin/env python3
"""Minimal CLIProxyAPI C-ABI and executor smoke test for a built plugin library."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import pathlib
import queue
import stat
import sys
import tempfile
import time


class Buffer(ctypes.Structure):
    _fields_ = [("ptr", ctypes.c_void_p), ("len", ctypes.c_size_t)]


Call = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_size_t,
    ctypes.POINTER(Buffer),
)
Free = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_size_t)
Shutdown = ctypes.CFUNCTYPE(None)


HostCall = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_size_t,
    ctypes.POINTER(Buffer),
)


class HostAPI(ctypes.Structure):
    _fields_ = [
        ("abi_version", ctypes.c_uint32),
        ("host_ctx", ctypes.c_void_p),
        ("call", HostCall),
        ("free_buffer", Free),
    ]


class PluginAPI(ctypes.Structure):
    _fields_ = [
        ("abi_version", ctypes.c_uint32),
        ("call", Call),
        ("free_buffer", Free),
        ("shutdown", Shutdown),
    ]


def make_mock_agy(root: pathlib.Path) -> pathlib.Path:
    path = root / "agy"
    path.write_text(r"""#!/usr/bin/env python3
import json
import pathlib
import sys
import time
import uuid

def emit(value):
    print(json.dumps(value), flush=True)

if sys.argv[1:] == ["--version"]:
    print("1.5.23")
    sys.exit(0)

if sys.argv[1] != "acp":
    assert sys.argv[1:] == ["usage", "--json"]
    if (pathlib.Path(__file__).parent / "fail-usage").exists():
        print("loadCodeAssist: EOF", file=sys.stderr)
        sys.exit(1)
    bucket = dict(id="mock-weekly", name="Weekly Limit Remaining", window="weekly",
                  remaining_fraction=0.5, reset_time="2099-01-01T00:00:00Z")
    group = dict(name="Mock Models", description="Models within this group: Mock Model", buckets=[bucket])
    emit(dict(status="SUCCESS", response="", command=dict(name="usage", data=dict(groups=[group]))))
    sys.exit(0)

models = [{"modelId": "mock-model-" + effort.lower(), "name": "Mock Model (" + effort + ")"}
          for effort in ["High", "XHigh"]]
live = set()
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    params = request["params"]
    sid = params.get("sessionId")
    result = {}
    if method == "initialize":
        load_only = (pathlib.Path(__file__).parent / "load-only").exists()
        capabilities = dict(loadSession=True) if load_only else dict(sessionCapabilities=dict(resume={}))
        version = "1.5.16" if (pathlib.Path.home() / "old-version").exists() else "1.5.23"
        capabilities["mcpCapabilities"] = dict(http=True)
        capabilities.setdefault("sessionCapabilities", {})["close"] = dict()
        result = dict(protocolVersion=1, agentInfo=dict(version=version), agentCapabilities=capabilities)
    elif method == "session/new":
        hold = pathlib.Path(__file__).parent / "hold"
        if hold.exists():
            hold.with_name("occupied").touch()
            for _ in range(1000):
                if not hold.exists():
                    break
                time.sleep(0.01)
        sid = str(uuid.uuid4())
        live.add(sid)
        result = dict(sessionId=sid, models=dict(availableModels=models), configOptions=[
            dict(id="model", category="model", options=[dict(value="mock-model", name="Mock Model")])])
        if (pathlib.Path(__file__).parent / "empty-catalog").exists():
            result = dict(sessionId=sid, configOptions=[dict(id="mode")])
    elif method in ("session/resume", "session/load"):
        assert method == ("session/load" if load_only else "session/resume")
        assert (pathlib.Path(__file__).parent / sid).is_file()
        if load_only:
            emit(dict(jsonrpc="2.0", method="session/update", params=dict(sessionId=sid, update=dict(
                sessionUpdate="agent_message_chunk", content=dict(type="text", text="replayed history")))))
        live.add(sid)
    elif method == "session/prompt":
        assert sid in live
        transcript = params["prompt"][0]["text"]
        assert transcript != "/usage"
        previous = pathlib.Path(__file__).parent / sid
        if "next turn" in transcript:
            assert previous.exists() and transcript == "next turn"
        previous.touch()
        if transcript != "next turn":
            for used in (0, 42, 31):
                emit(dict(jsonrpc="2.0", method="session/update", params=dict(sessionId=sid, update=dict(
                    sessionUpdate="usage_update", used=used, size=100))))
        emit(dict(jsonrpc="2.0", method="session/update", params=dict(sessionId=sid, update=dict(
            sessionUpdate="agent_message_chunk", content=dict(type="text", text="mock response")))))
        result = dict(stopReason="end_turn", usage=dict(inputTokens=8, cachedReadTokens=2,
                                                       outputTokens=3, thoughtTokens=1))
    elif method == "session/close":
        live.discard(sid)
    elif method == "session/cancel":
        continue
    else:
        assert method == "session/set_model", method
        if params["modelId"] == "absent-model":
            emit(dict(jsonrpc="2.0", id=request["id"], error=dict(code=-32602, message="Unknown model ID: absent-model")))
            continue
    emit(dict(jsonrpc="2.0", id=request["id"], result=result))
""")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} /path/to/plugin.so", file=sys.stderr)
        return 2

    path = pathlib.Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        os.environ.update(HOME=tmp, USERPROFILE=tmp, XDG_CONFIG_HOME=tmp, APPDATA=tmp)
        lib = ctypes.CDLL(str(path))
        expected_abi = os.environ.get("EXPECTED_ABI")
        if expected_abi:
            assert expected_abi in ("dual", "v1")
            assert hasattr(lib, "cliproxy_plugin_init_v2") == (expected_abi == "dual"), expected_abi
        lib.cliproxy_plugin_init.argtypes = [ctypes.c_void_p, ctypes.POINTER(PluginAPI)]
        lib.cliproxy_plugin_init.restype = ctypes.c_int

        events = queue.Queue()
        accepted = ctypes.create_string_buffer(b'{"ok":true}')
        rejected = ctypes.create_string_buffer(b'{"ok":false,"error":{"code":"closed","message":"stream closed"}}')

        @HostCall
        def receive(_ctx, method, request, length, response):
            event = json.loads(ctypes.string_at(request, length))
            events.put((method, event))
            fail = method == b"host.stream.emit" and event["stream_id"] == "reject"
            reply = rejected if fail else accepted
            response[0] = Buffer(ctypes.addressof(reply), len(reply.value))
            return int(fail)

        # The two reply buffers live for the duration of the test.
        host = HostAPI(1, None, receive, Free(lambda _ptr, _len: None))
        api = PluginAPI()
        rc = lib.cliproxy_plugin_init(ctypes.byref(host), ctypes.byref(api))
        if rc != 0 or api.abi_version != 1:
            raise RuntimeError(f"plugin init failed: rc={rc}, abi={api.abi_version}")

        # A second init of the same mapped image must not steal active callbacks.
        other = PluginAPI()
        assert lib.cliproxy_plugin_init(ctypes.byref(host), ctypes.byref(other)) != 0

        def call(method: str, payload: dict) -> tuple[int, dict]:
            raw = json.dumps(payload).encode()
            array = (ctypes.c_uint8 * len(raw)).from_buffer_copy(raw) if raw else None
            out = Buffer()
            call_rc = api.call(method.encode(), array, len(raw), ctypes.byref(out))
            data = ctypes.string_at(out.ptr, out.len) if out.ptr else b""
            if out.ptr:
                api.free_buffer(out.ptr, out.len)
            return call_rc, json.loads(data)

        mock_agy = make_mock_agy(root)
        data_dir = root / "runtime"
        config = f'binary_path: "{mock_agy}"\ndata_dir: "{data_dir}"\nrequest_timeout: 30m\n'.encode()
        rc, registration = call(
            "plugin.register",
            {
                "config_yaml": base64.b64encode(config).decode(),
                "schema_version": 6,
            },
        )
        if rc != 0 or not registration.get("ok"):
            raise RuntimeError(f"registration failed: {registration}")
        result = registration["result"]
        assert result["schema_version"] == 6
        expected_version = os.environ.get("EXPECTED_PLUGIN_VERSION")
        if expected_version is not None:
            actual_version = result["metadata"]["Version"]
            if actual_version != expected_version:
                raise RuntimeError(
                    f"plugin version mismatch: expected {expected_version!r}, got {actual_version!r}"
                )
        assert result["capabilities"]["executor_model_scope"] == "oauth"
        for key in ("executor_input_formats", "executor_output_formats"):
            assert result["capabilities"][key] == ["responses", "codex"]
        fields = {f["Name"]: f for f in result["metadata"]["ConfigFields"]}
        assert result["metadata"]["Name"] == "AgyRelay"
        logo_type, logo_data = result["metadata"]["Logo"].split(",", 1)
        assert logo_type == "data:image/svg+xml;base64"
        logo_path = pathlib.Path(__file__).resolve().parents[1] / "internal/plugin/assets/agy-relay.svg"
        assert base64.b64decode(logo_data, validate=True) == logo_path.read_bytes()
        assert "mode" not in fields
        assert fields["max_prompt_action"]["Default"] == "split"
        assert fields["request_timeout"]["Default"] == "30m"
        assert fields["use_cpa_proxy"]["Type"] == "boolean"
        assert fields["use_cpa_proxy"]["Default"] is False
        assert fields["data_dir"]["Default"] == ""
        assert fields["mcp_batch"]["Default"] is False
        assert fields["mcp_result_timeout"]["Default"] == "5m"
        assert fields["acp_max_processes"]["Default"] == 1
        assert fields["acp_recycle_after_sessions"]["Default"] == 64
        assert fields["acp_idle_timeout"]["Default"] == "5m"
        assert fields["acp_process_wait_timeout"]["Default"] == "5s"
        assert fields["mcp_max_concurrent"]["Default"] == 4
        assert fields["mcp_max_concurrent_per_account"]["Default"] == 0
        assert fields["acp_tool_transport"]["Default"] == "mcp"
        assert fields["acp_tool_transport"]["EnumValues"] == ["mcp", "prompt"]
        for name, field in fields.items():
            default = field["Default"]
            label = str(default).lower() if isinstance(default, bool) else str(default)
            assert field["Description"].startswith(f"Defaults to {label or 'empty'}. "), name
        if fields["reasoning_effort"]["Type"] != "enum" or fields["reasoning_effort"]["EnumValues"] != ["low", "medium", "high", "xhigh", "max"] or fields["binary_path"]["Default"] != "agy":
            raise RuntimeError(f"unexpected config field metadata: {fields}")

        if result["capabilities"].get("model_router"):
            raise RuntimeError("model_router must stay off: models are registered per agy auth")

        for method in ("executor.identifier", "auth.identifier", "quota.identifier"):
            rc, identifier = call(method, {})
            assert rc == 0 and identifier["result"]["identifier"] == "agy-relay", (method, identifier)

        rc, model_response = call("model.register", {})
        if rc != 0 or not model_response.get("ok"):
            raise RuntimeError(f"model registration failed: {model_response}")
        model_ids = [m["ID"] for m in model_response["result"]["Models"]]
        if model_ids != ["agy-relay/default"]:
            raise RuntimeError(f"expected default model: {model_ids}")

        rc, auth_models = call("model.for_auth", {"Metadata": {"home": tmp}})
        if rc != 0 or not auth_models.get("ok"):
            raise RuntimeError(f"model.for_auth failed: {auth_models}")
        auth_model_by_id = {m["ID"]: m for m in auth_models["result"]["Models"]}
        if "agy-relay/mock-model-high" not in auth_model_by_id or "agy-relay/mock-model-xhigh" not in auth_model_by_id or "agy-relay/mock-model" not in auth_model_by_id:
            raise RuntimeError(f"expected discovered models: {list(auth_model_by_id)}")
        if auth_model_by_id["agy-relay/mock-model-high"]["Name"] != "agy-relay/mock-model-high" or auth_model_by_id["agy-relay/mock-model-high"]["DisplayName"] != "Mock Model (High)":
            raise RuntimeError(f"unexpected Name/DisplayName: {auth_model_by_id['agy-relay/mock-model-high']}")
        model_ids = list(auth_model_by_id)

        rc, route = call("model.route", {"RequestedModel": "agy-relay/mock-model(high)"})
        if rc != 0 or route["result"]["Handled"]:
            raise RuntimeError(f"model.route must not handle under oauth scope: {route}")

        response_request = {
            "model": "agy-relay/mock-model-high",
            "input": [{"role": "user", "content": "hello"}],
            "reasoning": {"effort": "high"},
        }
        rc, execution = call(
            "executor.execute",
            {
                "Model": "agy-relay/mock-model-high",
                "Payload": base64.b64encode(json.dumps(response_request).encode()).decode(),
            },
        )
        if rc != 0 or not execution.get("ok"):
            raise RuntimeError(f"executor failed: {execution}")
        openai_payload = json.loads(base64.b64decode(execution["result"]["Payload"]))
        content = openai_payload["output"][0]["content"][0]["text"]
        if content != "mock response":
            raise RuntimeError(f"unexpected assistant content: {content!r}")
        if openai_payload["usage"]["total_tokens"] != 13:
            raise RuntimeError(f"unexpected usage: {openai_payload['usage']}")
        assert "usage_measurements" not in openai_payload
        assert openai_payload["agy_context"] == {"used": 31, "size": 100}
        metrics = {m["name"]: m["value"] for m in execution["result"]["usage_measurements"]}
        assert metrics["acp.prompt_parts"] == 1 and metrics["acp.seed_ms"] == 0, metrics
        conversation_id = openai_payload.get("conversation_id", "")
        if not conversation_id.startswith("agy.v1."):
            raise RuntimeError(f"expected conversation_id in payload: {openai_payload}")

        # CPA's codex translators read a terminal event on non-streaming calls.
        rc, translated = call("executor.execute", {
            "Format": "codex", "SourceFormat": "codex", "Model": response_request["model"],
            "Payload": base64.b64encode(json.dumps(response_request).encode()).decode(),
        })
        assert rc == 0 and translated.get("ok"), translated
        event = json.loads(base64.b64decode(translated["result"]["Payload"]))
        assert event["type"] == "response.completed" and event["response"]["object"] == "response"
        assert event["response"]["output"] == [dict(openai_payload["output"][0], id=event["response"]["output"][0]["id"])]

        # CPA can finalize usage as soon as it receives the terminal event.
        def run_stream(stream_id, request):
            rc, stream = call("executor.execute_stream", {
                "Model": request["model"],
                "Payload": base64.b64encode(json.dumps(dict(request, stream=True)).encode()).decode(),
                "stream_id": stream_id,
            })
            assert rc == 0 and stream["result"]["headers"]["Content-Type"] == ["text/event-stream"], stream
            frames = []
            measurements = None
            while True:
                method, event = events.get(timeout=10)
                assert event["stream_id"] == stream_id, event
                if method == b"host.stream.close":
                    if stream_id == "reject":
                        assert len(frames) == 1 and frames[0]["type"] == "response.created" and measurements is None
                        assert event["error_detail"]["message"] == "closed: stream closed", event
                        return
                    assert not event.get("error") and "usage_measurements" not in event, event
                    assert measurements and frames[-1]["type"] == "response.completed"
                    assert frames[-1]["response"]["usage"] == openai_payload["usage"]
                    return frames, measurements
                assert method == b"host.stream.emit", method
                assert measurements is None, "unexpected frame after response.completed"
                frame = base64.b64decode(event["payload"])
                assert b"usage_measurements" not in frame and b"acp.prompt_" not in frame
                frames.append(json.loads(frame.split(b"data: ", 1)[1]))
                if frames[-1]["type"] == "response.completed":
                    measurements = event.get("usage_measurements")
                    assert measurements, "terminal callback missing usage measurements"
                else:
                    assert "usage_measurements" not in event, event

        frames, measurements = run_stream("accept", response_request)
        assert frames[-1]["response"]["agy_context"] == openai_payload["agy_context"]
        assert measurements == execution["result"]["usage_measurements"]
        assert [e["sequence_number"] for e in frames] == list(range(len(frames))), frames
        assert frames[0]["type"] == "response.created"
        assert "".join(e["delta"] for e in frames if e["type"] == "response.output_text.delta") == content
        assert frames[-1]["response"]["output"][0]["content"][0]["text"] == content
        run_stream("reject", response_request)

        # Prefix metrics stay in the host envelope, even on a pre-stream failure.
        long_input = "x" * (120 * 1024)
        long_req = dict(Model=response_request["model"], Payload=base64.b64encode(
            json.dumps(dict(response_request, input=long_input)).encode()).decode())
        rc, seeded = call("executor.execute", long_req)
        assert rc == 0 and seeded["ok"], seeded
        metrics = {m["name"]: m["value"] for m in seeded["result"]["usage_measurements"]}
        assert metrics["acp.prompt_parts"] == 2 and metrics["acp.prompt_bytes"] > len(long_input), metrics
        assert metrics["acp.seed_ms"] >= 150 and metrics["acp.seed_failures"] == 0, metrics
        assert json.loads(base64.b64decode(seeded["result"]["Payload"]))["usage"] == openai_payload["usage"]
        _, measurements = run_stream("seeded", dict(response_request, input=long_input))
        streamed = {m["name"]: m["value"] for m in measurements}
        assert streamed["acp.prompt_parts"] == 2 and streamed["acp.prompt_bytes"] == metrics["acp.prompt_bytes"]
        assert streamed["acp.seed_ms"] >= 150 and streamed["acp.seed_failures"] == 0, streamed
        old_home = root / "old-agent"
        old_home.mkdir()
        (old_home / "old-version").touch()
        rc, _ = call("executor.execute_stream", dict(long_req, stream_id="old", AuthMetadata=dict(home=str(old_home))))
        assert rc == 0
        method, event = events.get(timeout=10)
        assert method == b"host.stream.close" and event["stream_id"] == "old", event
        assert event["error_detail"]["http_status"] == 413 and event["error_detail"]["code"] == "request_scoped", event
        metrics = {m["name"]: m["value"] for m in event["usage_measurements"]}
        assert metrics["acp.seed_failures"] == 1 and metrics["acp.prompt_parts"] == metrics["acp.prompt_bytes"] == 0, metrics

        # CPA uses the first host callback and the structured retry hint to schedule a failed stream.
        for model, status in [("absent-model", 404), ("mock-model-high", 503)]:
            if status == 503:
                (root / "empty-catalog").touch()
            probe = dict(model="agy-relay/" + model, input="hello", stream=True,
                         tools=[dict(type="function", name="lookup", parameters=dict(type="object"))])
            rc, stream = call("executor.execute_stream", {
                "Model": probe["model"], "Format": "codex", "SourceFormat": "codex",
                "Payload": base64.b64encode(json.dumps(probe).encode()).decode(), "stream_id": model,
            })
            assert rc == 0, stream
            method, event = events.get(timeout=10)
            assert method == b"host.stream.close" and event["stream_id"] == model, event
            detail = event["error_detail"]
            assert detail["http_status"] == status, detail
            if status == 503:
                assert detail["code"] == "agy_model_discovery_failed" and detail["retryable"], detail
                assert detail["retry_after_seconds"] == 5, detail
                (root / "empty-catalog").unlink()
            else:
                assert detail["code"] == "model_not_found" and not detail.get("retryable"), detail

        # Hold a native setup before its first frame. Both executor paths must
        # signal local capacity without cooling the credential or rotating it.
        limited = config + b"mcp_max_concurrent: 2\nmcp_max_concurrent_per_account: 1\n"
        assert call("plugin.reconfigure", {"config_yaml": base64.b64encode(limited).decode()})[0] == 0
        hold = root / "hold"
        hold.touch()
        model = "agy-relay/absent-model"
        wire = base64.b64encode(json.dumps(dict(probe, model=model)).encode()).decode()
        busy_req = dict(Model=model, Payload=wire, AuthID="one", AuthMetadata=dict(home=str(root)))
        rc, _ = call("executor.execute_stream", dict(busy_req, stream_id="occupied"))
        assert rc == 0
        try:
            for _ in range(500):
                if (root / "occupied").exists():
                    break
                time.sleep(0.01)
            assert (root / "occupied").exists()
            rc, hints = call("request.intercept_before", dict(Body=wire))
            assert rc == 0
            home = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
            candidates = [dict(ID=i, Provider="agy-relay", Attributes=dict(agy_session_home=h))
                          for i, h in [("one", home), ("alias", home), ("free", "other-home")]]
            rc, decision = call("scheduler.pick", dict(Provider="agy-relay", Options=hints["result"], Candidates=candidates))
            assert rc == 0 and not decision["result"]["Handled"]
            assert decision["result"]["ExcludeCandidates"] == ["one", "alias"], decision
            rc, full = call("scheduler.pick", dict(Provider="agy-relay", Options=hints["result"], Candidates=candidates[:2]))
            assert rc == 0 and full["result"] == {"Handled": False}, full
            bound = {"Headers": {**hints["result"]["Headers"], "X-Agy-Conversation-Id": [conversation_id]}}
            rc, pick = call("scheduler.pick", dict(Provider="agy-relay", Options=bound, Candidates=candidates))
            assert rc == 0 and pick["result"]["AuthID"] in ("one", "alias"), pick
            bound["Headers"]["X-Agy-Continue-On-Another-Account"] = ["true"]
            rc, pick = call("scheduler.pick", dict(Provider="agy-relay", Options=bound, Candidates=candidates))
            assert rc == 0 and pick["result"]["AuthID"] == "free", pick
            # Unrelated providers and ordinary text cannot opt into this scheduling hint.
            for other_model, body in [("codex/another", wire), (model, base64.b64encode(b'{"input":"hi"}').decode())]:
                rc, clean = call("request.intercept_before", dict(Model=other_model, Body=body, Headers=hints["result"]["Headers"]))
                assert rc == 0 and clean["result"] == {"ClearHeaders": ["X-Agy-Relay-Mcp-New"]}, clean
            rc, refused = call("executor.execute", dict(busy_req, AuthID="alias"))
            assert not refused["ok"], refused
            rc, _ = call("executor.execute_stream", dict(busy_req, stream_id="busy"))
            assert rc == 0
            method, event = events.get(timeout=5)
            assert method == b"host.stream.close" and event["stream_id"] == "busy", event
            assert event["error_detail"] == refused["error"]
            detail = refused["error"]
            assert detail["code"] == "request_scoped" and detail["http_status"] == 503, detail
            assert "mcp_busy" in detail["message"] and not detail.get("retryable"), detail

            # Reducing the global limit leaves the running worker intact.
            tighter = config + b"mcp_max_concurrent: 1\n"
            assert call("plugin.reconfigure", {"config_yaml": base64.b64encode(tighter).decode()})[0] == 0
            other = dict(busy_req, AuthID="free", AuthMetadata=dict(home=str(old_home)))
            rc, full = call("executor.execute", other)
            assert not full["ok"] and full["error"]["code"] == "request_scoped", full
            assert full["error"]["http_status"] == 503 and not full["error"].get("retryable"), full
        finally:
            hold.unlink()
        method, event = events.get(timeout=10)
        assert method == b"host.stream.close" and event["stream_id"] == "occupied"
        assert event["error_detail"]["code"] == "model_not_found", event
        rc, after = call("executor.execute", other)
        assert not after["ok"] and after["error"]["code"] == "model_not_found", after
        assert call("plugin.reconfigure", {"config_yaml": base64.b64encode(config).decode()})[0] == 0

        # Retire the resident and resume with each capability supported by the official CLI.
        response_request["conversation_id"] = conversation_id
        response_request["input"] += [
            {"role": "assistant", "content": "mock response"},
            {"role": "user", "content": "next turn"},
        ]
        for load_only in (False, True):
            if load_only:
                (root / "load-only").touch()
            rc, changed = call("plugin.reconfigure", {
                "schema_version": 6,
                "config_yaml": base64.b64encode(config if load_only else config + b"sandbox: true\n").decode(),
            })
            assert rc == 0 and changed.get("ok"), changed
            rc, execution = call("executor.execute", {
                "Model": response_request["model"], "Payload": base64.b64encode(json.dumps(response_request).encode()).decode(),
            })
            assert rc == 0 and execution.get("ok"), execution
            resumed = json.loads(base64.b64decode(execution["result"]["Payload"]))
            assert resumed["conversation_id"] == conversation_id, resumed
            assert "agy_context" not in resumed, resumed
            assert resumed["output"][0]["content"][0]["text"] == "mock response", resumed

        # A client prompt must never be expanded as an agy slash command.
        slash_request = {"model": "agy-relay/mock-model-high", "input": [{"role": "user", "content": "/usage"}]}
        rc, execution = call(
            "executor.execute",
            {"Model": "agy-relay/mock-model-high", "Payload": base64.b64encode(json.dumps(slash_request).encode()).decode()},
        )
        if rc != 0 or not execution.get("ok"):
            raise RuntimeError(f"slash-command executor call failed: {execution}")
        slash_payload = json.loads(base64.b64decode(execution["result"]["Payload"]))
        if slash_payload["output"][0]["content"][0]["text"] != "mock response":
            raise RuntimeError(f"client prompt was run as a slash command: {slash_payload}")

        # Client payload faults must not cool down the agy credential.
        bad_request = {"model": "agy-relay/mock-model-high", "input": []}
        rc, execution = call(
            "executor.execute",
            {"Model": "agy-relay/mock-model-high", "Payload": base64.b64encode(json.dumps(bad_request).encode()).decode()},
        )
        if rc == 0 or execution["error"]["code"] != "request_scoped" or execution["error"]["http_status"] != 400:
            raise RuntimeError(f"expected request_scoped 400: {execution}")

        rc, management = call("management.register", {})
        routes = management.get("result", {}).get("routes", [])
        assert rc == 0 and {
            ("GET", "/agy-relay/accounts"), ("GET", "/agy-relay/limits"), ("GET", "/agy-relay/proxy"),
            ("GET", "/agy-relay/runtime"), ("POST", "/agy-relay/runtime"),
        }.issubset({(r["Method"], r["Path"]) for r in routes}), management
        rc, page = call("management.handle", {"Method": "GET", "Path": "/v0/resource/plugins/cpa-agy-relay/accounts"})
        assert rc == 0 and page["result"]["StatusCode"] == 200
        html = base64.b64decode(page["result"]["Body"])
        assert b"/v8/management" in html and b"/v0/management" not in html
        # CPA normalizes v8 plugin-routes to this internal path before management.handle.
        runtime_path = "/v0/management/agy-relay/runtime"
        rc, runtime = call("management.handle", {"Method": "GET", "Path": runtime_path})
        assert rc == 0 and runtime["result"]["StatusCode"] == 200
        status = json.loads(base64.b64decode(runtime["result"]["Body"]))
        assert status["plugin_abi"] == 1 and status["plugin_schema"] == 6, status
        assert status["data_dir"] == str(data_dir) and status["source"] == "configured", status
        assert status["version"] == "1.5.23" and not status["running"], status
        for body, expected in [({"action": "install"}, 409), ({"action": "check", "url": "http://example.invalid"}, 400)]:
            rc, response = call("management.handle", {"Method": "POST", "Path": runtime_path,
                "Body": base64.b64encode(json.dumps(body).encode()).decode()})
            assert rc == 0 and response["result"]["StatusCode"] == expected, response
        rc, limits = call("management.handle", {"Method": "GET", "Path": "/v0/management/agy-relay/limits"})
        if rc != 0 or not limits.get("ok") or limits["result"]["StatusCode"] != 200:
            raise RuntimeError(f"limits route failed: {limits}")
        report = json.loads(base64.b64decode(limits["result"]["Body"]))
        if report["groups"][0]["buckets"][0]["remaining_fraction"] != 0.5:
            raise RuntimeError(f"unexpected limits report: {report}")

        quota_request = {"auth_index": "", "auth_id": "", "provider": "agy-relay"}
        rc, quota = call("quota.fetch", quota_request)
        if rc != 0 or not quota.get("ok") or quota["result"]["groups"][0]["displayName"] != "Mock Models":
            raise RuntimeError(f"quota.fetch failed: {quota}")
        failure = root / "fail-usage"
        failure.touch()
        rc, quota = call("quota.fetch", quota_request)
        if rc == 0 or quota.get("ok") or not quota.get("error") or "result" in quota:
            raise RuntimeError(f"quota.fetch hid a failed refresh: {quota}")
        failure.unlink()
        rc, quota = call("quota.fetch", quota_request)
        if rc != 0 or not quota.get("ok") or not quota["result"]["groups"]:
            raise RuntimeError(f"quota.fetch did not recover on retry: {quota}")

        rc, _ = call("plugin.quiesce", {})
        assert rc == 0
        rc, _ = call("plugin.reconfigure", {"config_yaml": base64.b64encode(config).decode(), "schema_version": 6})
        assert rc == 0
        resumed_frames, _ = run_stream("after-reconfigure", response_request)
        assert "agy_context" not in resumed_frames[-1]["response"]
        rc, _ = call("plugin.shutdown", {})
        assert rc == 0
        api.shutdown()
    print(f"ABI v1 smoke test passed: {result['metadata']['Name']} ({', '.join(model_ids)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
