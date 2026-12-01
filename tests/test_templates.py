"""The service templates' ContainerCpu: at its default every task definition is
what it was before the parameter existed, so adopting the template moves no task."""
import json
import os

import pytest

HERE = os.path.dirname(__file__)
SERVICE_TEMPLATES = ["service-template.json", "nlb-service-template.json", "alb-service-template.json"]
TEMPLATES = SERVICE_TEMPLATES + ["load-template.json"]
WITH_SIDECAR = ("service-template.json", "load-template.json")


def task_definition(template):
    """The template and its task definition, as it renders with ViaEdge false
    (the load template's one container that a condition can drop)."""
    t = json.load(open(os.path.join(HERE, "..", "service-api", template)))
    td = next(r for r in t["Resources"].values() if r["Type"] == "AWS::ECS::TaskDefinition")
    td["Properties"]["ContainerDefinitions"] = [
        c["Fn::If"][2] if "Fn::If" in c and c["Fn::If"][0] == "ViaEdge" else c
        for c in td["Properties"]["ContainerDefinitions"]]
    return t, td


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
    assert cpus == ({"app": 256, "envoy": 256, "cw-agent": 64} if template in WITH_SIDECAR else {"app": 256})


@pytest.mark.parametrize("template", TEMPLATES)
def test_otherwise_the_app_and_envoy_take_the_parameter(template):
    _, td = task_definition(template)
    cpus = {c["Name"]: resolve(c["Cpu"], default=False) for c in td["Properties"]["ContainerDefinitions"]}
    assert cpus["app"] == {"Ref": "ContainerCpu"} and cpus.get("envoy", cpus["app"]) == {"Ref": "ContainerCpu"}


def test_a_task_too_big_for_a_host_is_refused():
    caps = {f: json.load(open(os.path.join(HERE, "..", "service-api", f)))["Parameters"]["ContainerCpu"]["MaxValue"]
            for f in TEMPLATES}
    assert 2 * caps["service-template.json"] + 64 == 2 * caps["load-template.json"] + 64 == 4096
    assert caps["nlb-service-template.json"] == caps["alb-service-template.json"] == 4096


def test_the_api_s_cpu_limits_are_the_templates():
    import sys
    sys.path.insert(0, os.path.join(HERE, "..", "service-api"))
    for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL", "LOAD_TEMPLATE_URL",
                "DEMO_IMAGE", "LOAD_IMAGE", "REGISTRY_TABLE", "CLUSTER", "MESH_DOMAIN",
                "COMMAND_OUTPUT_BUCKET", "COMMAND_OUTPUT_PREFIX"):
        os.environ.setdefault(var, "test")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
    import handler
    p = json.load(open(os.path.join(HERE, "..", "service-api", "load-template.json")))["Parameters"]["ContainerCpu"]
    assert (handler.CONTAINER_CPU, handler.CONTAINER_CPU_MAX) == (p["Default"], p["MaxValue"])


def test_via_edge_drops_only_the_load_generator_s_envoy():
    t = json.load(open(os.path.join(HERE, "..", "service-api", "load-template.json")))
    assert t["Parameters"]["ViaEdge"]["Default"] == "false"
    assert t["Conditions"]["ViaEdge"] == {"Fn::Equals": [{"Ref": "ViaEdge"}, "true"]}
    task_definition = next(r for r in t["Resources"].values() if r["Type"] == "AWS::ECS::TaskDefinition")
    cds = task_definition["Properties"]["ContainerDefinitions"]
    dropped = [c for c in cds if "Fn::If" in c]
    assert len(dropped) == 1
    assert dropped[0]["Fn::If"][0] == "ViaEdge" and dropped[0]["Fn::If"][1] == {"Ref": "AWS::NoValue"}
    assert dropped[0]["Fn::If"][2]["Name"] == "envoy"
    app = next(c for c in cds if c.get("Name") == "app")
    assert app["DependsOn"]["Fn::If"][:2] == ["ViaEdge", {"Ref": "AWS::NoValue"}]


@pytest.mark.parametrize("template", TEMPLATES)
def test_the_task_definition_names_its_log_group_without_waiting_for_it(template):
    """A Ref to the log group would make the task definition, and so the ECS
    service, wait the ~10 s CloudFormation takes to call the group complete."""
    t, td = task_definition(template)
    group, = [(k, r) for k, r in t["Resources"].items() if r["Type"] == "AWS::Logs::LogGroup"]
    assert group[0] not in json.dumps(td)
    for c in td["Properties"]["ContainerDefinitions"]:
        assert c["LogConfiguration"]["Options"]["awslogs-group"] == group[1]["Properties"]["LogGroupName"]


# The stack names the API creates (service-api/handler.py), and the parameter
# each template's name comes from.
FAMILY_OF = {"service-template.json": ("mesh-svc", "ServiceName"),
             "nlb-service-template.json": ("mesh-svc", "ServiceName"),
             "alb-service-template.json": ("mesh-svc", "ServiceName"),
             "load-template.json": ("mesh-load", "Target")}


@pytest.mark.parametrize("template", TEMPLATES)
def test_each_stack_s_task_definition_has_a_family_of_its_own(template):
    """ECS takes only a few concurrent new revisions of one family, so a room's
    creates into a single shared family failed (CREATE_FAILED, "Too many
    concurrent attempts"). Each stack's family is its own name."""
    prefix, parameter = FAMILY_OF[template]
    _, td = task_definition(template)
    assert td["Properties"]["Family"] == {"Fn::Join": ["-", [prefix, {"Ref": parameter}]]}


@pytest.mark.parametrize("template", SERVICE_TEMPLATES)
def test_the_ecs_service_names_its_cloud_map_service_by_id_not_by_attribute(template):
    """CloudFormation resolves a GetAtt on the Cloud Map service by reading it
    back, and Cloud Map throttles that read to about one a second per account:
    in a burst of creates, each ECS service waited minutes to start. Its Ref,
    the id, comes with the create."""
    t = json.load(open(os.path.join(HERE, "..", "service-api", template)))
    cloud_map, = [k for k, r in t["Resources"].items() if r["Type"] == "AWS::ServiceDiscovery::Service"]
    service, = [r for r in t["Resources"].values() if r["Type"] == "AWS::ECS::Service"]
    arn = service["Properties"]["ServiceRegistries"][0]["RegistryArn"]
    assert "Fn::GetAtt" not in json.dumps(arn)
    assert arn == {"Fn::Join": ["", [
        "arn:", {"Ref": "AWS::Partition"}, ":servicediscovery:", {"Ref": "AWS::Region"}, ":",
        {"Ref": "AWS::AccountId"}, ":service/", {"Ref": cloud_map}]]}
    # Still created after the Cloud Map service, as before.
    assert cloud_map in service["DependsOn"]


def test_the_families_are_the_api_s_stack_names():
    handler = open(os.path.join(HERE, "..", "service-api", "handler.py")).read()
    assert 'f"mesh-svc-{name}"' in handler and 'f"mesh-load-{target}"' in handler
