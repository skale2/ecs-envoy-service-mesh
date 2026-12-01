"""execute picks the task a command runs on, and says which one it was."""
import copy
import io
import json
import os
import sys
import types

import pytest

for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL",
            "LOAD_TEMPLATE_URL", "DEMO_IMAGE", "LOAD_IMAGE", "REGISTRY_TABLE", "CLUSTER", "MESH_DOMAIN",
            "COMMAND_OUTPUT_BUCKET", "COMMAND_OUTPUT_PREFIX"):
    os.environ.setdefault(var, "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service-api"))
import handler  # noqa: E402

FIRST, SECOND, STOPPED, OTHER = "0b4bd93cceac4df3901e47bea90a228b", "37bd0cbe871b4cb7aa77df1f10fea099", \
    "56f98b8dd8f94eb9b984ab977c640019", "d5361d16d32744558e3c4f5b17369f99"


def task(task_id, ip, az, service="envoy-b", status="RUNNING", app_id="a7286", last=None):
    """The fields describe_tasks returns that execute reads."""
    return {
        "taskArn": f"arn:aws:ecs:us-west-2:123456789012:task/demo-envoy-mesh/{task_id}",
        "group": f"service:service-{service}",
        "lastStatus": last or status, "desiredStatus": status,
        "availabilityZone": az,
        "containerInstanceArn": "arn:aws:ecs:us-west-2:123456789012:container-instance/ci",
        "attachments": [{"type": "ElasticNetworkInterface", "details": [
            {"name": "subnetId", "value": "subnet-1"},
            {"name": "privateIPv4Address", "value": ip},
        ]}],
        "containers": [{"name": "envoy", "runtimeId": "556b6"}, {"name": "app", "runtimeId": app_id}],
    }


class FakeEcs:
    exceptions = types.SimpleNamespace(ServiceNotFoundException=type("ServiceNotFound", (Exception,), {}))

    def __init__(self, *tasks):
        self.tasks = {t["taskArn"].rsplit("/", 1)[1]: t for t in tasks}

    def list_tasks(self, cluster, serviceName, desiredStatus):
        return {"taskArns": [t["taskArn"] for t in self.tasks.values()
                             if t["group"] == f"service:{serviceName}" and t["desiredStatus"] == desiredStatus]}

    def describe_tasks(self, cluster, tasks):
        assert all(handler.TASK_ID_RE.match(t.rsplit("/", 1)[-1]) for t in tasks)
        # Copies, as the real API returns: a cached task doesn't change with ECS.
        return {"tasks": [copy.deepcopy(self.tasks[t.rsplit("/", 1)[-1]]) for t in tasks
                          if t.rsplit("/", 1)[-1] in self.tasks]}

    def describe_container_instances(self, cluster, containerInstances):
        return {"containerInstances": [{"ec2InstanceId": "i-1"}]}


@pytest.fixture(autouse=True)
def ecs(monkeypatch):
    fake = FakeEcs(task(FIRST, "10.0.44.47", "us-west-2b"), task(SECOND, "10.0.23.115", "us-west-2a"),
                   task(STOPPED, "10.0.28.95", "us-west-2a", status="STOPPED"),
                   task(OTHER, "10.0.38.205", "us-west-2b", service="envoy-a"))
    monkeypatch.setattr(handler, "ecs", fake)
    monkeypatch.setattr(handler, "_tasks", {})
    monkeypatch.setattr(handler, "_instances", {})
    return fake


def test_without_a_task_the_service_s_first_running_task():
    picked, error = handler._pick_task("envoy-b", None)
    assert error is None and picked["taskArn"].endswith(FIRST)


PENDING = "1a2b3c4d5e6f40718293a4b5c6d7e8f9"


def test_a_task_ecs_has_placed_but_not_started_is_passed_over(ecs):
    ecs.tasks = {PENDING: task(PENDING, "10.0.44.9", "us-west-2b", last="PENDING"), **ecs.tasks}  # listed first
    picked, error = handler._pick_task("envoy-b", None)
    assert error is None and picked["taskArn"].endswith(FIRST)


def test_with_every_task_still_starting_it_is_a_409_in_words(ecs):
    ecs.tasks = {PENDING: task(PENDING, "10.0.44.9", "us-west-2b", last="PENDING")}
    picked, error = handler._pick_task("envoy-b", None)
    assert picked is None and error["statusCode"] == 409
    assert json.loads(error["body"])["error"] == ("no task of service 'envoy-b' is running yet; "
                                                  "try again in a few seconds")


def test_opening_and_going_on_use_the_same_test(ecs, monkeypatch):
    """A session opens on the task the unpinned pick returns, then pins it:
    both must agree on which tasks a command can run on."""
    seen = []
    real = handler._runnable
    monkeypatch.setattr(handler, "_runnable", lambda t, name: seen.append(t["taskArn"][-32:]) or real(t, name))
    ecs.tasks = {PENDING: task(PENDING, "10.0.44.9", "us-west-2b", last="PENDING"), **ecs.tasks}
    opened, _ = handler._pick_task("envoy-b", None)
    pinned, error = handler._pick_task("envoy-b", opened["taskArn"][-32:])
    assert error is None and pinned["taskArn"] == opened["taskArn"] and seen == [PENDING, FIRST, FIRST]
    assert handler._pick_task("envoy-b", PENDING)[1]["statusCode"] == 404


def test_a_named_task_is_exactly_that_task():
    picked, error = handler._pick_task("envoy-b", SECOND)
    assert error is None and picked["taskArn"].endswith(SECOND)


@pytest.mark.parametrize("task_id", [STOPPED, OTHER, "f" * 32, "not-a-task-id", ""])
def test_a_task_that_is_not_a_running_task_of_the_service_is_a_404(task_id):
    picked, error = handler._pick_task("envoy-b", task_id)
    assert picked is None and error["statusCode"] == 404


def test_a_task_that_is_not_a_string_is_a_400():
    with pytest.raises(handler.BadRequest):
        handler._pick_task("envoy-b", 42)


def test_every_response_says_which_task_ran_the_command(monkeypatch):
    sent = {}
    monkeypatch.setattr(handler.time, "sleep", lambda s: None)
    monkeypatch.setattr(handler.ssm, "send_command",
                        lambda **kw: sent.update(kw) or {"Command": {"CommandId": "c"}})
    monkeypatch.setattr(handler.ssm, "get_command_invocation", lambda **kw: {
        "Status": "Failed", "ResponseCode": 1, "StandardOutputContent": "", "StandardErrorContent": "no"})
    resp = handler.execute_command("envoy-b", "hostname", SECOND)
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 200
    assert body == {"service": "envoy-b", "status": "Failed", "exitCode": 1, "stdout": "", "stderr": "no",
                    "task": {"id": SECOND, "ip": "10.0.23.115", "az": "us-west-2a"}}
    assert sent["Parameters"]["commands"] == ["docker exec a7286 sh -c 'hostname'"]


def test_a_named_task_whose_app_is_not_ready_is_a_409(ecs):
    ecs.tasks[SECOND]["containers"][1]["runtimeId"] = None
    assert handler.execute_command("envoy-b", "hostname", SECOND)["statusCode"] == 409


@pytest.fixture
def ssm(monkeypatch):
    calls = {"send": [], "get": [], "sleeps": []}
    answers = []
    monkeypatch.setattr(handler.time, "sleep", lambda s: calls["sleeps"].append(s))
    monkeypatch.setattr(handler.ssm, "send_command",
                        lambda **kw: calls["send"].append(kw) or {"Command": {"CommandId": "c"}})

    def get(**kw):
        calls["get"].append(kw)
        answer = answers.pop(0) if answers else {"Status": "Success", "ResponseCode": 0,
                                                 "StandardOutputContent": "ok", "StandardErrorContent": ""}
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(handler.ssm, "get_command_invocation", get)
    return types.SimpleNamespace(calls=calls, answers=answers)


def counting(ecs):
    seen = {"describe_tasks": 0, "describe_container_instances": 0}
    for op in seen:
        real = getattr(ecs, op)

        def wrapped(*a, _op=op, _real=real, **kw):
            seen[_op] += 1
            return _real(*a, **kw)
        setattr(ecs, op, wrapped)
    return seen


def test_a_pinned_session_looks_its_task_and_host_up_once(ecs, ssm):
    seen = counting(ecs)
    for _ in range(3):
        assert handler.execute_command("envoy-b", "hostname", SECOND)["statusCode"] == 200
    assert seen == {"describe_tasks": 1, "describe_container_instances": 1}


def test_the_first_look_is_soon_and_the_gaps_widen(ecs, ssm):
    running = {"Status": "InProgress"}
    ssm.answers.extend([running] * 6)
    handler.execute_command("envoy-b", "hostname", SECOND)
    assert ssm.calls["sleeps"] == [0.45, 0.15, 0.15, 0.15, 0.15, 0.2, 0.2]


def test_a_throttled_poll_backs_off_and_carries_on(ecs, ssm):
    from botocore.exceptions import ClientError
    ssm.answers.append(ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
                                   "GetCommandInvocation"))
    body = json.loads(handler.execute_command("envoy-b", "hostname", SECOND)["body"])
    assert body["status"] == "Success" and ssm.calls["sleeps"][:3] == [0.45, 1, 0.15]


def test_a_task_gone_since_it_was_cached_is_looked_up_afresh(ecs, ssm):
    gone = {"Status": "Failed", "ResponseCode": 1, "StandardOutputContent": "",
            "StandardErrorContent": "Error response from daemon: No such container: a7286"}
    handler.execute_command("envoy-b", "hostname", SECOND)
    ecs.tasks[SECOND]["lastStatus"] = ecs.tasks[SECOND]["desiredStatus"] = "STOPPED"
    ssm.answers.append(gone)
    assert handler.execute_command("envoy-b", "hostname", SECOND)["statusCode"] == 404
    assert SECOND not in handler._tasks

    seen = counting(ecs)
    handler.execute_command("envoy-b", "hostname")
    ssm.answers.append(gone)
    assert handler.execute_command("envoy-b", "hostname")["statusCode"] == 200  # retried once, fresh
    assert seen["describe_tasks"] == 2


def test_task_counts_come_from_side_by_side_batches(monkeypatch):
    names = [f"s{i}" for i in range(23)]
    asked = []

    class Ecs:
        def describe_services(self, cluster, services):
            asked.append(len(services))
            return {"services": [{"serviceName": n, "desiredCount": 2, "runningCount": 1} for n in services]}
    monkeypatch.setattr(handler, "ecs", Ecs())
    counts = handler._task_counts(names)
    assert sorted(asked) == [3, 10, 10] and counts["s22"] == {"desired": 2, "running": 1} and len(counts) == 23


def test_a_pinned_task_stopped_since_it_was_cached_is_a_404(ecs, ssm):
    handler.execute_command("envoy-b", "hostname", SECOND)
    ecs.tasks[SECOND]["lastStatus"] = ecs.tasks[SECOND]["desiredStatus"] = "STOPPED"
    # What docker says of a stopped container ECS hasn't cleaned up yet (3 h by default).
    ssm.answers.append({"Status": "Failed", "ResponseCode": 1, "StandardOutputContent": "",
                        "StandardErrorContent": "Error response from daemon: Container a7286 is not running"})
    assert handler.execute_command("envoy-b", "hostname", SECOND)["statusCode"] == 404
    assert SECOND not in handler._tasks


def test_a_command_that_itself_says_not_running_is_not_run_twice(ecs, ssm):
    ssm.answers.append({"Status": "Failed", "ResponseCode": 3, "StandardOutputContent": "",
                        "StandardErrorContent": "nginx is not running\n"})
    resp = handler.execute_command("envoy-b", "service nginx status")
    assert resp["statusCode"] == 200 and len(ssm.calls["send"]) == 1


# --------------------------------------------------------------------------- output longer than SSM returns

class FakeS3:
    """GetObject with a Range, on one object, or one error."""

    def __init__(self, body=b"", error=None):
        self.body, self.error, self.calls = body, error, []

    def get_object(self, Bucket, Key, Range):
        self.calls.append((Bucket, Key, Range))
        if self.error:
            raise self.error
        first, last = (int(n) for n in Range[len("bytes="):].split("-"))
        return {"Body": io.BytesIO(self.body[first:last + 1])}


def run(monkeypatch, ssm, s3, stdout):
    monkeypatch.setattr(handler, "s3", s3)
    ssm.answers.append({"Status": "Success", "ResponseCode": 0, "StandardOutputContent": stdout,
                        "StandardErrorContent": "", "CommandId": "c", "InstanceId": "i-1"})
    return json.loads(handler.execute_command("envoy-b", "curl -s localhost:9901/config_dump", SECOND)["body"])


WHOLE = b'{"configs": [' + b'{"x": "' + b"y" * 60000 + b'"}]}'
CUT = WHOLE[:23979].decode() + "\n--output truncated--"


def test_a_cut_output_is_read_whole_from_the_command_output_bucket(monkeypatch, ssm):
    s3 = FakeS3(WHOLE)
    body = run(monkeypatch, ssm, s3, CUT)
    assert body["stdout"] == WHOLE.decode()
    assert s3.calls == [("test", "test/c/i-1/awsrunShellScript/0.awsrunShellScript/stdout", "bytes=0-1048576")]
    sent = ssm.calls["send"][0]
    assert (sent["OutputS3BucketName"], sent["OutputS3KeyPrefix"]) == ("test", "test")


def test_a_short_output_comes_from_ssm_alone(monkeypatch, ssm):
    s3 = FakeS3(b"never read")
    assert run(monkeypatch, ssm, s3, "short\n")["stdout"] == "short\n"
    assert s3.calls == []


def test_if_the_bucket_cant_be_read_the_cut_output_comes_back_with_a_note(monkeypatch, ssm):
    from botocore.exceptions import ClientError
    s3 = FakeS3(error=ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject"))
    stdout = run(monkeypatch, ssm, s3, CUT)["stdout"]
    assert stdout.startswith(CUT) and "couldn't be read (AccessDenied)" in stdout


def test_an_output_over_a_megabyte_is_cut_there_and_says_so(monkeypatch, ssm):
    s3 = FakeS3(b"z" * (handler.MAX_OUTPUT_BYTES + 5000))
    stdout = run(monkeypatch, ssm, s3, "z" * 23980 + "\n--output truncated--")["stdout"]
    assert stdout == "z" * handler.MAX_OUTPUT_BYTES + f"\n--output cut at {handler.MAX_OUTPUT_BYTES} bytes--"


def test_an_output_of_exactly_a_megabyte_is_not_marked_as_cut(monkeypatch, ssm):
    s3 = FakeS3(b"z" * handler.MAX_OUTPUT_BYTES)
    assert run(monkeypatch, ssm, s3, "z" * 24000)["stdout"] == "z" * handler.MAX_OUTPUT_BYTES


def test_binary_output_is_cut_to_fit_lambda_s_response_limit(monkeypatch, ssm):
    # 1 MB of control characters: 7 bytes each once the body and then the response are JSON.
    s3 = FakeS3(b"\x01" * handler.MAX_OUTPUT_BYTES)
    monkeypatch.setattr(handler, "s3", s3)
    ssm.answers.append({"Status": "Success", "ResponseCode": 0, "StandardOutputContent": "\x01" * 24000,
                        "StandardErrorContent": "", "CommandId": "c", "InstanceId": "i-1"})
    resp = handler.execute_command("envoy-b", "cat /bin/sh", SECOND)
    assert len(json.dumps(resp)) < 5 * 1024 * 1024  # the runtime's encoding (Python 3.11: ASCII only)
    stdout = json.loads(resp["body"])["stdout"]
    kept = len(stdout) - len(stdout.lstrip("\x01"))
    assert 0 < kept < handler.MAX_OUTPUT_BYTES
    assert stdout.endswith(f"--output cut at {kept} characters to fit the API's response--")


def test_bytes_that_decode_to_replacement_characters_are_cut_to_fit_too(monkeypatch, ssm):
    # Each U+FFFD is 3 bytes in the body but 6 once Lambda's Python 3.11 runtime encodes the response.
    s3 = FakeS3(bytes(range(0x80, 0x100)) * (handler.MAX_OUTPUT_BYTES // 128))
    monkeypatch.setattr(handler, "s3", s3)
    ssm.answers.append({"Status": "Success", "ResponseCode": 0, "StandardOutputContent": "\ufffd" * 24000,
                        "StandardErrorContent": "", "CommandId": "c", "InstanceId": "i-1"})
    resp = handler.execute_command("envoy-b", "cat /bin/sh", SECOND)
    assert len(json.dumps(resp)) < 6 * 1024 * 1024
    assert json.loads(resp["body"])["stdout"].endswith("characters to fit the API's response--")


def test_text_output_of_a_megabyte_is_not_cut_to_fit(monkeypatch, ssm):
    s3 = FakeS3("é".encode() * (handler.MAX_OUTPUT_BYTES // 2))
    stdout = run(monkeypatch, ssm, s3, "é" * 24000)["stdout"]
    assert stdout == "é" * (handler.MAX_OUTPUT_BYTES // 2)


def test_a_response_keeps_non_ascii_characters_as_they_are():
    # Escaped, each would take 6 bytes in the body and 7 once Lambda encodes the response.
    assert handler._resp(200, {"stdout": "é"})["body"] == '{"stdout": "é"}'


# -------------------------------------------------------------------------- iptables: list-only, in the envoy container

@pytest.mark.parametrize("cmd", [
    "iptables -t nat -L -n -v", "iptables -S", "iptables -L ENVOY_EGRESS -n -v -x --line-numbers",
    "iptables -t nat -S ENVOY_EGRESS", "iptables -n -L", "iptables-save", "iptables-save -t nat",
])
def test_an_iptables_listing_runs_as_root_in_the_envoy_container(ecs, ssm, cmd):
    assert handler.execute_command("envoy-b", cmd, SECOND)["statusCode"] == 200
    assert ssm.calls["send"][0]["Parameters"]["commands"] == [f"docker exec -u 0 556b6 {cmd}"]


@pytest.mark.parametrize("cmd", [
    "iptables", "iptables -A INPUT -j DROP", "iptables -I INPUT 1", "iptables -D INPUT 1", "iptables -R INPUT 1",
    "iptables -F", "iptables -t nat -F", "iptables -X", "iptables -N FOO", "iptables -P INPUT DROP", "iptables -Z",
    "iptables -E A B", "iptables -L -j DROP", "iptables -L INPUT -A INPUT", "iptables -L -S", "iptables -L -L",
    "iptables -nvL", "iptables -t security -L", "iptables -t", "iptables -L lowercase", "iptables --flush",
    "iptables -L; reboot", "iptables -L | grep ENVOY", "iptables -L && reboot", "iptables -L $(reboot)",
    "iptables -L `reboot`", "iptables -L > /tmp/x", "iptables-save -c", "iptables-save -f /tmp/x",
    "iptables-save | sh", "iptables-save -t nat -t raw", "iptables-save -L", "iptables-save -n",
    # The host's root shell reads every word: a chain must be a whole word of its own.
    "iptables -L A;reboot", "iptables -L INPUT$(id)", "iptables -S A|id", "iptables -L 'A B'", "iptables -L A`id`",
])
def test_anything_but_a_listing_is_refused_before_it_reaches_a_host(ecs, ssm, cmd):
    with pytest.raises(handler.BadRequest, match="iptables here only lists"):
        handler.execute_command("envoy-b", cmd, SECOND)
    assert ssm.calls["send"] == []


@pytest.mark.parametrize("cmd", ["hostname", "cat /proc/net/ip_tables_names", "sudo iptables -L", "iptables-legacy -L"])
def test_other_commands_still_run_in_the_app_container(ecs, ssm, cmd):
    handler.execute_command("envoy-b", cmd, SECOND)
    assert ssm.calls["send"][0]["Parameters"]["commands"][0].startswith("docker exec a7286 sh -c ")


def test_a_listing_waits_for_the_envoy_container(ecs, ssm):
    ecs.tasks[SECOND]["containers"][0]["runtimeId"] = None
    resp = handler.execute_command("envoy-b", "iptables -S", SECOND)
    assert resp["statusCode"] == 409 and "envoy" in resp["body"]


def test_a_named_container_runs_the_command_there_and_says_so(ecs, ssm):
    body = json.loads(handler.execute_command("envoy-b", "hostname", SECOND, "envoy")["body"])
    assert body["container"] == "envoy" and body["task"]["id"] == SECOND
    # As nobody, never envoy's own user (a sudoer, in a container with NET_ADMIN).
    assert ssm.calls["send"][0]["Parameters"]["commands"] == ["docker exec -u 65534:65534 556b6 sh -c 'hostname'"]


def test_without_a_container_the_call_and_its_answer_are_as_before(ecs, ssm):
    body = json.loads(handler.execute_command("envoy-b", "hostname", SECOND)["body"])
    assert "container" not in body
    assert ssm.calls["send"][0]["Parameters"]["commands"] == ["docker exec a7286 sh -c 'hostname'"]
    body = json.loads(handler.execute_command("envoy-b", "hostname", SECOND, "app")["body"])
    assert body["container"] == "app"
    assert ssm.calls["send"][1]["Parameters"]["commands"] == ["docker exec a7286 sh -c 'hostname'"]


def test_an_iptables_listing_runs_in_envoy_as_root_whichever_container_is_named(ecs, ssm):
    body = json.loads(handler.execute_command("envoy-b", "iptables -t nat -S", SECOND, "app")["body"])
    assert body["container"] == "envoy"
    assert ssm.calls["send"][0]["Parameters"]["commands"] == ["docker exec -u 0 556b6 iptables -t nat -S"]


@pytest.mark.parametrize("container", ["cw-agent", "", "APP", 42, ["envoy"]])
def test_a_container_that_is_not_app_or_envoy_is_a_400_naming_both(ecs, ssm, container):
    with pytest.raises(handler.BadRequest, match="container must be one of: app, envoy"):
        handler.execute_command("envoy-b", "hostname", SECOND, container)
    assert ssm.calls["send"] == []


def test_a_container_the_task_does_not_have_is_a_400_naming_the_ones_it_has(ecs, ssm):
    ecs.tasks[SECOND]["containers"] = [{"name": "app", "runtimeId": "a7286"}, {"name": "cw-agent", "runtimeId": "c1"}]
    resp = handler.execute_command("envoy-b", "hostname", SECOND, "envoy")
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["error"] == "service 'envoy-b' has no envoy container; its tasks have: app"
    assert ssm.calls["send"] == []


def test_a_named_container_that_is_not_ready_is_a_409(ecs, ssm):
    ecs.tasks[SECOND]["containers"][0]["runtimeId"] = None
    resp = handler.execute_command("envoy-b", "hostname", SECOND, "envoy")
    assert resp["statusCode"] == 409 and "envoy container not ready yet" in resp["body"]
