# 2048 Game - ECS Deployment Demo

A containerized version of the classic 2048 game, deployed to Amazon ECS Fargate with AWS CDK (Python).

## Layout

| Path | What it is |
| --- | --- |
| `app/` | Docker build context: the `Dockerfile` and the static `game/` assets |
| `infra/` | CDK app that builds the image and deploys it |
| `.github/workflows/` | Pull request checks, run on a CodeBuild-hosted GitHub Actions runner |

## Architecture

`cdk deploy` builds `app/Dockerfile` locally, pushes it to the CDK bootstrap ECR repository
(no pre-created repo needed), and stands up:

- A VPC across 2 AZs — public subnets for the load balancer, private-with-egress subnets for the tasks (1 NAT gateway)
- An ECS cluster with Container Insights enabled
- A Fargate service (2 tasks, 256 CPU / 512 MiB, ARM64/Graviton) behind an internet-facing Application Load Balancer
- CPU target-tracking auto scaling (2–6 tasks) and a deployment circuit breaker with rollback
- A CloudWatch alarm on the load balancer's p95 `TargetResponseTime` (breaching above 1s), used as the health signal the pipeline bakes against
- CloudWatch log groups (7-day retention) for the container logs and for VPC flow logs
- An S3 bucket for ALB access logs (SSE-S3, public access blocked, 30-day expiry)

The ALB URL is emitted as the `GameUrl` stack output.

Every taggable resource gets `Project=2048-ecs-demo`, `CostCentre=NGDE` and `Owner=Chris`, applied at
App scope in `infra/app.py` so the tags cover any stack added later.

> The listener is plain **HTTP on port 80** with no TLS. For anything beyond a demo, attach an
> ACM certificate and set `redirect_http=True` on the service.

## Compliance checks

`infra/app.py` applies [cdk-nag](https://github.com/cdklabs/cdk-nag)'s AWS Solutions rule pack as a
CDK Aspect at App scope, so every stack is checked on synth. A CSV report lands in
`cdk.out/AwsSolutions--<stack>-NagReport.csv`.

`cdk synth` passes clean — every finding in the report is either compliant or suppressed with a
documented reason. Two suppressions live next to the resources they excuse in
`game_service_stack.py`.

`AwsSolutions-IAM5` (`Resource::*`) is suppressed on the task execution role: the CDK-generated
policy needs `ecr:GetAuthorizationToken`, which AWS only accepts on `"*"` because the token is
account/region scoped rather than repository scoped. The ECR pull and log-write statements in the
same policy are already scoped to the asset repository and the stack's log group.

`AwsSolutions-EC23` (ALB security group open to `0.0.0.0/0`) is suppressed in
`game_service_stack.py`: the load balancer is internet-facing by design, and only the port-80
listener is opened — the task security group accepts traffic from the ALB group alone.

The pipeline stack suppresses `AwsSolutions-IAM5` and `AwsSolutions-CB4` on the `CodePipeline`
construct subtree: the wildcards and the default artifact encryption come from CDK-generated pipeline
internals (pipeline role, CodeBuild roles, asset publishing roles) that can't be tightened without
escape hatches. The artifact bucket the stack owns itself is compliant.

The same two rules are suppressed again on the PR checks runner project, which sits outside that
subtree. Its wildcards are either CDK-generated for its own resources (log streams, report groups) or
unavoidable — CloudFormation stack ARNs end in a generated id suffix, and the bootstrap lookup role
name embeds a qualifier the stack doesn't know. It produces no build artifacts, so there is nothing
for a customer-managed key to encrypt.

cdk-nag is pinned to the 2.x line because that is where rule packs are Aspects — v3 replaced the
Aspect model with the `Validations.of(app).addPlugins(...)` plugin API.

## CI/CD pipeline (optional)

`infra/stacks/pipeline_stack.py` defines a self-mutating [CDK Pipeline](https://docs.aws.amazon.com/cdk/v2/guide/cdk_pipeline.html)
that sources from GitHub through a CodeStar (CodeConnections) connection, so no token or webhook
secret is stored in the account:

```
Source          GitHub via CodeStar Connection
Build/Synth     pip install -r infra/requirements.txt && cdk synth
UpdatePipeline  self mutation
Assets          builds app/Dockerfile on an ARM CodeBuild host, pushes to the bootstrap ECR repo
Deploy          pytest  ->  Deploy-Game2048Stack  ->  smoke test (curl the ALB URL)
                then bake 5 min against the response time alarm, rolling back if it fires
```

The smoke test reads the ALB URL from the stack's `GameUrl` output, polls it until it answers, and
checks the page renders. The pre-deploy step runs the same `infra/tests` suite you can run locally.

### Bake period and automatic rollback

Once the smoke test passes, an [On Success condition](https://docs.aws.amazon.com/codepipeline/latest/userguide/concepts-how-it-works-conditions.html)
holds the Deploy stage open for 5 minutes and polls the response time alarm with a managed
`CloudWatchAlarm` rule. `OK` and `INSUFFICIENT_DATA` let the stage close; `ALARM` fails the condition,
whose result is `ROLLBACK` — CodePipeline re-runs the whole stage from the last successful execution,
redeploying the previous template and image tag.

This covers a different failure than the ECS deployment circuit breaker. The circuit breaker catches
tasks that never pass their health check; the bake period catches a release that comes up healthy but
serves slowly. There is nothing to roll back to on the pipeline's first execution, so the condition
just fails the stage there.

Because the rule names its alarm as a literal string in the pipeline's own template, the alarm name
is fixed by `PipelineStack` (`<pipeline-stack>-Deploy-TargetResponseTime`) and passed down into the
stage. A standalone `Game2048Stack` leaves the name for CDK to generate. Tune the window and the
threshold via `bake_period_minutes` on `PipelineStack` and `response_time_threshold_seconds` on
`GameServiceStack`.

Create and authorize the connection first — a new one stays `PENDING` until you finish the handshake
in the console, and CDK cannot do that for you:

```bash
aws codeconnections create-connection --provider-type GitHub --connection-name github-2048
```

Then deploy the pipeline once by hand. It self-mutates from the repo after that:

```bash
cd infra
cdk deploy Game2048PipelineStack \
  -c pipeline:connectionArn=arn:aws:codeconnections:REGION:ACCOUNT:connection/ID \
  -c pipeline:repository=OWNER/REPO \
  -c pipeline:branch=main
```

That deploy also creates the runner project behind [Pull request checks](#pull-request-checks), which
reuses the same connection.

The pipeline stack is only synthesized when `pipeline:connectionArn` is supplied, so the plain
`cdk synth` / `cdk deploy` flow under [Deploy](#deploy) is unaffected. Note the pipeline deploys the game
under the stack name `Deploy-Game2048Stack`, which is separate from a hand-deployed `Game2048Stack` —
running both gives you two VPCs and two load balancers.

## Pull request checks

The pipeline covers merges. Pull requests are handled by `.github/workflows/pr-checks.yml`, which runs
on a [CodeBuild-hosted GitHub Actions runner](https://docs.aws.amazon.com/codebuild/latest/userguide/action-runner.html)
that `PipelineStack` provisions alongside the pipeline — an ARM Graviton container that CodeBuild
registers as an ephemeral self-hosted runner, runs one job on, then throws away. The workflow keeps
ordinary GitHub Actions syntax; only the compute moves into the account.

Four steps: install the Python dependencies, run `pytest`, run `cdk diff` against the deployed stack,
then have [Kiro CLI](https://kiro.dev/docs/cli/headless/) review the diff for CDK best practices and
security issues in headless mode. `cdk diff` doubles as the cdk-nag gate, since synth fails on
error-level findings. The review output lands in the job summary.

The runner reuses the pipeline's CodeConnections connection, so it still needs no GitHub token in the
account. Two things to know before it works:

- **The review step needs a `KIRO_API_KEY` repository secret.** Generate one at
  [app.kiro.dev](https://app.kiro.dev) and add it under Settings → Secrets and variables → Actions.
  Without it the step is skipped and the rest of the workflow still runs. The agent runs with
  `--trust-tools=fs_read`, so it can read and search the repo but cannot write to it or run commands.
- **CodeBuild's GitHub credential is account-level**, one per server type and region, rather than a
  property of the project. If CodeBuild in this account is already connected to GitHub, creating it
  again fails the deploy — pass `manage_github_source_credential=False` to `PipelineStack` and it will
  use the existing connection.

The connection is wired up in exactly two places, and the split matters. It is registered once as the
account's default GitHub credential (`AWS::CodeBuild::SourceCredential`), and the project's service
role is granted `codeconnections:GetConnection`/`GetConnectionToken`/`UseConnection` on it so CodeBuild
can redeem it for a GitHub token — both when it registers the webhook and when a build clones the repo.
That grant sits in a policy of its own so the project can depend on it; see the comment in
`pipeline_stack.py` before moving it. The connection ARN deliberately does **not** appear on the project's
own `Source.Auth`: that counts as passing a connection to a service, which requires
`codeconnections:PassConnection`, and its `PassedToService` condition doesn't recognise CodeBuild.
Setting it makes CloudFormation reject the project with `User is not authorized to access connection`
however much IAM access the deploy role has.

Fork pull requests are skipped by design: a self-hosted runner executing fork code would be running
arbitrary code with the project's IAM role.

The webhook filters on `WORKFLOW_JOB_QUEUED`, which is the only event CodeBuild processes for a runner
project — pull requests reach it through the workflow's own `on: pull_request` trigger, because
queueing the job is what emits `workflow_job`. A second `WORKFLOW_NAME` filter restricts the project
to this one workflow. GitHub routes a job to the runner by a `runs-on` label built from the project's
physical name, so unlike the rest of the app that project is explicitly named
(`game2048-pr-checks`); the full label is emitted as the `GitHubRunnerLabel` output. Change
`runner_project_name` or `runner_workflow_name` and the workflow's `runs-on` and `name:` must change
to match.

## Infrastructure tests

```bash
cd infra
source .venv/bin/activate
pip install -r requirements-dev.txt
python3 -m pytest tests -q
```

`infra/tests/test_game_service_stack.py` synthesizes the stack and asserts against the generated
template — an internet-facing application load balancer, a Fargate service with a desired count of 2,
and container port 80 wired through the task definition, listener, target group and service
registration. Synth-only, so no AWS credentials and no Docker daemon are required.

## Run the game locally

```bash
python3 -m http.server 8080 --directory app/game
# or
docker build -t 2048 app && docker run -p 8080:80 2048
```

## Deploy

Prerequisites: CDK CLI (`npm i -g aws-cdk`), Python 3.9+, Docker running, AWS credentials.

The image is built for `linux/arm64` to match the ARM64 task platform, so it builds natively on
Apple Silicon. On an x86 machine the build runs under emulation (needs QEMU/binfmt, which Docker
Desktop ships). If you switch one of the two, switch both — `DockerImageAsset`'s `platform` and the
service's `RuntimePlatform` `cpu_architecture` in `infra/stacks/game_service_stack.py`.

```bash
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cdk bootstrap        # once per account/region
cdk synth            # validate — writes cdk.out/, runs cdk-nag
cdk deploy
```

Tear down with `cdk destroy`. The ALB access log bucket is retained on purpose (a non-empty bucket
blocks the delete), so remove it by hand afterwards if you don't want it. The pipeline's artifact
bucket is retained for the same reason.

## Credits

Forked from [Gabriele Cirulli's 2048](https://github.com/gabrielecirulli/2048).
