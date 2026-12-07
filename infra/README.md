# infra: the cloud replica on AWS

Terraform for the read-only copy of the dashboard that runs on AWS. The plan,
the decisions and the costs are in
[docs/cloud-replica.md](../docs/cloud-replica.md). Each `.tf` file starts with
what it builds and why.

```
viewer -> CloudFront (cache) -> Lambda function URL -> the server image -> DynamoDB
                                                                              ^
                                               the Pi's replicator writes ----+  (Phase 4)
```

## Before any command

```bash
aws sts get-caller-identity   # must show user/claude-agent
```

If the session has expired, run `aws login` again. Terraform reads that
session; there are no access keys and no `.tfvars` file.

## Everyday use

```bash
cd infra
terraform init      # once per checkout
terraform plan      # read-only: shows what would change
terraform apply     # shows the same plan, then asks before changing anything
```

`terraform output` prints the replica's URL and the names of what was built.
Three outputs contain the AWS account ID (`ecr_repository_url`,
`deploy_role_arn`, `alarm_topic_arn`). This repo is public: keep them out of
files, commit messages and CI logs.

## Building it from nothing

Lambda can't create a function from an image that isn't in the repository
yet, so the first build goes in three steps.

1. The image repository:

   ```bash
   terraform apply -target=aws_ecr_repository.app \
     -target=aws_ecr_lifecycle_policy.app -target=aws_ecr_repository_policy.app
   ```

2. The first image, from the repo root:

   ```bash
   REPO=$(terraform -chdir=infra output -raw ecr_repository_url)
   aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
   docker buildx build --platform linux/amd64 --provenance=false --sbom=false \
     --tag "$REPO:latest" --push .
   docker logout "${REPO%%/*}"
   ```

   `--provenance=false --sbom=false` matter: with them off, the push is one
   plain image. With them on, Docker pushes an image index, which Lambda
   refuses.

3. Everything else:

   ```bash
   terraform apply
   ```

   CloudFront takes a few minutes. Then
   `curl "$(terraform output -raw cloud_url)/api/health"` answers
   `{"status":"ok"}`.

## Putting out a new image by hand

Phase 5 has GitHub Actions do this on a push to `main`. Until then, push as
in step 2 and point the function at the image:

```bash
aws lambda update-function-code --function-name airmon-replica --image-uri "$REPO:latest"
```

Terraform creates the function but ignores its image afterwards, so an
`apply` never rolls a deploy back.

## Not managed here

- The state bucket (made by hand, so Terraform can't delete its own state).
- The replicator's access key. It was made with the CLI in Phase 4 and exists
  only on the Pi: Terraform would store the secret in its state.
- The account's zero-spend budget.
- Who the alarm emails. The address stays out of this repo, so it is one
  command, run once, and then a click on the link AWS sends:

  ```bash
  aws sns subscribe --protocol email --notification-endpoint you@example.com \
    --topic-arn "$(terraform output -raw alarm_topic_arn)"
  ```

## Taking it down

`terraform destroy` removes everything above. The repository must be empty
first (`aws ecr batch-delete-image`), and so must the replicator's key list
(`aws iam delete-access-key --user-name airmon-replicator`): AWS won't delete
a user that still has a key. The table's data goes with the table; the
replicator's backfill (`python -m app.replicate --backfill` on the Pi) can
rebuild it.
