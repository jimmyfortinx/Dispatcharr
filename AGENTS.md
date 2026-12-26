# AGENTS

This is a fork of Dispatcharr. `dev` is the deployed branch and the base of pull requests.

## Follow a deployment

A push to `dev` runs `.github/workflows/ci.yml`, which publishes the `:dev` image.
The cluster then deploys that image by itself.

- After a push to `dev`, run `scripts/watch_deploy.sh <commit>` once, in the background.
  It exits when the commit is live, or at the first failed job with the failed tests.
- Do not poll the pipeline, Argo CD or the pod yourself while it runs.
- Exit codes: 0 live, 1 pipeline failed, 2 not live in time, 3 bad usage or no pipeline.
- The live URL is private and this repository is public: never commit it. The script
  reads `DISPATCHARR_URL`, or `git config dispatcharr.url`.

## Backend tests

- `scripts/ci_test_shards.py` splits the test packages into the parallel CI jobs. A new
  package runs in the `other` shard until it is listed.
- `scripts/ci_bootstrap_backend.sh <labels>` runs tests as CI does, inside the
  `ghcr.io/dispatcharr/dispatcharr:base` container.
