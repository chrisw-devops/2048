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
from stacks.pipeline_stack import PipelineStack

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

# --- Optional CI/CD pipeline ---------------------------------------------
# The pipeline needs an account-specific CodeStar connection ARN, so it is
# only synthesized when one is supplied. Without it the app behaves exactly as
# before (a single, directly deployable stack). Deploy the pipeline with:
#
#   cdk deploy Game2048PipelineStack \
#     -c pipeline:connectionArn=arn:aws:codeconnections:eu-west-2:111122223333:connection/abc \
#     -c pipeline:repository=my-org/2048 \
#     -c pipeline:branch=main
#
# After that first manual deploy the pipeline self-mutates from the repo.
connection_arn = app.node.try_get_context("pipeline:connectionArn")
if connection_arn:
    PipelineStack(
        app,
        "Game2048PipelineStack",
        docker_context_path=str(DOCKER_CONTEXT),
        connection_arn=connection_arn,
        repository=app.node.try_get_context("pipeline:repository"),
        branch=app.node.try_get_context("pipeline:branch") or "main",
        description="CodePipeline that builds and deploys the 2048 game stack",
        # The pipeline itself must be environment-specific: CDK Pipelines
        # cannot synthesize an env-agnostic pipeline.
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
