# Product

2048 game — a static web implementation of the classic sliding-tile puzzle game, where the player merges numbered tiles by moving them with arrow keys until reaching 2048.

This repo is a fork of Gabriele Cirulli's original 2048 game, repurposed as a demo for deploying a static web app to Amazon ECS via a containerized nginx server. Deployment is defined as code with AWS CDK (Python) in `infra/` — ECS Fargate behind an Application Load Balancer, with the image built from the local `app/Dockerfile`.

Core gameplay:
- 4x4 grid, tiles start at 2, merge on collision to double value (2 -> 4 -> 8 ... -> 2048)
- Controls: arrow keys (desktop), swipe gestures (touch)
- Score and best-score tracked and persisted via local storage
- Win state at 2048 tile, with "keep playing" option to continue past it
