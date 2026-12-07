# infra: the cloud replica on AWS

Terraform for the read-only copy of the dashboard that runs on AWS. The plan,
the decisions and the costs are in
[docs/cloud-replica.md](../docs/cloud-replica.md). Each `.tf` file starts with
what it builds and why.

```
viewer -> CloudFront (cache) -> Lambda function URL -> the server image -> DynamoDB
          cloud.airmon.utoker.com                                             ^
                                               the Pi's replicator writes ----+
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

## Deploys

A push to `main` deploys the server image from GitHub Actions (the
`deploy-aws` job in `.github/workflows/deploy.yml`): build and push the
image, point the function at it, make one request so the slow first start is
not a viewer's, clear CloudFront's cache, and check the dashboard loads.
Terraform creates the function but ignores its image afterwards, so an
`apply` never rolls a deploy back.

The job holds no AWS key. It trades a short-lived token from GitHub for the
`airmon-deploy` role (`iam.tf`), which AWS gives to a run on this repo's
`main` branch and to nothing else. Two settings tie the workflow to what
Terraform built:

- The repo's Actions secret `AWS_DEPLOY_ROLE_ARN`. It is a secret and not a
  variable because the ARN holds the account ID. Set it without printing it:

  ```bash
  terraform output -raw deploy_role_arn | gh secret set AWS_DEPLOY_ROLE_ARN --repo utoker/airmon
  ```

- `DISTRIBUTION_ID` in the workflow file, which must equal
  `terraform output distribution_id`. It only changes if the distribution is
  destroyed and rebuilt.

## The hostname

`cloud.airmon.utoker.com` needs two DNS records. The zone is at Cloudflare,
so Terraform does not manage them. Both are CNAME records and both must be
DNS-only (grey cloud, `"proxied": false`): Cloudflare's free certificate
does not cover a name two levels under `utoker.com`, and CloudFront serves
its own certificate.

| Record | Points at | Printed by |
|---|---|---|
| the certificate's validation record | a name under `acm-validations.aws` | `terraform output certificate_validation_records` |
| `cloud.airmon.utoker.com` | the distribution's `cloudfront.net` name | `terraform output cloudfront_domain` |

Keep the validation record. AWS checks it again each time it renews the
certificate, and renewal is automatic only while the record exists. While
it exists, a certificate for the same name in the same account validates
without a new record, so a rebuild of `infra/` does not need one.

They were created with the Pi's Cloudflare token, on the Pi, so the token
never left it. Fill in the name and the target, and run it once per record:

```bash
ssh airmon 'sudo bash -s' <<'EOF'
. /etc/homelab/cloudflare.env
curl -sS -X POST "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID_UTOKER/dns_records" \
  -H "Authorization: Bearer $CF_API_TOKEN" -H "Content-Type: application/json" \
  --data '{"type":"CNAME","name":"<name>","content":"<target>","ttl":1,"proxied":false}'
EOF
```

The answer is JSON that starts with `"success":true` and repeats the record.

## Building it from nothing

Lambda can't create a function from an image that isn't in the repository
yet, and CloudFront can't use a certificate that isn't issued yet, so the
first build goes in steps.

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

3. The certificate, if its validation record is not in DNS yet ("The
   hostname" above; skip this step if it is):

   ```bash
   terraform apply -target=aws_acm_certificate.cloud
   terraform output certificate_validation_records   # create this record
   ```

4. Everything else:

   ```bash
   terraform apply
   ```

   It waits until AWS has issued the certificate (a few minutes once the
   validation record exists; it gives up after 75), and CloudFront takes a
   few minutes more. Then point the hostname's record at
   `terraform output cloudfront_domain`, and
   `curl "$(terraform output -raw cloud_url)/api/health"` answers
   `{"status":"ok"}`.

5. The two settings under "Deploys" above, so the next push to `main` can
   deploy.

## Putting out a new image by hand

GitHub Actions does this on every push to `main` ("Deploys" above). By hand,
for when Actions can't: push as in step 2 with `--pull` added, then point
the function at the image and clear the cache.

```bash
aws lambda update-function-code --function-name airmon-replica --image-uri "$REPO:latest" > /dev/null
aws lambda wait function-updated --function-name airmon-replica
curl "$(terraform -chdir=infra output -raw cloud_url)/api/health?since=$(date +%s)"
aws cloudfront create-invalidation --paths '/*' \
  --distribution-id "$(terraform -chdir=infra output -raw distribution_id)"
```

The `curl` takes the new image's slow first start. `since` makes the URL
one CloudFront has not cached, so the request reaches the function.

To go back to the image before the last deploy (the repository keeps two),
find its digest with `aws ecr describe-images --repository-name airmon` and
run the same commands with `--image-uri "$REPO@sha256:<digest>"`.

## Not managed here

- The state bucket (made by hand, so Terraform can't delete its own state).
- The replicator's access key. It was made with the CLI in Phase 4 and exists
  only on the Pi: Terraform would store the secret in its state.
- The account's zero-spend budget.
- The hostname's two DNS records at Cloudflare ("The hostname" above).
- The repo's `AWS_DEPLOY_ROLE_ARN` secret ("Deploys" above).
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
