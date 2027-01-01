# epik8s-platform

Platform-layer configuration for EPIK8S clusters: networking, storage, monitoring,
backend (MongoDB/Elasticsearch/Kafka) and the AI platform - everything a beamline
deployed via `epik8s-chart` needs underneath it, kept separate from beamline
charts (`epik8s-chart` and the per-facility `epik8-sparc` / `epik8s-btf` /
`epik8s-eli` repos).

Target direction: this chart is the single platform layer for an EPIK8S
cluster, able to bootstrap an empty Kubernetes cluster (optionally including
ArgoCD) and then operate as the ongoing owner of shared platform services.

This codifies what is *actually running* on the `k8sda` cluster today into a
Helm chart, so that state has a git source of truth for the first time. It does
**not** change anything on the live cluster - see "What this is not" below.

## Why this exists

Before this chart, the platform layer had no single source of truth:

- MetalLB `IPAddressPool`/`L2Advertisement` and all `NetworkAttachmentDefinition`s
  were applied by hand, no git source.
- The 4 site `StorageClass`es (`nfs20t`, `archiver-lts`, `archiver-mts`, `cephfs-rwx`)
  were applied by hand.
- Monitoring (`kube-prometheus-stack` + `grafana`) was installed via plain
  `helm install`, not tracked by ArgoCD.
- The `ai-platform` namespace (vllm, litellm, qdrant, embeddings,
  confluence-ingester, mcp servers, `openwebui`) existed as a kustomize tree in
  `k8sda/ai-platform/` that was **not** wired into ArgoCD - the live objects were
  applied from it manually, and had already drifted from that tree in places
  (e.g. `epics-mcp` and `git-mcp` exist live but have no corresponding directory
  in `k8sda/ai-platform/`). `openwebui` has since been replaced by a
  centralized LibreChat - see "Centralized LibreChat" below; that part is new
  capability, not codification of something live.
- The `backend` namespace (MongoDB, Elasticsearch/Kibana via the ECK operator,
  Kafka via the Strimzi operator - referenced by every beamline's
  `backend.mongo.host` / `.elasticsearch.host` / `.kafka.host` values in
  `epik8s-chart`) *is* ArgoCD-managed, but by a real external repo
  (`github.com/infn-epics/epik8s-backend.git`, branch `backend-operators`) whose
  locally-checked-out branch (`main`) had already drifted from what's live - see
  the note in `templates/backend/` below.

This chart was built directly from live `kubectl`/`helm` state (not from the
`k8sda` git tree, which was found to be stale/incomplete in places), and every
resource it renders was diffed against the live cluster - see "Verification"
below.

## Scope: what's codified vs. what's a prerequisite

This chart codifies **site-specific policy objects** - the CRs/values that
encode "this cluster, these subnets, these hostnames, these credentials-by-reference".
It can also install selected dependencies directly (Helm subcharts), including
an optional ArgoCD bootstrap mode for fresh clusters.

## Bootstrap modes

- `platformBootstrap.argocd.enabled=false` (default): normal mode, for clusters
  where ArgoCD already exists and this chart is reconciled by ArgoCD.
- `platformBootstrap.argocd.enabled=true`: bootstrap mode, installs ArgoCD
  (`argo-cd` dependency) to seed a fresh cluster. Do not leave this enabled if
  this same chart is later managed by ArgoCD, to avoid self-management loops.

Shared services can be enabled/disabled per environment through values:

- Backend stack (ECK/Strimzi operators + backend resources): `backend.enabled`
- Monitoring stack: `monitoring.kubePrometheusStack.enabled`, `monitoring.grafana.enabled`
- Logging stack: `logging.loki.enabled`, `logging.alloy.enabled`

Underlying non-Helm infrastructure still remains a prerequisite:

| Codified here | Prerequisite (install separately) |
|---|---|
| MetalLB `IPAddressPool` / `L2Advertisement` | MetalLB controller (native manifest, `quay.io/metallb/controller:v0.15.2` on this cluster - not a Helm release) |
| `NetworkAttachmentDefinition`s | Multus, whereabouts IPAM (RKE2 addon on this cluster) |
| `StorageClass`es | csi-driver-nfs, cephfs-csi-operator |
| ArgoCD (optional) | none when `platformBootstrap.argocd.enabled=true`; otherwise pre-existing ArgoCD |
| kube-prometheus-stack + grafana | ingress-nginx (RKE2 addon), cert-manager if TLS is terminated by cert-manager-issued secrets |
| ai-platform workloads | GPU operator (for `vllm`'s `nvidia.com/gpu` request), ingress-nginx |
| Elasticsearch/Kibana/Kafka CRs | eck-operator, strimzi-kafka-operator - both ARE Helm dependencies of this chart (see below), so nothing extra to install for those two specifically |
| Centralized LibreChat (`aiPlatform.librechat`) | **ArgoCD** (this is the one domain in this chart that isn't a plain `helm template`/`helm install` target - see "Centralized LibreChat" below), and `argus-helm-chart` pushed to a real git remote |
| Loki + Alloy (`logging.loki`/`logging.alloy`) | ingress-nginx not required (no Ingress in this domain) - just a default StorageClass for Loki's PVC. Both ARE Helm dependencies of this chart, so nothing extra to install for those two specifically |

A from-scratch cluster needs those prerequisites in place first; this chart
covers everything layered on top of them.

## Node-level tuning: inotify limits

`sysctlTuning` (`templates/sysctl-tuning/daemonset.yaml`) is a small
privileged `kube-system` DaemonSet that runs `sysctl -w
fs.inotify.max_user_instances=1024` (plus re-asserting
`max_user_watches=1048576`, already correctly set) on every node at
startup. Confirmed live via a Loki query across the whole cluster: ~140
unrelated pods, spanning multiple nodes and including core system
DaemonSets (`kube-proxy`, `rke2-canal`, `csi-nfs-node`, `whereabouts`,
`ceph-csi`), hit `failed to create fsnotify watcher: too many open files`
over a 24h window - not any single application's bug. Root cause:
`fs.inotify.max_user_watches` had already been tuned up on this cluster,
but `fs.inotify.max_user_instances` was left at the untouched Linux kernel
default of 128 - a pool shared per-UID across every container on a node,
easily exhausted by a burst of pod restarts on a busy multi-tenant node.

This is the one domain in this chart that's genuinely node/kernel-level
rather than a Kubernetes API object - `sysctl -w` isn't persistent across a
node reboot on its own, which is why this runs as a DaemonSet (re-applies
on every node, including new nodes joining the cluster) rather than a
one-off manual command. `hostPID: true` + a privileged initContainer is the
standard, minimal-footprint pattern for this - the main container just
sleeps, existing only so `kubectl get ds -n kube-system sysctl-tuning`
shows whether every node has actually had the fix applied.

## Centralized LibreChat

`aiPlatform.librechat` replaces the old `openwebui` component with a single,
cluster-wide [LibreChat](https://www.librechat.ai/) instance, deployed via
[argus-helm-chart](../argus-helm-chart) (LibreChat + optional
[ARGUS MCP](https://github.com/infn-argus/argus-mcp-server), the
accelerator-control MCP server). Unlike every other `ai-platform` component,
`templates/ai-platform/librechat.yaml` does **not** render a raw manifest or a
native Helm dependency - `argus-helm-chart` isn't published to any Helm/OCI
repository (git-only), and a `file://../argus-helm-chart` Chart.yaml
dependency would only resolve on a machine that happens to have both repos
checked out as siblings, silently breaking the moment ArgoCD (which only
checks out this repo) tries to `helm dependency build` it. Instead it renders
**one ArgoCD `Application`** sourcing `argus-helm-chart`'s repo directly - the
same pattern `epik8s-da-infra` already uses for `epik8s-platform` itself. This
is a deliberate, scoped exception: it's the only place in this chart that
assumes ArgoCD at runtime.

**Known blocker, same category as `epik8s-da-infra`'s note about this repo**:
`aiPlatform.librechat.repoURL` in `values-k8sda.yaml` points at
`https://baltig.infn.it/lnf-da-control/argus-helm-chart.git`, which doesn't
exist yet - `argus-helm-chart` has only been developed locally. Push it there
(or wherever it ends up, updating `repoURL` accordingly) before this
Application will sync.

**Why LibreChat, not each beamline's own instance**: every beamline used to
deploy a full `argus-helm-chart` release (its own LibreChat + MongoDB +
Meilisearch + a local ARGUS MCP wired to that beamline's own EPICS/archiver/
channelfinder/etc.) via `epik8s-chart`'s `argus` service branch. The chat
frontend is now centralized here instead; the per-beamline part that's
genuinely beamline-specific - the ARGUS MCP server itself - stays exactly
where it is. `argus-helm-chart` gained a `librechat.enabled` toggle (default
`true`, so every existing per-beamline release is unaffected) so a beamline
release can run ARGUS MCP only and register with this central instance
instead - see that repo's own values.yaml. **No beamline has been migrated as
part of this** - existing per-beamline releases keep running exactly as
before until someone deliberately flips a specific one over later.

**Registering a beamline's ARGUS MCP**: append to
`aiPlatform.librechat.argusMcpServers` in `values-k8sda.yaml`:

```yaml
aiPlatform:
  librechat:
    argusMcpServers:
      - name: btf-argus
        namespace: btf
        serviceName: argus-argus-helm-chart-argus-mcp # confirm, don't assume - see below
        roomName: btf-argus-control-room
        # port defaults to 8000, path defaults to "/sse"
```

`serviceName` is **not** simply `argus-mcp` - `argus-helm-chart`'s Helm naming
convention makes it `<release-name>-argus-helm-chart-argus-mcp` unless that
beamline's release set `fullnameOverride`. Confirm with
`kubectl get svc -n <beamline-namespace> | grep argus-mcp` before adding an
entry, don't assume the name above. This is a manually-maintained list, not
automatic discovery - by design, matching the scope of this change.

Also carries forward what `openwebui`'s `TOOL_SERVER_CONNECTIONS` already
registered (`kubernetes-observer`, `rag-mcp`) as `aiPlatform.librechat.mcpServers`
entries, and points `llm.endpoints` at the already-deployed `litellm` gateway
  rather than duplicating a direct-to-vllm endpoint (`argus-helm-chart`'s own
`vllmService` "facility-wide singleton" stays disabled, since this chart
  already has that singleton as `aiPlatform.vllm`).

### LibreChat's data: the backend MongoDB and Retain volumes

Deleting the `epik8s-platform-librechat` Argo CD Application deletes every
resource it deployed, its volume claims included. On 2026-10-27 that wiped
LibreChat's own MongoDB (every account, conversation and agent): its volume
was `local-path` (reclaim Delete), and nothing backed it up. Now:

- **LibreChat's database is the backend domain's MongoDB**
  (`aiPlatform.librechat.mongoUri`, database `LibreChat`). The LibreChat
  subchart's own MongoDB isn't deployed. That database lives outside
  LibreChat's Application, so deleting it can't touch the data. It sits on
  Retain NFS (`archiver-lts`), and the nightly `cluster-backup` already dumps
  it (`clusterBackup.centralServices.mongodb`). To restore only LibreChat, run
  `mongorestore --archive --nsInclude='LibreChat.*' --drop` from that dump.
- **Meilisearch and the uploaded-images volume** stay with LibreChat, on
  `local-path-retain`: the same node-local provisioner, but with reclaim
  policy Retain (`storage.classes`, core domain). A deleted claim leaves its
  volume `Released` with the data still there; to reuse it, clear the
  volume's `claimRef` and recreate the claim with the same name. LibreChat
  rebuilds the Meilisearch index from MongoDB, so that volume is a
  convenience, not a record.

Trade-off: the backend MongoDB runs **without authentication** and has no
NetworkPolicy, so any pod in the cluster can read LibreChat's conversations,
as it already can the beamlines' Olog attachments stored there. LibreChat's
previous MongoDB had no authentication either, but did have a NetworkPolicy.
Turning on authentication in the backend MongoDB, with one user per
database, would close this for both. That means giving Olog credentials,
so it's a change of its own.

### The ai-platform domain under Argo CD

`argocd/epik8s-platform-ai-platform.yaml` is the domain's own Application:
it renders `values-k8sda.yaml` + `values-domain-ai-platform.yaml` from
`main`, which includes the LibreChat and argus-mcp-instances child
Applications. It replaces the hand-run `helm template | kubectl apply`.
Apply it once with `kubectl apply -f`.

- **Sync is automated, with self-heal and without pruning.** A change on
  `main` rolls out by itself. Removing something from git leaves it
  running until someone prunes it after reading `argocd app diff`.
- **Deleting is safe by construction.** The parent has no resources
  finalizer. The Namespace, every PVC (including LibreChat's, through its
  subcharts) and the child Applications carry
  `argocd.argoproj.io/sync-options: Delete=false,Prune=false`
  (`epik8s-platform.keepOnDelete`). Deleting or pruning, even a cascading
  delete from the UI, leaves them and their data in place. To remove only
  an Application, use **Non-cascading (Orphan)** delete, or
  `argocd app delete <app> --cascade=false`.

### ARGUS knowledge-source comparison (`argusMcpInstances`)

`aiPlatform.librechat.argusMcpInstances` deploys extra argus-mcp servers,
each as its own ArgoCD Application of `argus-helm-chart` (MCP only, in the
`ai-platform` namespace), and registers them into the central LibreChat.
Each instance picks where ARGUS gets its knowledge:

| `source` | Device inventory (`list_beamline_devices`) | Documentation | Logbook reads |
|---|---|---|---|
| `yaml` | the beamline's deploy YAML in git | RAGFLOW / local, as configured | Olog |
| `knowledgeHub` | ARGUS Knowledge Hub Control Devices | Knowledge Hub | Knowledge Hub (Olog mirror) |

Run the same beamline once with each source and ask both servers the same
question (the chat menu titles say which is which, e.g. "BTF ARGUS (YAML)"
and "BTF ARGUS (Knowledge Hub)"). Tool names and result shapes are the same
for both, so differences in the answers come from the sources. Live
backends (EPICS, archiver, Kubernetes, Loki) come from `defaults` and are
shared. An instance's own `argusMcp` overrides its source's preset, e.g. a
hub-backed inventory with RAGFLOW documentation.

The hub is reached with an ARGUS Knowledge Hub **personal access token
made by an administrator with the Read and Administer scopes, not fixed to
a workspace**: that token reads every workspace, and `workspaces:` (empty =
all) chooses which ones the instance asks in. It lives only in the
out-of-band Secret `argusMcpInstances.credentialsSecret`, never in values;
see the `kubectl create secret` command in `values.yaml`. Instances never
render a Secret of their own, because the central LibreChat release already
owns `argus-librechat-credentials` in the same namespace. For a worked BTF
example, see the commented `argusMcpInstances` in `values-k8sda.yaml`.

### Kubernetes MCP profiles

`containers/kubernetes-mcp-server` is deployed as two deliberately separate
identities. `kubernetes-mcp-observer` is the only profile registered in the
chart-managed LibreChat configuration: it can inspect cluster resources,
events, metrics, and pod logs, but runs in MCP read-only mode and its RBAC
cannot read Secrets or ConfigMaps. `kubernetes-mcp-operator` is not registered
in LibreChat and has no Ingress. It is namespace-scoped (initially
`ai-platform`) and only permits pod inspection, logs, and `pods/exec`.

Do not add the operator as a global YAML-defined LibreChat MCP entry. To make
it available to named users or groups, add it in LibreChat as an admin-managed
MCP server and grant its resource ACL only to the approved users/groups/roles.
For a security boundary stronger than LibreChat visibility, configure the MCP
server's OIDC/OAuth support and map each authenticated identity to Kubernetes
RBAC; a shared ServiceAccount cannot distinguish individual LibreChat users.

## Voice Assistant (experimental, Jarvis-like)

Disabled by default (`aiPlatform.livekit.enabled` / `voiceToken.enabled` /
`voiceAgent.enabled`, all `false`). Adds a real-time, streaming voice
interface to the accelerator control system - distinct from LibreChat's
existing push-to-talk-transcribe-then-chat voice I/O (`aiPlatform.librechat.speech`
above), which is request/response, not a persistent session. Three new
components, one Helm template each, same convention as everything else in
`templates/ai-platform/`:

- **`livekit.yaml`** - a single-node LiveKit server (`livekit/livekit-server`).
  Handles the WebRTC room the browser and the voice agent both join. See the
  template's own header comment for the required Secret shape and, most
  importantly, the RTC/UDP networking caveat - the signaling path (port 7880)
  works fine behind the shared ingress, but the media path (a UDP port range)
  does not go through a normal HTTP(S) ingress and needs a real
  `LoadBalancer`/reachable IP, which is entirely environment-specific.
- **`voice-token.yaml`** - `files/ai-platform/voice-token-server.py`, a
  small stdlib-only HTTP service that mints LiveKit JWTs for
  `POST {room, identity} -> {token}`. This is the one component of the
  three that needs external ingress reachability, since it's called
  directly from the operator's browser (not server-to-server).
- **`voice-agent.yaml`** - `files/ai-platform/voice-agent/`, a
  `livekit-agents` Python worker wiring together:
  - **STT**: `aiPlatform.argusStt` (already deployed, see above)
  - **LLM**: the `litellm` gateway (already deployed, see above)
  - **TTS**: `aiPlatform.argusTts` (already deployed, see above)
  - **Tools**: `kubernetes-observer` + `rag-mcp` via `livekit-agents`' native
    MCP integration (their entire tool surface, since both are read-only
    by construction - see their own RBAC/Qdrant-client code), plus one
    `ArgusMcpBridge` selected by the current LiveKit room's exact
    `roomName` match in `aiPlatform.librechat.argusMcpServers` (reused, not
    duplicated - same beamline argus-mcp deployments LibreChat already talks
    to). Unknown or ambiguously configured rooms fail closed before any
    beamline tool is exposed.

### Safety: why the agent's tool access is an explicit allowlist

`argus-mcp-server` (the beamline-side MCP server, a separate repo) exposes
`set_pv`/`set_pv_value` (writes any PV to any value via EPICS `caput`, no
confirmation, no allowlist, no value validation) and `restart_ioc` (deletes
a live IOC pod to force a restart) alongside its read-only tools, with
**no built-in confirmation, rate-limit, or allowlist gate of its own** -
and these write tools are already reachable from the central LibreChat's
plain text chat today. A voice interface makes misuse *more* likely than
text chat, not less - STT can mishear a PV name or a number, and a spoken
command has no undo/edit step before it's "sent".

`files/ai-platform/voice-agent/argus_mcp_bridge.py` therefore does **not**
use `livekit-agents`' native MCP integration for argus-mcp servers (that
integration has no per-tool filtering) - it hand-rolls the MCP client and
applies `READ_ONLY_TOOLS`, an explicit **allowlist** (not a denylist): any
tool a future `argus-mcp-server` release adds - including one that doesn't
exist yet - is excluded by default unless deliberately added to that set.
Today's exclusions: `set_pv`, `set_pv_value`, `restart_ioc`,
`execute_procedure` (currently a disarmed stub, excluded pre-emptively
anyway), `create_logbook_entry` (a write, but low blast-radius - trivial
to re-include if wanted).

**Before adding any write tool to this agent in a future phase**, both of
these need to happen, not just one:

1. The agent must gate the tool call behind a `confirm_request`/
   `confirm_action` round-trip and wait for the operator's answer before
   calling the underlying MCP tool - `events.py`'s `send_confirm_request()`
   already speaks the wire format `epik8s-dashboard`'s frontend expects
   (`src/voice/events.js`), but nothing calls it yet, and the frontend's
   confirmation banner **never executes anything itself** - it only
   forwards the operator's choice back over the data channel, so the
   actual gate has to live server-side, in this agent (or argus-mcp-server
   itself).
2. `argus-mcp-server` itself should grow a server-side confirmation/
   allowlist/rate-limit gate - a voice agent should not be the only thing
   standing between "the LLM decided to call `set_pv`" and "a real PV
   changes state on a live accelerator".

### Wiring `epik8s-dashboard` to this

The dashboard's voice module (`src/voice/`, disabled by default there too)
expects a `voiceAssistant` block under
`config.epicsConfiguration.services` in the *beamline's own* `values.yaml`
(a different repo/chart - `epik8s-chart`/`epik8s-btf`, not this one):

```yaml
epicsConfiguration:
  services:
    voiceAssistant:
      enabled: true
      tokenEndpoint: "https://<voice-token ingress host>/token"
      serverUrl: "wss://<livekit-server ingress host>"
      roomName: "<beamline>-argus-control-room"
```

`tokenEndpoint`/`serverUrl` are this chart's `aiPlatform.voiceToken.ingress.host`
/ `aiPlatform.livekit.ingress.host` (both need `ingress.enabled: true` and a
real DNS host set, same pattern as every other `ingress.host` in this chart).
Set the dashboard's `roomName` to the exact `roomName` on that beamline's
`aiPlatform.librechat.argusMcpServers` entry. The token service rejects rooms
outside this generated allowlist, and the voice agent requires exactly one
matching MCP server, so rooms cannot share or inherit cross-beamline tools.

## Centralized logging

`logging.loki`/`logging.alloy` add cluster-wide pod log ingestion: Grafana
[Loki](https://grafana.com/oss/loki/) as the log store, and [Grafana
Alloy](https://grafana.com/docs/alloy/latest/) (a DaemonSet) as the collector,
shipping every pod's logs to it. Both are real Helm dependencies of this
chart, same pattern as `kube-prometheus-stack`/`eck-operator`/
`strimzi-kafka-operator` - not bespoke templates.

**Why Loki, not the existing `backend` Elasticsearch**: that Elasticsearch is
genuinely control-critical - live ChannelFinder (`sparc-channelfinder`:
1.74M docs, `euaps-channelfinder`: 2.37M docs), olog, and save-and-restore
data the control room actively depends on, not a spare metadata store.
High-volume pod logs sharing that cluster risks resource contention against
services that matter operationally. Loki is also the right storage model for
this kind of data - it indexes labels (`namespace`/`pod`/`container`/`app`),
not full log content, which is both cheaper and matches what the original
architecture doc already called for (Loki + Grafana, not a second
Elasticsearch).

**Loki** runs `deploymentMode: SingleBinary` (this isn't at a scale that
needs the chart's distributed read/write/backend split), `storage.type:
filesystem` on the cluster's default StorageClass (no S3/GCS/MinIO stood up
just for a short retention window), `limits_config.retention_period: 168h`
(7 days on `values-k8sda.yaml`, 72h on `values-generic.yaml`) - logs are
disposable troubleshooting data, unlike the control-critical Elasticsearch
content next to it, which already has its own much longer retention.

**Alloy** ships as a DaemonSet, configured (via the chart's `configMap.content`
value, in [River](https://grafana.com/docs/alloy/latest/get-started/configuration-syntax/)
syntax) to discover every pod cluster-wide via `discovery.kubernetes`,
attach `namespace`/`pod`/`container`/`app` labels, and forward to Loki's
write endpoint via `loki.source.kubernetes` (reads pod logs through the
Kubernetes API, not a hostPath tail) - the standard k8s-logs-to-Loki recipe.
Its `ClusterRole` is extended (`pods`, `pods/log`, `namespaces`, `nodes` -
`get`/`list`/`watch`) to allow that.

**Double-nesting gotcha**: the chart dependency is named `alloy` (an outer
key that just scopes values to that subchart, same as every other
dependency here), but Alloy's own `values.yaml` *separately* has a
top-level key also called `alloy:`, wrapping `configMap`/`stabilityLevel`.
So `logging.*`-adjacent overrides in this repo need `alloy: { alloy: {
configMap: { content: ... } } }` - two `alloy:` keys, not one - while `rbac:`
sits at the first level only. Getting this wrong doesn't error, it just
silently renders the chart's bundled example config instead of the real
pipeline (caught by inspecting the rendered ConfigMap directly, not by
`helm lint`/`helm template` exiting clean - see Verification below).

`grafana:` (already deployed, already has a SPARC-archiver datasource from
before this domain existed) gets a `Loki` datasource added too, so there's a
log-browsing UI in Grafana itself immediately, independent of anything else
consuming Loki later.

**Not included in this domain**: any ARGUS/`argus-mcp-server` integration.
`argus-mcp-server` already has a `get_logs` tool shaped for exactly this kind
of data, but wiring it up (a `LokiProvider`, `argus-helm-chart` exposure,
`epik8s-chart` `argusDefaults` plumbing) is a deliberate later step - this
phase only stands up the ingestion pipeline and confirms logs actually flow,
so there's real data to wire AI troubleshooting to when that follow-up
happens.

## Observability: Langfuse

`langfuse.enabled` adds self-hosted [Langfuse](https://langfuse.com/) - LLM/MCP
observability for the centralized LibreChat: every chat turn becomes a
queryable trace, thumbs-up/down feedback becomes a structured score (with
`conversationId`/`messageId`/`userId` attached), and Langfuse ships its own
MCP server so an LLM session can directly query its own trace/feedback
history to help debug and improve ARGUS's tools - not just a human staring at
a dashboard.

**Real new footprint, not a lightweight addition**: the `langfuse/langfuse`
chart (one Helm dependency here, same pattern as `loki`/`kube-prometheus-stack`)
bundles Postgres, ClickHouse (which itself pulls in Zookeeper, even at a
single replica - Langfuse's schema uses replicated table engines that need
Keeper coordination regardless of replica count), Redis/Valkey, and MinIO as
dependencies. That's **6 stateful/app workloads** (Postgres, Zookeeper,
ClickHouse, Redis, MinIO, plus `langfuse-web`/`langfuse-worker`), not one.
Nothing on this cluster was reusable for any of the four datastores at the
time this was added (checked: no existing Postgres/ClickHouse/Redis/MinIO
anywhere, only ArgoCD's own internal Redis, which isn't shareable) - all
provisioned fresh.

**Deliberately single-replica/dev-mode throughout** (`postgresql`/`redis`
`architecture: standalone`, `clickhouse.replicaCount: 1`, its bundled
`clickhouse.zookeeper.replicaCount: 1` - the chart's own default is 3,
independent of the top-level `clickhouse.replicaCount` and easy to miss),
same right-sized-not-textbook-production posture as Loki's `SingleBinary`
mode - not the chart's own HA-by-default guidance, which assumes a much
larger production deployment than this cluster's scale warrants today.

**Secrets**: same policy as everywhere else in this chart - no literal
values in git. `langfuse.langfuse.salt`/`encryptionKey`/`nextauth.secret`
and every datastore's `auth.existingSecret` point at one `langfuse-secrets`
Secret, provisioned once, out of band:

```bash
kubectl create secret generic langfuse-secrets -n langfuse \
  --from-literal=salt="$(openssl rand -base64 32)" \
  --from-literal=encryption-key="$(openssl rand -hex 32)" \
  --from-literal=nextauth-secret="$(openssl rand -base64 32)" \
  --from-literal=postgres-password="$(openssl rand -base64 24)" \
  --from-literal=redis-password="$(openssl rand -base64 24)" \
  --from-literal=clickhouse-password="$(openssl rand -base64 24)" \
  --from-literal=minio-root-user="langfuse" \
  --from-literal=minio-root-password="$(openssl rand -base64 24)"
```

**Bootstrap ordering, not a bug**: `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`
(the credentials LibreChat needs to actually send traces) can only be
generated *from Langfuse's own UI*, after first login to the deployed
instance - there's no way to pre-generate them before Langfuse exists. Until
that manual, one-time step happens and the result is patched into
`argus-helm-chart`'s `secrets.data.LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`
(same out-of-band pattern already used for `RAGFLOW_API_KEY`), this domain's
plumbing is ready but traces won't actually flow yet.

**Not included in this phase**: deep per-tool-call span instrumentation
inside `argus-mcp-server` itself via the Langfuse Python SDK (would nest
individual tool-call spans under each LibreChat trace, giving one unified
view instead of two separately-correlated systems - Loki's `conversation_id`/
`message_id` labels vs. Langfuse's own trace data). Bigger lift, deliberately
deferred until the lighter correlation-ID approach below proves useful.

### MCP tool-call correlation (Loki side) - tried, reverted

ARGUS's own MCP server registrations (both the per-beamline self-registered
`argus:` entry in `argus-helm-chart` and the centralized `argusMcpServers`
entries this chart's own `templates/ai-platform/librechat.yaml` renders)
briefly carried `headers:` using LibreChat's
`{{LIBRECHAT_BODY_CONVERSATIONID}}`/`{{LIBRECHAT_BODY_MESSAGEID}}`/
`{{LIBRECHAT_USER_ID}}` placeholders, with `argus-mcp-server` reading them
per-call (`server.request_context.request.headers`, the MCP Python SDK's
per-message request context) and binding them into its structured-logging
scope - the idea being every tool-call log line in Loki would carry which
LibreChat conversation/message/user it came from.

**Reverted** (`argus-helm-chart` commit `d06e88d`, this repo's own
`templates/ai-platform/librechat.yaml`): it broke LibreChat's manual
"Initialize"/reconnect action for every argus-family server with `MCP error
-32600: Request body field(s) required to resolve runtime MCP placeholders:
conversationId, messageId` - that flow runs outside any chat message, so
there's no request body for LibreChat to resolve those placeholders from,
and it hard-fails rather than substituting an empty value. Live chat-based
tool calls worked fine (those requests do carry a conversationId), but
breaking the ability to manually reconnect/test a server in the UI wasn't
an acceptable tradeoff. `argus-mcp-server`'s header-extraction code
(`argus/mcp_server/correlation.py`) is still in place and harmless - it
just never finds these headers now, since nothing sends them. Revisit only
if LibreChat adds a way to make body-scoped placeholders optional.

## Authentication (Keycloak)

`auth.keycloak` deploys [Keycloak](https://www.keycloak.org/) with its own
PostgreSQL in the `keycloak` namespace, to replace the dashboard's Git-token
login with OpenID Connect and to give the services behind it (ARGUS voice token
service, ARGUS MCP, ...) real roles to authorise against. **This is a test
deployment**: one Keycloak replica, one PostgreSQL replica on node-local
storage. Templates: `templates/auth/keycloak.yaml`; realm:
`files/keycloak/epik8s-realm.yaml` (commented YAML, rendered to the JSON
Keycloak imports). Issuer: `https://keycloak.k8sda.lnf.infn.it/realms/epik8s`.

### RBAC model

Three layers, so a policy can change here without touching any service:

1. **Level roles** (composite): `epik8s-viewer` < `epik8s-operator` <
   `epik8s-expert` < `epik8s-admin`. Each level includes everything below it.
2. **Capability roles** - what a service should actually check:

   | capability | viewer | operator | expert | admin |
   |---|:-:|:-:|:-:|:-:|
   | `pv.read`, `logbook.read` | x | x | x | x |
   | `pv.write`, `logbook.write`, `argus.use`, `procedure.run` | | x | x | x |
   | `config.edit`, `ioc.control`, `argus.actions`, `connect.broadcast` | | | x | x |
   | `platform.admin` | | | | x |

   `argus.use` is the read-only ARGUS assistant; `argus.actions` is confirming
   the state-changing actions it proposes. `connect.broadcast` is publishing
   announcements in ARGUS Connect; a realm created before it was added gets it by
   hand (docs/installation.md of argus-connect, step 2).
3. **Beamline membership = group** (`btf`, `sparc`, `euaps`), emitted as the
   `beamlines` claim. A role applies on the beamlines you belong to.

**Rule for services: authorise `capability role` AND `beamline in beamlines`,
and refuse everything else** - an authenticated user with no role or no
beamline gets nothing (deny by default; the `norole.btf` test user exists to
prove that).

Access tokens carry `roles` (flat, effective, composites expanded),
`realm_access.roles`, `beamlines`, and `aud` = `epik8s-services`, and live 300 s
(the SSO session covers a shift: 2 h idle / 12 h max).

### Clients

| client | purpose |
|---|---|
| `epik8s-dashboard` | the SPA. Public client, **Authorization Code + PKCE (S256) only**, no password grant. Redirects: the three dashboards' `https://<host>/*` plus the `devRedirectUris` (vite dev/preview) |
| `epik8s-services` | audience only (bearer-only); services require `aud=epik8s-services` |
| `epik8s-test-cli` | **test only** - password grant, so a script can inspect a token without a browser. Remove before production |

### Deploying / operating

Credentials are never in git. Provision them once, out of band:

```bash
kubectl create namespace keycloak
kubectl -n keycloak create secret generic keycloak-admin \
  --from-literal=username=kcadmin --from-literal=password="$(openssl rand -base64 36 | tr -d '/+=\n' | cut -c1-28)"
kubectl -n keycloak create secret generic keycloak-db \
  --from-literal=password="$(openssl rand -base64 36 | tr -d '/+=\n' | cut -c1-28)"

helm template epik8s-platform . -f values-k8sda.yaml -f values-domain-auth.yaml \
  --show-only templates/auth/keycloak.yaml | kubectl apply -f -

docs/keycloak/create-test-users.sh     # 6 test users; passwords only in secret/keycloak-test-users
kubectl -n keycloak get secret keycloak-admin -o jsonpath='{.data.password}' | base64 -d   # admin console
```

The **realm is imported once**, when it does not exist yet (`--import-realm`,
strategy IGNORE_EXISTING); a later change to `epik8s-realm.yaml` does *not*
touch a running realm. Apply it through the admin console / `kcadm`, or on a
test instance delete the realm and restart the pod to re-import.

**TLS**: ingress-nginx runs with `--default-ssl-certificate=kube-system/
k8sda-wildcard-tls`, a GEANT `*.k8sda.lnf.infn.it` wildcard, so Keycloak's
ingress deliberately has no cert-manager annotation and no secret. cert-manager
/ Let's Encrypt HTTP-01 cannot work on this domain (the names resolve to the
private `192.168.108.10`, which Let's Encrypt refuses); the existing
`Certificate` objects for argocd, langfuse, grafana and the kubernetes
dashboard sit `Ready=False` for the same reason and are harmless, but retry
forever.

### Verified

Against the public HTTPS endpoint with strict TLS: discovery and JWKS served;
health/metrics not exposed; for each of the six test users the token carries
exactly the roles and beamlines above and none it should not have; the
dashboard client serves the login page for its three real redirect URIs and the
dev origin, and refuses a missing PKCE challenge, an unknown redirect host and
a wrong scheme; the password grant is refused on the dashboard client.

### Before production

- Replicated PostgreSQL (or an external managed one), Keycloak clustering, and
  backups (`pg_dump`); node-local storage does not survive a node loss.
- The admin console is reachable wherever the ingress is - restrict it (ingress
  allow-list, or port-forward only).
- Delete `epik8s-test-cli` and the test users.
- **Passwords and policy.** On k8sda the realm password policy is deliberately off
  (`auth.keycloak.passwordPolicy: ""` in `values-k8sda.yaml`) so the admin and the
  test users can have simple test passwords. That is only acceptable for this test
  instance: restore the default policy (`length(12) and notUsername`) and rotate
  the admin and all test passwords before it is used for anything real. The
  policy is applied at import time only - on a running realm change it in the
  admin console or with `kcadm update realms/epik8s`.
- Federate the corporate identity - prepared, see "Federating INFN AAI" below.
- SMTP for password reset, and review the token/session lifetimes.

### Federating INFN AAI

`auth.keycloak.identityProviders.infnAai` brokers INFN AAI
(`https://idp-test.app.infn.it/auth/realms/aai`) into the realm: the login page
gets a "Sign in with INFN AAI" button, the user authenticates at AAI, and this
realm still issues the token - so `roles`, `beamlines` and `aud` are unchanged
and no service or dashboard change is needed. A brokered user is created with
**no role and no beamline group**; an admin assigns them (deny by default).

The block is rendered only when `clientId` is set; `enabled` is Keycloak's
on/off flag for the provider. On k8sda it is prepared with `clientId: camunda`
(the client webolog uses) and **`enabled: false`**, because AAI's `camunda`
client lists exact redirect URIs (the webolog hosts) and refuses ours. To turn
it on:

1. Ask INFN AAI to add this exact redirect URI - preferably to a dedicated
   confidential client rather than `camunda`:
   `https://keycloak.k8sda.lnf.infn.it/realms/epik8s/broker/infn-aai/endpoint`
2. Check it is accepted (AAI's login page = OK; "Invalid parameter:
   redirect_uri" = not yet):
   ```bash
   curl -s -G https://idp-test.app.infn.it/auth/realms/aai/protocol/openid-connect/auth \
     --data-urlencode client_id=camunda --data-urlencode response_type=code --data-urlencode scope=openid \
     --data-urlencode redirect_uri=https://keycloak.k8sda.lnf.infn.it/realms/epik8s/broker/infn-aai/endpoint \
     | grep -o 'Invalid parameter: redirect_uri' || echo accepted
   ```
3. Set `enabled: true` (and `clientId`, plus `clientSecretName` for a
   confidential client: `kubectl -n keycloak create secret generic infn-aai-client
   --from-literal=client-secret=...`). That covers fresh installs.
4. The running realm is not re-imported, so create the provider there too,
   from the same rendered definition:
   ```bash
   helm template epik8s-platform . -f values-k8sda.yaml --show-only templates/auth/keycloak.yaml \
     | yq 'select(.metadata.name=="keycloak-realm") | .data["epik8s-realm.json"]' \
     | jq '.identityProviders[0]' > /tmp/infn-aai.json   # confidential: put the real secret in .config.clientSecret
   POD=$(kubectl -n keycloak get pod -l app=keycloak -o name)
   kubectl -n keycloak cp /tmp/infn-aai.json ${POD#pod/}:/tmp/infn-aai.json
   kubectl -n keycloak exec $POD -- sh -c '/opt/keycloak/bin/kcadm.sh config credentials --server http://localhost:8080 \
     --realm master --user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" \
     && /opt/keycloak/bin/kcadm.sh create identity-provider/instances -r epik8s -f /tmp/infn-aai.json; rm -f /tmp/infn-aai.json'
   ```
   (Update later with `kcadm.sh update identity-provider/instances/infn-aai -r epik8s -s enabled=true`.)
5. After a user's first AAI login, grant access: add them to their beamline
   group(s) and a level role (`epik8s-viewer` ... `epik8s-admin`).

A user whose email matches an existing local account is offered to link the
two on first login (Keycloak's "first broker login" flow); `trustEmail` is off,
so linking needs the local password.

### Replacing the dashboard's Git-token login

Not done by this install. Note the Git token currently does **two jobs**:
identity/role, *and* the credential the browser uses against the Git API (file
browser, save-and-restore, configuration commits). Replacing it means the
dashboard logs in with Keycloak and those Git operations move behind the
dashboard backend (`epik8s-dashboard-backend`), which validates the Keycloak
token, authorises by capability role, and holds the Git credential itself. The
ARGUS voice token service would validate the same token and derive the
operator's identity and per-operator room from it.

## ARGUS Connect

Conversations and announcements for the beamlines, in the dashboards. It is a
service with its own repository (`argus-connect`), chart and PostgreSQL, in the
namespace `argus-connect`; its docs/installation.md is the guide. This
repository has three things of it, none of which does anything by itself:

- `argocd/argus-connect.yaml`, its Argo CD Application, applied once by hand
  after its namespace and Secret are there. No domain renders it.
- The role `connect.broadcast` in `files/keycloak/epik8s-realm.yaml`, which
  Keycloak reads only when it creates the realm.
- Its part of the nightly backup, `clusterBackup.centralServices.argusConnect`,
  on in `values-k8sda.yaml` and off by default: with no Connect to back up the
  whole job fails, so turn it off before removing Connect. It keeps a `pg_dump` in each night's directory, and one copy of the
  attachments in `/backup/argus-connect-attachments`, which each night adds to.
  Restoring is `deploy/restore.sh` in argus-connect.

## What's a pre-existing oddity, reproduced not fixed

Per the compatibility mandate, known inconsistencies on the live cluster are
reproduced as-is rather than silently corrected:

- `metallb-system` has two `L2Advertisement`s (`advert-valan-109` and `l2`) bound
  to the same pool/selector - redundant, harmless.
- `kube-prometheus-stack`'s live release has `nodeExporter.extraArgs` /
  `hostNetwork` / `service.port(9200)` set as Helm values, but those keys are
  actually inert for this chart version (the real subchart scoping key is
  `prometheus-node-exporter:`, not `nodeExporter:` - the latter is only used for
  the dependency's enable/disable condition). The live DaemonSet actually runs
  on hostNetwork with the chart's default port 9100. This chart reproduces what's
  **actually running** (port 9100), not what was attempted.
- `embeddings`, `epics-mcp`, and `git-mcp` are currently `hashicorp/http-echo`
  placeholders, not real backends.
- The `eph-kafka` cluster has **two** `KafkaNodePool`s (`dual`, ephemeral storage
  with no resource limits, and `eph-kafka-pool`, persistent + resourced) - looks
  like a leftover from a migration between the two, reproduced as-is.
- MongoDB has no auth enabled (`mongo.auth.enabled: false` live) and no
  `NetworkPolicy` restricting access - reproduced as-is, not a new gap.

## Secrets handling

No Secret content is stored in this repo. Where a live Deployment consumes a
Secret (grafana admin credentials, ai-platform API keys, confluence-ingester
credentials), the chart references the **existing** Secret object by name
(`existingSecret`, `secretKeyRef`) rather than creating or embedding one:

- `grafana`: `admin.existingSecret: grafana` (keys `admin-user`/`admin-password`)
  instead of the live release's literal `adminPassword` value.
- ai-platform: `qdrant-secrets`, `confluence-ingester-secrets` are expected to
  already exist in the `ai-platform` namespace; this chart does not create them.
- Centralized LibreChat: `aiPlatform.librechat.*` never sets `secrets.data` -
  real LLM API keys and any argus-mcp backend credentials must be supplied
  out-of-band (e.g. `--set` on the generated Application, or a separate
  untracked overlay), the same policy argus-helm-chart's own README documents.
- Elasticsearch `elastic` password: `elasticsearch-es-elastic-user` in the
  backend namespace (key `elastic`), generated by ECK. It is the only source:
  never copy it into values, Argo Applications or ConfigMaps. Beamline charts
  copy their values into ConfigMaps such as `epics-configuration`, so a password
  in `backend.elasticsearch` is exposed widely. `phoebus-services-chart` services
  that use Elasticsearch read this Secret in an init container and pass it to
  Java at startup, so a rotated password takes effect when they restart.
- Beamline Git tokens (`epik8s-secret`, key `git_token`, used by IOC init
  containers to clone private submodules): format, rotation, and a proposed
  one-token-per-group scheme in [docs/git-credentials.md](docs/git-credentials.md).

## Repo layout

```
Chart.yaml            # kube-prometheus-stack, grafana, eck-operator, strimzi-kafka-operator,
                       #   loki, alloy - as Helm dependencies, pinned to specific versions
values.yaml            # domain toggles + chart-level defaults
values-k8sda.yaml       # this cluster's exact current state
files/ai-platform/      # embedded script sources (mounted into ConfigMaps via .Files.Get)
templates/
  networking/           # values-driven: IPAddressPool, L2Advertisement, NAD
  storage/               # values-driven: StorageClass
  backend/                # Elasticsearch/Kibana CRs, Kafka+KafkaNodePool CRs, MongoDB
  ai-platform/             # one file per component, values for the site-specific bits;
                            #   librechat.yaml is the one exception that renders an
                            #   ArgoCD Application instead of a raw manifest, see below
```

Monitoring and the ECK/Strimzi operators are modelled as Helm chart
**dependencies** rather than bespoke templates, since they're large upstream
charts - reinventing them would be pure risk for no benefit. Because this bundles
formerly-independent Helm releases (`prometheus`, `grafana`) under one umbrella
release, `fullnameOverride` is set explicitly (`kube-prometheus-stack`,
`kube-state-metrics`, `prometheus-node-exporter`, `grafana` sub-blocks in
`values-k8sda.yaml`) to reproduce the exact live resource names - without it,
Helm's default naming would derive names from the umbrella release name instead
and rename every resource.

The Elasticsearch/Kibana/Kafka **CRs themselves** (not the operators) are raw
templates in `templates/backend/`, built directly from live `kubectl get
elasticsearch|kibana|kafka|kafkanodepool -o yaml` output - the actual
`epik8s-backend` repo's checked-out branch (`main`) doesn't match what's
deployed (live runs on branch `backend-operators`: ECK-managed Elasticsearch/
Kibana and KRaft-mode Kafka, `main` has the classic `helm.elastic.co` chart
approach and a ZooKeeper-based Kafka values block). MongoDB's raw manifests
(Service + PVC + StatefulSet) *do* match `main` and were verified against live
objects the same way.

## What this is NOT

This phase produces **config, not a cutover**. Nothing in this repo has been
applied to the cluster, and no ArgoCD `Application` points at it. Wiring ArgoCD
to actually manage/adopt these already-running resources is a separate,
higher-risk step - `kubectl apply`/`helm upgrade --install` against objects an
operator (prometheus-operator) or another ArgoCD app (`cephfs-config` for
`cephfs-rwx`) already partially manages needs its own explicit review and is out
of scope here.

## Verification

Every resource this chart renders was diffed against live cluster state as part
of building it:

- All 11 `NetworkAttachmentDefinition`s: `spec.config` string compared
  **byte-for-byte** against `kubectl get network-attachment-definitions -A -o json`.
- All 4 `StorageClass`es: `provisioner`/`reclaimPolicy`/`volumeBindingMode`/
  `allowVolumeExpansion`/`mountOptions`/`parameters` compared field-by-field
  against `kubectl get storageclass -o json`.
- `IPAddressPool`/`L2Advertisement`: compared against
  `kubectl get ipaddresspools,l2advertisements -n metallb-system -o yaml`.
- Monitoring: resource names, grafana Deployment (image/env/volumes/init
  containers), grafana Ingress, grafana PVC (`existingClaim: grafana-nfs`), and
  Prometheus/node-exporter/kube-state-metrics Service ports compared against live
  objects and `helm get values prometheus|grafana -n monitoring`.
- ai-platform: all 44 rendered resources (9 Deployments, 9 Services, 4 Ingresses,
  3 PVCs, 1 CronJob, 4 HPAs, 10 ConfigMaps, RBAC) compared field-by-field
  (image, command/args, env wiring including `configMapKeyRef`/`secretKeyRef`
  names, Service ports/selectors, Ingress rules/tls, PVC accessModes/
  storageClassName/size, ConfigMap data, HPA replica bounds) against
  `kubectl get deploy,svc,ingress,pvc,cronjob,hpa,cm -n ai-platform -o json` -
  zero mismatches. The three embedded Python scripts
  (`kubernetes-mcp-server.py`, `rag-mcp-server.py`, `confluence_ingest.py`) were
  compared byte-for-byte against the live ConfigMap data.
- backend: `Elasticsearch`, `Kibana`, `Kafka`, both `KafkaNodePool`s, and the
  MongoDB `StatefulSet`/`Service`/`PersistentVolumeClaim` compared field-by-field
  against `kubectl get elasticsearch,kibana,kafka,kafkanodepool,statefulset,
  service,pvc -n backend -o json` - all match except fields the API server/ECK
  webhook injects as defaults (empty sub-objects, `imagePullPolicy`, etc.), which
  is expected and not something a manifest should specify.

Centralized logging (Loki + Alloy) is also new capability, not codification -
there's no live instance to diff against either. Verified by rendering both
value profiles (`values-k8sda.yaml`, `values-generic.yaml`) and inspecting
the actual output rather than trusting a clean `helm lint`/`helm template`
exit code: `helm template epik8s-platform . -f <profile> --show-only
charts/alloy/templates/configmap.yaml` to confirm the rendered River config
contains the real `loki.write` endpoint URL (not the chart's bundled example
pipeline - this is exactly the double-nesting bug described above, which
`helm template` alone doesn't catch since a wrong key nesting still renders
successfully, just with the wrong content), `--show-only
charts/alloy/templates/rbac.yaml` to confirm the custom `ClusterRole` rule is
present alongside the chart's defaults, `--show-only
charts/loki/templates/config.yaml` to confirm `retention_period` matches each
profile (168h/72h), and `--show-only charts/grafana/templates/configmap.yaml`
to confirm the `Loki` datasource entry renders next to the existing SPARC
Archiver one. Per "What this is NOT" above, nothing has been applied to the
live cluster - deploying Loki/Alloy (new pods, new storage) needs its own
explicit go-ahead, and once live, actually confirming logs are flowing
(`logcli` or Grafana Explore against Loki) before starting the deferred ARGUS
follow-up.

Centralized LibreChat is new capability, not codification - there's no live
instance to diff against, so it was verified differently: the rendered
Application's embedded Helm values were extracted and fed into
`argus-helm-chart` directly (`helm template argus-helm-chart -f
<extracted-values>`), confirming the whole LibreChat/MongoDB/Meilisearch stack
renders, `argusMcp` stays disabled (deployed per-beamline separately, not by
this Application), and - a real bug this caught - that `mcpServers` entries
actually appear in the rendered `librechat.yaml` (argus-helm-chart's own
template expects each entry to still carry `enabled`, since it does its own
`omit`; an earlier version of `librechat.yaml` here stripped that field first,
which silently dropped every entry). Also verified: `argus-helm-chart` renders
byte-identical output for its existing example values before/after adding the
`librechat.enabled` toggle (module random secret generation, expected across
separate `helm template` runs), and that `--set librechat.enabled=false`
renders ARGUS MCP's Deployment/Service/RBAC with no LibreChat/MongoDB/
Meilisearch/ConfigMap and no orphaned Secret dependency.

To re-verify after any change:

```bash
helm dependency build .
helm template epik8s-platform . -f values-k8sda.yaml > /tmp/rendered.yaml
# then diff relevant resources against:
kubectl get ipaddresspools,l2advertisements -n metallb-system -o yaml
kubectl get network-attachment-definitions -A -o yaml
kubectl get storageclass <name> -o yaml
kubectl get deploy,svc,ingress,pvc,cronjob,hpa,cm -n ai-platform -o yaml
kubectl get deploy,svc -n monitoring -o yaml
kubectl get elasticsearch,kibana,kafka,kafkanodepool,statefulset,svc,pvc -n backend -o yaml
```

No `helm install`, `kubectl apply`, or ArgoCD change was made to the live
cluster while building this chart.
