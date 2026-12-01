"""discover_endpoints leaves out a task as soon as ECS starts stopping it.

Measured on the demo mesh: ECS took a stopping task out of Cloud Map 2 s after
marking it to stop and stopped its containers 14 s after. Nothing started a
pass in between, so eds.yaml dropped the task only as it died, and its callers
sent to it for the 4 s their next poll took: 219 503s at 200 TPS.
"""
import os
import sys
import types

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
    os.environ.setdefault(k, "testing")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "xds-transformer"))
import aws_io  # noqa: E402

CLUSTER = "arn:aws:ecs:us-west-2:123456789012:cluster/mesh"


class Pages:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kwargs):
        return self.pages(**kwargs)


class FakeCloudMap:
    """Cloud Map as ECS fills it: one instance per task, its id the task id."""

    def __init__(self, services):
        self.services = services  # {name: [task id, ...]}

    def get_paginator(self, operation):
        if operation == "list_services":
            self.listed = getattr(self, "listed", 0) + 1
            return Pages(lambda **_: [{"Services": [{"Name": n, "Id": f"srv-{n}"} for n in self.services]}])
        raise AssertionError(f"tasks come from DiscoverInstances, not {operation}")

    def get_namespace(self, Id):
        return {"Namespace": {"Id": Id, "Name": "demo.mesh"}}

    def discover_instances(self, NamespaceName, ServiceName, HealthStatus, MaxResults):
        assert NamespaceName == "demo.mesh" and HealthStatus == "ALL"
        return {"Instances": [
            {"InstanceId": task_id, "Attributes": {"AWS_INSTANCE_IPV4": f"10.0.0.{i}", "AWS_INSTANCE_PORT": "8080",
                                                   "AVAILABILITY_ZONE": "us-west-2a"}}
            for i, task_id in enumerate(self.services[ServiceName])]}


class FakeEcs:
    """DescribeTasks on a dict of task id -> (lastStatus, desiredStatus); ids it doesn't hold come back as failures."""

    exceptions = types.SimpleNamespace(ClientError=ClientError)

    def __init__(self, statuses):
        self.statuses, self.calls, self.error, self.error_after = statuses, [], None, 0

    def describe_tasks(self, cluster, tasks):
        assert 0 < len(tasks) <= 100, "ECS takes 1 to 100 tasks a call"
        self.calls.append((cluster, list(tasks)))
        if self.error and len(self.calls) > self.error_after:
            if isinstance(self.error, Exception):
                raise self.error
            raise ClientError({"Error": {"Code": self.error}}, "DescribeTasks")
        return {"tasks": [{"taskArn": f"arn:aws:ecs:us-west-2:123456789012:task/mesh/{t}",
                           "lastStatus": self.statuses[t][0], "desiredStatus": self.statuses[t][1]}
                          for t in tasks if t in self.statuses],
                "failures": [{"arn": t, "reason": "MISSING"} for t in tasks if t not in self.statuses]}


@pytest.fixture
def aws(monkeypatch):
    def install(services, statuses):
        monkeypatch.setattr(aws_io, "cloudmap", FakeCloudMap(services))
        monkeypatch.setattr(aws_io, "_namespace_names", {})
        monkeypatch.setattr(aws_io, "ecs", FakeEcs(statuses))
        return aws_io.ecs
    return install


def ips(endpoints, name):
    return [task["ip"] for task in endpoints[name]]


RUNNING = ("RUNNING", "RUNNING")


def test_a_task_ecs_is_stopping_is_left_out_while_cloud_map_still_lists_it(aws):
    ecs = aws({"orders": ["t1", "t2", "t3"]}, {"t1": RUNNING, "t2": RUNNING, "t3": RUNNING})
    assert ips(aws_io.discover_endpoints("ns", ["orders"], CLUSTER), "orders") == ["10.0.0.0", "10.0.0.1", "10.0.0.2"]
    ecs.statuses["t3"] = ("DEACTIVATING", "STOPPED")  # still serving, and the event for this starts a pass
    assert ips(aws_io.discover_endpoints("ns", ["orders"], CLUSTER), "orders") == ["10.0.0.0", "10.0.0.1"]
    assert {cluster for cluster, _ in ecs.calls} == {CLUSTER}


def test_a_new_task_is_published_as_soon_as_cloud_map_lists_it(aws):
    # ECS lists a task in Cloud Map while ACTIVATING, after all its containers have started, and it answers.
    aws({"orders": ["t1", "t2"]}, {"t1": RUNNING, "t2": ("ACTIVATING", "RUNNING")})
    endpoints = aws_io.discover_endpoints("ns", ["orders"], CLUSTER)
    assert endpoints["orders"] == [{"ip": "10.0.0.0", "port": 8080, "az": "us-west-2a"},
                                   {"ip": "10.0.0.1", "port": 8080, "az": "us-west-2a"}]


def test_a_task_ecs_no_longer_knows_is_left_out(aws):
    aws({"orders": ["t1", "gone"]}, {"t1": RUNNING})
    assert ips(aws_io.discover_endpoints("ns", ["orders"], CLUSTER), "orders") == ["10.0.0.0"]


def test_every_service_is_checked_in_batches_of_a_hundred(aws):
    services = {f"svc{s}": [f"s{s}t{t}" for t in range(50)] for s in range(5)}
    ecs = aws(services, {task_id: RUNNING for ids in services.values() for task_id in ids})
    endpoints = aws_io.discover_endpoints("ns", sorted(services), CLUSTER)
    assert all(len(endpoints[name]) == 50 for name in services)
    assert [len(tasks) for _, tasks in ecs.calls] == [100, 100, 50]


def test_with_no_tasks_ecs_is_not_called(aws):
    ecs = aws({"idle": []}, {})
    assert aws_io.discover_endpoints("ns", ["idle", "not-in-cloud-map-yet"], CLUSTER) == {
        "idle": [], "not-in-cloud-map-yet": []}
    assert ecs.calls == []


def test_if_ecs_cant_be_asked_every_task_cloud_map_lists_is_kept(aws):
    ecs = aws({"orders": ["t1", "t2"]}, {"t1": RUNNING, "t2": ("DEACTIVATING", "STOPPED")})
    ecs.error = "ThrottlingException"
    assert ips(aws_io.discover_endpoints("ns", ["orders"], CLUSTER), "orders") == ["10.0.0.0", "10.0.0.1"]


def test_if_ecs_knows_none_of_the_tasks_every_task_cloud_map_lists_is_kept(aws):
    # The wrong cluster answers with every task MISSING; that mustn't empty the mesh.
    ecs = aws({"orders": ["t1", "t2"], "users": ["t3"]}, {})
    endpoints = aws_io.discover_endpoints("ns", ["orders", "users"], CLUSTER)
    assert (ips(endpoints, "orders"), ips(endpoints, "users")) == (["10.0.0.0", "10.0.0.1"], ["10.0.0.0"])
    assert len(ecs.calls) == 1


def test_a_failure_part_way_through_keeps_every_task_too(aws):
    services = {"orders": [f"t{t}" for t in range(150)]}
    ecs = aws(services, {task_id: ("DEACTIVATING", "STOPPED") for task_id in services["orders"]})
    ecs.error, ecs.error_after = "ThrottlingException", 1  # the first 100 are answered, the next call fails
    assert len(aws_io.discover_endpoints("ns", ["orders"], CLUSTER)["orders"]) == 150


def test_a_timeout_keeps_every_task_too(aws):
    ecs = aws({"orders": ["t1", "t2"]}, {"t1": RUNNING, "t2": ("DEACTIVATING", "STOPPED")})
    ecs.error = ReadTimeoutError(endpoint_url="https://ecs.us-west-2.amazonaws.com")
    assert ips(aws_io.discover_endpoints("ns", ["orders"], CLUSTER), "orders") == ["10.0.0.0", "10.0.0.1"]


def test_the_same_tasks_in_any_order_give_the_same_endpoints(aws, monkeypatch):
    """DiscoverInstances answers in no fixed order; eds.yaml must not change when only that order does."""
    aws({"features": ["t1", "t2", "t3"]}, {t: ("RUNNING", "RUNNING") for t in ("t1", "t2", "t3")})
    answers = [{"InstanceId": t, "Attributes": {"AWS_INSTANCE_IPV4": ip, "AWS_INSTANCE_PORT": "8080",
                                               "AVAILABILITY_ZONE": "us-west-2a"}}
               for t, ip in (("t1", "10.0.0.1"), ("t2", "10.0.0.2"), ("t3", "10.0.0.3"))]
    order = [answers, answers[::-1]]
    monkeypatch.setattr(aws_io.cloudmap, "discover_instances", lambda **_: {"Instances": order.pop(0)})
    first = aws_io.discover_endpoints("ns-1", ["features"], CLUSTER)
    assert aws_io.discover_endpoints("ns-1", ["features"], CLUSTER) == first


def test_the_rest_of_a_pass_reuses_the_service_list(aws):
    aws({"a": ["t1"], "a-load": ["t2"]}, {"t1": RUNNING, "t2": RUNNING})
    aws_io.discover_endpoints("ns", ["a"], CLUSTER)
    assert sorted(aws_io.namespace_names("ns")) == ["a", "a-load"] and aws_io.cloudmap.listed == 1


def test_a_task_with_no_port_in_cloud_map_has_none(aws, monkeypatch):
    aws({"x": ["t1"]}, {"t1": RUNNING})
    monkeypatch.setattr(aws_io.cloudmap, "discover_instances", lambda **_: {"Instances": [
        {"InstanceId": "t1", "Attributes": {"AWS_INSTANCE_IPV4": "10.0.0.1", "AVAILABILITY_ZONE": "us-west-2a"}}]})
    found = aws_io.discover_endpoints("ns-1", ["x"], CLUSTER)
    assert found["x"] == [{"ip": "10.0.0.1", "port": None, "az": "us-west-2a"}]
