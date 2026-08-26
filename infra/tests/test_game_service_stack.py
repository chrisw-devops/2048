"""Unit tests for ``GameServiceStack``.

These are synth-only assertions against the generated CloudFormation
template - no AWS credentials and no Docker daemon are needed. The
``DockerImageAsset`` only stages the build context at synth time; the image
itself is built by the CDK CLI at deploy time.
"""

import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from stacks.game_service_stack import GameServiceStack

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKER_CONTEXT = REPO_ROOT / "app"
CDK_JSON = REPO_ROOT / "infra" / "cdk.json"

CONTAINER_PORT = 80
DESIRED_COUNT = 2


@pytest.fixture(scope="module")
def template() -> Template:
    """Synthesize the stack once and share the template across tests.

    Feature flags are loaded from ``cdk.json`` so the synthesized output
    matches what ``cdk synth`` produces on the CLI.
    """
    context = json.loads(CDK_JSON.read_text())["context"]
    app = cdk.App(context=context)
    stack = GameServiceStack(
        app,
        "TestStack",
        docker_context_path=str(DOCKER_CONTEXT),
        env=cdk.Environment(account="123456789012", region="us-east-1"),
    )
    return Template.from_stack(stack)


def test_load_balancer_is_internet_facing_application_alb(template: Template) -> None:
    template.resource_count_is("AWS::ElasticLoadBalancingV2::LoadBalancer", 1)
    template.has_resource_properties(
        "AWS::ElasticLoadBalancingV2::LoadBalancer",
        {
            "Scheme": "internet-facing",
            "Type": "application",
        },
    )


def test_fargate_service_has_expected_desired_count(template: Template) -> None:
    template.resource_count_is("AWS::ECS::Service", 1)
    template.has_resource_properties(
        "AWS::ECS::Service",
        {
            "LaunchType": "FARGATE",
            "DesiredCount": DESIRED_COUNT,
        },
    )


def test_task_definition_exposes_container_port_80(template: Template) -> None:
    template.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {
            "RequiresCompatibilities": ["FARGATE"],
            "ContainerDefinitions": Match.array_with(
                [
                    Match.object_like(
                        {
                            "PortMappings": Match.array_with(
                                [
                                    Match.object_like(
                                        {
                                            "ContainerPort": CONTAINER_PORT,
                                            "Protocol": "tcp",
                                        }
                                    )
                                ]
                            )
                        }
                    )
                ]
            ),
        },
    )


def test_service_and_listener_wire_through_port_80(template: Template) -> None:
    """The ALB listener, target group and service registration all use port 80."""
    template.has_resource_properties(
        "AWS::ElasticLoadBalancingV2::Listener",
        {"Port": CONTAINER_PORT, "Protocol": "HTTP"},
    )
    template.has_resource_properties(
        "AWS::ElasticLoadBalancingV2::TargetGroup",
        {"Port": CONTAINER_PORT, "Protocol": "HTTP", "TargetType": "ip"},
    )
    template.has_resource_properties(
        "AWS::ECS::Service",
        {
            "LoadBalancers": Match.array_with(
                [Match.object_like({"ContainerPort": CONTAINER_PORT})]
            )
        },
    )
