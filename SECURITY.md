# Security

This document describes the security architecture, controls, and responsibilities for the Envoy Service Mesh demo.

## Shared Responsibility Model

| Responsibility | AWS | Customer |
|----------------|-----|----------|
| Underlying ECS/EC2 infrastructure, hypervisor, hardware | Manages | — |
| VPC networking infrastructure, NLB service | Manages | — |
| IAM service availability and enforcement | Manages | — |
| IAM roles and policies (least privilege) | — | Configures |
| Security group rules | — | Configures |
| Container capabilities (NET_ADMIN, NET_RAW) | — | Configures |
| S3 bucket access policies and encryption | — | Configures |
| Network segmentation within VPC | — | Configures |
| iptables rules and traffic interception | — | Configures |
| Application-level authentication/authorization | — | Implements |
| TLS certificates and encryption in transit | — | Implements |

Reference: [AWS Shared Responsibility Model](https://aws.amazon.com/compliance/shared-responsibility-model/)

## Security Design

### Network Security Model

Traffic interception uses iptables NAT rules in each task's network namespace:

- The Envoy sidecar container sets up iptables REDIRECT rules at startup
- All egress TCP traffic (except from Envoy itself, UID 101) is redirected to Envoy on port 15000
- Envoy inspects the Host header and routes to the correct backend service
- This creates a security boundary where all service-to-service traffic passes through Envoy

The edge proxy receives external traffic via the NLB without iptables interception.

### IAM and Access Control

Principle of least privilege is applied to:

- **Envoy task role**: S3 read-only access (xDS configs), SSM for ECS Exec debugging, CloudWatch for metrics
- **Transformer Lambda role**: Cloud Map `ListServices`, `GetNamespace` and `DiscoverInstances` (which IAM cannot scope to a namespace, so the function filters by namespace), S3 read/write to the xDS bucket, read-only on the service registry table, and ECS `DescribeTasks`, limited by the `ecs:cluster` condition to the mesh's cluster, to leave out the tasks ECS is stopping. The transformer never writes the registry; it only renders it.
- **Service API Lambda role**: writes the service registry table (`PutItem`, `UpdateItem`, `DeleteItem`): a service's row goes in, CREATING, before its stack starts, and the API records `dependsOn` and UPDATING, and removes the row a failed create left. It reads two prefixes of the xDS bucket only: the CloudFormation templates (`service-api/`) and each service's endpoints (`mesh/xds/services/`, which say when a new service is routed). It creates, updates and deletes CloudFormation stacks scoped to `mesh-svc-*` and `mesh-load-*`, and has the permissions those templates' resources need: ECS services only as `service-*` in the mesh's cluster, log groups only under `/ecs/<meshDomain>/`. For `/execute` it may run `ssm:SendCommand`, with the `AWS-RunShellScript` document only, on the mesh's own hosts only (instances tagged with one of the mesh's two Auto Scaling groups), and `s3:GetObject` on the command output bucket's `commands/` prefix, to return a command's whole output. The transformer owns the generated config, which no other role can write.
- **ECS execution role**: Standard `AmazonECSTaskExecutionRolePolicy` for image pull and log creation
- **ECS host role**: the ECS and SSM managed policies, plus `s3:PutObject` and `s3:PutObjectAcl` on the command output bucket's `commands/` prefix, where the SSM agent writes a Run Command's output (it uploads with the `bucket-owner-full-control` ACL)

### Container Security

- **NET_ADMIN / NET_RAW capabilities**: Granted only to the Envoy sidecar container (not app containers). Required for iptables rule creation. Envoy runs as UID 101, which holds no capability itself (its effective set is empty), so it changes iptables only through `sudo`, and the image's sudoers lets UID 101 run exactly the six interception commands, with their exact arguments, and nothing else: no shell, and no other iptables arguments (`--modprobe` would run a program as root). The one other thing that runs as root there is a list-only iptables command through the mesh API's `/execute` (`docker exec -u 0`, no shell), and the API refuses any other iptables command before it reaches a host.
- **Edge proxy**: Runs entirely as UID 101 (non-root) since it does not use iptables.
- **IMDSv2**: Enforced on all EC2 instances (`requireImdsv2: true`) to prevent SSRF attacks against instance metadata.

### Encryption

**At rest:**
- S3 xDS configuration bucket: Encrypted with SSE-S3 (AES-256)
- Block Public Access enabled on all S3 buckets
- S3 access logging for the xDS bucket and the command output bucket, to a dedicated log bucket
- Command output bucket (SSM Run Command output, which `/execute` reads when SSM cuts it at 24,000 characters): SSE-S3, ACLs disabled, objects expire after one day
- Service registry table: DynamoDB encryption at rest (always on), point-in-time recovery enabled, no resource policy — reachable only through IAM: written by the service API (a service's row, CREATING, `dependsOn`, UPDATING), by the status Lambda (each stack's status, and removing a deleted service's row) and by each stack's registry entry through the mesh's custom-resource provider (READY); read by the transformer and the graph Lambda

**In transit:**
- NLB to edge proxy: Plaintext within VPC (demo only; see below)
- Service-to-service within mesh: Plaintext within VPC (demo only)
- AWS API calls: HTTPS only (SDK default). S3 bucket policy additionally rejects any non-TLS requests (enforceSSL).

**Production recommendation:** Add TLS termination at the NLB with ACM certificates, and implement mTLS between Envoy proxies using SDS (Secret Discovery Service).

## Security Guidelines by AWS Service

### Amazon ECS
- Tasks use `awsvpc` network mode for per-task security group enforcement
- ECS Exec enabled for debugging (requires SSM permissions)
- Task definitions specify minimum required CPU/memory

### Amazon S3
- Server-side encryption enabled (SSE-S3)
- Block Public Access: BLOCK_ALL
- enforceSSL: All requests must use HTTPS
- Versioning enabled for config audit trail
- Access logging to dedicated bucket

### Network Load Balancer
- Internal: reachable from inside the VPC only, which is all the mesh ingress needs. Nothing in the mesh is reachable from the internet.
- Health checks use Envoy admin `/ready` endpoint
- Production recommendation: If the mesh ever needs a public entry point, put it behind a separate internet-facing load balancer with TLS termination, AWS WAF and Shield Advanced, rather than making this one public.

### IAM
- Task roles follow least-privilege (read-only S3 access, scoped managed policies)
- Service Discovery: `ListServices` and `DiscoverInstances` take `resources: ["*"]` (IAM has no resource-level scoping for them). Scoping is enforced at the application layer: `ListServices` filters on `CLOUDMAP_NAMESPACE_ID`, and `DiscoverInstances` names the namespace. `GetNamespace` reads that namespace's name once. Tasks are read with `DiscoverInstances`, Cloud Map's lookup API, rather than `ListInstances`, whose request budget ECS also uses to register tasks.
- Managed policies used only where appropriate (SSM, CloudWatch, ECS execution)

### AWS Lambda
- The transformer's role is scoped to the xDS bucket and the registry table; its Cloud Map calls take `*`, as above, and the code names the namespace
- The transformer, the service API and the status Lambda run without VPC attachment (Amazon S3, AWS Cloud Map and the other APIs through public endpoints). The graph Lambda runs in the VPC, because it reads each task's Envoy on port 9901
- Timeout configured to prevent runaway invocations

### Security Groups
- One group for all awsvpc tasks, allowing intra-VPC traffic only (demo debuggability). No rule in the mesh admits traffic from outside the VPC.
- The edge proxy needs no rule of its own. Its NLB is internal, so every client — and every health check — reaches it from a VPC-local address that the intra-VPC rule already covers.
- Envoy's admin interface, which has no authentication and can reconfigure or stop Envoy, listens on loopback only (127.0.0.1:9902). The VPC gets a read-only view on port 9901, through a listener that passes `GET` for `/ready`, `/server_info`, `/stats`, `/stats/prometheus`, `/clusters`, `/listeners`, `/config_dump`, `/memory`, `/runtime` and `/certs` and answers anything else, and every other method, with 403; nothing opens 9901 beyond the VPC.
- Production recommendation: Restrict the intra-VPC rule to specific ports — 8080 (app), 15000 (Envoy), 9901 (admin), 8126/UDP (StatsD)

## Risk Assessment

### Deployment Risks
- The Quick Start uses `--require-approval never` for simplicity. In production, always review CloudFormation changesets before deployment (`--require-approval broadening` at minimum).

### Operational Risks
- **No mTLS**: Services within the mesh communicate in plaintext. A compromised task could sniff traffic. Mitigate by enabling Envoy mTLS.
- **Envoy admin interface**: Loopback only. Port 9901 serves a read-only subset to the VPC (readiness, stats, cluster membership, listeners and the full `/config_dump`), which discloses the mesh's topology, routes, task IPs and the whole proxy configuration to anything inside it. The demo carries no secrets in that configuration (no TLS); a mesh with mTLS keys or tokens in Envoy's config must drop `/config_dump` and `/certs` from that list.
- **Control plane latency**: Endpoint updates propagate in a few seconds — an ECS task state change invokes the transformer, and sidecars pick up the new config on their next 5-second poll. Traffic may route to a terminating task during that window.

### Container Capability Risks
- NET_ADMIN allows iptables manipulation. Envoy, UID 101, can't use it directly, and sudo lets it run only the six interception commands. A process that is root in the sidecar (a container escape, or `/execute`'s `docker exec -u 0` if the API's grammar check failed) could still alter routing rules.
- NET_RAW allows raw socket creation. Mitigated by container isolation and VPC security groups.

## Compliance Considerations

- **Data residency**: All resources deploy within a single AWS region
- **Audit trail**: S3 access logs, CloudTrail (for API calls), CloudWatch Logs (for application and Envoy logs)
- **Monitoring**: CloudWatch metrics via StatsD from Envoy, ECS service metrics
