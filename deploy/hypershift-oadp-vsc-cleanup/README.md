# OADP VSC Cleanup CronJob

Kubernetes CronJob to clean up orphan VolumeSnapshotContent (VSC), VolumeSnapshot (VS), DeleteBackupRequest (DBR), and Backup resources on HyperShift Management Clusters (MCs).

On MCs, OADP (Velero) backs up every hosted control plane namespace on a schedule, using CSI snapshots of the etcd PVCs. Each snapshot is a VS in the hosted control plane namespace, a cluster-scoped VSC, and an EBS snapshot in AWS. Velero is supposed to remove the in-cluster VS/VSC objects once each backup finishes. This CronJob removes the ones that were left behind.

## Background

[SLSRE-531](https://redhat.atlassian.net/browse/SLSRE-531): Two categories of orphan resources accumulate on Management Clusters and need periodic cleanup:

- **Retain VSCs** (Part A): Legacy VSCs with `deletionPolicy: Retain` — caused by an incorrect VolumeSnapshotClass ([SLSRE-384](https://redhat.atlassian.net/browse/SLSRE-384)) — were never cleaned up after their parent Backup CRs expired (TTL).
- **Hourly-full-backup resources** (Part B): Old `hourly-full-backup-*` DBRs, Backups, VS, and VSCs from the deprecated MC full-backup schedule.

[ROSAENG-77773](https://redhat.atlassian.net/browse/ROSAENG-77773): a third category is handled by Part C:

- **Orphaned Velero CSI snapshots** (Part C): VS/VSC created by the per-HostedCluster backup Schedules (Backups named `<cluster-id>-<schedule>-<timestamp>`, e.g. `-1-hourly-`, `-daily-`, `-weekly-`) that Velero never removed. Parts A and B do not match them. Most of them have `deletionPolicy: Delete`, their backup name does not start with `hourly-full-backup`, and some VSCs do not even carry the `velero.io/backup-name` label. See [Why Velero leaves VolumeSnapshots behind](#why-velero-leaves-volumesnapshots-behind).

These cause:
- CSI driver performance degradation (6-9x slower snapshot operations)
- OADP backup queue accumulation (violating 6h RPO)
- Unnecessary AWS EBS snapshot costs

## What This CronJob Does

### Part A: Retain VSC Cleanup

| Step | Description |
|------|-------------|
| A1 | Gather all Velero-labelled VSCs with `deletionPolicy: Retain` |
| A2a | **Direct delete** — Retain VSCs without a bound VolumeSnapshot: patch to `Delete` policy, then delete VSC. Finalizers are patched after delete to unblock stuck-in-terminating VSCs. |
| A2b | **Cascade delete** — Retain VSCs with a bound VolumeSnapshot: patch to `Delete` policy, then delete VS (CSI cascade deletes VSC + EBS). |
| A3 | **Safeguard** — Re-scan for remaining Retain VSCs + bound VS. Deletes VS first (with finalizer patching), then VSC (with finalizer patching). Catches slow cascades. |

### Part B: Hourly-Full-Backup Cleanup

| Step | Description |
|------|-------------|
| B1 | Delete stuck `hourly-full-backup-*` DeleteBackupRequests |
| B2 | Delete `hourly-full-backup-*` Backups |
| B3a | **Direct delete** — Hourly VSCs without a bound VS: delete VSC, then patch finalizers to unblock terminating resources. |
| B3b | **Cascade delete** — Hourly VSCs with a bound VS: delete VS (cascade to VSC). Patches VS finalizers on failure. |
| B3c | **Orphaned VS** — Delete remaining `hourly-full-backup-*` VS by label (orphaned, not bound to any VSC). Patches finalizers on failure. |
| B4 | **Safeguard** — Re-scan for remaining hourly VSCs and delete with finalizer patching. |
| B4b | **Safeguard VS** — Re-scan for remaining hourly VS and delete with finalizer patching. |

### Part C: Orphaned Velero CSI Snapshots

Part C runs after Parts A and B. It gets its own fresh list of Backups, VS and VSC, classifies every Velero-created VS/VSC, and acts only on the orphaned ones.

| Step | Matches | Action |
|------|---------|--------|
| C0 | List Backups (`openshift-adp`), all VS and all VSC. If any list fails, Part C does nothing (fail-closed). | Classify (see below) |
| C1 | VS labelled `velero.io/backup-name` whose Backup no longer exists | Set its VSC to `Delete`, then delete the VS. The CSI snapshot controller deletes the VSC and the EBS snapshot. |
| C2 | VS whose Backup still exists and is `Completed` or `PartiallyFailed` | Do what Velero should have done at the end of the backup: set the VSC to `Retain`, delete the VSC, delete the VS. **The EBS snapshot is kept**, because the Backup can still be restored. Velero deletes the EBS snapshot when the Backup expires. If the VSC delete fails, its policy is set back to `Delete`. |
| C3 | VSC labelled `velero.io/backup-name`, `deletionPolicy: Delete`, whose VS no longer exists | Same as C1 if the Backup is gone, same as C2 if the Backup is completed. |
| C4 | VSC **without** `velero.io/backup-name`, whose VS no longer exists, whose `spec.volumeSnapshotRef.name` starts with `velero-`, older than `UNLINKED_MIN_AGE_DAYS` | Set it to `Delete`, then delete the VSC. This removes the EBS snapshot. |

A Backup is matched by the `velero.io/backup-uid` label when it is present, otherwise by `velero.io/backup-name`. The log prints one line per VS/VSC, with the action and the reason.

Part C **never** touches:

- anything younger than `ORPHAN_MIN_AGE_HOURS`, to protect backups that are still running;
- VS/VSC of Backups that are still running (`New`, `Queued`, `ReadyToStart`, `InProgress`, `WaitingForPluginOperations*`, `Finalizing*`);
- VS/VSC of Backups in `Failed`, `FailedValidation` or `Deleting`. These usually have no tarball, and in that case Velero's DeleteBackupRequest removes their VS when the Backup expires. They are reported as `SKIP` for manual review;
- VS/VSC created by a restore (`velero.io/restore-name` label);
- VS/VSC not created by Velero, or already being deleted;
- labelled `Retain` VSCs, which Part A handles;
- a VS whose `velero.io/backup-name` value is 63 characters long and that has no `velero.io/backup-uid`. Velero truncates long label values, so the Backup cannot be matched reliably. These are reported as `SKIP`.

Part C never removes finalizers, so the CSI driver always handles the EBS snapshot through the normal path.

### Why Velero leaves VolumeSnapshots behind

For every PVC in a backup (on MCs, the `data-etcd-*` PVCs of each hosted control plane namespace), Velero's built-in CSI support works like this (Velero ≥ 1.14 / OADP ≥ 1.4):

1. While the backup runs, Velero creates a VS named `velero-<pvc>-<random>` and labelled `velero.io/backup-name`. The CSI snapshot controller creates the VSC and the EBS snapshot.
2. In the backup's **Finalizing** phase, Velero sets the VSC to `Retain` and deletes the VSC and the VS. The EBS snapshot survives, and is recorded in the backup tarball in S3 ([`volumesnapshot_action.go`](https://github.com/vmware-tanzu/velero/blob/v1.18.1/pkg/backup/actions/csi/volumesnapshot_action.go), `DeleteReadyVolumeSnapshot`).
3. When the Backup expires, the DeleteBackupRequest reads the tarball and deletes the EBS snapshot through a temporary VSC. It removes leftover VS from the cluster **only when the tarball cannot be downloaded** ([`backup_deletion_controller.go`](https://github.com/vmware-tanzu/velero/blob/v1.18.1/pkg/controller/backup_deletion_controller.go), `deleteCSIVolumeSnapshotsIfAny`).

Step 2 is the only place where the in-cluster objects are normally removed. If it does not run, or is interrupted, they stay forever. Known triggers are a Velero pod restart while a backup is running (Velero marks in-progress backups as `Failed` on startup), a failed or timed-out async item operation, and a Backup CR deleted directly (`oc delete backup`, cleanup scripts) instead of through a DeleteBackupRequest. Depending on where the flow stopped, the leftovers look different:

| What is left in the cluster | Likely cause | Cleaned by |
|---|---|---|
| VSC `Retain`, no `velero.io/backup-name` label, VS gone | Legacy VolumeSnapshotClass with `Retain` (SLSRE-384) | C4 |
| VSC `Retain`, labelled, VS gone | Finalizing interrupted after the VSC was set to `Retain` | Part A |
| VS and VSC (`Delete`), both labelled, Backup expired/deleted | Finalizing never ran for these snapshots | C1 |
| VS labelled, VSC (`Delete`) **without** labels, Backup expired/deleted | Interrupted before Velero copied the labels to the VSC | C1 |
| VS and VSC of a `Completed` Backup older than `ORPHAN_MIN_AGE_HOURS` | Finalizing skipped or failed for this snapshot | C2 |

Example from a production MC (December 2026): 39 VSC and 32 VS, all `readyToUse: true`, from 16 hosted clusters, the oldest from early 2025. None of the referenced Backups existed any more, and every namespace was still active. Parts A and B covered only the 2 labelled `Retain` VSCs. A dry run of Part C's classification against that data selected the other 37 objects: all 32 VS (C1, whose cascade removes their VSCs) and 6 unlabelled legacy VSCs (C4).

### Summary

The CronJob outputs a combined summary with counts for each step (OK/FAIL), the Part C counts (cleaned / failed / skipped / planned in dry run), and grand totals. If the Job fails or a count is non-zero, the per-object lines above the summary say why.

## Configuration

Environment variables on the `cleanup` container. The defaults are set in `10-cronjob.yaml`.

| Variable | Default | Description |
|----------|---------|-------------|
| `DRY_RUN` | `false` | When `true`, Part C only logs what it would do (`DRY-RUN` lines, counted as *planned*). Parts A and B are not executed, but their counts are still printed. |
| `ORPHAN_MIN_AGE_HOURS` | `24` | Part C: minimum age of a VS/VSC before it can be considered orphaned. It must be larger than the longest time a backup can take (the largest `itemOperationTimeout` used by MC Schedules is 4h). |
| `UNLINKED_MIN_AGE_DAYS` | `120` | Part C (C4): minimum age of a Velero VSC that cannot be linked to any Backup. It must be larger than the longest Backup TTL used by MC Schedules (currently `2160h` = 90 days), so a snapshot that an unexpired Backup could still restore from is never deleted. |

If the MC backup Schedules change (a longer TTL or a longer timeout), review these values.

## Deployment

This CronJob is deployed via SelectorSyncSet to all Management Clusters (`ext-hypershift.openshift.io/cluster-type: management-cluster`).

### Promotion Path

1. **Integration** — Test on int MCs first
2. **Stage** — Validate on staging MCs
3. **Production** — Roll out to all prod MCs

### Files

| File | Purpose |
|------|---------|
| `01-serviceaccount.yaml` | ServiceAccount for the CronJob (in `openshift-adp` namespace) |
| `02-clusterrole.yaml` | RBAC: VSC/VS get/list/patch/delete, Backup/DBR get/list/delete (Part C uses the same permissions, no change) |
| `03-clusterrolebinding.yaml` | Binds ClusterRole to ServiceAccount |
| `10-cronjob.yaml` | The cleanup CronJob (suspended by default, uses jq) |
| `config.yaml` | SelectorSyncSet targeting MCs only |
| `audit-oadp-all-mcs.sh` | Unified read-only audit script (see [Audit Script](#audit-script)) |
| `trigger-cleanup-all-mcs.sh` | Multi-MC trigger / status / tail script (see [Trigger Script](#trigger-script)) |

## Usage

The CronJob deploys in a **suspended state** (`suspend: true`). This allows controlled, on-demand execution.

### Option 1: Manual trigger (recommended)

Create a Job from the CronJob template — can be run multiple times:

```bash
oc create job --from=cronjob/oadp-vsc-cleanup manual-cleanup-$(date +%s) \
  -n openshift-adp

# Watch progress
oc logs -n openshift-adp -f job/manual-cleanup-<timestamp>
```

### Option 2: Enable scheduled execution

Set a real cron schedule for periodic cleanup:

```bash
oc patch cronjob oadp-vsc-cleanup -n openshift-adp \
  --type merge -p '{"spec":{"schedule":"0 2 * * 0","suspend":false}}'
```

### Dry run

Run a one-off Job with `DRY_RUN=true` without changing the CronJob:

```bash
oc create job --from=cronjob/oadp-vsc-cleanup manual-dryrun-$(date +%s) \
  -n openshift-adp --dry-run=client -o json \
  | jq '(.spec.template.spec.containers[0].env[] | select(.name=="DRY_RUN")).value = "true"' \
  | oc create -f -
```

Check the `C0`/`DRY-RUN` lines in the Job log before running for real.

### Option 3: One-time via unsuspend

```bash
# Unsuspend to trigger immediately on next schedule tick
oc patch cronjob oadp-vsc-cleanup -n openshift-adp \
  --type merge -p '{"spec":{"suspend":false}}'

# Re-suspend after Job starts
oc patch cronjob oadp-vsc-cleanup -n openshift-adp \
  --type merge -p '{"spec":{"suspend":true}}'
```

## Trigger Script

The `trigger-cleanup-all-mcs.sh` script automates triggering, checking status, and tailing logs across multiple MCs.

### Modes

| Mode | Description |
|------|-------------|
| `--trigger` | Create a manual Job on each MC, wait, show first N log lines (default) |
| `--check` | Check if CronJob exists on each MC and show its suspended state |
| `--status` | Check status of all `manual-cleanup-*` jobs on each MC |
| `--tail` | Show last N lines of logs for each `manual-cleanup-*` job on each MC |

### Options

| Option | Description |
|--------|-------------|
| `--mc <name>` | Target only this MC (repeatable). Skips OCM discovery. |
| `--lines <N>` | Number of log lines to show (default: 50). Used in `--trigger` and `--tail`. |
| `--wait <seconds>` | Seconds to wait for pod logs after creation (default: 30). `--trigger` only. |
| `--dry-run` | Only show what would be done; do not create jobs. `--trigger` only. |

### Examples

```bash
# Trigger on all MCs (OCM autodiscovery)
./trigger-cleanup-all-mcs.sh --trigger

# Trigger on specific MCs
./trigger-cleanup-all-mcs.sh --trigger --mc hs-mc-aaa --mc hs-mc-bbb

# Trigger on all MCs with more wait and log lines
./trigger-cleanup-all-mcs.sh --trigger --lines 100 --wait 60

# Check which MCs have the CronJob deployed
./trigger-cleanup-all-mcs.sh --check

# Check job status across all MCs
./trigger-cleanup-all-mcs.sh --status

# Show last 100 lines of each job's logs
./trigger-cleanup-all-mcs.sh --tail --lines 100 --mc hs-mc-aaa

# Dry run (no jobs created)
./trigger-cleanup-all-mcs.sh --trigger --dry-run
```

## Audit Script

The `audit-oadp-all-mcs.sh` script provides a unified read-only audit across Management Clusters. It supports different cases matching the CronJob parts.

### Cases

| Case | CronJob Part | Columns |
|------|-------------|---------|
| `hourly` (default) | Part B | `HOURLY_DBR`, `HOURLY_BKP`, `HOURLY_VS`, `HOURLY_VSC`, VSC EBS status, stuck DBRs |
| `retain` | Part A | `TOTAL_VSC`, `VELERO_VSC`, `VELERO_VS`, `RETAIN_VSC`, `RETAIN_VS` |
| `all` | Both | Combined key columns from both cases |

### Options

| Option | Description |
|--------|-------------|
| `--case <hourly\|retain\|all>` | Audit case (default: `hourly`) |
| `--mc <name>` | Audit only this MC (repeatable). Skips OCM discovery. |
| `--check-aws` | Enable AWS EBS snapshot counting (needs creds, slower). Adds `EBS_SNAPS` column. |
| `--detail` | Per-VSC detail table (`hourly`/`all` cases only). |
| `-o <file>` | Write TSV summary to file (for before/after diff). |
| `-n <namespace>` | Namespace for DBR/Backup (default: `openshift-adp`). |

### Prerequisites

```bash
# 1. OCM login
ocm login --token=... --url=integration   # integration
ocm login --token=... --url=staging        # stage
ocm login --token=... --url=production     # production

# 2. For --check-aws (Kerberos + SAML):
kinit $USER@IPA.REDHAT.COM

# Integration / Stage:
rh-aws-saml-login osd-staging-1

# Production:
rh-aws-saml-login rh-control
```

### Examples

```bash
# Hourly audit (default), all MCs
./audit-oadp-all-mcs.sh

# Retain audit with AWS EBS count
./audit-oadp-all-mcs.sh --case retain --check-aws

# Combined overview, single MC
./audit-oadp-all-mcs.sh --case all --mc hs-mc-xxx

# Hourly with per-VSC detail + AWS cross-check
./audit-oadp-all-mcs.sh --case hourly --detail --check-aws --mc hs-mc-xxx

# Before/after diff
./audit-oadp-all-mcs.sh -o before.tsv
# ... run cleanup ...
./audit-oadp-all-mcs.sh -o after.tsv
diff before.tsv after.tsv
```

## Monitoring

```bash
# List CronJob and spawned Jobs
oc get cronjob,jobs -n openshift-adp

# View logs from latest Job
oc logs -n openshift-adp -l job-name --tail=200

# View specific Job logs
oc logs -n openshift-adp job/<job-name>
```

## Job History

The CronJob keeps history of recent runs:
- `successfulJobsHistoryLimit: 3` — Keeps last 3 successful Jobs
- `failedJobsHistoryLimit: 3` — Keeps last 3 failed Jobs
- `ttlSecondsAfterFinished: 604800` — Auto-deletes Jobs after 7 days

## Troubleshooting

### Re-execute if job hangs

```bash
# 1. Check running jobs
oc get jobs -n openshift-adp | grep cleanup

# 2. Kill hung job (if needed)
oc delete job <job-name> -n openshift-adp

# 3. Trigger new run
oc create job --from=cronjob/oadp-vsc-cleanup manual-cleanup-$(date +%s) -n openshift-adp
```

### Estimated duration

The script has built-in throttling (0.2s sleep per deletion) to avoid overwhelming the CSI driver:
- 1,000 orphan resources: ~5 minutes
- 5,000 orphan resources: ~20 minutes
- 15,000 orphan resources: ~50 minutes

## Safety

- **Scoped**: Part A targets only labelled Retain VSCs. Part B targets only `hourly-full-backup-*` resources (DBR, Backup, VS, VSC). Part C targets only Velero-created VS/VSC (never Backup CRs) under the rules in [Part C](#part-c-orphaned-velero-csi-snapshots). It never touches the snapshots of running backups, of failed backups, or of restores.
- **Restorable data is preserved**: Part C deletes an EBS snapshot only when its Backup no longer exists (C1/C3), or when the VSC is older than the longest Backup TTL and cannot be linked to any Backup (C4). For existing completed Backups it keeps the EBS snapshot (C2).
- **Age guards**: `ORPHAN_MIN_AGE_HOURS` and `UNLINKED_MIN_AGE_DAYS` (see [Configuration](#configuration)).
- **Fail-closed**: Part C does nothing if it cannot list Backups, VS or VSC.
- **Dry run**: `DRY_RUN=true` reports without changing anything.
- **Finalizer handling**: Parts A and B patch out stuck finalizers after delete, to unblock terminating resources. Part C never removes finalizers.
- **No AWS credentials needed**: CSI driver handles EBS cleanup in the normal path.
- **Idempotent**: Safe to re-run; skips already-processed resources.
- **Concurrency protection**: `concurrencyPolicy: Forbid` prevents overlapping runs.
- **Throttled**: 0.2s pause between deletions to prevent CSI/AWS API overload.
- **History preserved**: Can review previous Job logs.

## Related

- JIRA: [SLSRE-531](https://redhat.atlassian.net/browse/SLSRE-531) (Parts A and B), [SLSRE-384](https://redhat.atlassian.net/browse/SLSRE-384) (Retain VolumeSnapshotClass), [ROSAENG-77773](https://redhat.atlassian.net/browse/ROSAENG-77773) (Part C)
- Velero CSI snapshot lifecycle: [CSI snapshot data movement / CSI support](https://velero.io/docs/v1.18/csi/)
- Related CronJob: [`hypershift-oadp-orphaned-schedule-cleanup`](../hypershift-oadp-orphaned-schedule-cleanup/README.md) (Schedules and Backups of deleted HostedClusters)
