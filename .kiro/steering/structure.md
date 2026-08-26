# Project Structure

```
2048/
├── README.md
├── .github/
│   └── workflows/
│       └── pr-checks.yml   # PR checks; runs on the CodeBuild-hosted runner from PipelineStack
├── app/                    # the deployable container: everything served to the browser
│   ├── Dockerfile          # nginx:alpine image serving game/ on port 80
│   └── game/
│       ├── index.html      # entry point; loads all scripts/styles
│       ├── favicon.ico
│       ├── meta/           # apple touch icons / startup images
│       ├── style/
│       │   ├── main.scss   # source styles (partials via helpers.scss)
│       │   ├── main.css    # compiled output, checked into git
│       │   └── fonts/      # Clear Sans webfont + its own css
│       └── js/
│           ├── application.js              # bootstraps GameManager on load
│           ├── game_manager.js             # core game logic/state, move & merge rules
│           ├── grid.js                     # grid data structure (cells, positions)
│           ├── tile.js                     # tile model (position, value)
│           ├── html_actuator.js            # DOM rendering of grid/tiles/score/messages
│           ├── keyboard_input_manager.js   # input: keyboard, touch/swipe, restart/retry
│           ├── local_storage_manager.js    # persistence of game state, score, best score
│           ├── animframe_polyfill.js
│           ├── bind_polyfill.js
│           └── classlist_polyfill.js
└── infra/                  # AWS CDK app (Python) — deploys app/ to ECS Fargate
    ├── app.py              # CDK entry point; instantiates Game2048Stack (+ optional pipeline), applies cdk-nag Aspect
    ├── cdk.json            # CDK Toolkit config ("app": "python3 app.py")
    ├── requirements.txt    # aws-cdk-lib, constructs, cdk-nag
    ├── requirements-dev.txt
    ├── .gitignore          # ignores .venv, cdk.out, __pycache__
    ├── .venv/              # local virtualenv (not committed)
    ├── stacks/
    │   ├── __init__.py
    │   ├── game_service_stack.py   # VPC, ECS cluster, DockerImageAsset, ALB + Fargate service
    │   └── pipeline_stack.py       # GameStage + PipelineStack: CodePipeline that synths and deploys
    │                               # the stage, plus the PR-checks GitHub Actions runner project
    └── tests/
        ├── __init__.py                  # makes pytest put infra/ on sys.path
        └── test_game_service_stack.py   # synth-only assertions on the generated template
```

## Conventions — game code (`app/game/`)

- Each `.js` file defines a single constructor/module attached to the global scope (e.g. `GameManager`, `Grid`, `Tile`) — no module system (no CommonJS/ES modules)
- Prototype-based "classes": methods defined via `Thing.prototype.method = function () {}`
- `game_manager.js` is the central coordinator: wires together `InputManager`, `Actuator`, and `StorageManager` (dependency injection via constructor params), and owns the game loop logic (move, merge, win/loss detection)
- `html_actuator.js` is the only file that touches the DOM for rendering — keep rendering logic there, not in `game_manager.js` or `grid.js`
- `keyboard_input_manager.js` is the only file that binds input events (keydown, touch, click) — emits events (`move`, `restart`, `keepPlaying`) that `game_manager.js` listens to via `.on()`
- Script load order in `index.html` matters: polyfills → input/actuator → grid/tile → storage → game_manager → application. Preserve this order if adding new scripts.
- Load event to bootstrap the game lives in `application.js`

## Conventions — infrastructure (`infra/`)

- Python CDK v2. `GameServiceStack` covers network, cluster, image asset and service; `PipelineStack` covers CI/CD. Stack classes live under `stacks/`, one file per stack
- `pipeline_stack.py` holds both `PipelineStack` and the `GameStage` (`cdk.Stage`) it deploys. A Stage is not a stack, so it does not get its own file; it lives with the pipeline that adds it
- Anything a pipeline step needs from a deployed stack is exposed as an attribute on the stack, then re-exposed on the stage — that is why `GameServiceStack` keeps its ALB URL `CfnOutput` as `self.game_url_output` (the smoke test reads it via `env_from_cfn_outputs`). That only works for pipeline *steps*, which resolve outputs at run time. A pipeline *stage condition* is static in the pipeline's own template, so values it needs (the alarm name) are passed down into the stage instead of read back out
- Prefer L2/L3 constructs (`ecs_patterns.ApplicationLoadBalancedFargateService`) over raw `Cfn*` resources
- No physical resource names are hardcoded — CDK generates them so the stack can be deployed more than once per account. The one named resource is the response time alarm, and only when the pipeline deploys it: a CodePipeline stage condition can only name its alarm as a literal string, so `PipelineStack` derives one from its own stack name and passes it down. Standalone deploys leave the prop unset and keep the generated name. The second is the GitHub Actions runner project: GitHub routes a job by a `runs-on` label built from the project's physical name, and that label is a literal in `.github/workflows/pr-checks.yml`. Both exceptions share the same cause — a name that has to appear as a literal string somewhere CloudFormation cannot reach
- The Docker build context is passed into the stack as the `docker_context_path` prop from `app.py`, resolved from the repo root via `pathlib`. Don't hardcode relative paths inside the stack, they break when `cdk` runs from a different cwd
- Tunables (`cpu`, `memory_limit_mib`, `desired_count`, `container_port`, `max_azs`, `nat_gateways`, `response_time_threshold_seconds` on the service stack; `bake_period_minutes`, `runner_project_name`, `runner_workflow_name`, `diffable_stack_names`, `manage_github_source_credential` on the pipeline stack) are keyword-only constructor props with defaults, not environment variable lookups
- `app/` is the Docker build context, so anything the image needs must live under `app/`. The `Dockerfile` `COPY game/ ...` path is relative to `app/`
- App-wide concerns (tags, cdk-nag Aspects) are applied in `app.py` against the `App` scope, not inside individual stacks, so they cover any stack added later
- cdk-nag rule suppressions belong next to the resource they excuse, via `NagSuppressions` in the stack module — not as blanket stack-level suppressions in `app.py`. In `pipeline_stack.py` that means suppressing on the `CodePipeline` construct subtree (which is where the findings originate) rather than on the stack, and separately on the runner project, which sits outside that subtree
- Account-specific values that cannot have a sensible default (the CodeStar connection ARN, the GitHub repo) come from CDK context in `app.py` under the `pipeline:` prefix, not from constructor defaults. The pipeline stack is only instantiated when `pipeline:connectionArn` is set, so plain `cdk synth` stays a single-stack app
- Tests live in `infra/tests/`, one `test_<stack_module>.py` per stack, and assert against the synthesized template via `aws_cdk.assertions.Template.from_stack`. `tests/__init__.py` must stay so pytest adds `infra/` to `sys.path` and `from stacks... import` resolves; run pytest from `infra/`
- Test fixtures build the `App` with the `context` block loaded from `cdk.json` so feature flags match CLI synth. Synth once per module (module-scoped fixture) rather than per test
