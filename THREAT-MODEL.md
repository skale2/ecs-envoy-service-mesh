# Threat Model

This document identifies trust boundaries, attack surfaces, threat scenarios, and mitigations for the Envoy Service Mesh on ECS/EC2.

## Trust Boundaries

```
┌───────────────────────────────────────────────────────────────┐
│ Clients elsewhere in the VPC, or in another VPC of this       │
│ account, through the edge NLB's PrivateLink endpoint service  │
└───────────────────────────────┬───────────────────────────────┘
                                │
              ──────────────────┼──── Boundary 1: External → NLB
                                │
┌─ VPC ─────────────────────────┼───────────────────────────────┐
│                               ▼                               │
│  ┌─────────────────────────────────────────────────────────┐  │
│  │          Edge NLB, then the edge proxy (Envoy)          │  │
│  └────────────────────────────┬────────────────────────────┘  │
│                               │                               │
│             ──────────────────┼──── Boundary 2: Edge → Mesh   │
│                               │                               │
│  ┌────────────────────────────┼────────────────────────────┐  │
│  │   Mesh services: an app and its Envoy sidecar per task  │  │
│  └────────────────────────────┬────────────────────────────┘  │
│                               │                               │
└───────────────────────────────┼───────────────────────────────┘
                                │
              ──────────────────┼──── Boundary 3: Data → Control
                                │
┌───────────────────────────────┴───────────────────────────────┐
│ Control plane: regional AWS services, outside the VPC         │
│ AWS Lambda (the transformer), Amazon S3, AWS Cloud Map and    │
│ the DynamoDB service registry                                 │
└───────────────────────────────────────────────────────────────┘
```

### Boundary 1: External clients → NLB
- Traffic from elsewhere in the VPC, or from another VPC in the account through the PrivateLink endpoint service, enters via the NLB
- The NLB forwards to the edge proxy Envoy on port 15000

### Boundary 2: Edge proxy → Mesh services
- The edge proxy routes by Host header to backend task IPs
- Backend services trust traffic from the edge proxy (no mutual authentication in demo)

### Boundary 3: Data plane → Control plane
- The control plane (Lambda) writes xDS configs to S3
- Envoy sidecars read configs from S3
- Compromise of the control plane means control over all mesh routing

## Attack Surface

| Component | Exposure | Ports |
|-----------|----------|-------|
| Edge NLB | Internal (VPC only; PrivateLink for clients outside it) | The edge ports (`edgeProxyPorts`, default 8080) |
| Edge proxy Envoy | VPC-internal (through the NLB, or at a task's own address) | 15000 (listener), 9901 (read-only admin view) |
| Mesh service Envoy sidecars | VPC-internal | 15000, 9901 (read-only admin view) |
| App containers | VPC-internal | App port (e.g., 8080) |
| Envoy admin interface | Loopback only | 127.0.0.1:9902 |
| S3 xDS bucket | AWS API (IAM-gated) | HTTPS |
| Transformer Lambda | EventBridge rules (task changes, a schedule) and the registry's DynamoDB stream | N/A |
| Service API (API Gateway) | Public endpoint, IAM (SigV4) auth on every method | HTTPS |
| Service registry (DynamoDB) | AWS API (IAM-gated) | HTTPS |
| AWS Cloud Map | AWS API (IAM-gated) | HTTPS |

## Threat Scenarios

### T1: Unauthorized service access via NLB

**Threat:** An external attacker sends requests to the NLB with crafted Host headers to reach internal services.

**Likelihood:** Low — the NLB is internal, so a caller must already be inside the VPC, or in a VPC of this account with an interface endpoint to it.

**Impact:** Access to any service registered in the mesh.

**Mitigations:**
- Envoy routes a mesh Host header only to the matching service's cluster
- **Accepted risk:** a Host header no service matches is not rejected. Every proxy has a `*` virtual host to the passthrough cluster (ORIGINAL_DST). At a sidecar, the request goes to whatever address the app dialed, as it would without the mesh; at the edge proxy, which has no original destination to send it to, it gets a 503
- Production: Add authentication at the edge proxy (JWT validation, OAuth2 filter)

### T2: Container escape via NET_ADMIN capability

**Threat:** An attacker exploits a vulnerability in Envoy to leverage NET_ADMIN for container escape or network manipulation.

**Likelihood:** Low — requires an Envoy RCE vulnerability.

**Impact:** High — could manipulate iptables to intercept or redirect traffic.

**Mitigations:**
- Envoy runs as UID 101, with no effective capability; sudo lets it run only the six interception commands, with their exact arguments, so an Envoy RCE can't take root or change the rules through sudo
- After setup, root runs in the sidecar only for the service API's `/execute` listing iptables (`docker exec -u 0`, no shell; the API accepts list-only iptables words and refuses the rest, so it can't change rules), and for ECS Exec, which runs its sessions as root: a principal allowed `ecs:ExecuteCommand` on the cluster can change the rules
- NET_ADMIN is on the sidecar only, not the app container
- VPC security groups provide network-level isolation
- Production: AppArmor/SELinux profiles to constrain capabilities

### T3: Traffic interception bypass

**Threat:** A compromised app container bypasses iptables interception to communicate directly with other services, circumventing mesh policies.

**Likelihood:** Medium — modifying iptables requires NET_ADMIN, which only the sidecar has, but the rules exempt three kinds of traffic by design, and don't intercept UDP.

**Impact:** Medium — bypasses any mesh-level access control or observability.

**Mitigations:**
- App containers do not have NET_ADMIN capability
- iptables rules are set by the sidecar's entrypoint at container start (sidecar uses `dependsOn` with a health check, so the app container waits until iptables is configured)
- **Accepted risk:** the rules RETURN all traffic from UID 101 (Envoy's own, or it would loop), to link-local addresses (the task's credentials and metadata) and to TCP port 443 (so AWS API calls go straight out). An app that runs as UID 101, or as root (as the sample app does), which can switch to it, or that calls another service on port 443, skips Envoy with no extra capability, and leaves no trace in the graph or Envoy's stats
- Production: Implement NetworkPolicy or service-level mTLS for authentication

### T4: Control plane compromise (Lambda or S3)

**Threat:** Attacker gains write access to the S3 xDS bucket or compromises the Lambda function, injecting malicious routing configs. Writing the registry is a way in too: a load-balanced service's row holds the address its cluster points at.

**Likelihood:** Low — requires IAM credential compromise.

**Impact:** Critical — full control over mesh routing (redirect traffic, add malicious clusters, exfiltrate data).

**Mitigations:**
- S3 bucket has Block Public Access, enforceSSL, and encryption at rest
- Lambda IAM role is scoped to specific resources
- Besides the transformer, only CDK's template-upload function (BucketDeployment, which is granted the whole bucket) and its bucket-emptying function on stack deletion can write the bucket
- S3 versioning enables audit trail and rollback
- S3 access logging tracks all read/write operations
- Production: S3 Object Lock for immutability, CloudTrail alerts on unauthorized access

### T5: Envoy admin interface exploitation

**Threat:** Attacker with VPC access uses Envoy's admin interface to dump configs, modify log levels, drain listeners, or stop Envoy.

**Likelihood:** Low — the admin interface listens on loopback only, so this requires code execution inside a task.

**Impact:** Low from the VPC — the read-only view on port 9901 discloses service topology, routes, task IPs and the full proxy configuration (`/config_dump`), which in this demo holds no secrets; Medium from inside a task.

**Mitigations:**
- Admin interface bound to 127.0.0.1:9902
- Port 9901 is a separate listener that passes only `GET` for `/ready`, `/server_info`, `/stats`, `/stats/prometheus`, `/clusters`, `/listeners`, `/config_dump`, `/memory`, `/runtime` and `/certs` to it, and answers everything else with 403
- A deployment with secrets in Envoy's config (mTLS keys, tokens) drops `/config_dump` and `/certs` from that list
- 9901 is reachable only within the VPC (security group restricted), with no internet-facing path

### T6: SSRF against instance metadata

**Threat:** Attacker exploits an application vulnerability to query EC2 instance metadata and steal IAM credentials.

**Likelihood:** Low — IMDSv2 is required on the hosts the tasks run on.

**Impact:** High — could escalate to other AWS API access.

**Mitigations:**
- IMDSv2 required on the mesh's hosts (`requireImdsv2: true`; the bastion takes its AMI's default) — requires a PUT-based token exchange, preventing simple GET-based SSRF from extracting credentials
- Task roles use least-privilege permissions, limiting blast radius of stolen credentials
- ECS agent injects task-specific credentials via the task credential endpoint (169.254.170.2), so tasks don't need to query instance IMDS for their own role

### T7: Service API and `/execute` abuse

**Threat:** A caller of the service API, or code that runs as its Lambda role, uses it beyond its purpose: a shell in any service's container through `POST /services/{name}/execute`, or the role's CloudFormation, ECS and SSM rights against resources that aren't the mesh's.

**Likelihood:** Low — every method requires IAM (SigV4) auth, so only principals the account grants `execute-api:Invoke` can call it.

**Impact:** High — `/execute` runs any shell command in a task's app container as the app's user, or in its Envoy container as `nobody`; an `iptables` listing runs in the Envoy container as root. It works through SSM `SendCommand` on the task's host, which runs `docker exec` as root.

**Mitigations:**
- IAM auth on every method; no anonymous or API-key access
- `ssm:SendCommand` is allowed only on instances whose `aws:autoscaling:groupName` tag is one of the mesh's host Auto Scaling groups, and only with the `AWS-RunShellScript` document, so the role can't reach the bastion or any other instance in the account
- The command runs inside the named container (`docker exec`), never on the host itself. In the Envoy container it runs as `nobody`, not as Envoy's user, whose `sudo` runs the interception commands; an `iptables` listing must match a fixed grammar of listing flags before it is sent
- The role creates, updates and deletes ECS services only as `service-*` in the mesh's cluster, and log groups only under `/ecs/<meshDomain>/`. Its rights to task definitions, Cloud Map services and load balancers take `*`
- **Accepted risk:** within those bounds, anyone who may invoke the API gets a shell in any mesh service's app container. The demo grants it to its operators only

## Residual Risks

| Risk | Status | Recommendation |
|------|--------|----------------|
| No mTLS between services | Accepted (demo) | Implement Envoy SDS with SPIFFE certificates |
| No authentication at edge proxy | Accepted (demo) | Add JWT/OAuth2 filter in Envoy |
| Plaintext traffic within VPC | Accepted (demo) | Enable TLS on NLB listener + mTLS in mesh |
| Allow-all intra-VPC security groups | Accepted (demo) | Restrict to specific ports per service |
| No rate limiting at NLB | Accepted (demo) | Add connection/request rate limits in Envoy config |
| ECS Exec runs as root in the sidecar | Accepted (demo) | Deny `ecs:ExecuteCommand` on the envoy container (`ecs:container-name`) |
| Service API role's `*` grants (task definitions, Cloud Map services, load balancers) | Accepted (demo) | Scope them to the mesh's resources |
