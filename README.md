# 2048 Game - ECS Deployment Demo

A containerized version of the classic 2048 game, deployed to Amazon ECS Fargate with AWS CDK (Python).

## Layout

| Path | What it is |
| --- | --- |
| `app/` | Docker build context: the `Dockerfile` and the static `game/` assets |
| `infra/` | CDK app that builds the image and deploys it |

## Architecture

`cdk deploy` builds `app/Dockerfile` locally, pushes it to the CDK bootstrap ECR repository
(no pre-created repo needed), and stands up:

- A VPC across 2 AZs — public subnets for the load balancer, private-with-egress subnets for the tasks (1 NAT gateway)
- An ECS cluster with Container Insights enabled
- A Fargate service (2 tasks, 256 CPU / 512 MiB) behind an internet-facing Application Load Balancer
- CPU target-tracking auto scaling (2–6 tasks) and a deployment circuit breaker with rollback
- A CloudWatch log group with 7-day retention

The ALB URL is emitted as the `GameUrl` stack output.

> The listener is plain **HTTP on port 80** with no TLS. For anything beyond a demo, attach an
> ACM certificate and set `redirect_http=True` on the service.

## Run the game locally

```bash
python3 -m http.server 8080 --directory app/game
# or
docker build -t 2048 app && docker run -p 8080:80 2048
```

## Deploy

Prerequisites: CDK CLI (`npm i -g aws-cdk`), Python 3.9+, Docker running, AWS credentials.

```bash
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cdk bootstrap        # once per account/region
cdk synth            # validate — writes cdk.out/
cdk deploy
```

Tear down with `cdk destroy`.

## Credits

Forked from [Gabriele Cirulli's 2048](https://github.com/gabrielecirulli/2048).
