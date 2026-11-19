"""execute picks the task a command runs on, and says which one it was."""
import json
import os
import sys
import types

import pytest

for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL",
            "LOAD_TEMPLATE_URL", "DEMO_IMAGE", "LOAD_IMAGE", "REGISTRY_TABLE", "CLUSTER", "MESH_DOMAIN"):
    os.environ.setdefault(var, "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service-api"))
import handler  # noqa: E402

FIRST, SECOND, STOPPED, OTHER = "0b4bd93cceac4df3901e47bea90a228b", "37bd0cbe871b4cb7aa77df1f10fea099", \
    "56f98b8dd8f94eb9b984ab977c640019", "d5361d16d32744558e3c4f5b17369f99"


def task(task_id, ip, az, service="envoy-b", status="RUNNING", app_id="a7286"):
    """The fields describe_tasks returns that execute reads."""
    return {
        "taskArn": f"arn:aws:ecs:us-west-2:123456789012:task/demo-envoy-mesh/{task_id}",
        "group": f"service:service-{service}",
        "lastStatus": status, "desiredStatus": status,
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
        return {"tasks": [self.tasks[t.rsplit("/", 1)[-1]] for t in tasks if t.rsplit("/", 1)[-1] in self.tasks]}

    def describe_container_instances(self, cluster, containerInstances):
        return {"containerInstances": [{"ec2InstanceId": "i-1"}]}


@pytest.fixture(autouse=True)
def ecs(monkeypatch):
    fake = FakeEcs(task(FIRST, "10.0.44.47", "us-west-2b"), task(SECOND, "10.0.23.115", "us-west-2a"),
                   task(STOPPED, "10.0.28.95", "us-west-2a", status="STOPPED"),
                   task(OTHER, "10.0.38.205", "us-west-2b", service="envoy-a"))
    monkeypatch.setattr(handler, "ecs", fake)
    return fake


def test_without_a_task_the_service_s_first_running_task():
    picked, error = handler._pick_task("envoy-b", None)
    assert error is None and picked["taskArn"].endswith(FIRST)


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
