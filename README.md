# fsx-ontap-qtree-reporting

Daily per-qtree capacity reporting for Amazon FSx for NetApp ONTAP.

> **Important:** This is sample code for demonstration and learning. It is
> not production ready. Review and test it against your own security,
> availability and compliance requirements before you use it in production.
> See [Security considerations](#security-considerations) for recommended
> hardening.

## Overview

FSx for ONTAP provides volumes, qtrees, quotas, and NFS access, but it does
not publish a native CloudWatch metric for every qtree. This sample adds a
small scheduled reporter that answers a practical question:

> Which qtrees are consuming storage, and how close is each one to its quota?

You deploy one CloudFormation template, `reporting.yaml`, against an existing
FSx for ONTAP file system. The reporting stack reads qtree and tree quota data
from one volume, from every volume of one storage virtual machine (SVM), or
from every SVM of the file system (see [Choose the scope](#choose-the-scope)).
It does not create or modify storage objects.

If you don't have a file system yet, the optional stack `examples/storage.yaml`
creates one with sample qtrees first. See
[No file system yet?](#no-file-system-yet). After it, you continue with the
same steps.

| Capability | Implementation |
| --- | --- |
| Daily collection | EventBridge-triggered Lambda |
| Historical records | Structured JSON in CloudWatch Logs |
| Optional monitoring | Four custom CloudWatch metrics per qtree |
| ONTAP access | Dedicated `qtree-reporter` account with the `fsxadmin-readonly` role, read-only REST `GET` requests |
| Packaging | Lambda source inline in the template; no artifact bucket, no third-party dependencies |

At 01:00 UTC by default, the reporter Lambda:

1. Lists every non-root qtree in its scope.
2. Reads ONTAP tree quota reports for the same scope.
3. Correlates each qtree with its quota usage.
4. Writes one structured JSON event per qtree.
5. Writes one `qtree_usage_summary` event with totals and, per volume, the
   qtree count and the qtrees that have no quota report.
6. Optionally publishes CloudWatch metrics from the per-qtree events.
7. Fails, so the error alarm counts it, when the scope has no qtrees or no
   qtree in it has a quota report.

Two CloudWatch alarms watch the function. The error alarm goes to `ALARM`
when a day has a failed run. The missed-run alarm goes to `ALARM` after
25 hours without any run, for example when the schedule rule is disabled.
Its window is longer than a day, so CloudWatch evaluates it only once an
hour: after you create the stack it shows `INSUFFICIENT_DATA` until its first
evaluation, and after a run it can take up to an hour to show `OK`. If you
change `DailyScheduleExpression` to run less than once a day, the missed-run
alarm fires between runs.

`reporting.yaml` accepts resource identifiers directly. It does not import
CloudFormation exports and does not depend on `examples/storage.yaml`.

## Architecture

![Architecture diagram of the reporting stack. In an AWS Region, an Amazon EventBridge daily rule invokes the reporter Lambda function in a private subnet of your VPC (step 1). The function reads the read-only ONTAP credential from AWS Secrets Manager and resolves the management endpoint with the Amazon FSx API DescribeFileSystems call, both through interface VPC endpoints (step 2). It calls the management endpoint of your FSx for ONTAP file system over HTTPS on port 443 to read qtrees and tree quota reports (step 3). It writes one JSON event per qtree to Amazon CloudWatch Logs (step 4), from which CloudWatch can extract optional per-qtree metrics in Embedded Metric Format (step 5). Two CloudWatch alarms watch the function, one for reporter errors and one for missed runs (step 6). EventBridge, the Lambda function, the log group and both alarms are created by reporting.yaml. A note says that the optional stack examples/storage.yaml creates the VPC, endpoints and file system if you don't have one.](docs/architecture.png)

1. EventBridge invokes the reporter Lambda function once a day.
2. The function reads the `qtree-reporter` credential from Secrets Manager and
   resolves the management endpoint with the FSx API, through interface
   endpoints.
3. It reads qtrees and tree quota reports from the ONTAP REST API over HTTPS
   (TLS, port 443).
4. It writes one JSON event per qtree and a summary event to CloudWatch Logs.
5. Optionally, CloudWatch extracts four per-qtree metrics from the events.
6. Two alarms watch the function: failed runs and missed runs.

Orange outlines mark the resources that `reporting.yaml` creates. With your own
file system, you provide the VPC, subnets, security groups, the secret, and
private access to the FSx API and Secrets Manager. For the diagram that also
shows the optional stack `examples/storage.yaml`, see
[docs/architecture-detailed.png](docs/architecture-detailed.png).

## Supported Regions

| Region | Name |
| --- | --- |
| `ap-southeast-1` | Asia Pacific (Singapore) |
| `eu-central-1` | Europe (Frankfurt) |
| `eu-west-1` | Europe (Ireland) |
| `us-east-1` | US East (N. Virginia) |

Each Lambda embeds the official FSx root CA for these Regions in
`FSX_CA_BUNDLES` and verifies the ONTAP certificate and hostname with it.
Both templates refuse to deploy in other Regions, and the Lambdas fail with a
clear error if `AWS_REGION` has no embedded CA.

To add a Region, download its bundle from
`https://fsx-aws-certificates.s3.amazonaws.com/bundle-<region>.pem`
([documentation][ontap-api]), add it to `FSX_CA_BUNDLES` in both `src/*.py`,
add the Region to the `SupportedRegion` rule in both templates, and run
`make inline test validate`.

## Prerequisites

You need:

- **Tools and permissions.** AWS CLI v2 with credentials for the target
  account. Permission to create CloudFormation stacks with IAM roles
  (including `iam:PassRole` for the Lambda execution role), Lambda
  functions, EventBridge rules, CloudWatch alarms and log groups, and
  `secretsmanager:CreateSecret` for the credential. The lookup commands below
  also use `fsx:Describe*` and `ec2:Describe*`.
- **A file system with quotas.** An FSx for ONTAP file system in a supported
  Region, with an SVM, a volume, qtrees, and tree quota rules. The sample was
  tested on Single-AZ file systems.
- **Admin access to ONTAP.** SSH (TCP `22`) to the file system management
  endpoint as `fsxadmin` from an admin host, to check quotas and create the
  read-only account. HTTPS (TCP `443`) works too, see the REST alternative in
  [Prepare the credential](#prepare-the-credential).
- **Private subnets for the Lambda function.** One or two subnets in the file
  system's VPC.
- **A Lambda security group.** It allows outbound TCP `443`. The file
  system's security group allows inbound TCP `443` from it.
- **Private access to two AWS APIs.** From those subnets, the Lambda function
  calls Amazon FSx (`DescribeFileSystems`) and AWS Secrets Manager
  (`GetSecretValue`). Use interface VPC endpoints
  (`com.amazonaws.REGION.fsx` and `com.amazonaws.REGION.secretsmanager`, with
  private DNS, and a security group that allows inbound TCP `443` from the
  Lambda security group) or a route to a NAT gateway. Private DNS needs DNS
  resolution and DNS hostnames turned on in the VPC. CloudWatch Logs needs no
  network path, because Lambda delivers the logs.

Set the Region and the reporting stack name once; every command below uses
them:

```bash
export AWS_REGION=eu-central-1   # or ap-southeast-1, eu-west-1, us-east-1
export REPORTING_STACK=fsx-ontap-qtree-reporting
```

Find your file system and its VPC, then set the file system ID to your ID
from the table:

```bash
aws fsx describe-file-systems \
  --region "${AWS_REGION}" \
  --query 'FileSystems[?FileSystemType==`ONTAP`].[FileSystemId,VpcId,DeploymentType,Tags[?Key==`Name`]|[0].Value]' \
  --output table
```

```bash
export FILE_SYSTEM_ID=fs-0123456789abcdef0
```

Look up the management endpoint, which the ONTAP commands below connect to:

```bash
aws fsx describe-file-systems \
  --file-system-ids "${FILE_SYSTEM_ID}" \
  --region "${AWS_REGION}" \
  --query 'FileSystems[0].OntapConfiguration.Endpoints.Management.DNSName' \
  --output text
```

Check that quotas are on. Connect with `ssh fsxadmin@MANAGEMENT_DNS_NAME`
(the name from the previous command) and run the following, with your SVM and
volume names, for each volume you want to report on. `volume quota show` must
report the state `on`, and the report must list your qtrees with their limits.
If the state is `off`, turn quotas on:

```text
volume quota show -vserver SVM_NAME -volume VOLUME_NAME
volume quota report -vserver SVM_NAME -volume VOLUME_NAME -quota-type tree
volume quota on -vserver SVM_NAME -volume VOLUME_NAME
```

Check the private API access. This lists the endpoints in the file system's
VPC; you need `fsx` and `secretsmanager` with private DNS on, unless the
Lambda subnets route to a NAT gateway:

```bash
aws ec2 describe-vpc-endpoints \
  --region "${AWS_REGION}" \
  --filters Name=vpc-id,Values="$(aws fsx describe-file-systems \
      --file-system-ids "${FILE_SYSTEM_ID}" --region "${AWS_REGION}" \
      --query 'FileSystems[0].VpcId' --output text)" \
  --query 'VpcEndpoints[].[ServiceName,VpcEndpointType,State,PrivateDnsEnabled]' \
  --output table
```

### No file system yet?

The optional stack `examples/storage.yaml` creates a disposable environment
that meets every prerequisite above:

- A VPC with one private subnet and one route table. The VPC has no internet
  gateway or NAT gateway. The file system is Single-AZ, so a second subnet
  would add no availability.
- Interface endpoints for FSx and Secrets Manager, and an S3 gateway endpoint
  for CloudFormation custom-resource responses.
- A Single-AZ (`SINGLE_AZ_1`) FSx for ONTAP file system in the private
  subnet, with 1024 GiB SSD and 128 MBps throughput, the minimum for this
  deployment type. Automatic backups are off.
- A UNIX SVM `files`, a volume `data`, three NFS qtrees with tree quotas, and
  quotas turned on.
- An `fsxadmin` secret, and the read-only ONTAP account `qtree-reporter`
  (role `fsxadmin-readonly`, application `http`, password authentication)
  with its secret. Both secrets are encrypted with a customer managed KMS key
  (alias `alias/STACK_NAME-secrets`, automatic rotation on) that accounts
  can use only through Secrets Manager.
- A file system security group that allows only the ONTAP REST API
  (TCP `443`) from the automation security group and NFS (TCP `2049`) from
  the client security group. It has no SSH (TCP `22`) rule, so the ONTAP CLI
  commands in this README don't reach the demo file system. For admin work,
  use the REST alternative in
  [Prepare the credential](#prepare-the-credential) from an instance in the
  private subnet with the `LambdaSecurityGroupId` security group attached.

| Qtree | NFS path | Hard quota | Soft quota |
| --- | --- | ---: | ---: |
| `engineering` | `/data/engineering` | 20 GiB | 18 GiB |
| `finance` | `/data/finance` | 10 GiB | 9 GiB |
| `shared` | `/data/shared` | 50 GiB | 45 GiB |

While the stack runs, these resources are billed by the hour. Check the
prices for your Region before you deploy:

- The file system: 1,024 GiB of SSD storage and 128 MBps of throughput
  capacity ([FSx for ONTAP pricing][fsx-pricing]).
- Two interface VPC endpoints (FSx and Secrets Manager) in one Availability
  Zone, each billed per Availability Zone, plus data processed
  ([AWS PrivateLink pricing][privatelink-pricing]). The S3 gateway endpoint
  has no charge.
- Two secrets ([Secrets Manager pricing][secrets-pricing]).
- One customer managed KMS key, about USD 1 per month plus requests
  ([AWS KMS pricing][kms-pricing]).

With `EnableCloudWatchMetrics=true`, the reporting stack adds four custom
metrics per qtree, 12 for the three sample qtrees, and it has two alarms
([CloudWatch pricing][cloudwatch-pricing]). After you delete the stack, the
final backup of the `data` volume is billed until you delete it (see
[Clean up](#clean-up)).

Deploy it:

```bash
export STORAGE_STACK=fsx-ontap-qtree-reporting-storage

aws cloudformation deploy \
  --stack-name "${STORAGE_STACK}" \
  --template-file examples/storage.yaml \
  --region "${AWS_REGION}" \
  --capabilities CAPABILITY_IAM
```

FSx for ONTAP creation is the long-running step: the stack took about
20 minutes to create in `eu-central-1`. For optional parameters, see
[Optional stack parameters](#optional-stack-parameters).

A configurator Lambda function in the stack creates the export policy,
qtrees, quota rules, and the read-only account. It writes one
`ontap_reconcile` event to the log group named by the
`ConfiguratorLogGroupName` output:

```bash
CONFIGURATOR_LOG_GROUP=$(
  aws cloudformation describe-stacks \
    --stack-name "${STORAGE_STACK}" \
    --region "${AWS_REGION}" \
    --query 'Stacks[0].Outputs[?OutputKey==`ConfiguratorLogGroupName`].OutputValue' \
    --output text
)

aws logs filter-log-events \
  --log-group-name "${CONFIGURATOR_LOG_GROUP}" \
  --filter-pattern '{ $.event_type = "ontap_reconcile" }' \
  --region "${AWS_REGION}" \
  --query 'events[].message' \
  --output text
```

On the first deployment, `change_count` is `11` and `changes` lists the
export policy and its rule, the qtrees `engineering`, `finance`, and `shared`,
a quota rule for each qtree, the policy assignment, `enabled quotas`, and the
read-only ONTAP account `qtree-reporter`.
An `ontap_reconcile_error` event means the create or update failed; its
`error_type` names the cause.

The optional stack already does both steps of
[Prepare the credential](#prepare-the-credential), and its
`ReportingParameters` output holds the six required reporting parameters and
`SecretKmsKeyArn`, so skip to
[With the optional stack](#with-the-optional-stack).

#### Optional: mount and write data

To see non-zero usage in the first report, write some data. Attach the
`ClientSecurityGroupId` output to a Linux instance in the private subnet. The
stack's VPC has no internet access, so you need your own way to reach the
instance, for example an EC2 Instance Connect Endpoint.

```bash
sudo mkdir -p /mnt/engineering
sudo mount -t nfs4 \
  -o nfsvers=4.1,nosuid,nodev \
  NFS_DNS_NAME:/data/engineering \
  /mnt/engineering

dd if=/dev/urandom \
  of=/mnt/engineering/capacity-demo.bin \
  bs=1M count=8 conv=fsync
```

Read `NFS_DNS_NAME` from the `NfsDnsName` output. The engineering qtree is
owned by UID/GID `1000:1000` with mode `750`; write as that identity or
override `EngineeringUnixId`. On Amazon Linux 2023, `ec2-user` is UID 1000.
Don't run `dd` with `sudo`: the export squashes root, so root gets
`Permission denied`. Finance and shared use `FinanceUnixId` (`1001`) and
`SharedUnixId` (`1002`).

#### Optional stack parameters

| Parameter | Default | Purpose |
| --- | --- | --- |
| `VpcCidr` | `10.0.0.0/16` | New VPC CIDR and NFS export client range |
| `ExportPolicyName` | `linux-clients` | ONTAP export policy created by the stack |
| `EngineeringUnixId` | `1000` | Engineering qtree UNIX UID/GID |
| `FinanceUnixId` | `1001` | Finance qtree UNIX UID/GID |
| `SharedUnixId` | `1002` | Shared qtree UNIX UID/GID |
| `EngineeringQuotaGiB` | `20` | Engineering hard quota |
| `FinanceQuotaGiB` | `10` | Finance hard quota |
| `SharedQuotaGiB` | `50` | Shared hard quota |
| `FileSystemStorageCapacityGiB` | `1024` | Provisioned SSD capacity |
| `ThroughputCapacityMBps` | `128` | FSx throughput capacity (SINGLE_AZ_1 values) |
| `VolumeSizeMiB` | `102400` | Thin-provisioned volume size |
| `KmsKeyArn` | AWS managed key | Optional customer managed KMS key for FSx data. The secrets always use the stack's own key. |
| `LogRetentionDays` | `30` | Configurator log retention |

The configurator applies `ExportPolicyName`, the UNIX IDs, and the quotas to
ONTAP only when the stack is created. Changing them in a stack update does
not change ONTAP. Changing `VpcCidr` or `KmsKeyArn` replaces the file system:
the configurator then fails the update with `File system or volume replaced`,
and CloudFormation rolls the stack back to the existing file system. To apply
new values, delete the stack and deploy it again.

## Prepare the credential

If you deployed the optional stack, skip to
[With the optional stack](#with-the-optional-stack).

1. Create a read-only ONTAP account. Connect to the file system management
   endpoint with SSH as `fsxadmin` and run:

   ```text
   security login create -user-or-group-name qtree-reporter -application http -authentication-method password -role fsxadmin-readonly
   ```

   ONTAP prompts for the new password. To check the account:

   ```text
   security login show -user-or-group-name qtree-reporter
   ```

   **REST alternative**, for an admin host that reaches the management
   endpoint on TCP `443` but not on `22`. Download the regional FSx CA bundle
   `https://fsx-aws-certificates.s3.amazonaws.com/bundle-REGION.pem` to that
   host as `fsx-ca.pem`, or copy it to the host if it has no internet access.
   Set `MANAGEMENT_DNS_NAME`, and run the following. It prompts for the new
   password, and `curl` prompts for the `fsxadmin` password; neither is saved
   in your shell history. A successful create prints `{ }`:

   ```bash
   printf 'new qtree-reporter password: '; read -rs QTREE_PW; echo
   printf '{"name":"qtree-reporter","password":"%s","role":{"name":"fsxadmin-readonly"},"applications":[{"application":"http","authentication_methods":["password"]}]}' "${QTREE_PW}" \
     | curl --fail --cacert fsx-ca.pem --user fsxadmin \
         --header 'Content-Type: application/json' --data-binary @- \
         "https://${MANAGEMENT_DNS_NAME}/api/security/accounts" && unset QTREE_PW
   ```

2. Store the credential in Secrets Manager. Enter the password at the prompt,
   then create the secret:

   ```bash
   printf 'qtree-reporter password: '; read -rs QTREE_PW; echo
   printf '{"username":"qtree-reporter","password":"%s"}' "${QTREE_PW}" \
     | aws secretsmanager create-secret \
         --name fsx-ontap-qtree-reporting/ontap-reader \
         --secret-string file:///dev/stdin \
         --region "${AWS_REGION}" \
         --query ARN --output text && unset QTREE_PW
   ```

   The prompt does not echo the password, and your shell history records only
   the variable name. `printf` is a shell builtin and `create-secret` reads
   the JSON from standard input, so the password is not in any process's
   arguments. The password must not contain `"` or `\`, because the JSON is
   built without escaping. The command prints the secret ARN that you pass to
   the reporting stack.

## Deploy the reporting stack

```bash
aws cloudformation deploy \
  --stack-name "${REPORTING_STACK}" \
  --template-file reporting.yaml \
  --region "${AWS_REGION}" \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    FileSystemId=fs-0123456789abcdef0 \
    SvmName=SVM_NAME \
    VolumeName=VOLUME_NAME \
    OntapReadOnlySecretArn=SECRET_ARN \
    PrivateSubnetIds=subnet-0123456789abcdef0,subnet-0fedcba9876543210 \
    LambdaSecurityGroupId=sg-0123456789abcdef0 \
    EnableCloudWatchMetrics=true
```

Replace the example values in `--parameter-overrides`. The commands below
look up each value; they use `FILE_SYSTEM_ID` from
[Prerequisites](#prerequisites).

- `FileSystemId`: the file system ID (`fs-...`) from the table in
  Prerequisites, or the Amazon FSx console.
- `SvmName`: the SVM that holds the volume. Leave it out to report on every
  SVM of the file system (see [Choose the scope](#choose-the-scope)). On the
  console, it is on the file system's **Storage virtual machines** tab:

  ```bash
  aws fsx describe-storage-virtual-machines \
    --filters Name=file-system-id,Values="${FILE_SYSTEM_ID}" \
    --region "${AWS_REGION}" \
    --query 'StorageVirtualMachines[].[Name,StorageVirtualMachineId,Lifecycle]' \
    --output table
  ```

- `VolumeName`: the ONTAP volume that contains the qtrees, not the SVM root
  volume (the one whose third column is `True`). Leave it out to report on
  every volume of the SVM. On the console, it is on the **Volumes** tab:

  ```bash
  aws fsx describe-volumes \
    --filters Name=file-system-id,Values="${FILE_SYSTEM_ID}" \
    --region "${AWS_REGION}" \
    --query 'Volumes[].[Name,OntapConfiguration.JunctionPath,OntapConfiguration.StorageVirtualMachineRoot,OntapConfiguration.StorageVirtualMachineId]' \
    --output table
  ```

- `OntapReadOnlySecretArn`: the secret ARN that `create-secret` printed. To
  print it again:

  ```bash
  aws secretsmanager describe-secret \
    --secret-id fsx-ontap-qtree-reporting/ontap-reader \
    --region "${AWS_REGION}" \
    --query ARN --output text
  ```

- `PrivateSubnetIds`: one or two private subnet IDs in the file system's VPC,
  separated by a comma. They need the private API access from Prerequisites.
  This lists the subnets of the file system's VPC:

  ```bash
  aws ec2 describe-subnets \
    --filters Name=vpc-id,Values="$(aws fsx describe-file-systems \
        --file-system-ids "${FILE_SYSTEM_ID}" --region "${AWS_REGION}" \
        --query 'FileSystems[0].VpcId' --output text)" \
    --region "${AWS_REGION}" \
    --query 'Subnets[].[SubnetId,AvailabilityZone,CidrBlock,MapPublicIpOnLaunch,Tags[?Key==`Name`]|[0].Value]' \
    --output table
  ```

- `LambdaSecurityGroupId`: the Lambda security group from
  [Prerequisites](#prerequisites) (`sg-...`). This prints the security groups
  that the file system's security groups accept on TCP `443`; use one of
  them. If it prints nothing, add an inbound rule for TCP `443` from your
  Lambda security group to the file system's security group first:

  ```bash
  aws ec2 describe-security-groups \
    --region "${AWS_REGION}" \
    --group-ids $(aws ec2 describe-network-interfaces \
        --region "${AWS_REGION}" \
        --network-interface-ids $(aws fsx describe-file-systems \
            --file-system-ids "${FILE_SYSTEM_ID}" --region "${AWS_REGION}" \
            --query 'FileSystems[0].NetworkInterfaceIds[0]' --output text) \
        --query 'NetworkInterfaces[0].Groups[].GroupId' --output text) \
    --query 'SecurityGroups[].IpPermissions[?ToPort==`443`][].UserIdGroupPairs[].GroupId' \
    --output text
  ```

- `EnableCloudWatchMetrics`: `true` publishes billed per-qtree custom
  metrics. The default is `false`; leave out that line if the log records are
  enough.
- `SecretKmsKeyArn` (optional, not in the command above): the ARN of the
  customer managed KMS key that encrypts the secret, if it uses one. The
  stack then lets the reporter role call `kms:Decrypt` on that key through
  Secrets Manager only. Leave it out when the secret uses the default
  `aws/secretsmanager` key, as `create-secret` above does.

The reporting stack takes about 2 minutes to create.

All parameters:

| Parameter | Default | Purpose |
| --- | --- | --- |
| `FileSystemId` | Required | Existing FSx for ONTAP file system ID |
| `SvmName` | Empty (all SVMs) | SVM to report on |
| `VolumeName` | Empty (all volumes) | Volume to report on; needs `SvmName` |
| `OntapReadOnlySecretArn` | Required | Secret for the `qtree-reporter` account (role `fsxadmin-readonly`) |
| `PrivateSubnetIds` | Required | One or two private subnets for the Lambda |
| `LambdaSecurityGroupId` | Required | Lambda security group |
| `SecretKmsKeyArn` | Empty | Customer managed KMS key ARN of the secret, if it has one |
| `DailyScheduleExpression` | `cron(0 1 * * ? *)` | Daily UTC schedule |
| `LogRetentionDays` | `30` | Reporter log retention |
| `EnableCloudWatchMetrics` | `false` | Enables per-qtree custom metrics |
| `CloudWatchMetricNamespace` | `FSxONTAP/Qtrees` | Metric namespace |

### Choose the scope

One reporting stack covers one file system. `SvmName` and `VolumeName` choose
what part of it the reporter reads:

| Scope | `SvmName` | `VolumeName` | Example |
| --- | --- | --- | --- |
| One volume | Set | Set | `SvmName=files VolumeName=data` |
| Every volume of one SVM | Set | Empty | `SvmName=files` |
| Every volume of every SVM | Empty | Empty | neither parameter |

A volume name is unique only within its SVM, so the stack rejects
`VolumeName` without `SvmName` (a CloudFormation rule fails the deploy before
any resource is created). The reporter reads the same `qtree-reporter`
account for every scope: the `fsxadmin-readonly` role can read every SVM of
the file system. Volumes without non-root qtrees, such as SVM root volumes,
do not appear in the report. A volume with quotas off next to volumes with
quotas on does not fail the run; the summary event shows it with
`quota_report_count` 0.

Stacks deployed before this option was added keep their single-volume
scope: they pass both parameters, and the parameter names did not change.

### Cover several file systems

Deploy one reporting stack per file system, each with its own read-only
secret, because each file system has its own `qtree-reporter` account. A
shell loop works; so do [CloudFormation StackSets][stacksets] for many
accounts or Regions. For a loop, write one line per file system to
`file-systems.txt`: the file system ID, its secret ARN, its Lambda subnets
(comma-separated) and its Lambda security group, for example:

```text
fs-0123456789abcdef0 arn:aws:secretsmanager:eu-central-1:111122223333:secret:fsx-ontap-qtree-reporting/ontap-reader-fs-0123456789abcdef0-AbCdEf subnet-0123456789abcdef0 sg-0123456789abcdef0
fs-0fedcba9876543210 arn:aws:secretsmanager:eu-central-1:111122223333:secret:fsx-ontap-qtree-reporting/ontap-reader-fs-0fedcba9876543210-GhIjKl subnet-0fedcba9876543210 sg-0fedcba9876543210
```

Then deploy a stack per line:

```bash
while read -r FS SECRET_ARN SUBNETS SG; do
  aws cloudformation deploy \
    --stack-name "fsx-ontap-qtree-reporting-${FS}" \
    --template-file reporting.yaml \
    --region "${AWS_REGION}" \
    --capabilities CAPABILITY_IAM \
    --parameter-overrides \
      FileSystemId="${FS}" \
      OntapReadOnlySecretArn="${SECRET_ARN}" \
      PrivateSubnetIds="${SUBNETS}" \
      LambdaSecurityGroupId="${SG}" < /dev/null
done < file-systems.txt
```

Without `SvmName` and `VolumeName`, each stack reports on its whole file
system. The metrics of all stacks can share one namespace: the
`FileSystemId` dimension keeps their series apart.

### Scale and timeout

The reporter lists qtrees and quota reports once each for the whole scope,
with up to 1,000 records per ONTAP REST page and at most 100 pages per list.
A scope with more than 100,000 qtrees or quota reports fails with an error
that names the list; split it into several stacks by SVM or volume.

The function has a 600-second timeout and 256 MB of memory. A few thousand
qtrees need a few ONTAP pages per list; the time goes to ONTAP building the
quota report, and each request may take up to its 30-second HTTP timeout. In
local tests, 5,000 qtrees needed about 12 MiB of Python memory and under a
second of CPU time to match and log. If fewer than 30 seconds of the timeout
remain, the reporter stops and fails with an error that says how far it got,
so the error alarm counts the run instead of Lambda ending it. If that
happens, narrow the scope or raise `Timeout` in the template (at most 900
seconds).

### With the optional stack

The optional stack's outputs have the same names as the six required
parameters and `SecretKmsKeyArn`:

| Storage stack output | Reporting parameter |
| --- | --- |
| `FileSystemId` | `FileSystemId` |
| `SvmName` | `SvmName` |
| `VolumeName` | `VolumeName` |
| `OntapReadOnlySecretArn` | `OntapReadOnlySecretArn` |
| `PrivateSubnetIds` | `PrivateSubnetIds` |
| `LambdaSecurityGroupId` | `LambdaSecurityGroupId` |
| `SecretKmsKeyArn` | `SecretKmsKeyArn` |

Copy them into the command above, or use the `ReportingParameters` output,
which holds all seven as `Key=Value` pairs. The command substitution below is
unquoted on purpose: bash and zsh split its result into one argument per
parameter.

```bash
aws cloudformation deploy \
  --stack-name "${REPORTING_STACK}" \
  --template-file reporting.yaml \
  --region "${AWS_REGION}" \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides EnableCloudWatchMetrics=true $(
    aws cloudformation describe-stacks \
      --stack-name "${STORAGE_STACK}" \
      --region "${AWS_REGION}" \
      --query "Stacks[0].Outputs[?OutputKey=='ReportingParameters'].OutputValue" \
      --output text
  )
```

## Run and verify the report

You do not need to wait for the daily schedule:

```bash
REPORTER_FUNCTION=$(
  aws cloudformation describe-stacks \
    --stack-name "${REPORTING_STACK}" \
    --region "${AWS_REGION}" \
    --query 'Stacks[0].Outputs[?OutputKey==`ReporterFunctionName`].OutputValue' \
    --output text
)

aws lambda invoke \
  --function-name "${REPORTER_FUNCTION}" \
  --payload '{}' \
  --cli-binary-format raw-in-base64-out \
  --region "${AWS_REGION}" \
  qtree-report.json

cat qtree-report.json
```

`qtree_count` is the number of non-root qtrees in the scope. With the
optional stack, the response is:

```json
{"qtree_count": 3}
```

The run fails when the scope has no qtrees, or when no qtree in it has a tree
quota report, for example because quotas are off or `SvmName` or
`VolumeName` names another volume. `aws lambda invoke` then prints
`"FunctionError": "Unhandled"`, `qtree-report.json` holds the
`errorMessage`, and the run counts as a Lambda error for the alarm. A qtree
without a quota rule, or a volume with quotas off while other volumes in the
scope have them on, does not fail the run; the summary event lists them under
`volumes`.

After a successful run, the error alarm shows `OK` within a few minutes and
the missed-run alarm within an hour:

```bash
aws cloudwatch describe-alarms \
  --alarm-name-prefix "${REPORTING_STACK}-Reporter" \
  --region "${AWS_REGION}" \
  --query 'MetricAlarms[].[AlarmName,StateValue]' \
  --output table
```

## Explore the logs and metrics

Each invocation writes one `qtree_usage` event per qtree, then one
`qtree_usage_summary` event. All `qtree_usage` events from one run share the
same `timestamp`. `quota_report_found` is `false` when a qtree has no tree quota
rule; its limit fields are then `null`.

With `EnableCloudWatchMetrics=true`, a `qtree_usage` event looks like this.
The capitalized fields and the `_aws` block are the Embedded Metric Format
fields; without metrics the event has only the lowercase fields.

```json
{
  "FileSystemId": "fs-0123456789abcdef0",
  "HardLimitBytes": 21474836480,
  "HardLimitPercent": 0,
  "Qtree": "engineering",
  "SVM": "files",
  "SoftLimitBytes": 19327352832,
  "UsedBytes": 8429568,
  "Volume": "data",
  "_aws": {
    "CloudWatchMetrics": [
      {
        "Dimensions": [["FileSystemId", "SVM", "Volume", "Qtree"]],
        "Metrics": [
          {"Name": "UsedBytes", "Unit": "Bytes"},
          {"Name": "HardLimitBytes", "Unit": "Bytes"},
          {"Name": "SoftLimitBytes", "Unit": "Bytes"},
          {"Name": "HardLimitPercent", "Unit": "Percent"}
        ],
        "Namespace": "FSxONTAP/Qtrees"
      }
    ],
    "Timestamp": 1794404921512
  },
  "event_type": "qtree_usage",
  "file_system_id": "fs-0123456789abcdef0",
  "hard_limit_bytes": 21474836480,
  "hard_limit_percent": 0,
  "qtree": "engineering",
  "quota_report_found": true,
  "soft_limit_bytes": 19327352832,
  "svm": "files",
  "timestamp": "2026-11-11T13:48:41.512309+00:00",
  "used_bytes": 8429568,
  "used_gib": 0.008,
  "volume": "data"
}
```

The `qtree_usage_summary` event closes each run. `svm` and `volume` show the
scope (`null` for all). `quota_report_count` is the number of qtrees with a
quota report. `volumes` has one entry per volume with qtrees, with up to 20
names of qtrees without a quota report (`qtrees_without_quota_report_omitted`
counts the rest). The event stays under 200,000 bytes; when a scope has too
many volumes for that, `volumes_omitted` counts the volumes left out, and the
`qtree_usage` events still cover every qtree. With the optional stack:

```json
{"event_type": "qtree_usage_summary", "file_system_id": "fs-0123456789abcdef0", "qtree_count": 3, "qtrees_without_quota_report_count": 0, "quota_report_count": 3, "svm": "files", "volume": "data", "volume_count": 1, "volumes": [{"qtree_count": 3, "qtrees_without_quota_report": [], "quota_report_count": 3, "svm": "files", "volume": "data"}], "volumes_omitted": 0, "volumes_without_quota_report_count": 0}
```

Before the scope option, the summary listed the qtrees without a quota report
in a top-level `qtrees_without_quota_report`; they are now in each entry of
`volumes`.

Use this CloudWatch Logs Insights query on the log group named by the
`ReporterLogGroupName` output:

```text
fields @timestamp, svm, volume, qtree, used_gib, hard_limit_percent
| filter event_type = "qtree_usage"
| sort @timestamp desc
```

Log retention defaults to 30 days. Set `LogRetentionDays` to any standard
CloudWatch Logs retention value to keep a longer history.

When `EnableCloudWatchMetrics=true`, CloudWatch extracts these metrics from the
log events using Embedded Metric Format:

| Metric | Unit | Meaning |
| --- | --- | --- |
| `UsedBytes` | Bytes | Current logical usage |
| `HardLimitBytes` | Bytes | Enforced hard quota |
| `SoftLimitBytes` | Bytes | Warning threshold |
| `HardLimitPercent` | Percent | Percentage of hard quota consumed |

Every metric has the dimensions `FileSystemId`, `SVM`, `Volume`, and
`Qtree`, so stacks for different file systems never write to the same series.
List the metrics of one file system:

```bash
aws cloudwatch list-metrics \
  --namespace FSxONTAP/Qtrees \
  --dimensions Name=FileSystemId,Value="${FILE_SYSTEM_ID}" \
  --region "${AWS_REGION}"
```

If you deployed an earlier version of this sample, its metrics had only the
dimensions `SVM`, `Volume`, and `Qtree`. CloudWatch treats every dimension
set as a separate metric, so after the update the reporter writes new series,
and alarms and dashboards on the old series stop receiving data. Point them
at the new dimension set, with `FileSystemId`.

No `cloudwatch:PutMetricData` permission is required because Lambda writes
Embedded Metric Format events to its own log group. Set
`EnableCloudWatchMetrics=false` to stop publishing.

Each qtree with a quota report has up to four metrics: `HardLimitBytes` and
`HardLimitPercent` only exist for a hard limit, `SoftLimitBytes` only for a
soft limit. CloudWatch prorates custom metrics by the hour and charges only
for hours in which a metric receives data ([CloudWatch pricing][cloudwatch-pricing]).
With one run a day, each metric receives data in about 30 of the about 730
hours of a month, so:

```text
metric-months per month = 4 x qtrees x (30 / 730)
100 qtrees:   up to   400 metrics, about  16 metric-months
1,000 qtrees: up to 4,000 metrics, about 164 metric-months
```

Multiply by the price per metric-month for your Region on the pricing page.
A run that crosses an hour boundary, or more than one run a day, adds hours.

## Clean up

Delete the reporting stack. Deleting it never modifies the file system.

```bash
aws cloudformation delete-stack \
  --stack-name "${REPORTING_STACK}" \
  --region "${AWS_REGION}"
aws cloudformation wait stack-delete-complete \
  --stack-name "${REPORTING_STACK}" \
  --region "${AWS_REGION}"
```

On your own file system, the secret and the `qtree-reporter` ONTAP account
stay. Delete the secret if you no longer need it. Secrets Manager keeps it for
the recovery window (7 days here) before it deletes it:

```bash
aws secretsmanager delete-secret \
  --secret-id fsx-ontap-qtree-reporting/ontap-reader \
  --recovery-window-in-days 7 \
  --region "${AWS_REGION}"
```

Optionally, delete the ONTAP account. Connect to the management endpoint with
SSH as `fsxadmin` and run:

```text
security login delete -user-or-group-name qtree-reporter -application http -authentication-method password
```

If you deployed the optional stack, skip both: deleting that stack removes
the secret and the account.

The custom metrics cannot be deleted. They drop out of `list-metrics` two
weeks after the last sample, their data points expire on their own after
15 months, and they cost nothing once no new samples arrive.

### If you deployed the optional stack

Delete it after the reporting stack. Record the `data` volume ID and the KMS
key ARN first; you need them to find the final backup and to check the key.
The stack took 25 to 40 minutes to delete in our tests in `eu-central-1`.

```bash
DATA_VOLUME_ID=$(
  aws cloudformation describe-stack-resource \
    --stack-name "${STORAGE_STACK}" \
    --logical-resource-id DataVolume \
    --region "${AWS_REGION}" \
    --query StackResourceDetail.PhysicalResourceId \
    --output text
)
SECRETS_KEY_ARN=$(
  aws cloudformation describe-stacks \
    --stack-name "${STORAGE_STACK}" \
    --region "${AWS_REGION}" \
    --query 'Stacks[0].Outputs[?OutputKey==`SecretKmsKeyArn`].OutputValue' \
    --output text
)

aws cloudformation delete-stack \
  --stack-name "${STORAGE_STACK}" \
  --region "${AWS_REGION}"
aws cloudformation wait stack-delete-complete \
  --stack-name "${STORAGE_STACK}" \
  --region "${AWS_REGION}"
```

Neither stack has `Retain` policies. Deleting the optional stack removes the
file system, SVM, volume, all data on them, both secrets, the
`qtree-reporter` account, the configurator log group, the KMS key alias, and
the VPC.
CloudFormation deletes both secrets without a recovery window, so they don't
appear in `aws secretsmanager list-secrets --include-planned-deletion`. Lambda
VPC network interfaces can take up to about 20 minutes to release, which
delays subnet and security group deletion.

The stack schedules its KMS key for deletion with a 7-day waiting period.
AWS KMS does not bill a key that is scheduled for deletion
([AWS KMS pricing][kms-pricing]). This prints `PendingDeletion` and the
deletion date:

```bash
aws kms describe-key \
  --key-id "${SECRETS_KEY_ARN}" \
  --region "${AWS_REGION}" \
  --query 'KeyMetadata.[KeyState,DeletionDate]' \
  --output text
```

FSx takes a final backup of the `data` volume when the stack deletes it, and
CloudFormation has no property to skip it. The backup is billed at FSx backup
storage rates until you delete it. Find it by the volume ID you recorded, then
delete it by its backup ID:

```bash
aws fsx describe-backups \
  --filters Name=volume-id,Values="${DATA_VOLUME_ID}" \
  --region "${AWS_REGION}" \
  --query 'Backups[].[BackupId,CreationTime]' \
  --output text

aws fsx delete-backup \
  --backup-id BACKUP_ID \
  --region "${AWS_REGION}"
```

Replace `BACKUP_ID` with the `backup-...` ID from the first command. Apart
from the custom metrics and the KMS key until its deletion date, nothing else
remains.

## Security considerations

- FSx data is encrypted at rest.
- ONTAP REST calls validate TLS and the hostname with the official regional
  FSx CA. The Lambdas accept only `https://` URLs.
- The reporter uses an ONTAP account with the `fsxadmin-readonly` role and
  issues only `GET` requests. Provisioning code exists only in the optional
  stack's configurator.
- Lambdas receive only Secrets Manager ARNs, never plaintext passwords. A
  secret without both `username` and `password` is rejected.
- In the optional stack:
  - Both secrets are encrypted with the stack's customer managed KMS key.
    Its key policy lets account principals administer the key, and use it
    only through Secrets Manager in the stack's Region, in each case only
    with their own IAM permissions. The configurator role may call
    `kms:Decrypt` on that key only through Secrets Manager.
  - NFS ingress is limited by both a security group and an export policy CIDR.
  - The VPC has no internet path; Lambda HTTPS egress can only reach the
    file system and the VPC endpoints.
  - The configurator creates the dedicated export policy with one approved
    rule.
  - Root squashing is enabled with `superuser: none`, and qtrees use UNIX
    mode `750`. Suggested client mounts include `nosuid` and `nodev`.
- NFS uses `AUTH_SYS` with numeric UID/GID ownership. Root on an approved
  client can impersonate any identity, so UID/GID assignments are not an
  authorization boundary against a compromised client.

This is a sample. Before production use, consider customer managed KMS keys
for the reporter's secret and for logs, credential rotation, an SNS action on
both reporter alarms, and longer log retention. The sample keeps these out to
stay small; the related checkov findings are suppressed with a comment in each
template. If the reader secret is encrypted with a customer managed key, pass
its ARN as `SecretKmsKeyArn`. The stack then grants the reporter role
`kms:Decrypt` on that key with the condition `kms:ViaService` =
`secretsmanager.REGION.amazonaws.com`. Without it, `GetSecretValue` fails with
`AccessDeniedException`.

## How the optional stack configures ONTAP

- The configurator runs when the stack is created. It creates the export
  policy and its rule, the qtrees, the tree quota rules, and the read-only
  account, and skips any qtree or export rule that already exists.
- Stack updates make no ONTAP changes. New qtree, quota, UNIX ID, or export
  parameter values are not applied, and manual changes in ONTAP are not
  reverted. An update that replaces the file system or the volume fails, so
  the stack never keeps an unconfigured file system.
- The configurator creates the read-only account once and fails if an account
  with that name exists with a different role.
- The configurator reads the file system, SVM, volume, secrets, NFS client
  range, and qtree definitions from its own environment variables, which the
  template sets. It ignores those values in the request, so a principal that
  can invoke the function cannot point it at other ONTAP objects.
- The reporter alarms detect failed and missed runs but have no
  notification action.

## Repository layout

```text
.
|-- reporting.yaml          # Reporting stack: daily reporting and optional metrics
|-- examples/storage.yaml   # Optional stack: VPC, FSx, SVM, volume, qtrees, quotas
|-- src/reporter.py         # Read-only qtree reporting handler
|-- src/configurator.py     # Optional stack's configurator custom-resource handler
|-- tests/test_lambdas.py   # Unit tests
|-- scripts/sync_inline.py  # Copies src/*.py into the templates' Code.ZipFile
|-- docs/architecture.png   # Architecture diagram (reporting stack)
|-- docs/architecture-detailed.png  # Diagram with the optional stack
`-- Makefile
```

## Validate changes

Both templates contain their Lambda source in `Code.ZipFile`, so no artifact
bucket is required. Local validation needs Python 3.10 or later and
`cfn-lint`. Before deploying a change, run:

```bash
make inline
make test
make validate
```

`make inline` copies each tested handler into its template, and
`make validate` fails if either inline block is stale. The inline copy is
re-indented to one space per level so the storage template stays under the
51,200-byte limit for a direct upload; `src/` is the readable source, and
`make validate` proves that each inline copy parses to the same Python program
(identical AST, docstrings included).

The tests cover definition validation, creation of the export policy,
qtrees and quotas (also with quotas already on), a full Create through the
HTTP client with its SUCCESS and FAILED responses, the update no-op and the
replaced-file-system failure, the Lambda deadlines of both functions,
read-only account creation, credential and URL validation, pagination
(including many full pages and the page cap), error redaction, CA coverage
per Region, the three reporting scopes and the rule that a volume needs its
SVM, quota-report correlation (by SVM, volume and qtree ID; missing and
soft-only reports; volumes with quotas off; runs without usable data), the
summary size limit, structured logging, and metric output with the
`FileSystemId` dimension.

## References

- [Availability by AWS Region][regions]
- [Mounting FSx for ONTAP volumes on Linux][mounting]
- [FSx for ONTAP security-group ports][security-groups]
- [Managing FSx for ONTAP with ONTAP applications][ontap-api]
- [CloudWatch Embedded Metric Format][emf]

[regions]: https://docs.aws.amazon.com/fsx/latest/ONTAPGuide/available-aws-regions.html
[mounting]: https://docs.aws.amazon.com/fsx/latest/ONTAPGuide/mounting-linux.html
[security-groups]: https://docs.aws.amazon.com/fsx/latest/ONTAPGuide/limit-access-security-groups.html
[ontap-api]: https://docs.aws.amazon.com/fsx/latest/ONTAPGuide/managing-resources-ontap-apps.html
[emf]: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch_Embedded_Metric_Format.html
[fsx-pricing]: https://aws.amazon.com/fsx/netapp-ontap/pricing/
[privatelink-pricing]: https://aws.amazon.com/privatelink/pricing/
[secrets-pricing]: https://aws.amazon.com/secrets-manager/pricing/
[kms-pricing]: https://aws.amazon.com/kms/pricing/
[cloudwatch-pricing]: https://aws.amazon.com/cloudwatch/pricing/
[stacksets]: https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/what-is-cfnstacksets.html

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
