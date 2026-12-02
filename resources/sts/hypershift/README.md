# ROSA HCP AWS Managed Policies

This directory (`resources/sts/hypershift/` in [`openshift/managed-cluster-config`](https://github.com/openshift/managed-cluster-config/tree/master/resources/sts/hypershift)) is the Red Hat source of truth for the **unversioned AWS managed policies** used by ROSA Hosted Control Planes (HCP).

Unlike ROSA Classic, HCP policies are not versioned per OpenShift Y-stream. AWS owns and publishes the managed policies globally (`arn:<partition>:iam::aws:policy/service-role/<PolicyName>`), and updates apply automatically to every attached role across customer accounts.

---

## 1. Policies Deployed in the Customer AWS Account

Every ROSA HCP cluster attaches AWS managed policies to two role groups inside the customer AWS account:

1. **Account-wide roles** — created once per prefix (`*-HCP-ROSA-*-Role`) and shared across clusters.
2. **Per-cluster operator roles** — created per HCP cluster and assumed by control-plane/cluster operators via OIDC STS.

> **ARN format:** All ROSA policies attach via `arn:<partition>:iam::aws:policy/service-role/<PolicyName>`. The Zero Egress ECR policy (`AmazonEC2ContainerRegistryReadOnly`) uses `/policy/` instead of `/service-role/`.  
> **Size note (`>6.1 KB`):** Five HCP policies exceed the standard 6,144-byte customer-managed policy limit (`ROSAInstallerPolicy`, `ROSAControlPlaneOperatorPolicy`, `ROSANodePoolManagementPolicy`, `ROSAAmazonEBSCSIDriverOperatorPolicy`, and `ROSAKarpenterControllerPolicy`), which is one reason AWS managed policies (or split custom policies when testing) are required.

```mermaid
flowchart LR
  subgraph AWS["Customer AWS Account"]
    direction TB
    subgraph ACCT["Account-Wide Roles (created once per prefix)"]
      I["*-HCP-ROSA-Installer-Role<br/>ROSAInstallerPolicy (>6.1 KB)"]
      S["*-HCP-ROSA-Support-Role<br/>ROSASRESupportPolicy"]
      W["*-HCP-ROSA-Worker-Role<br/>ROSAWorkerInstancePolicy<br/>+ AmazonEC2ContainerRegistryReadOnly (Zero Egress)"]
      SV["Shared VPC (VPC owner account, optional)<br/>ROSASharedVPCRoute53Policy<br/>ROSASharedVPCEndpointPolicy"]
    end

    subgraph OPS["Per-Cluster Operator Roles (OIDC STS, unique per HCP)"]
      CPO["Control Plane Operator → ROSAControlPlaneOperatorPolicy (>6.1 KB)"]
      CAPA["CAPA / NodePool Mgr → ROSANodePoolManagementPolicy (>6.1 KB)"]
      CSI["EBS CSI Driver Operator → ROSAAmazonEBSCSIDriverOperatorPolicy (>6.1 KB)"]
      KCM["Kube Controller Mgr → ROSAKubeControllerPolicy"]
      REG["Image Registry Operator → ROSAImageRegistryOperatorPolicy"]
      ING["Ingress Operator → ROSAIngressOperatorPolicy"]
      CNCC["Cloud Network Config → ROSACloudNetworkConfigOperatorPolicy"]
      KMS["KMS Provider (etcd) → ROSAKMSProviderPolicy"]
      KARP["Karpenter (optional) → ROSAKarpenterControllerPolicy (>6.1 KB)"]
    end
  end
```

---

## 2. End-to-End Policy & Cluster Creation Workflow

### Lane A — Authoring, Review & Global Publish (Red Hat ↔ AWS)

```mermaid
flowchart LR
  A1["1. Author Tight Policy<br/>(AWS Service Auth Ref)"] --> A2["2. Exhaustive Testing<br/>(all supported Y-streams &amp; code)<br/>⚠ Gap: no fleet regression suite"]
  A2 --> A3["3. Merge MCC PR<br/>(resources/sts/hypershift/)"]
  A3 --> A4["4. Email AWS w/ Merged PR<br/>(AWS publishes global version)"]
  A4 --> A5["5. Register in OCM CS (New Only)<br/>sts_managed_policies.go<br/>→ aws_inquiries/sts_policies"]
```

1. **Author the tight policy:** Scope every action, resource, and condition key against the [AWS Service Authorization Reference](https://docs.aws.amazon.com/service-authorization/latest/reference/reference_policies_actions-resources-contextkeys.html).
2. **Conduct exhaustive testing:** Validate candidate JSONs as customer-managed policies across all supported HCP versions and affected code paths before submitting. *(Current gap: there is no automated fleetwide multi-version regression suite yet.)*
3. **Merge MCC PR:** Land the updated policy JSON in `openshift/managed-cluster-config` under `resources/sts/hypershift/`.
4. **Email AWS:** Send the merged MCC PR to AWS for review and global publication.
5. **Register in OCM Cluster Service *(new policies only)*:** Map the new policy key → AWS ARN in `sts_managed_policies.go` so OCM serves it via `aws_inquiries/sts_policies`.

### Lane B — Cluster Creation Policy Mapping (ROSA CLI → OCM → AWS IAM → HyperShift)

```mermaid
flowchart LR
  B1["1. Account Roles<br/>rosa create account-roles<br/>--hosted-cp"] --> B2["2. OIDC Config<br/>rosa create oidc-config<br/>--mode=auto"]
  B2 --> B3["3. Operator Roles<br/>rosa create operator-roles<br/>--hosted-cp --prefix &lt;p&gt;"]
  B3 --> B4["4. Cluster Create<br/>rosa create cluster<br/>--hosted-cp --sts ..."]
  B4 --> B5["5. Live HCP STS Runtime<br/>CPO, CAPA, KCM, CSI,<br/>Ingress, CNCC, KMS, Karpenter"]
```

1. **Account roles (`rosa create account-roles --hosted-cp`):** Fetches `sts_hcp_*` ARNs from OCM, creates the 3 account roles, tags them `rosa_managed_policies=true`, and calls `iam:AttachRolePolicy`.
2. **OIDC config (`rosa create oidc-config --mode=auto`):** Registers the OIDC provider in OCM and AWS IAM for STS `WebIdentity` trust on operator roles.
3. **Operator roles (`rosa create operator-roles --hosted-cp --prefix <p>`):** Calls `sts_credential_requests` (`is_hypershift=true`) and `sts_policies`, maps `openshift_hcp_*` keys to AWS ARNs, and attaches them (plus Shared VPC policies if configured).
4. **Cluster create (`rosa create cluster --hosted-cp --sts ...`):** OCM preflight runs `validateRoles`, `ValidateSupportRoleForSts`, and Zero Egress ECR checks against the attached AWS managed policies.
5. **Live HCP runtime:** HyperShift CPO, CAPA, KCM, EBS CSI, Ingress, CNCC, KMS, and (optionally) Karpenter assume their OIDC roles backed by the AWS managed policies.

### CLI & Versioning Notes

- **No embedded HCP JSONs in `rosa`:** The CLI queries OCM (`GetPolicies` / `GetCredRequests(true)`), resolves `sts_hcp_*` and `openshift_hcp_*` keys via `GetManagedPolicyARN`, and attaches ARNs with `iam:AttachRolePolicy` (or prints `aws iam` commands in `--mode=manual`).
- **Unversioned & enforced:** `rosa create account-roles --hosted-cp` ignores `--version`, tags roles with `rosa_managed_policies=true`, and rejects mixing unmanaged roles with HCP clusters.
- **Public documentation:** [AWS ROSA HCP Getting Started](https://docs.aws.amazon.com/rosa/latest/userguide/getting-started-hcp.html) · [Red Hat ROSA HCP IAM Resources](https://docs.redhat.com/en/documentation/red_hat_openshift_service_on_aws/latest/html/introduction_to_rosa/rosa-hcp-about-iam-resources)

---

## 3. Complete 1-to-1 AWS ↔ MCC Policy Matrix

All 15 JSON files in `resources/sts/hypershift/`:

### Account-Wide & Shared VPC Policies (5)

| AWS Managed Policy | MCC File (`resources/sts/hypershift/`) | Services | Scope / Notes |
|---|---|---|---|
| [ROSAInstallerPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAInstallerPolicy.html) `>6.1 KB` | [`sts_hcp_installer_permission_policy.json`](./sts_hcp_installer_permission_policy.json) | `ec2`, `elb`, `iam`, `kms`, `route53`, `secretsmanager`, `servicequotas` | Cluster provisioning, OIDC secret read, CapRes, subnet k8s tags, role attachment checks. Boundary: `red-hat-managed`, approved AMIs, `rosa-service-managed-*`. |
| [ROSASRESupportPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSASRESupportPolicy.html) | [`sts_hcp_support_permission_policy.json`](./sts_hcp_support_permission_policy.json) | `cloudtrail`, `cloudwatch`, `ec2`, `elb`, `iam`, `route53`, `sts` | SRE diagnostics + EC2 lifecycle on `red-hat-managed` instances. Intentionally excludes SQS/EventBridge (`ops-sop`). |
| [ROSAWorkerInstancePolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAWorkerInstancePolicy.html) | [`sts_hcp_worker_instance_permission_policy.json`](./sts_hcp_worker_instance_permission_policy.json) | `ec2`, `ecr` | Worker bootstrap & Red Hat ECR pulls. Zero Egress also requires `AmazonEC2ContainerRegistryReadOnly`. |
| [ROSASharedVPCRoute53Policy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSASharedVPCRoute53Policy.html) | [`openshift_hcp_shared_vpc_route_53_credentials_policy.json`](./openshift_hcp_shared_vpc_route_53_credentials_policy.json) | `route53`, `tag` | Shared VPC DNS records restricted via `ChangeResourceRecordSetsNormalizedRecordNames` (`.hypershift.local`, `.openshiftapps.com`, etc.). |
| [ROSASharedVPCEndpointPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSASharedVPCEndpointPolicy.html) | [`openshift_hcp_shared_vpc_vpc_endpoint_credentials_policy.json`](./openshift_hcp_shared_vpc_vpc_endpoint_credentials_policy.json) | `ec2` | Shared VPC VPCE & Security Group lifecycle scoped by `red-hat-managed` tag. |

### Per-Cluster Operator Role Policies (9)

| AWS Managed Policy | MCC File (`resources/sts/hypershift/`) | Services | Scope / Notes |
|---|---|---|---|
| [ROSAAmazonEBSCSIDriverOperatorPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAAmazonEBSCSIDriverOperatorPolicy.html) `>6.1 KB` | [`openshift_hcp_cluster_csi_driver_ebs_operator_cloud_credentials_policy.json`](./openshift_hcp_cluster_csi_driver_ebs_operator_cloud_credentials_policy.json) | `ec2`, `kms` | EBS CSI 1.61: volumes, snapshots, lock/FSR, user-brought volumes + CMK KMS grants (`EncryptionContextSubset` `aws:ebs:id`). |
| [ROSAKarpenterControllerPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAKarpenterControllerPolicy.html) `>6.1 KB` | [`openshift_hcp_karpenter_controller_credentials_policy.json`](./openshift_hcp_karpenter_controller_credentials_policy.json) | `ec2`, `iam`, `kms`, `pricing` | Optional (AutoNode). Dynamic EC2 fleets, Launch Templates, Pricing API, EBS KMS grants, `rosa-service-managed-*` instance profiles. Added Jul 2026. |
| [ROSANodePoolManagementPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSANodePoolManagementPolicy.html) `>6.1 KB` | [`openshift_hcp_capa_controller_manager_credentials_policy.json`](./openshift_hcp_capa_controller_manager_credentials_policy.json) | `ec2`, `iam`, `kms`, `sqs` | CAPA worker lifecycle, CapRes, KMS root vol, SQS Spot (`red-hat=true`). Upstream MCC + AWS Nov 5, 2026 added `DeleteTags` & IMDS modify. |
| [ROSAControlPlaneOperatorPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAControlPlaneOperatorPolicy.html) `>6.1 KB` | [`openshift_hcp_control_plane_operator_credentials_policy.json`](./openshift_hcp_control_plane_operator_credentials_policy.json) | `ec2`, `route53` | VPCE, tagged SGs, Route 53 DNS. Upstream MCC + AWS Nov 12, 2026 added hosted-zone create/tag/delete for Managed DNS. |
| [ROSAKubeControllerPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAKubeControllerPolicy.html) | [`openshift_hcp_kube_controller_manager_credentials_policy.json`](./openshift_hcp_kube_controller_manager_credentials_policy.json) | `ec2`, `elasticloadbalancing`, `kms` | Kubernetes Service NLB/ELB, target groups, SGs, KMS `DescribeKey`. Updated Mar 2026. |
| [ROSAImageRegistryOperatorPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAImageRegistryOperatorPolicy.html) | [`openshift_hcp_image_registry_operator_permission_policy.json`](./openshift_hcp_image_registry_operator_permission_policy.json) | `s3` | Scoped S3 bucket & object management for internal registry across Commercial & GovCloud. |
| [ROSAIngressOperatorPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAIngressOperatorPolicy.html) | [`openshift_hcp_cluster_ingress_operator_cloud_credentials_policy.json`](./openshift_hcp_cluster_ingress_operator_cloud_credentials_policy.json) | `elasticloadbalancing`, `route53`, `tag` | ELB describe, `tag:GetResources` for hosted zone discovery, Route 53 record edits. |
| [ROSACloudNetworkConfigOperatorPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSACloudNetworkConfigOperatorPolicy.html) | [`openshift_hcp_cloud_network_config_cloud_credentials_permission_policy.json`](./openshift_hcp_cloud_network_config_cloud_credentials_permission_policy.json) | `ec2` | Private IP / ENI management for pod overlay networking on `red-hat-managed` instances. |
| [ROSAKMSProviderPolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ROSAKMSProviderPolicy.html) | [`openshift_hcp_kms_provider_credential_policy.json`](./openshift_hcp_kms_provider_credential_policy.json) | `kms` | `Encrypt`, `Decrypt`, `DescribeKey` on `red-hat=true` KMS keys for etcd encryption. |

### MCC-Only Policy (1)

| AWS Managed Policy | MCC File (`resources/sts/hypershift/`) | Services | Scope / Notes |
|---|---|---|---|
| *(Not published in AWS Docs)* | [`sts_extended_hcp_support_permission_policy.json`](./sts_extended_hcp_support_permission_policy.json) | `ec2`, `ec2-instance-connect`, `tiros` | Customer-attached during incidents, removed afterward: EC2 Serial Console SSH, VPC Reachability Analyzer (`NetworkInsightsPath`), `tiros` network verifier. |

---

## Code References

- **ROSA CLI:** `rosa/cmd/create/accountroles/creators.go`, `rosa/cmd/create/operatorroles/by_prefix.go`, `rosa/pkg/aws/helpers.go`, `rosa/pkg/ocm/helpers.go`
- **OCM Cluster Service:** `sts_managed_policies.go` (`aws_inquiries/sts_policies`)
