# DICOM bundling

Sower job that zips each DICOM series in an S3 bucket into one file, written next to the series folder, and registers the zips in indexd.

```
patient_001/brain_mri/t2/image_001.dcm ... image_032.dcm   →   patient_001/brain_mri/t2.zip
```

The zipping runs in AWS, not in the job: the job starts an S3 Batch Operations job that calls a Lambda (`dicom_bundling/bundler.py`) once per series. The Lambda streams the images into the zip, computes the zip's MD5 and size, and reads a few allow-listed fields from the first image's DICOM header. The job then reads those from the Batch Operations completion report, and creates one indexd record per zip.

## How it works

1. The job checks the request, and asks Arborist whether the caller may run it and create indexd records under the requested `authz`.
2. It lists the bucket, finds the series folders, and writes a CSV **manifest** with one line per series to the work bucket.
3. It starts a Batch Operations job on the **manifest**, and waits for it. Batch Operations calls the Lambda for each line, then writes a completion report.
4. It creates an indexd record for each zip in the report (with the job's indexd credentials), with the DICOM fields as the record's `metadata`.
5. Series that got no zip get a new Batch Operations job, up to `max_rounds`. It stops early after a round that zipped nothing, since retrying then won't help.
6. It outputs a summary: how many records it created or found, and which zips and series need a look.

## Usage

```
POST /job/dispatch
{
  "action": "bundle-dicom",
  "input": {
    "bucket": "my-dicom-data-bucket",
    "prefix": "",
    "series_pattern": "*/*/*",
    "authz": ["/programs/my_program/projects/my_project"]
  }
}
```

- `bucket` must be in the job's `allowed_buckets`.
- `prefix` is the folder to search (default `""`, the whole bucket).
- `series_pattern` says which folders below the prefix are series folders, one path segment per pattern segment, with shell-style wildcards. The default `*/*/*` is `<patient>/<study>/<series>`; `*/*` is `<patient>/<series>`; `*/*/*/DICOM` matches `<patient>/<study>/<series>/DICOM`. The images are the objects directly inside each series folder.
- `authz` is given to every indexd record. The caller needs indexd `create` on each path (and, by default, on `/programs`: see [Job settings](#job-settings)).

Follow it with `GET /job/status?UID=<uid>`. Once it's `Completed`, `GET /job/output?UID=<uid>` gives the summary, as a JSON string:

```json
{"output": "{\"created\": 120, \"exists\": 3, \"conflicts\": [\"s3://my-dicom-data-bucket/patient_001/brain_mri/t2.zip\"], \"not_bundled\": [\"patient_002/ct/se1/\"]}"}
```

- `created` and `exists` count the zips whose indexd record was created, or was already there with the same MD5 and `authz`. Running the job again on unchanged images is safe: the zips come out identical and their records `exist`.
- `conflicts` are the zips whose existing record has a different MD5 or `authz`. They're left alone for someone to decide. A different MD5 means the images changed and the zip was rebuilt, so that record no longer matches its object.
- `not_bundled` are the series folders that got no zip after all rounds, or whose zip wasn't indexed because of an error. Running the job again retries them.
- A refused request (bucket not allowed, no permission, bad input, no series found) or any other error outputs `{"error": "..."}`. The job still ends as `Completed`, because Kubernetes would rerun a failed job and zip everything again. An error after Batch Operations jobs ran also outputs the counts so far.

Sower deletes a finished job, with its output, once 30 minutes have passed since the job *started*. So a job that ran longer than that is deleted within a minute of finishing, often before anyone reads its output. The records stay in indexd either way: `GET /index/?url=s3://my-dicom-data-bucket/patient_001/brain_mri/t2.zip` finds a zip's record.

Each record's `metadata` holds fields from the header of the series' first image, named as the `imaging_file` properties in the data dictionary, ready for a sheepdog submission linked to the case whose `submitter_id` is `patient_id`:

```json
{
  "patient_id": "patient_001",
  "study_instance_uid": "1.2.826...",
  "series_instance_uid": "1.2.826...",
  "modality": "MR",
  "body_part_examined": "BRAIN"
}
```

Only the fields in `DICOM_FIELDS` (in `bundler.py`) are read; nothing else in the header leaves the image. A field is left out if the header doesn't have it, has it empty, or has anything but a single text value.

## Configuration

### Sower

In the commons' `sowerConfig`:

```json
{
  "name": "dicom-bundling",
  "action": "bundle-dicom",
  "serviceAccountName": "dicom-bundling-job",
  "restart_policy": "Never",
  "activeDeadlineSeconds": 86400,
  "container": {
    "name": "job-task",
    "image": "quay.io/cdis/dicom-bundling:master",
    "pull_policy": "Always",
    "env": [{"name": "AWS_DEFAULT_REGION", "value": "us-east-1"}],
    "volumeMounts": [
      {"name": "creds-volume", "readOnly": true, "mountPath": "/creds.json", "subPath": "config.json"}
    ],
    "cpu-limit": "1",
    "memory-limit": "1Gi"
  },
  "volumes": [{"name": "creds-volume", "secret": {"secretName": "sower-jobs-g3auto"}}]
}
```

The job mostly waits for AWS, so it needs little CPU or memory. `activeDeadlineSeconds` must cover all rounds of Batch Operations jobs.

### Job settings

In the `sower-jobs-g3auto` secret (`sowerjobsG3auto` in the gen3-helm sower chart), next to the other jobs' settings:

```json
"dicom-bundling": {
  "job_requires": {"arborist_url": "http://arborist-service", "job_access_req": []},
  "aws_account_id": "ACCOUNT",
  "bundler_lambda_arn": "arn:aws:lambda:REGION:ACCOUNT:function:dicom-bundler",
  "batch_operations_role_arn": "arn:aws:iam::ACCOUNT:role/dicom-bundler-batch",
  "work_bucket": "WORK_BUCKET",
  "work_prefix": "dicom-bundling",
  "allowed_buckets": ["IMAGES_BUCKET"],
  "indexd_user": "INDEXD_USER",
  "indexd_password": "INDEXD_PASSWORD",
  "max_rounds": 3
}
```

- Records are created with the indexd credentials, not the caller's token, because a token can expire long before a large job finishes. The caller's permission is checked when the job starts.
- `job_access_req` is what the caller needs to run the job, checked with Arborist. Empty means `access` on `/sower` (service `job`) plus indexd `create` on `/programs`, as for the manifest indexing job. The bar is high because the job reads the buckets with its own role: anyone allowed to run it can zip any folder in an allowed bucket and register it under their own `authz`. Lower it only if every allowed bucket holds a single project's images. Indexd `create` on each requested `authz` path is always checked on top.

## AWS setup

The job itself doesn't zip anything: it asks AWS to do the work, right next to the images, so they never travel through the commons. For that, the AWS account needs three things, set up once by someone with AWS admin rights. Neither the job nor the Helm chart creates them:

- **The bundler Lambda**, the small program that builds one zip. It may read the images, and write only `.zip` files.
- **A role for S3 Batch Operations**, the AWS service that runs the Lambda once per series. It may read the job's list of series, call the Lambda and write a report of the results.
- **A role for the job**, so it can list the images bucket and start and check Batch Operations jobs.

Each gets only the access it needs. The steps below create them, plus a cleanup rule for unfinished uploads.

Replace `IMAGES_BUCKET`, `WORK_BUCKET`, `WORK_PREFIX` (default `dicom-bundling`), `ACCOUNT` and `REGION` below.

### Bundler Lambda

Role for the Lambda, with the managed policy `AWSLambdaBasicExecutionRole` (for logs) plus:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::IMAGES_BUCKET"},
    {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::IMAGES_BUCKET/*"},
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::IMAGES_BUCKET/*.zip"
    }
  ]
}
```

Write access is limited to `*.zip` keys, so the Lambda can't overwrite the original images. It does overwrite an existing `<series folder>.zip`. If the bucket uses SSE-KMS, the role also needs `kms:Decrypt` and `kms:GenerateDataKey` on the key.

Add a lifecycle rule to the images bucket that removes unfinished uploads. When the Lambda times out, it can't abort its upload, and S3 bills the uploaded parts until they're removed:

```
aws s3api put-bucket-lifecycle-configuration --bucket IMAGES_BUCKET --lifecycle-configuration '{
  "Rules": [{"ID": "abort-unfinished-uploads", "Status": "Enabled", "Filter": {},
             "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}}]
}'
```

If the bucket already has lifecycle rules, add this one to them: the command replaces the whole configuration.

Deploy it from this folder. The package is `bundler.py` plus pydicom; boto3 comes with the Lambda runtime:

```
rm -rf dist/lambda dist/bundler-lambda.zip
uv pip install --quiet --target dist/lambda pydicom
cp dicom_bundling/bundler.py dist/lambda/
(cd dist/lambda && zip -qr ../bundler-lambda.zip .)
aws lambda create-function \
  --function-name dicom-bundler \
  --runtime python3.13 \
  --handler bundler.handler \
  --zip-file fileb://dist/bundler-lambda.zip \
  --role arn:aws:iam::ACCOUNT:role/dicom-bundler-lambda \
  --timeout 900 \
  --memory-size 1024
```

The Lambda holds at most one 16 MiB part plus about 2 MiB of read buffers in memory. More memory mainly buys more CPU, which speeds up compression. A series must be zipped within the 15-minute Lambda limit.

### Batch Operations role

The role S3 Batch Operations assumes for each job (`batch_operations_role_arn`). Manifests are written with SSE-S3 (`AES256`), because Batch Operations can't read CSV manifests encrypted with SSE-KMS; a `WORK_BUCKET` policy that requires SSE-KMS breaks every job.

Trust policy:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {"Service": "batchoperations.s3.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }
  ]
}
```

Permissions:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:GetObjectVersion"],
      "Resource": "arn:aws:s3:::WORK_BUCKET/WORK_PREFIX/manifests/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": "arn:aws:s3:::WORK_BUCKET/WORK_PREFIX/reports/*"
    },
    {
      "Effect": "Allow",
      "Action": "lambda:InvokeFunction",
      "Resource": "arn:aws:lambda:REGION:ACCOUNT:function:dicom-bundler"
    }
  ]
}
```

### Job role

The role of the job's service account (`serviceAccountName` above, via IRSA):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": ["arn:aws:s3:::IMAGES_BUCKET", "arn:aws:s3:::WORK_BUCKET"]
    },
    {
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": [
        "arn:aws:s3:::WORK_BUCKET/WORK_PREFIX/manifests/*"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::WORK_BUCKET/WORK_PREFIX/reports/*"
    },
    {"Effect": "Allow", "Action": ["s3:CreateJob", "s3:DescribeJob"], "Resource": "*"},
    {
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::ACCOUNT:role/dicom-bundler-batch"
    }
  ]
}
```

`ListBucket` on the work bucket lets S3 answer "no such key" for a Batch Operations job that stopped before writing a report, rather than "access denied".

## Limits

- **Not yet run against real AWS.** The Batch Operations calls are checked against the AWS API definitions, and the Lambda is tested against moto. Check the completion report format on the first real job.
- **Listing happens in the job.** Millions of images take minutes to list, at about 1,000 objects per S3 call. For full-scale runs, build the manifest from an S3 Inventory report instead.
- **DICOM fields come from the first image only.** A folder that mixes series or patients isn't detected. `patient_id` is only as de-identified as the images are.

## Development

```
uv sync
uv run pytest
```

The tests run against moto (fake S3) and local HTTP servers for indexd and Arborist; no AWS account is needed.
