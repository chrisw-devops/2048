"""Self-mutating CDK Pipeline that builds and deploys the 2048 game stack.

Source comes from GitHub through a CodeStar (CodeConnections) connection, so
no OAuth token or webhook secret is stored in the account. The connection has
to be created once by hand - CDK cannot complete the GitHub handshake:

    aws codeconnections create-connection --provider-type GitHub \\
        --connection-name github-2048

Then finish the authorization in the console (a brand new connection sits in
``PENDING`` until you do) and pass the ARN in as ``connection_arn``.

Pipeline shape::

    Source (GitHub)
      -> Build      : pip install -r infra/requirements.txt && cdk synth
      -> UpdatePipeline (self mutation, added by CodePipeline)
      -> Assets     : builds app/Dockerfile, pushes to the bootstrap ECR repo
      -> Deploy stage
           pre  : pytest infra/tests
           deploy: GameServiceStack
           post : curl the ALB URL and check the page renders
"""

from typing import Optional

from aws_cdk import (
    Environment,
    RemovalPolicy,
    Stack,
    Stage,
    aws_codebuild as codebuild,
    aws_s3 as s3,
    pipelines,
)
from cdk_nag import NagSuppressions
from constructs import Construct

from stacks.game_service_stack import GameServiceStack

# Pinned so a CLI release cannot change how the pipeline self-mutates or
# publishes assets between runs. Keep roughly in step with aws-cdk-lib in
# requirements.txt.
DEFAULT_CLI_VERSION = "2.1031.1"


class GameStage(Stage):
    """One deployable copy of the game: a single ``GameServiceStack``."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        docker_context_path: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.service = GameServiceStack(
            self,
            "Game2048Stack",
            docker_context_path=docker_context_path,
            description=(
                "2048 game on ECS Fargate behind an Application Load Balancer"
            ),
        )

        # Surfaced so the pipeline can wire the deployed URL into the
        # post-deploy smoke test.
        self.game_url_output = self.service.game_url_output


class PipelineStack(Stack):
    """CodePipeline that synthesizes this app and deploys one game stage."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        docker_context_path: str,
        connection_arn: str,
        repository: str,
        branch: str = "main",
        deployment_env: Optional[Environment] = None,
        cli_version: str = DEFAULT_CLI_VERSION,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # --- Source ------------------------------------------------------
        # `trigger_on_push` leaves the connection's managed webhook in place,
        # so merges to `branch` start a run.
        source = pipelines.CodePipelineSource.connection(
            repository,
            branch,
            connection_arn=connection_arn,
            trigger_on_push=True,
        )

        # --- Artifact bucket --------------------------------------------
        # Declared explicitly rather than letting CodePipeline generate one,
        # so it gets the same access-logging and TLS-only posture as the ALB
        # log bucket (AwsSolutions-S1/S10).
        artifact_bucket = s3.Bucket(
            self,
            "ArtifactBucket",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            server_access_logs_prefix="s3-access-logs/",
            removal_policy=RemovalPolicy.RETAIN,
        )

        # --- Synth -------------------------------------------------------
        # The repo root is the checkout root, so everything is prefixed with
        # `infra/`. `primary_output_directory` points at the cloud assembly
        # produced by `cdk synth` inside that directory.
        #
        # The pipeline's own configuration is forwarded back into `cdk synth`
        # as context. app.py only adds this stack when the connection ARN is
        # present, so without these the cloud assembly would not contain the
        # pipeline stack and the self-mutation step would fail to find it.
        synth = pipelines.ShellStep(
            "Synth",
            input=source,
            env={
                "PIPELINE_CONNECTION_ARN": connection_arn,
                "PIPELINE_REPOSITORY": repository,
                "PIPELINE_BRANCH": branch,
            },
            install_commands=[
                f"npm install -g aws-cdk@{cli_version}",
                "python -m pip install --upgrade pip",
                "pip install -r infra/requirements.txt",
            ],
            commands=[
                "cd infra",
                "cdk synth"
                ' -c "pipeline:connectionArn=$PIPELINE_CONNECTION_ARN"'
                ' -c "pipeline:repository=$PIPELINE_REPOSITORY"'
                ' -c "pipeline:branch=$PIPELINE_BRANCH"',
            ],
            primary_output_directory="infra/cdk.out",
        )

        pipeline = pipelines.CodePipeline(
            self,
            "Pipeline",
            synth=synth,
            artifact_bucket=artifact_bucket,
            cli_version=cli_version,
            cross_account_keys=False,
            publish_assets_in_parallel=False,
            # The game image is pinned to linux/arm64 to match the Fargate
            # ARM64 runtime platform, so publish assets on an ARM CodeBuild
            # host and build it natively. Building arm64 on the default x86
            # image would need qemu binfmt registered first. CodePipeline
            # turns on privileged mode for the Docker asset project itself.
            asset_publishing_code_build_defaults=pipelines.CodeBuildOptions(
                build_environment=codebuild.BuildEnvironment(
                    build_image=codebuild.LinuxArmBuildImage.AMAZON_LINUX_2_STANDARD_3_0,
                    compute_type=codebuild.ComputeType.SMALL,
                ),
            ),
        )

        # Defaults to the pipeline's own account and region. The stage cannot
        # be environment-agnostic - the game stack turns on ALB access
        # logging, which needs a concrete region at synth time.
        stage = GameStage(
            self,
            "Deploy",
            docker_context_path=docker_context_path,
            env=deployment_env
            or Environment(account=self.account, region=self.region),
        )

        pipeline.add_stage(
            stage,
            pre=[
                pipelines.ShellStep(
                    "UnitTests",
                    input=source,
                    install_commands=[
                        "pip install -r infra/requirements.txt",
                        "pip install -r infra/requirements-dev.txt",
                    ],
                    commands=[
                        "cd infra",
                        "python -m pytest tests -q",
                    ],
                )
            ],
            post=[
                pipelines.ShellStep(
                    "SmokeTest",
                    # Resolved from the deployed stack's CfnOutput at run
                    # time, so the test always hits the ALB it just deployed.
                    env_from_cfn_outputs={"GAME_URL": stage.game_url_output},
                    commands=[
                        # Targets can pass their health check a beat before the
                        # ALB starts routing, so poll rather than fail on the
                        # first refusal.
                        'for i in $(seq 1 10); do curl -sSf "$GAME_URL" -o page.html'
                        " && break || sleep 15; done",
                        'test -s page.html || { echo "no response from $GAME_URL"; exit 1; }',
                        'grep -q "2048" page.html',
                    ],
                )
            ],
        )

        # Build now so the generated CodeBuild projects, roles and policies
        # exist as constructs before cdk-nag's Aspect visits the tree.
        # Without this, CodePipeline builds itself during stack synthesis,
        # which happens after aspects run, and the suppressions below would
        # have nothing to attach to.
        pipeline.build_pipeline()

        self._suppress_pipeline_nag_findings(pipeline)

    @staticmethod
    def _suppress_pipeline_nag_findings(pipeline: pipelines.CodePipeline) -> None:
        """cdk-nag exceptions for CDK-managed pipeline internals.

        Scoped to the ``CodePipeline`` construct subtree, which is where every
        finding in this stack originates: the pipeline role, the CodeBuild
        project roles, and the asset publishing roles. None of them can be
        tightened from here without escape hatches. Resources this stack owns
        directly - the artifact bucket - are compliant on their own.

        Note the pinned cdk-nag 2.38.2 AWS Solutions pack has no rule for
        CodeBuild privileged mode, so the (required) privileged Docker asset
        project needs no suppression. Only CB4 and CB5 evaluate CodeBuild.
        """
        NagSuppressions.add_resource_suppressions(
            pipeline,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Wildcards are in CDK-generated pipeline policies: the "
                        "artifact bucket object prefix, the CDK bootstrap "
                        "deploy/publish role pattern (cdk-*-role-*), and "
                        "actions such as ecr:GetAuthorizationToken, "
                        "logs:*LogStream and codebuild report writes that AWS "
                        "only accepts on '*'."
                    ),
                },
                {
                    "id": "AwsSolutions-CB4",
                    "reason": (
                        "CodeBuild projects created by CodePipeline use the "
                        "default S3-managed encryption for their artifacts. "
                        "cross_account_keys is false, so there is no customer "
                        "managed KMS key in this pipeline by design."
                    ),
                },
            ],
            apply_to_children=True,
        )
