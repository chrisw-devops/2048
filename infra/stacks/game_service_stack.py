"""ECS Fargate service, fronted by an Application Load Balancer, running the
2048 game container built from the local Dockerfile in ``app/``.

The container image is built locally and published to the CDK bootstrap ECR
repository via ``DockerImageAsset`` - no pre-created ECR repository is needed.
"""

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_ecs_patterns as ecs_patterns,
    aws_logs as logs,
)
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

        cluster = ecs.Cluster(
            self,
            "Cluster",
            vpc=vpc,
            container_insights_v2=ecs.ContainerInsights.ENABLED,
        )

        # --- Container image -------------------------------------------
        # Built from app/Dockerfile at synth time. Platform is pinned to
        # linux/amd64 so the image still runs on X86_64 Fargate when it is
        # built on an arm64 workstation.
        image_asset = ecr_assets.DockerImageAsset(
            self,
            "GameImage",
            directory=docker_context_path,
            platform=ecr_assets.Platform.LINUX_AMD64,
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
                cpu_architecture=ecs.CpuArchitecture.X86_64,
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

        CfnOutput(
            self,
            "GameUrl",
            value=f"http://{service.load_balancer.load_balancer_dns_name}",
            description="Public URL of the 2048 game",
        )
        CfnOutput(
            self,
            "ImageUri",
            value=image_asset.image_uri,
            description="ECR URI of the image built from app/Dockerfile",
        )
