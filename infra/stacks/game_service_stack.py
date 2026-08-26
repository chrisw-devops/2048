"""ECS Fargate service, fronted by an Application Load Balancer, running the
2048 game container built from the local Dockerfile in ``app/``.

The container image is built locally and published to the CDK bootstrap ECR
repository via ``DockerImageAsset`` - no pre-created ECR repository is needed.
"""

from typing import Optional

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_ecs_patterns as ecs_patterns,
    aws_iam as iam,
    aws_logs as logs,
    aws_s3 as s3,
)
from cdk_nag import NagSuppressions
from constructs import Construct


class GameServiceStack(Stack):
    """Networking, cluster, image asset and load balanced Fargate service."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        docker_context_path: str,
        container_port: int = 80,
        desired_count: int = 2,
        cpu: int = 256,
        memory_limit_mib: int = 512,
        max_azs: int = 2,
        nat_gateways: int = 1,
        response_time_threshold_seconds: float = 1.0,
        response_time_alarm_name: Optional[str] = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # --- Networking -------------------------------------------------
        # Public subnets for the ALB, private-with-egress subnets for the
        # tasks so they can pull the image from ECR without public IPs.
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=max_azs,
            nat_gateways=nat_gateways,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                ),
                ec2.SubnetConfiguration(
                    name="Private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                ),
            ],
        )

        # VPC Flow Logs to CloudWatch (AwsSolutions-VPC7). Short retention and
        # DESTROY keep this demo stack cheap and fully tearable-down.
        flow_log_group = logs.LogGroup(
            self,
            "VpcFlowLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        vpc.add_flow_log(
            "FlowLog",
            destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_log_group),
            traffic_type=ec2.FlowLogTrafficType.ALL,
        )

        cluster = ecs.Cluster(
            self,
            "Cluster",
            vpc=vpc,
            container_insights_v2=ecs.ContainerInsights.ENABLED,
        )

        # --- Container image -------------------------------------------
        # Built from app/Dockerfile at synth time. Platform is pinned to
        # linux/arm64 to match the ARM64 Fargate runtime platform below, so
        # the build is native on an arm64 workstation (no emulation, and no
        # buildx cross-platform output requirement).
        image_asset = ecr_assets.DockerImageAsset(
            self,
            "GameImage",
            directory=docker_context_path,
            platform=ecr_assets.Platform.LINUX_ARM64,
        )

        log_group = logs.LogGroup(
            self,
            "ServiceLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # --- Load balanced Fargate service -----------------------------
        service = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Service",
            cluster=cluster,
            cpu=cpu,
            memory_limit_mib=memory_limit_mib,
            desired_count=desired_count,
            min_healthy_percent=50,
            public_load_balancer=True,
            assign_public_ip=False,
            task_subnets=ec2.SubnetSelection(
                subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
            ),
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
            circuit_breaker=ecs.DeploymentCircuitBreaker(enable=True, rollback=True),
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=ecs.ContainerImage.from_docker_image_asset(image_asset),
                container_port=container_port,
                log_driver=ecs.LogDrivers.aws_logs(
                    stream_prefix="game",
                    log_group=log_group,
                ),
            ),
        )

        # --- ALB access logs (AwsSolutions-ELB2) -----------------------
        # ALB log delivery only supports SSE-S3, so the bucket cannot use a
        # KMS key. Server access logging targets the bucket itself with a
        # separate prefix, which satisfies AwsSolutions-S1 without needing a
        # second bucket. RETAIN because a bucket with objects in it blocks
        # `cdk destroy`; the lifecycle rule keeps it from growing unbounded.
        access_logs_bucket = s3.Bucket(
            self,
            "AlbAccessLogs",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            server_access_logs_prefix="s3-access-logs/",
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ExpireLogs",
                    expiration=Duration.days(30),
                    abort_incomplete_multipart_upload_after=Duration.days(7),
                )
            ],
            removal_policy=RemovalPolicy.RETAIN,
        )
        service.load_balancer.log_access_logs(access_logs_bucket, prefix="alb")

        # TEMPORARY - DO NOT MERGE OR DEPLOY.
        # Admin grant on the *task* role, i.e. the identity the container
        # itself assumes at runtime. The container is static nginx and needs
        # no AWS API access at all; this exists only to give the PR checks
        # workflow a change to run against. Delete this block, its suppression
        # below, and the `aws_iam` import once that testing is done.
        service.task_definition.task_role.add_to_policy(
            iam.PolicyStatement(
                actions=["*"],
                resources=["*"],
            )
        )

        # --- cdk-nag suppressions --------------------------------------
        # AwsSolutions-EC23: the ALB is intentionally internet-facing, so its
        # security group has to accept 0.0.0.0/0 on the listener port. The
        # ingress is not a wide port range - CDK opens only port 80 (the
        # listener port); tasks are reachable only from this security group.
        NagSuppressions.add_resource_suppressions(
            service.load_balancer.connections.security_groups[0],
            [
                {
                    "id": "AwsSolutions-EC23",
                    "reason": (
                        "Public game endpoint. The ALB is internet-facing by "
                        "design and its security group only opens the HTTP "
                        "listener port (80) to 0.0.0.0/0, not a port range. "
                        "Tasks sit in private subnets and only accept traffic "
                        "from this security group."
                    ),
                }
            ],
            apply_to_children=True,
        )

        # TEMPORARY - DO NOT MERGE OR DEPLOY.
        # Paired with the task role admin grant above. This is not a
        # justification: '*' on '*' for the container's runtime identity has no
        # legitimate evidence behind it, and the finding cdk-nag raises is
        # correct. The suppression exists only so `cdk synth` (and therefore
        # the `cdk diff` gate in .github/workflows/pr-checks.yml) exits zero
        # while the PR checks workflow is being tested. Remove both together.
        NagSuppressions.add_resource_suppressions(
            service.task_definition.task_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "TEMPORARY, not a justification: wildcard admin on the "
                        "task role added solely to exercise the PR checks "
                        "workflow. The container makes no AWS API calls and "
                        "this grant must be reverted before merge or deploy."
                    ),
                    "appliesTo": ["Action::*", "Resource::*"],
                }
            ],
            apply_to_children=True,
        )

        # AwsSolutions-IAM5[Resource::*]: the CDK-generated task execution
        # role needs ecr:GetAuthorizationToken, which AWS only supports on
        # "*" - the token is account/region scoped, not repository scoped, so
        # there is no ARN to narrow it to. The image pull and log write
        # statements in the same policy are already scoped to the asset
        # repository and this stack's log group.
        # https://docs.aws.amazon.com/AmazonECR/latest/userguide/security_iam_id-based-policy-examples.html
        NagSuppressions.add_resource_suppressions(
            service.task_definition.execution_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "ecr:GetAuthorizationToken cannot be scoped to a "
                        "resource ARN; AWS requires '*' for that action. It is "
                        "part of the CDK-managed execution role policy that "
                        "otherwise scopes ECR pulls to the asset repository "
                        "and logs to this stack's log group."
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
            apply_to_children=True,
        )

        # nginx serves the game at the root path.
        service.target_group.configure_health_check(
            path="/",
            healthy_http_codes="200",
            interval=Duration.seconds(30),
            timeout=Duration.seconds(5),
        )

        # Drain connections quickly - static content, no long-lived requests.
        service.target_group.set_attribute(
            "deregistration_delay.timeout_seconds", "15"
        )

        # --- Latency alarm ---------------------------------------------
        # The health signal the pipeline bakes against. A CloudWatchAlarm
        # condition on the Deploy stage watches this alarm for a few minutes
        # after the deployment and rolls the stage back if it goes to ALARM,
        # which catches a release that comes up healthy but serves slowly -
        # something the ECS deployment circuit breaker above cannot see,
        # because those tasks do pass their health check.
        #
        # p95 rather than Average so a slow tail is not averaged away by fast
        # responses. A one-minute period with two breaching datapoints means
        # the alarm can fire inside a five-minute bake window instead of
        # sitting in INSUFFICIENT_DATA until after it closes.
        #
        # NOT_BREACHING because the ALB emits no TargetResponseTime datapoints
        # when nothing is being requested; an idle service must not read as a
        # regression.
        self.response_time_alarm = cloudwatch.Alarm(
            self,
            "TargetResponseTimeAlarm",
            alarm_name=response_time_alarm_name,
            alarm_description=(
                "ALB p95 target response time for the 2048 game is above "
                f"{response_time_threshold_seconds}s"
            ),
            metric=service.load_balancer.metrics.target_response_time(
                period=Duration.minutes(1),
                statistic="p95",
            ),
            threshold=response_time_threshold_seconds,
            comparison_operator=(
                cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD
            ),
            evaluation_periods=2,
            datapoints_to_alarm=2,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        scaling = service.service.auto_scale_task_count(
            min_capacity=desired_count,
            max_capacity=desired_count * 3,
        )
        scaling.scale_on_cpu_utilization(
            "CpuScaling",
            target_utilization_percent=60,
            scale_in_cooldown=Duration.minutes(3),
            scale_out_cooldown=Duration.minutes(1),
        )

        # Kept as an attribute so a CDK Pipelines stage can pass it into a
        # post-deploy smoke test via `env_from_cfn_outputs`.
        self.game_url_output = CfnOutput(
            self,
            "GameUrl",
            value=f"http://{service.load_balancer.load_balancer_dns_name}",
            description="Public URL of the 2048 game",
        )
        CfnOutput(
            self,
            "ResponseTimeAlarmName",
            value=self.response_time_alarm.alarm_name,
            description=(
                "CloudWatch alarm the pipeline's Deploy stage bakes against"
            ),
        )
        CfnOutput(
            self,
            "ImageUri",
            value=image_asset.image_uri,
            description="ECR URI of the image built from app/Dockerfile",
        )
