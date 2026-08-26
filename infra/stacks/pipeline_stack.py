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
           on success: bake for `bake_period_minutes` against the service's
                       response time alarm, rolling the stage back if it fires

This stack also owns a second, independent piece of CI: a CodeBuild project
that acts as a self-hosted GitHub Actions runner for pull requests. It shares
nothing with the pipeline above except the GitHub connection - see
``_add_github_actions_runner``.
"""

from typing import Optional, Sequence

from aws_cdk import (
    ArnFormat,
    CfnOutput,
    Duration,
    Environment,
    RemovalPolicy,
    Stack,
    Stage,
    aws_codebuild as codebuild,
    aws_codepipeline as codepipeline,
    aws_iam as iam,
    aws_logs as logs,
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

# Construct id of the deployment stage, which is also the CodePipeline stage
# name. The rollback condition has to find the stage by that name.
DEPLOY_STAGE_NAME = "Deploy"

# How long CodePipeline holds the Deploy stage open after its last action
# succeeds, polling the alarm before it lets the stage close.
DEFAULT_BAKE_PERIOD_MINUTES = 5

# Physical name of the GitHub Actions runner project. GitHub routes a workflow
# job to a CodeBuild runner by matching a label built from this exact string,
# and that label is a literal in .github/workflows/pr-checks.yml - it cannot be
# a CloudFormation token. So unlike everything else here, this resource is
# explicitly named. Change it and the workflow's `runs-on` must change too.
DEFAULT_RUNNER_PROJECT_NAME = "game2048-pr-checks"

# Must match the `name:` of .github/workflows/pr-checks.yml. Used as a
# WORKFLOW_NAME webhook filter so this project only provisions runners for
# that one workflow, which is the workflow that runs on pull request events.
DEFAULT_RUNNER_WORKFLOW_NAME = "PR Checks"

# Stacks the runner's `cdk diff` step is allowed to read the deployed template
# of. The Deploy stage's own stack name is appended to this at synth time.
# `Game2048Stack` is the id app.py gives the hand-deployed copy.
DEFAULT_DIFFABLE_STACK_NAMES = ("Game2048Stack",)


class GameStage(Stage):
    """One deployable copy of the game: a single ``GameServiceStack``."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        docker_context_path: str,
        response_time_alarm_name: Optional[str] = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.service = GameServiceStack(
            self,
            "Game2048Stack",
            docker_context_path=docker_context_path,
            response_time_alarm_name=response_time_alarm_name,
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
        bake_period_minutes: int = DEFAULT_BAKE_PERIOD_MINUTES,
        runner_project_name: str = DEFAULT_RUNNER_PROJECT_NAME,
        runner_workflow_name: str = DEFAULT_RUNNER_WORKFLOW_NAME,
        diffable_stack_names: Sequence[str] = DEFAULT_DIFFABLE_STACK_NAMES,
        manage_github_source_credential: bool = True,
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

        # The rollback condition names its alarm as a literal string inside
        # this pipeline's own template, and that alarm lives in a stack the
        # pipeline has not deployed yet - there is no cross-stack reference to
        # resolve. So the name is fixed here and handed down to the stage.
        # Deriving it from this stack's name keeps two pipelines in one
        # account from claiming the same alarm name (CloudWatch alarm names
        # are unique per account and region).
        response_time_alarm_name = (
            f"{self.stack_name}-{DEPLOY_STAGE_NAME}-TargetResponseTime"
        )

        # Defaults to the pipeline's own account and region. The stage cannot
        # be environment-agnostic - the game stack turns on ALB access
        # logging, which needs a concrete region at synth time.
        stage = GameStage(
            self,
            DEPLOY_STAGE_NAME,
            docker_context_path=docker_context_path,
            response_time_alarm_name=response_time_alarm_name,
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

        self._add_bake_period_rollback(
            pipeline,
            stage_name=DEPLOY_STAGE_NAME,
            alarm_name=response_time_alarm_name,
            alarm_account=stage.account or self.account,
            alarm_region=stage.region or self.region,
            bake_period_minutes=bake_period_minutes,
        )

        self._suppress_pipeline_nag_findings(pipeline)

        # --- PR checks runner -------------------------------------------
        # Independent of the pipeline above: it reacts to pull requests, not
        # to merges, and it runs GitHub Actions jobs rather than CodeBuild
        # buildspecs.
        self.runner_project = self._add_github_actions_runner(
            connection_arn=connection_arn,
            repository=repository,
            cli_version=cli_version,
            project_name=runner_project_name,
            workflow_name=runner_workflow_name,
            diffable_stack_names=[
                *diffable_stack_names,
                stage.service.stack_name,
            ],
            manage_source_credential=manage_github_source_credential,
        )

    def _add_github_actions_runner(
        self,
        *,
        connection_arn: str,
        repository: str,
        cli_version: str,
        project_name: str,
        workflow_name: str,
        diffable_stack_names: Sequence[str],
        manage_source_credential: bool,
    ) -> codebuild.Project:
        """CodeBuild project that runs this repo's PR checks as a GH Actions runner.

        CodeBuild can register itself as an ephemeral self-hosted runner: on a
        ``workflow_job`` webhook it starts a container, joins it to the repo as
        a runner, lets GitHub drive the job's steps, then throws the container
        away. The workflow keeps its GitHub Actions syntax; only the compute
        moves into the account.

        Two things about the webhook are not negotiable:

        * The filter group has to match ``WORKFLOW_JOB_QUEUED``. That is the
          only event CodeBuild will process for a runner project - a
          ``PULL_REQUEST_*`` filter here would just never fire a runner. Pull
          requests are what *reaches* this project, via the ``on: pull_request``
          trigger in the workflow: GitHub queues the job, and queueing the job
          is what emits ``workflow_job``.
        * The job is routed by label, and the label embeds this project's
          physical name. Hence ``project_name`` rather than a generated one.

        On top of the required event filter we add a ``WORKFLOW_NAME`` filter,
        so only jobs belonging to ``workflow_name`` can claim this compute -
        without it, any workflow added to the repo later could run on it. CDK
        2.215 has no ``FilterGroup.and_workflow_name_is``, so that filter is
        appended to the generated group with an L1 override.

        Authentication reuses the pipeline's CodeConnections connection through
        an ``AWS::CodeBuild::SourceCredential`` of type ``CODECONNECTIONS``,
        which keeps the "no GitHub token in the account" property the pipeline
        already has. Two things about that:

        * The credential is an *account-level* singleton per (server type,
          region), not a property of this project. If CodeBuild in this account
          is already connected to GitHub, creating it again fails, so set
          ``manage_github_source_credential=False`` and let the project use the
          credential that is already there.
        * The connection ARN must not also appear on the project itself as
          ``Source.Auth``. See the comment at that point below - it is what
          makes CloudFormation reject the project outright.

        The project's service role separately needs to be allowed to redeem the
        connection for a GitHub token. That grant lives in its own
        ``iam.Policy`` rather than the role's default policy, for ordering
        reasons spelled out where it is created.
        """
        owner, _, repo = repository.partition("/")
        if not owner or not repo:
            raise ValueError(
                f"repository must be 'owner/repo', got {repository!r}"
            )

        # Own log group so the runner's logs get the same 7-day retention and
        # teardown as the rest of the app. CodeBuild would otherwise create
        # /aws/codebuild/<project> with no expiry.
        log_group = logs.LogGroup(
            self,
            "GitHubActionsRunnerLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        project = codebuild.Project(
            self,
            "GitHubActionsRunner",
            project_name=project_name,
            description=(
                "Self-hosted GitHub Actions runner for pull request checks on "
                f"{repository}"
            ),
            source=codebuild.Source.git_hub(
                owner=owner,
                repo=repo,
                webhook=True,
                webhook_filters=[
                    codebuild.FilterGroup.in_event_of(
                        codebuild.EventAction.WORKFLOW_JOB_QUEUED
                    )
                ],
            ),
            # ARM Graviton compute. Also keeps the runner on the same
            # architecture as the game image, so anything the workflow does
            # with the Docker build context behaves the same way the asset
            # publishing project does.
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxArmBuildImage.AMAZON_LINUX_2023_STANDARD_3_0,
                compute_type=codebuild.ComputeType.SMALL,
            ),
            environment_variables={
                # Read by the workflow so the pinned CLI version lives in one
                # place instead of being duplicated in the YAML.
                "CDK_CLI_VERSION": codebuild.BuildEnvironmentVariable(
                    value=cli_version
                ),
            },
            timeout=Duration.minutes(30),
            queued_timeout=Duration.minutes(15),
            logging=codebuild.LoggingOptions(
                cloud_watch=codebuild.CloudWatchLoggingOptions(
                    log_group=log_group
                )
            ),
            # Ignored for runner builds - CodeBuild replaces the build phase
            # with the runner agent. Present so a manual "Start build" fails
            # loudly instead of hunting for a buildspec.yml that isn't there.
            build_spec=codebuild.BuildSpec.from_object(
                {
                    "version": "0.2",
                    "phases": {
                        "build": {
                            "commands": [
                                'echo "This project only runs GitHub Actions'
                                ' workflow jobs." && exit 1'
                            ]
                        }
                    },
                }
            ),
        )

        cfn_project = project.node.default_child

        # Narrow the generated filter group to this one workflow. Index 0 is
        # the EVENT/WORKFLOW_JOB_QUEUED filter CDK emitted above; appending at
        # index 1 ANDs the two together within the same group.
        cfn_project.add_property_override(
            "Triggers.FilterGroups.0.1",
            {"Type": "WORKFLOW_NAME", "Pattern": workflow_name},
        )

        if manage_source_credential:
            credential = codebuild.CfnSourceCredential(
                self,
                "GitHubRunnerSourceCredential",
                server_type="GITHUB",
                auth_type="CODECONNECTIONS",
                # For CODECONNECTIONS the token field carries the connection
                # ARN, not a secret.
                token=connection_arn,
            )
            # The webhook is created as part of the project, so the account's
            # GitHub credential has to exist first.
            cfn_project.add_dependency(credential)

        # Do NOT also set `Source.Auth` to the connection ARN on the project.
        # Naming a connection inline in a resource definition is "passing a
        # connection to a service", which requires codeconnections:
        # PassConnection on the deploying principal - and the PassedToService
        # condition only recognises codepipeline, proton and codeguru-reviewer,
        # not codebuild. CloudFormation fails the project with
        # "User is not authorized to access connection <arn>"
        # (OAuthProviderException) even when the deploy role is an admin.
        # The account-level SourceCredential above is the supported route: it
        # becomes the default GitHub credential and the project picks it up
        # without referencing the connection itself.

        # --- Runner permissions ------------------------------------------
        runner_role = project.role
        if runner_role is None:  # Project always creates one when not passed.
            raise ValueError("expected the CodeBuild project to have a role")

        # The project's own role is what exchanges the connection for a GitHub
        # token, both when CodeBuild registers the webhook while the project is
        # being created and later when a build clones the repo.
        #
        # This is a policy of its own rather than an add_to_role_policy call,
        # and it has to stay that way. add_to_role_policy lands in the role's
        # DefaultPolicy, and the statements CDK generates there embed the
        # project name in log group and report group ARNs - so DefaultPolicy
        # already depends on the project. CloudFormation therefore creates the
        # project *first*, CreateWebhook runs before the role can read the
        # connection, and the project fails with
        # "Access denied to connection <arn>". Making the project depend on
        # DefaultPolicy to fix the order is a circular dependency.
        #
        # A separate policy naming only the connection breaks the cycle:
        # nothing in it refers to the project, so the project can depend on it.
        connection_access = iam.Policy(
            self,
            "GitHubActionsRunnerConnectionAccess",
            roles=[runner_role],
            statements=[
                iam.PolicyStatement(
                    actions=[
                        "codeconnections:GetConnection",
                        "codeconnections:GetConnectionToken",
                        "codeconnections:UseConnection",
                    ],
                    resources=[connection_arn],
                )
            ],
        )
        cfn_project.add_dependency(connection_access.node.default_child)

        # The workflow's `cdk diff` step compares the synthesized template
        # against what is deployed, which is a read of the live stack. Scoped
        # to the stacks this repo owns; the trailing /* is the stack id suffix
        # CloudFormation generates.
        project.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "cloudformation:DescribeStacks",
                    "cloudformation:GetTemplate",
                ],
                resources=[
                    self.format_arn(
                        service="cloudformation",
                        resource="stack",
                        resource_name=f"{name}/*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    )
                    for name in diffable_stack_names
                ],
            )
        )

        # Context lookups during synth (the VPC's availability zones) go
        # through the bootstrap lookup role. cdk.context.json usually has them
        # cached, but a cache miss should not turn into a confusing failure.
        # The bootstrap qualifier is not known here, hence the wildcard.
        project.add_to_role_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[
                    self.format_arn(
                        service="iam",
                        region="",
                        resource="role",
                        resource_name=(
                            f"cdk-*-lookup-role-{self.account}-{self.region}"
                        ),
                    )
                ],
            )
        )

        self._suppress_runner_nag_findings(project)

        CfnOutput(
            self,
            "GitHubRunnerProjectName",
            value=project_name,
            description=(
                "CodeBuild project backing the self-hosted GitHub Actions "
                "runner for pull request checks"
            ),
        )
        CfnOutput(
            self,
            "GitHubRunnerLabel",
            # Literal GitHub Actions expressions, not CDK tokens - this is the
            # `runs-on` value the workflow has to use.
            value=(
                f"codebuild-{project_name}-"
                "${{ github.run_id }}-${{ github.run_attempt }}"
            ),
            description=(
                "runs-on label that routes a workflow job to this runner"
            ),
        )

        return project

    @staticmethod
    def _suppress_runner_nag_findings(project: codebuild.Project) -> None:
        """cdk-nag exceptions for the GitHub Actions runner project.

        Same two rules the pipeline's own CodeBuild projects hit, for the same
        reasons - this project is just outside the ``CodePipeline`` subtree the
        other suppressions cover.
        """
        NagSuppressions.add_resource_suppressions(
            project,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Wildcards are either CDK-generated for the project's "
                        "own resources (log streams under its log group, "
                        "codebuild report groups named <project>-*) or "
                        "unavoidable: CloudFormation stack ARNs end in a "
                        "generated id suffix, and the CDK bootstrap lookup "
                        "role name embeds a qualifier this stack does not "
                        "know. Both are still scoped to named stacks and to "
                        "this account and region."
                    ),
                },
                {
                    "id": "AwsSolutions-CB4",
                    "reason": (
                        "The project produces no build artifacts (it only "
                        "hosts GitHub Actions runners), so the default "
                        "S3-managed encryption applies to nothing that needs "
                        "a customer managed KMS key."
                    ),
                },
            ],
            apply_to_children=True,
        )

    def _add_bake_period_rollback(
        self,
        pipeline: pipelines.CodePipeline,
        *,
        stage_name: str,
        alarm_name: str,
        alarm_account: str,
        alarm_region: str,
        bake_period_minutes: int,
    ) -> None:
        """Roll the Deploy stage back if the latency alarm fires while baking.

        An On Success condition keeps the stage open after its last action
        succeeds and polls a ``CloudWatchAlarm`` rule for ``WaitTime`` minutes.
        For On Success conditions, OK and INSUFFICIENT_DATA satisfy the rule
        and ALARM fails it; a failed condition engages the condition's result,
        here ROLLBACK. CodePipeline then re-runs the whole stage from the last
        successful execution's assembly, so the previous template and the
        previous image tag are redeployed. Nothing to roll back to on a
        pipeline's first execution - the condition just fails the stage.

        ``AlarmStates`` is deliberately not set: the default On Success
        semantics above are already the ones we want, and narrowing the
        monitored states would only reintroduce them by hand.

        CDK Pipelines builds the ``codepipeline.Stage`` objects itself and
        ``add_stage()`` takes no condition props, so the condition goes on via
        an L1 override. That has to happen after ``build_pipeline()``, once the
        stages exist to be indexed.
        """
        cfn_pipeline = pipeline.pipeline.node.default_child
        stage_names = [stage.stage_name for stage in pipeline.pipeline.stages]
        try:
            stage_index = stage_names.index(stage_name)
        except ValueError:
            raise ValueError(
                f"no {stage_name!r} stage in the pipeline; found {stage_names}"
            ) from None

        # Raw CloudFormation shape, so the keys are CFN property names rather
        # than the L2's Python ones.
        cfn_pipeline.add_property_override(
            f"Stages.{stage_index}.OnSuccess",
            {
                "Conditions": [
                    {
                        "Result": codepipeline.Result.ROLLBACK.value,
                        "Rules": [
                            {
                                "Name": "BakeTargetResponseTime",
                                "RuleTypeId": {
                                    "Category": "Rule",
                                    "Owner": "AWS",
                                    "Provider": "CloudWatchAlarm",
                                    "Version": "1",
                                },
                                "Configuration": {
                                    "AlarmName": alarm_name,
                                    "WaitTime": str(bake_period_minutes),
                                },
                                "InputArtifacts": [],
                            }
                        ],
                    }
                ]
            },
        )

        # The rule runs under the pipeline's service role and has to read the
        # alarm's state. Scoped to this one alarm - cloudwatch:DescribeAlarms
        # accepts an alarm ARN, so no wildcard and no AwsSolutions-IAM5
        # exception is needed here.
        #
        # The rule omits `Region`, so CodePipeline looks for the alarm in the
        # pipeline's own region. A `deployment_env` in another region would
        # also need `Region` set on the rule and a cross-region artifact store.
        pipeline.pipeline.role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["cloudwatch:DescribeAlarms"],
                resources=[
                    self.format_arn(
                        service="cloudwatch",
                        resource="alarm",
                        resource_name=alarm_name,
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        account=alarm_account,
                        region=alarm_region,
                    )
                ],
            )
        )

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
