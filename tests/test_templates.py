"""The service templates' ContainerCpu: at its default every task definition is
what it was before the parameter existed, so adopting the template moves no task."""
import json
import os

import pytest

HERE = os.path.dirname(__file__)
TEMPLATES = ["service-template.json", "nlb-service-template.json", "alb-service-template.json"]


def task_definition(template):
    t = json.load(open(os.path.join(HERE, "..", "service-api", template)))
    return t, next(r for r in t["Resources"].values() if r["Type"] == "AWS::ECS::TaskDefinition")


def resolve(value, default):
    """A container's Cpu with the DefaultContainerCpu condition true or false."""
    if isinstance(value, dict) and "Fn::If" in value:
        condition, if_true, if_false = value["Fn::If"]
        assert condition == "DefaultContainerCpu"
        return if_true if default else if_false
    return value


@pytest.mark.parametrize("template", TEMPLATES)
def test_at_the_default_each_container_s_cpu_is_the_literal_it_always_was(template):
    t, td = task_definition(template)
    assert t["Parameters"]["ContainerCpu"]["Default"] == 256
    assert t["Conditions"]["DefaultContainerCpu"] == {"Fn::Equals": [{"Ref": "ContainerCpu"}, "256"]}
    cpus = {c["Name"]: resolve(c["Cpu"], default=True) for c in td["Properties"]["ContainerDefinitions"]}
    # An int, not the string a Number parameter's Ref gives: CloudFormation
    # compares resolved values, and a string would replace the task definition.
    assert all(type(v) is int for v in cpus.values())
    assert cpus == ({"app": 256, "envoy": 256, "cw-agent": 64} if template == "service-template.json" else {"app": 256})


@pytest.mark.parametrize("template", TEMPLATES)
def test_otherwise_the_app_and_envoy_take_the_parameter(template):
    _, td = task_definition(template)
    cpus = {c["Name"]: resolve(c["Cpu"], default=False) for c in td["Properties"]["ContainerDefinitions"]}
    assert cpus["app"] == {"Ref": "ContainerCpu"} and cpus.get("envoy", cpus["app"]) == {"Ref": "ContainerCpu"}


def test_a_task_too_big_for_a_host_is_refused():
    caps = {f: json.load(open(os.path.join(HERE, "..", "service-api", f)))["Parameters"]["ContainerCpu"]["MaxValue"]
            for f in TEMPLATES}
    assert 2 * caps["service-template.json"] + 64 == 4096
    assert caps["nlb-service-template.json"] == caps["alb-service-template.json"] == 4096
