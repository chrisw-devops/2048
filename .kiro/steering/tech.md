# Tech Stack

## Game (`app/game/`)

- Plain HTML5, CSS3 (compiled from SCSS), and vanilla JavaScript (ES5-style, no ES modules, no build transpilation)
- No JS framework, no package manager, no bundler — scripts are loaded directly via `<script>` tags in `app/game/index.html`, in dependency order (polyfills first, then managers/UI, then `application.js` which bootstraps the game)
- No package.json / npm dependencies for the game
- SCSS (`app/game/style/main.scss`, `helpers.scss`) compiles to the checked-in `app/game/style/main.css`. There is no automated build step in-repo — if editing `.scss` files, compile with any Sass compiler (e.g. `sass app/game/style/main.scss app/game/style/main.css`) and commit the resulting CSS.
- Custom webfont: Clear Sans (`app/game/style/fonts/`)
- Browser polyfills included directly as separate files: `bind_polyfill.js`, `classlist_polyfill.js`, `animframe_polyfill.js` — needed for older browser support, don't remove

## Container

- `app/Dockerfile` builds on `public.ecr.aws/nginx/nginx:alpine`, copies `game/` into the nginx docroot, serves on port 80
- Includes a Docker `HEALTHCHECK` hitting `http://localhost/`
- Build context is `app/`, so `COPY game/ ...` is relative to that directory

## Infrastructure (`infra/`)

- AWS CDK v2, Python (`aws-cdk-lib`, pinned in `infra/requirements.txt`)
- Requires the CDK CLI (`npm i -g aws-cdk`), Python 3.9+, and a running Docker daemon (the image is built locally at deploy time)
- The image is built from `app/Dockerfile` via `aws_ecr_assets.DockerImageAsset` and published to the CDK bootstrap `container-assets` ECR repository. There is no separately managed ECR repo.
- Image platform is pinned to `linux/amd64` and the task to `X86_64`/`LINUX`, so builds on arm64 machines (Apple Silicon) still run on Fargate
- Runtime: ECS Fargate service behind an internet-facing Application Load Balancer, built with `ecs_patterns.ApplicationLoadBalancedFargateService`
- Networking: dedicated VPC, 2 AZs, 1 NAT gateway. ALB in public subnets, tasks in `PRIVATE_WITH_EGRESS` subnets with no public IPs.
- Listener is plain HTTP on port 80 — no TLS/ACM certificate. Add `certificate` + `redirect_http=True` to the service props before treating this as production.
- Logs go to a CloudWatch log group with 7-day retention and `RemovalPolicy.DESTROY`
- Target-tracking auto scaling on CPU (60%), plus deployment circuit breaker with rollback

## Common Commands

Serve the game locally without Docker:
```bash
python3 -m http.server 8080 --directory app/game
```

Build and run the container locally:
```bash
docker build -t 2048 app
docker run -p 8080:80 2048
```

CDK (from `infra/`):
```bash
cd infra
source .venv/bin/activate          # first time: python3 -m venv .venv
pip install -r requirements.txt
cdk synth                          # writes cdk.out/Game2048Stack.template.json
cdk bootstrap                      # once per account/region
cdk deploy                         # builds + pushes the image, then deploys
cdk destroy
```

There are no test suites, linters, or CI configs in this repo.
