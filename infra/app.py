#!/usr/bin/env python3
"""CDK entry point.

Synthesizes the stack that builds the 2048 container from ``app/Dockerfile``
and deploys it on ECS Fargate behind an Application Load Balancer.
"""

import os
from pathlib import Path

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from stacks.game_service_stack import GameServiceStack

# Repo root, so the Docker build context resolves regardless of the cwd
# the CDK CLI is invoked from.
REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKER_CONTEXT = REPO_ROOT / "app"

app = cdk.App()

GameServiceStack(
    app,
    "Game2048Stack",
    docker_context_path=str(DOCKER_CONTEXT),
    description="2048 game on ECS Fargate behind an Application Load Balancer",
    # Environment-agnostic by default. Set CDK_DEFAULT_ACCOUNT/REGION (the CLI
    # does this automatically from your credentials) to pin the stack.
    env=cdk.Environment(
        account=os.getenv("CDK_DEFAULT_ACCOUNT"),
        region=os.getenv("CDK_DEFAULT_REGION"),
    ),
)

# Applied at the App scope so they propagate to every taggable resource in
# every stack, including any stack added later.
cdk.Tags.of(app).add("Project", "2048-ecs-demo")
cdk.Tags.of(app).add("CostCentre", "NGDE")
cdk.Tags.of(app).add("Owner", "Chris")

# cdk-nag: validate every stack in the app against the AWS Solutions rule pack.
# Applied at the App scope so it covers any stack added later. Findings are
# reported as annotations during synth; errors fail the synth.
cdk.Aspects.of(app).add(AwsSolutionsChecks(verbose=True))

app.synth()
