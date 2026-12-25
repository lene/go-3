# go3d Read-Only Lambda Terraform

This stack deploys the issue #128 read-only Lambda migration baseline in `eu-central-1`.

Managed resources:

- DynamoDB tables `go3d-active-games` and `go3d-players`
- S3 archive bucket `go3d-game-archives-<account_id>-eu-central-1`
- S3 model bucket `go3d-models-<account_id>-eu-central-1` (output `model_bucket_name`): the
  promoted generations and match logs of the AlphaZero engine, which
  `go3d.engine.PublishModels` uploads (`docs/model-contract.md`, The model bucket). Private
  like the archive (public access blocked, `BucketOwnerEnforced`, TLS only, SSE AES256),
  versioned, and earlier versions of a replaced object expire after 30 days. A local publish
  uses the operator's credentials (a local admin profile), a cloud training host its role
- Cloud GPU training (`training.tf`, `cloud-run` in `docs/development.md`):
  - the IAM role and instance profile `go3d-training` of the training hosts (output
    `training_instance_profile_name`): `s3:ListBucket` and `s3:GetObject` on the model bucket,
    `s3:PutObject` only on the prefixes `<size>/*` of the training sizes (variable
    `training_sizes`, default 5, 7, 9, 11 and 13), `training/logs/*` and `training/state/*`
    (not on cloud-run's ledger `training/ledger/*`), `s3:DeleteObject` only on
    `training/state/*` (the loop's state that a host mirrors, to resume a run),
    `autoscaling:TerminateInstanceInAutoScalingGroup` only on groups with the tag
    `go3d-training-run` (the host that ends a run ends its group), and
    `AmazonSSMManagedInstanceCore` for Session Manager;
  - the role `go3d-training-terminate` (output `training_terminate_role_arn`), which the
    one-time EventBridge Scheduler schedule of each host or Auto Scaling group assumes to end it
    10 minutes after its deadline: `ec2:TerminateInstances` and
    `autoscaling:DeleteAutoScalingGroup`, only on instances and groups with the tag
    `go3d-training-run`;
  - the cost limits `training_run_limit_usd` (default 10) and `training_month_limit_usd`
    (default 30) as the SSM parameters `/go3d/training/run-limit-usd` and
    `/go3d/training/month-limit-usd` (output `training_limit_parameter_names`), which
    `cloud-run` reads before every launch;
  - the public training status page (`status.tf`): the bucket `go3d-status-<random suffix>`
    (output `status_bucket_name`; no account id in its name), public-read under `status/`
    through its bucket policy (`s3:GetObject` only; ACLs blocked, `BucketOwnerEnforced`, TLS
    only, SSE AES256), served over S3's HTTPS endpoint (output `status_page_url`), with the
    page `status/index.html` from the template `status/index.html` here, with a card per
    training size (`training_sizes`), and the SSM parameter
    `/go3d/training/status-bucket` that names the bucket. The training role gets `s3:PutObject`
    on `status/*.json` only, not on the page. An account-level S3 Block Public Access setting refuses its policy.

  The hosts, their spot requests, their termination schedules and the per-region security
  group `go3d-training` (no ingress) are made by `cloud-run`, not by this stack. Creating the
  instance profile needs the bootstrap's instance-profile rights: re-apply `../bootstrap`
  before the first apply with it
- IAM role `go3d-lambda-readonly-role`
- Lambda function `go3d-read`
- HTTP API routes `GET /health`, `GET /status/{gameId}`, `GET /status/{gameId}/{moveCount}`,
  `GET /archived/{gameId}` and `GET /openGames`, throttled to
  `api_throttling_rate_limit` requests per second (burst `api_throttling_burst_limit`); clients
  over the limit get HTTP 429
- CloudWatch log groups, alarms, the `go3d` dashboard and Logs Insights queries (baseline, per-route latency and errors)
- With `enable_write_routes`: the Lambda function `go3d-read-archive-recovery` (see Archive
  recovery) and the alarms on DynamoDB write operations

All resources receive `Project=go3d`, `Environment=prod`, and `Phase=lambda-migration` tags. Use those tags for Cost Explorer cost allocation after enabling the `Project`, `Environment`, and `Phase` cost allocation tags in the AWS Billing console. The optional `go3d-account-monthly-cost` alarm is account-level because CloudWatch billing metrics are not tag-scoped.

## One-time setup

1. **Bootstrap** (an AWS administrator, once): `../bootstrap` creates the S3 state bucket
   (versioned, encrypted, S3 native locking), the GitHub Actions OIDC provider and two roles:
   - `go3d-github-terraform-plan`: `ReadOnlyAccess` plus state access; assumable from pull
     requests and `master`.
   - `go3d-github-terraform-apply`: `PowerUserAccess`, IAM rights limited to `go3d-*` roles
     and instance profiles, and state access; assumable only by jobs in the GitHub
     `production` environment.

   ```bash
   cd infra/terraform/bootstrap
   terraform init && terraform apply
   terraform output
   ```
   Set `create_github_oidc_provider=false` if the account already has the GitHub OIDC provider.
   Keep the bootstrap's local `terraform.tfstate` safe (it is git-ignored).
2. **GitHub settings**:
   - Repository variables: `TF_STATE_BUCKET`, `AWS_TF_PLAN_ROLE_ARN`, `AWS_TF_APPLY_ROLE_ARN`
     (from `terraform output`).
   - Repository variable `ALARM_EMAIL`: address that receives the CloudWatch alarm
     notifications (production only; `staging.tfvars` opts out). The Terraform apply creates SNS
     topics and sends a confirmation mail per topic (one in `eu-central-1`, one in `us-east-1`
     for the billing alarm); alarms notify nobody until you confirm the subscriptions.
   - Environment `production` with required reviewers (and deployment branch `master`).
3. **Existing resources**: run `./check-existing.sh` with admin credentials (and `GITLAB_TOKEN`
   to check the old GitLab-managed state). Earlier runs of the former `infra/setup-*.sh` scripts
   or an earlier apply may already have created the tables, bucket, role or function. If
   anything exists, either migrate the old state (`terraform init -migrate-state` from the GitLab
   HTTP backend) or `terraform import` the resources before the first apply.
4. **Canary**: after the first apply, set the repository variable `GO3D_API_URL` to
   `terraform output -raw api_base_url`. `.github/workflows/canary.yml` then calls the read routes
   every 15 minutes (see Baseline Metrics).

## CI/CD (`.github/workflows/terraform.yml`)

- **Terraform validate** (every PR and master push touching Terraform, the workflow, `src/main`
  or `build.sbt`): `terraform fmt -check`, `init -backend=false` and `validate` for this stack and
  the bootstrap.
- **Terraform plan** (once the variables are set): builds the Lambda assembly with `sbt assembly`,
  plans against the S3 state with the plan role, shows the plan in the job summary and uploads
  `tfplan`, `tfplan.txt` and the JAR.
- **Terraform apply** (master only, `production` environment): after a reviewer approves, applies
  exactly the uploaded plan with the apply role.

Issue #101 requires CI to produce the reviewed plan before #128 is applied.

## Staging stack

`staging.tfvars` describes a second copy of the stack with `-staging` names, its own state key
(`go3d-staging/terraform.tfstate`) and `enable_write_routes = true`: the Lambda then also serves
`GET /new/{size}[?komi=k]`, `/register/{gameId}/{color}`, `/set/{gameId}/{x}/{y}/{z}` and
`/pass/{gameId}`, with write access to its own tables and to `archives/*` in its own bucket.
Production keeps `enable_write_routes = false` until the cutover (#125).

One-time setup:

1. Re-apply `../bootstrap`, so the apply role also trusts the GitHub environment `staging`.
2. Create the GitHub environment `staging` (deployment branch `master`; reviewers optional).

Deploy: run the Terraform workflow manually on `master` with `environment = staging`. The plan
and apply jobs use the staging state and tfvars; apply runs in the `staging` environment.

Smoke test (tokens from the register responses):

```bash
API="$(terraform output -raw api_base_url)"   # after init with the staging state key
ID=$(curl -s "$API/new/3" | jq -r .id)   # add ?komi=6.5 for another komi
BLACK=$(curl -s "$API/register/$ID/%40" | jq -r .authToken)
WHITE=$(curl -s "$API/register/$ID/O" | jq -r .authToken)
curl -s -H "Authentication: Bearer $BLACK" "$API/set/$ID/2/2/2"
curl -s -H "Authentication: Bearer $WHITE" "$API/pass/$ID"
curl -s -H "Authentication: Bearer $BLACK" "$API/pass/$ID"   # game over: archived to S3
curl -s "$API/status/$ID" | jq .over
```

Full game: set the repository variable `GO3D_STAGING_API_URL` to the staging `api_base_url`, then
run the `Staging gameplay` workflow (`.github/workflows/staging-gameplay.yml`) by hand. It builds
the clients and plays one bot-vs-bot game through the API with `ci/test-gameplay.sh` and
`API_URL`; the bots poll every 500 ms to stay below the API throttling limit. The same works
locally:

```bash
sbt "Universal / packageBin" && unzip -q target/universal/go-3d-*.zip
API_URL="$API" INSTALL_DIR="$(ls -d "$PWD"/go-3d-*/)" BOARD_SIZE=5 POLL_INTERVAL_MS=500 \
  ci/test-gameplay.sh
```

## Load test

Run the `Load test` workflow by hand (`.github/workflows/load-test.yml`), or `ci/load-test.sh`
with `API_URL`. Against staging it plays `games` concurrent games to the end through the write
routes while `status_per_min` status requests per minute hit `/status` (defaults: 100 games, 1000
per minute, 60 s). Against production, which has no write routes before the cutover, it only
loads `/status`. The summary lists count, 429s, 5xx and p50/p95/max per route; any 5xx, unexpected
answer, unfinished game or missing archive fails the run. 429s are expected above the throttling
limit and are counted, not failures. The client-side times include the network, so read the
server-side p95 (API Gateway `IntegrationLatency`, Lambda `Duration`) in CloudWatch.

## Alarms and dashboard

All alarms notify the SNS topic `go3d-alarms` (`alarm_email`; the billing alarm uses its own topic
in `us-east-1`) and treat missing data as not breaching. `terraform output alarm_names` lists them.

- Lambda errors, HTTP API 4xx and 5xx (and the optional Lambda Insights `init_duration` p95)
- DynamoDB `ThrottledRequests` and `SystemErrors` per operation: `GetItem` on the games table,
  `Scan` and `Query` on the players table, and with `enable_write_routes` also `PutItem`,
  `UpdateItem` and `TransactWriteItems` on both tables
- `go3d-read-archive-failures`: a finished game could not be archived to S3. The request still
  succeeds, so no other alarm fires; the game service logs a line containing `ARCHIVE_FAILED`
  (`GameService.ArchiveFailedMarker`), which a log metric filter counts as `ArchiveFailures`.
  Change the marker and the filter pattern together (a unit test checks that they match). The
  alarm clears after a quiet period and sends no all-clear: run the recovery job after every
  notification, because the unarchived game expires 30 days after its last move. Failures inside a
  recovery run are logged in the job's own log group and raise no alarm; read the `failed` list.
- `go3d-account-monthly-cost` (production only; account level, `billing_alarm_threshold_usd`)

The `go3d` dashboard (`go3d-<environment>` outside production; `terraform output dashboard_name`)
shows API requests, errors and latency, Lambda invocations, errors and duration, DynamoDB
throttles, system errors and latency, failed archives and (production) the estimated account
charges.

## Archive recovery

A game that ends while the S3 archive fails stays in DynamoDB without an `archiveKey` and keeps
its 30-day inactivity expiry, so it can vanish unarchived. After the `archive-failures` alarm
fires, run the recovery job by hand (only on stacks with `enable_write_routes`):

```bash
aws lambda invoke --function-name "$(terraform output -raw archive_recovery_function_name)" \
  --cli-binary-format raw-in-base64-out --cli-read-timeout 0 --payload '{}' out.json && cat out.json
```

`--cli-read-timeout 0` keeps the CLI from giving up after 60 s and re-sending the request while the
job (timeout `archive_recovery_timeout_seconds`) is still running. The command exits 0 even when
the function failed: check that the output has no `FunctionError` and that `failed` is empty.

The job scans the games table, archives every finished game without an archive key to S3 and
sets the archive key and the 7-day expiry. It returns `{"archived": [...], "failed": [...]}`
with game ids; failures are logged with the `ARCHIVE_FAILED` marker and the others carry on.
When every game was archived, running it again changes nothing and returns two empty lists; games
in `failed` are tried again. It never deletes data. An unreadable item in the games table is
logged and skipped. If the games
cannot be listed the invocation fails and shows as a Lambda error. Running it against production
changes data in AWS: ask for approval first.

## Teardown

Run the `Terraform destroy` workflow (`.github/workflows/terraform-destroy.yml`) by hand on
`master`, choose the `environment` and type its name again in `confirm`. The plan job lists what
would be deleted; the destroy job then waits for approval in that GitHub environment and applies
exactly the plan you reviewed. Nothing is deleted before that approval.

- Staging sets `archive_force_destroy = true`, so its archive and model buckets go with their
  test objects.
  Terraform destroys with the values stored in state, so apply a change to
  `archive_force_destroy` (run the Terraform workflow) before you destroy.
- Production does not: if its archive bucket still holds game archives, or its model bucket
  model generations, the destroy stops at that bucket and the objects stay. Export them first and empty the bucket yourself if you really
  want it gone.
- The bootstrap stack (state bucket, OIDC provider, plan and apply roles) is not part of this
  and stays until you remove it by hand; its state bucket has `prevent_destroy`.
- Afterwards, unset `GO3D_STAGING_API_URL` (or `GO3D_API_URL` for production), so the staging
  gameplay workflow and the canary skip instead of failing against a missing API.

## Local use

```bash
sbt assembly
cd infra/terraform/go3d-readonly
cp backend.hcl.example backend.hcl   # fill in the bucket name
terraform init -backend-config=backend.hcl
terraform plan -var lambda_jar_path="$(ls ../../../target/scala-*/go-3d-lambda-*.jar)" -out=tfplan
terraform apply tfplan
```

Review the plan before applying. It should include only go3d resources.

## Runtime Checks

```bash
API_BASE_URL="$(terraform output -raw api_base_url)"
curl -i "$API_BASE_URL/health"
curl -i "$API_BASE_URL/openGames"
curl -i "$API_BASE_URL/status/missing-game-id"
```

Expected results:

- `/health` returns HTTP 200 and body `1`
- `/openGames` returns HTTP 200 JSON
- `/status/missing-game-id` returns HTTP 404 JSON

## Baseline Metrics

The canary workflow (`.github/workflows/canary.yml`) calls `/health`, `/openGames` and
`/status/CANARY` every 15 minutes, which includes cold and warm executions. Each run records
status codes and response times in its job summary, and fails on a 5xx or on a response slower
than 10 seconds. GitHub disables scheduled workflows after 60 days without repository activity;
re-enable it in the Actions tab if that happens.

After the canary has run for at least a week, use the `go3d/read/lambda-baseline` Logs Insights
query definition for:

- Lambda cold start p50, p95, p99, and max from `@initDuration`
- Lambda warm duration p50, p95, p99, and max from `@duration`
- Invocation report count

The Lambda logs one JSON access line per invocation (`go3d.server.AccessLog`): `time`, `ip` (the
`requestContext.identity.sourceIp` of the event), `method`, `path`, `route` (the route template,
`unmatched` for none), `status`, `durationMs` and `coldStart` (true at the first invocation in the
JVM). It never contains the `Authentication` header. Two query definitions read it:

- `go3d/read/route-latency`: p50, p95 and max of `durationMs` and the request count per route
- `go3d/read/route-errors`: the count of responses with status 400 or above per route and status

Use CloudWatch metrics and alarms for:

- Lambda errors
- HTTP API `4xx` and `5xx`
- DynamoDB `ThrottledRequests` and `SystemErrors` (all operations above)
- Failed archives of finished games (`ArchiveFailures`)
- S3 bucket object/storage baseline
- Account-level estimated monthly spend
