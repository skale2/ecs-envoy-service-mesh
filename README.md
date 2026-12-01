# Envoy Service Mesh on ECS/EC2

A working demo of an Envoy-based service mesh on Amazon ECS (EC2 launch type). Deploy one CDK stack to get:

- **Envoy sidecar proxies** on each service with transparent iptables egress interception
- **Edge proxy** (standalone Envoy behind an NLB) for external traffic into the mesh
- **xDS control plane** (AWS Lambda + EventBridge) generating Envoy configs from AWS Cloud Map
- **Uniform DNS addressing** — callers use `{service}.{prefix}.mesh` whether inside or outside the mesh
- **Service API** — a REST endpoint (`POST /services/{name}`) that onboards new mesh services at runtime, no CDK required
- **Load testing** — `POST /load/{target}` holds a fixed TPS against any service, using [Fortio](https://github.com/fortio/fortio)
- **DynamoDB service registry** — one table both entrypoints write to and the control plane reads
- **Config as per-service shards in S3** — a proxy polls one manifest and fetches only the shards that changed; every proxy has every service unless a service declares the ones it calls (`dependsOn`)

## How It Works

Every service in the mesh gets a DNS name like `predict.demo.mesh`. The same address works from two places:

**From inside the mesh** (sidecar path):
```
App calls predict.demo.mesh:8080
  → DNS resolves to the edge NLB's IP (a Route 53 wildcard CNAME to the NLB)
  → iptables intercepts the outbound TCP before it leaves
  → Redirects to local Envoy sidecar on port 15000
  → Envoy matches the Host header, routes to predict's task IPs
```

**From outside the mesh** (edge proxy path):
```
Client calls predict.demo.mesh:8080
  → DNS resolves to the edge NLB's IP (a Route 53 wildcard CNAME to the NLB)
  → NLB forwards to edge proxy Envoy on port 15000
  → Envoy matches the Host header, routes to predict's task IPs
```

Both paths use the same Envoy xDS configuration, unless the calling service has narrowed its own with `dependsOn` (see below). The only difference is where the caller sits.

### The control plane is files in S3

There is no xDS server. A Lambda function (`xds-transformer/`) reads which services exist from the registry and where their tasks are from AWS Cloud Map, and writes the mesh's config to S3 as shards that change only when their own service does, under `mesh/xds/`:

| Object | Holds |
|---|---|
| `base.yaml` | the listener on :15000, the route table, and the passthrough for traffic leaving the mesh |
| `services/<name>/cluster.yaml` | the service's cluster, and its route by Host header |
| `services/<name>/eds.yaml` | the service's tasks, grouped by zone (a service behind its own load balancer has none) |
| `manifest.json.gz` | the version of every shard, for any proxy, and which services have a manifest of their own |
| `manifests/<name>.json.gz` | the versions of only the shards that service's proxies need (see below) |

A pass writes the shards first, then the services' own manifests, then the mesh-wide one, and only then removes what it no longer writes, at most once a second. Every proxy polls its manifest every 5 seconds with a conditional GET (`envoy-sidecar/refresh.py`), so an unchanged manifest costs a 304. When it changes, the proxy fetches only the shards whose version differs, checks each against the manifest, and puts together the files Envoy watches: `cds.yaml`, `lds.yaml`, `rds.yaml`, and an endpoints file per cluster, `eds/<service>.yaml`. A deploy or a scale-out therefore changes only endpoint files: Envoy updates the cluster's hosts in place and keeps its connections, instead of rebuilding the cluster. A shard that doesn't match its manifest yet is being written, and the next poll fetches what is still behind.

The transformer also still writes the whole mesh as four files, `mesh/{cds,eds,lds,rds}.yaml`, the same config, file for file, that a proxy following the mesh-wide manifest puts together. A proxy that finds no manifest at all fetches those instead.

Two details make filesystem EDS reliable:

- **Endpoints before clusters, routes before removals.** Envoy rejects a `cds.yaml` that names a cluster whose endpoints file doesn't exist yet, and doesn't look at it again until the next `cds.yaml`. So a proxy installs endpoint shards as they arrive, before the `cds.yaml` that names them. A new cluster goes in before the route to it, and a route comes out before its cluster does, so no request meets a route to a cluster Envoy lacks.
- **inotify instances.** Envoy watches each file with an inotify instance of its own, one per service. Linux allows 128 per user per host, and every sidecar on a host runs as the same user, so the hosts raise `fs.inotify.max_user_instances` at boot (`cdk/lib/mesh/mesh.ts`). Without it, Envoy aborts once a host's sidecars together watch more than 128 files.

### Declaring what a service calls

By default the mesh is fully connected: every proxy follows the mesh-wide manifest, so it has a cluster and a route for every service, and any service can call any other by name. As the mesh grows, that is mostly config for calls that never happen. A mesh service can say which services it calls, through the API (`scripts/mesh.sh` doesn't take it):

```bash
# POST at create, or PATCH later; null puts the service back on every service.
# MESH_API and AWS_REGION are what scripts/mesh.sh exports once a mesh command
# has run. MESH_API ends in a slash, which ${MESH_API%/} drops.
awscurl --service execute-api --region "$AWS_REGION" -X PATCH \
  -d '{"dependsOn": ["bravo", "charlie"]}' "${MESH_API%/}/services/alpha"
```

Its proxies then follow a manifest of their own, `manifests/alpha.json.gz`, with the services it named, itself (its own endpoints are its zone-aware `local` cluster), and any service on a port the edge proxy doesn't serve. Changing `dependsOn` writes only the registry row, so no task restarts. It is for services with a sidecar: one behind its own load balancer has nothing to scope. A load test's generators follow a manifest of their target alone, without being asked.

A call to a service it didn't name still works, one hop longer. No route on the caller's proxy matches the Host header, so the call takes the passthrough to the address the app dialed, which is the edge proxy's NLB, and the edge proxy, which has every service, routes it. That holds on the ports the edge NLB listens on, `edgeProxyPorts` on the `Mesh` (8080 by default), which the CDK app also hands the transformer as `EDGE_PORTS`. Because the caller's Envoy counts such a call as passthrough traffic, `GET /graph`, the dashboards and the metrics routes show it as `edge-proxy` calling the target, not as the caller.

### Zone-aware routing

A sidecar keeps each request in its own Availability Zone as far as the upstream's tasks there can take it, and spreads the rest, so a balanced service never pays for a cross-zone hop. Each sidecar learns its zone from the ECS task metadata, and its own service's spread across zones from the `local` cluster in its bootstrap, which reads the same endpoints file as the service's callers.

## Quick Start

You need Node.js, Docker (the deploy builds the container images and bundles the control plane's Lambda), the AWS CLI, and credentials for the account. `scripts/mesh.sh` also needs `awscurl` and `python3`, and the `aws ecs execute-command` and `aws ssm start-session` commands below need the Session Manager plugin for the AWS CLI.

The commands in this README use us-west-2. Set the Region before you start: otherwise the CDK app deploys to your AWS CLI's default Region, or us-east-1 if there is none. For another Region, use it in the commands below too, and set `MESH_REGION` for `scripts/mesh.sh`.

```bash
export AWS_REGION=us-west-2
```

The hosts are c7i.xlarge, and each awsvpc task needs a network interface of its own. ENI trunking is what lets a host hold 7 tasks of the default size rather than 3, and ECS uses it only if the account has opted in before the hosts launch. Opt in once per account and Region:

```bash
aws ecs put-account-setting-default --name awsvpcTrunking --value enabled
```

The stack keeps 50 c7i.xlarge hosts running, so that creating a service never waits for one to boot: about $9 an hour for the hosts alone. To run fewer, lower `minCapacity` in `cdk/lib/mesh-stack.ts` before you deploy.

Then deploy. The first deploy to an account and Region needs CDK's bootstrap stack:

```bash
cd cdk
npm install
npx cdk bootstrap          # once per account and Region
npx cdk deploy --all --require-approval never
```

## Validating the Mesh

### Option 1: From inside a service container (sidecar path)

Exec into a service's app container and call another service by its mesh hostname.
The request is transparently intercepted by iptables and routed through the local Envoy sidecar.

```bash
CLUSTER="demo-envoy-mesh"

# Get a task from the predict service
TASK=$(aws ecs list-tasks --cluster $CLUSTER \
  --service-name service-predict --region us-west-2 \
  --query 'taskArns[0]' --output text)

# Call features through the mesh — the app has no idea Envoy is involved
aws ecs execute-command --cluster $CLUSTER --task $TASK \
  --container app --interactive --region us-west-2 \
  --command "curl -s http://features.demo.mesh:8080/health"
# → {"service":"features","status":"healthy"}

# Full round-trip: predict → sidecar → features → sidecar → predict
aws ecs execute-command --cluster $CLUSTER --task $TASK \
  --container app --interactive --region us-west-2 \
  --command "curl -s http://features.demo.mesh:8080/forward/predict"
# → {"service":"features","called":"predict","response":{"service":"predict",...}}
```

### Option 2: From outside the mesh (edge proxy path)

The stack deploys a bastion EC2 instance in the VPC. It can resolve mesh DNS
names via the Amazon Route 53 private hosted zone, but it is **not** part of the mesh —
it has no sidecar and no iptables. Its traffic goes through the NLB to the
edge proxy, exactly like any external client would.

```bash
# Get the bastion instance ID from stack outputs
BASTION=$(aws cloudformation describe-stacks --stack-name DemoEnvoyServiceMesh \
  --region us-west-2 --query 'Stacks[0].Outputs[?OutputKey==`BastionInstanceId`].OutputValue' \
  --output text)

# Open a shell on the bastion
aws ssm start-session --target $BASTION --region us-west-2

# Same DNS name, same port — traffic flows through the edge proxy instead of a sidecar:
curl http://predict.demo.mesh:8080/health
curl http://features.demo.mesh:8080/forward/predict
```

### Option 3: From another VPC (AWS PrivateLink)

The edge NLB is also published as a VPC endpoint service. Only principals
in the mesh stack's own account may connect to it, and their connections are
accepted without a manual approval step. A client VPC reaches the mesh with an
interface endpoint, plus its own private hosted zone that points the canonical
names at that endpoint. The VPCs' CIDRs may overlap.

```bash
# The endpoint service name, from SSM (also the stack output whose key starts with MeshEndpointServiceName)
SVC=$(aws ssm get-parameter --name /demo-mesh/endpointServiceName \
  --region us-west-2 --query Parameter.Value --output text)

# The AZs it is offered in: the endpoint's subnets must be in these
aws ec2 describe-vpc-endpoint-services --service-names $SVC --region us-west-2 \
  --query 'ServiceDetails[0].AvailabilityZones'

# Interface endpoint in the client VPC. Its security group admits TCP 8080 from the clients.
aws ec2 create-vpc-endpoint --vpc-endpoint-type Interface --service-name $SVC \
  --vpc-id <client-vpc> --subnet-ids <subnet-a> <subnet-b> \
  --security-group-ids <endpoint-sg> --region us-west-2
```

Then, in a Route 53 private hosted zone `demo.mesh` associated with the client
VPC, add a wildcard `*.demo.mesh` CNAME to the endpoint's regional DNS name (the
first entry of its `DnsEntries`). From the client VPC, the same names and port
work as inside the mesh VPC. The request goes client, endpoint, NLB, edge proxy,
service:

```bash
curl http://features.demo.mesh:8080/health
```

PrivateLink carries TCP only, so `ping` gets no reply through the endpoint.

## Creating Services from the Command Line

`scripts/mesh.sh` wraps the API, so no hand-written `awscurl` is needed. It works in bash and zsh, and needs the AWS CLI, `awscurl`, `python3` and credentials for the mesh account. Set `MESH_PROFILE` to a named AWS profile to use it for every mesh command without changing `AWS_PROFILE`; a profile whose credentials refresh themselves (credential_process or SSO) means you set it up once.

```bash
source scripts/mesh.sh

mesh create checkout               # the sample app; returns once it is routable
mesh exec checkout curl -s http://predict.demo.mesh:8080/forward/features
mesh scale checkout 20             # returns once all 20 tasks are running
mesh stats checkout                # requests per replica, summed over every Envoy that calls it
mesh list
mesh delete checkout
```

Commands print tables and one-line summaries; `MESH_JSON=1` prints the API's own JSON instead. `mesh create`, `mesh scale` and `mesh load create` wait for the service, its tasks, or the first results, unless given `--no-wait`. `--count N` is `--tasks N` for up to 10 replicas.

`mesh create <name> <image-uri>` runs your own image instead of the sample app. Use an immutable tag or a digest: hosts reuse a cached image of the same tag rather than pulling it again. Run `mesh help` for the full list.

`mesh create <name> --nlb` builds the comparison case instead: the app alone, with no Envoy sidecar, behind an internal NLB of its own, and `<name>.demo.mesh` a CNAME to that NLB. Its own calls go out uninterrupted and through the next service's NLB, as they would without a mesh. Mesh callers, load generators included, still reach it by name: the control plane gives it an Envoy cluster that points at the NLB. `mesh create <name> --alb` is the same comparison behind an internal ALB, which balances per request, as the mesh does.

A service can run up to 200 tasks (`mesh create --tasks N`, or `mesh scale` later). Every task is placed through the cluster's capacity provider, so when the tasks don't fit on the fleet — a c7i.xlarge holds 7 tasks of the default size, limited by its CPU, since ENI trunking gives it an ENI for each of 20 awsvpc tasks — ECS managed scaling adds instances, up to the fleet's `maxCapacity` (230 in `cdk/lib/mesh-stack.ts`), and drains them again once they are empty. On the demo's earlier fleet of t3.xlarge (3 tasks each, limited by their ENIs), scaling one service from 40 to 130 tasks grew it from 50 to 63 instances, and had every task running 3 minutes later.

## Load Testing

A load test is a mesh service, `<target>-load`, made of [Fortio](https://github.com/fortio/fortio) load generators with their own Envoy sidecars, so their requests take the same path real traffic does. It holds the requested TPS until it is deleted, and reports achieved TPS, latency percentiles and errors every 30 seconds.

A test runs on as many generator tasks as its TPS needs, up to 200, and the API works out how many: at most 800,000 TPS, and it refuses a test that would need more tasks. A generator's own Envoy sidecar is what runs out first, so each task is given at most 4,000 TPS, less for large payloads (16 KB costs ~20%, 64 KB ~40%) and for slow targets (each task stays under 1,000 connections). Every task ends its windows on the same :00 and :30, and the API sums their histograms, so the percentiles reported are of every request in the test, not an average of each task's.

```bash
mesh create alpha && mesh create bravo && mesh create charlie
mesh load create alpha 1000 --path /forward/bravo/charlie --delay 50    # load -> alpha -> bravo -> charlie, 50 ms at charlie
mesh load watch alpha
mesh load delete alpha
```

The sample app forwards along any `/forward/...` path: `alpha` receives `/forward/bravo/charlie`, asks `bravo` for `/forward/charlie`, and `bravo` asks `charlie` for `/`. `--delay` and `--resp` set the latency and response size of whichever service ends the path, so every hop before it adds only what forwarding costs. `--req` sends a request body of that size.

Measured through the mesh on t3.xlarge, 2 tasks per service, with every hop going through its caller's Envoy sidecar (median of the 30-second windows):

| Path | TPS held | p50 | p99 | Errors |
|---|---|---|---|---|
| One service | 6,000 | 1.3 ms | 5.4 ms | 0 |
| Three hops | 3,000 | 5.3 ms | 29.7 ms | 0 |
| Three hops | 6,000 | 4.2 ms | 19.5 ms | 0 |

The sample app is two Go files using only the standard library. On a single core it answers about 33,000 requests a second, or forwards about 8,000. A forwarding hop's limit is usually its Envoy sidecar instead, at around 4,000 TPS per task, so size each service in a chain at one task per few thousand TPS.

At scale, against one 40-task service:

| Test | Load tasks | Achieved | p50 | p99 | Errors |
|---|---|---|---|---|---|
| 100,000 TPS | 25 | 99,850 | 1.4 ms | 22 ms | 0 |
| 100,000 TPS, split finer | 40 | 99,850 | 1.4 ms | 21 ms | 0 |

Splitting the same load across more generators doesn't change the tail, so the generators aren't what sets it. The busy fleet does: during these tests the median t3 instance peaked at 57% CPU, with up to 26% lost to hypervisor steal. Compute-optimized instances are the lever for a lower p99 at this scale, and the fleet has since moved to c7i.xlarge, whose cores aren't shared; the numbers above are from the t3 fleet.

## Live Graph API

`GET /graph` returns the mesh as a graph: one node per service, load generators and the edge proxy included, and an edge for every pair of services exchanging traffic. Each edge carries its request and error counts, its p50 and p99, how often its answers came from the caller's own zone, and which side timed it (`measuredBy`), because an Envoy's number and an app's number are not the same measurement. A live view of the mesh polls it every few seconds. The page that draws one is not part of this repository.

`GET /graph` reads each task's Envoy stats, from the read-only view of its admin interface on port 9901 (the admin interface itself listens on loopback only), where every sidecar keeps a running count of the requests it has sent to each upstream, and returns those counts per task. A client turns two successive polls into rates. Counts are diffed per task rather than per service, since a counter restarts from zero when its task is replaced. A service behind its own load balancer (`--nlb` or `--alb`) has no Envoy to read, so its app keeps the same counts itself and serves them at `/stats`: the instrumentation every service would need if the mesh weren't counting for it.

## Architecture

```
                         ┌──────────────┐
                         │ AWS Lambda + │
                         │  EventBridge │  reads AWS Cloud Map IPs,
                         │  (xDS ctrl   │  writes xDS configs to Amazon S3
                         │   plane)     │
                         └──────┬───────┘
                                │
                                ▼
                         ┌──────────────┐
                         │ Amazon S3    │  a manifest, and shards that change
                         │  (xDS YAML)  │  only with their own service
                         └──────┬───────┘
                                │ each proxy polls its manifest every 5s
               ┌────────────────┼────────────────┐
               ▼                ▼                 ▼
        ┌────────────┐  ┌────────────┐    ┌───────────┐
        │  predict   │  │  features  │    │   Edge    │
        │ ┌────────┐ │  │ ┌────────┐ │    │   Proxy   │
        │ │  App   │ │  │ │  App   │ │    │  (Envoy)  │
        │ ├────────┤ │  │ ├────────┤ │    │           │
        │ │ Envoy  │ │  │ │ Envoy  │ │    │  port     │
        │ │sidecar │ │  │ │sidecar │ │    │  15000    │
        │ ├────────┤ │  │ ├────────┤ │    └─────┬─────┘
        │ │iptables│ │  │ │iptables│ │          │
        │ └────────┘ │  │ └────────┘ │     NLB :8080
        └────────────┘  └────────────┘          │
                                           Amazon Route 53
                                        predict.demo.mesh
                                        features.demo.mesh
```

## Project Structure

```
├── .github/workflows/                CI: lint and test on every push and pull request
├── cdk/                              CDK infrastructure (TypeScript)
│   ├── bin/app.ts                    the demo app
│   ├── bin/templates.ts              synthesizes the templates behind the service API
│   └── lib/
│       ├── mesh-stack.ts             demo stack: VPC, mesh, two services, the API, a bastion
│       ├── service-stack.ts          per-service template (POST /services)
│       ├── load-stack.ts             per-load-test template (POST /load)
│       ├── container-cpu.ts          the templates' ContainerCpu parameter
│       ├── service-api/api.ts        API Gateway + the service API's Lambda functions
│       └── mesh/
│           ├── mesh.ts               the mesh: ECS cluster and hosts, control plane, edge proxy
│           ├── service.ts            MeshService: a service's app, sidecar, and registry row
│           ├── dashboard.ts          a CloudWatch dashboard per service, from Envoy's own stats
│           ├── nlb-front-door.ts     the NLB in front of a service with no sidecar
│           ├── alb-front-door.ts     the ALB in front of one, the other comparison
│           ├── control-plane.ts      Cloud Map, Route 53, the xDS bucket, the registry, the transformer
│           ├── edge-proxy.ts         the edge NLB and its standalone Envoy
│           ├── registry-entry.ts     a registry row as a CloudFormation resource
│           ├── constants.ts          ports, CPU and image constants shared by the mesh
│           ├── index.ts              what the mesh construct library exports
│           └── ref.ts                what a service needs from the mesh, shared through SSM
├── xds-transformer/                  the control plane (Python Lambda)
│   ├── transformer.py                the Lambda: derives the mesh's shards and manifests
│   ├── envoy_config.py               the files' content, as Envoy v3 API dicts
│   ├── status_snapshot.py            each pass's view of the services, for the service API
│   ├── aws_io.py                     its reads and writes: the registry, Cloud Map, ECS and S3
│   └── requirements.txt              PyYAML, bundled into the Lambda
├── envoy-sidecar/                    one image for the sidecar and the edge proxy
│   ├── entrypoint.sh                 iptables, then the bootstrap, then Envoy
│   ├── admin.yaml                    the loopback admin interface and its read-only view
│   ├── bootstrap-extra.yaml          the stats Envoy keeps, merged into every bootstrap
│   ├── refresh.py                    keeps this proxy's files in step with its manifest
│   ├── sudoers                       the six iptables commands Envoy's user may run as root
│   └── Dockerfile
├── service-api/                      REST entrypoint (Python Lambda)
│   ├── handler.py                    services and load tests, a CloudFormation stack each
│   ├── status.py                     a service's status, following its stack's
│   ├── graph.py                      GET /graph: per-task request counters
│   ├── replicas.py                   GET /services/{name}/replicas: requests per replica, from every caller's Envoy
│   ├── metrics.py                    GET /services/{name}/metrics[/{target}]: Envoy's stats as time series
│   └── *-template.json               templates synthesized by bin/templates.ts
├── tests/                            unit tests (python3 -m pytest tests/), with captured Envoy output
├── scripts/mesh.sh                   the `mesh` command
├── sample-services/
│   ├── demo/                         Go sample app
│   └── load/                         Fortio load generator
├── SECURITY.md                       the security design and its controls
└── THREAT-MODEL.md                   trust boundaries, threats and mitigations
```

## Development

The Python's tests and lint need no AWS account, and CI runs both on every
push and pull request (`.github/workflows/python.yml`, settings in `pyproject.toml`):

```bash
python3 -m pip install ruff pytest boto3 pyyaml "moto>=4.2,<5"
python3 -m pytest
ruff check .
```

## Development

Every push and pull request type-checks, lints and synthesizes the CDK app (`.github/workflows/cdk.yml`). The same checks, from `cdk/`:

```bash
npm run typecheck        # tsc
npm run lint:install     # once: ESLint, typescript-eslint and Prettier, left out of the lockfile
npm run lint             # ESLint
npm run synth:templates  # the service API's templates: git diff shows nothing if they are current
npx cdk synth --quiet    # the mesh stack
```

## Cleanup

The services and load tests you created through the API are CloudFormation stacks of their own (`mesh-svc-<name>` and `mesh-load-<target>`), outside the CDK app, and their ECS services and load balancers keep the mesh's cluster and VPC from being deleted. Delete them first, and wait until `mesh list` and `mesh load list` no longer show them:

```bash
mesh load delete <target>    # each load test
mesh delete <name>           # each service you created
```

Then:

```bash
cd cdk
npx cdk destroy --all
```

## Security

The security design and its controls are in [SECURITY.md](SECURITY.md), and the threat model in [THREAT-MODEL.md](THREAT-MODEL.md).

## License

MIT. See [LICENSE](LICENSE).
