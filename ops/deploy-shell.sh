#!/usr/bin/env bash
# Opens a shell in a throwaway pod cloned from a deployment's pod template.
#
# The pod runs `sleep infinity` with one container's image, env, volume mounts and
# service account. It drops probes, ports, lifecycle hooks, init containers, other
# containers, pod (anti-)affinity, topology spread, readiness gates and priority, and
# gets its own labels so the deployment's Services and controllers ignore it.
# Kubernetes stops it after 24h (activeDeadlineSeconds); the pod object stays until deleted.
set -euo pipefail

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  B=$'\e[1m' DIM=$'\e[2m' RED=$'\e[31m' GRN=$'\e[32m' YLW=$'\e[33m' BLU=$'\e[34m' CYN=$'\e[36m' RST=$'\e[0m'
else
  B='' DIM='' RED='' GRN='' YLW='' BLU='' CYN='' RST=''
fi
info() { printf '%s\n' "${BLU}🔹 $*${RST}"; }
ok() { printf '%s\n' "${GRN}✅ $*${RST}"; }
warn() { printf '%s\n' "${YLW}⚠️  $*${RST}"; }
err() { printf '%s\n' "${RED}❌ $*${RST}" >&2; }
die() {
  err "$@"
  exit 1
}

usage() {
  cat <<EOF
Usage: $(basename "$0") [options] <namespace> <deployment> [container]

  container               defaults to the first container in the pod template

Options:
  --context NAME          kube context (default: current context)
  --cpu VALUE             CPU request and limit (e.g. 500m)
  --memory VALUE          memory request and limit (e.g. 1Gi)
  --cpu-request VALUE     CPU request only
  --cpu-limit VALUE       CPU limit only
  --memory-request VALUE  memory request only
  --memory-limit VALUE    memory limit only
  --print                 print the pod manifest and exit, without changing the cluster

Options take "--flag value" or "--flag=value".
The *-request/*-limit flags take precedence over --cpu/--memory.
Resources not given keep the deployment's values.
EOF
  exit "${1:-0}"
}
usage_err() {
  err "$*"
  usage 1 >&2
}

PRINT=0
CTX='' CPU='' MEMORY='' CPU_REQUEST='' CPU_LIMIT='' MEMORY_REQUEST='' MEMORY_LIMIT=''
set_opt() {
  [[ -n "$2" && "$2" != -* ]] || usage_err "$1 needs a value"
  case "$1" in
    --context) CTX=$2 ;;
    --cpu) CPU=$2 ;;
    --memory) MEMORY=$2 ;;
    --cpu-request) CPU_REQUEST=$2 ;;
    --cpu-limit) CPU_LIMIT=$2 ;;
    --memory-request) MEMORY_REQUEST=$2 ;;
    --memory-limit) MEMORY_LIMIT=$2 ;;
    *) usage_err "Unknown option $1" ;;
  esac
}

args=()
while (($#)); do
  case "$1" in
    -h | --help) usage ;;
    --print) PRINT=1 ;;
    --*=*) set_opt "${1%%=*}" "${1#*=}" ;;
    --context | --cpu | --memory | --cpu-request | --cpu-limit | --memory-request | --memory-limit)
      set_opt "$1" "${2:-}"
      shift
      ;;
    -*) usage_err "Unknown option $1" ;;
    *) args+=("$1") ;;
  esac
  shift
done
((${#args[@]} >= 2 && ${#args[@]} <= 3)) || usage_err "Expected <namespace> <deployment> [container]"
NS=${args[0]}
DEPLOY=${args[1]}
CONTAINER=${args[2]:-}
POD="$DEPLOY-shell"
CPU_REQUEST=${CPU_REQUEST:-$CPU}
CPU_LIMIT=${CPU_LIMIT:-$CPU}
MEMORY_REQUEST=${MEMORY_REQUEST:-$MEMORY}
MEMORY_LIMIT=${MEMORY_LIMIT:-$MEMORY}

# Pin the context so every call, and the printed delete command, hit the same cluster.
CTX=${CTX:-$(kubectl config current-context)}
k() { kubectl --context "$CTX" -n "$NS" "$@"; }

deploy_json=$(k get deploy "$DEPLOY" -o json) ||
  die "Can't read deployment ${B}$NS/$DEPLOY${RST}${RED} in context ${B}$CTX${RST}${RED} (see error above)"

containers=$(jq -r '.spec.template.spec.containers[].name' <<<"$deploy_json")
CONTAINER=${CONTAINER:-$(head -n1 <<<"$containers")}
grep -qxF -- "$CONTAINER" <<<"$containers" ||
  die "Container ${B}$CONTAINER${RST}${RED} not in $DEPLOY. Available: $(paste -sd' ' <<<"$containers")"

manifest=$(jq --arg pod "$POD" --arg c "$CONTAINER" --arg deploy "$DEPLOY" \
  --arg cpu_request "$CPU_REQUEST" --arg cpu_limit "$CPU_LIMIT" \
  --arg memory_request "$MEMORY_REQUEST" --arg memory_limit "$MEMORY_LIMIT" '
def set_if($path; $v): if $v == "" then . else setpath($path; $v) end;
{
  apiVersion: "v1",
  kind: "Pod",
  metadata: {
    name: $pod,
    namespace: .metadata.namespace,
    labels: {"app.kubernetes.io/name": "deploy-shell"},
    annotations: {"deploy-shell/deployment": $deploy, "deploy-shell/container": $c}
  },
  spec: (.spec.template.spec
    | .containers = [.containers[] | select(.name == $c)
        | .command = ["sleep", "infinity"]
        | del(.args, .livenessProbe, .readinessProbe, .startupProbe, .ports, .lifecycle)
        | set_if(["resources", "requests", "cpu"]; $cpu_request)
        | set_if(["resources", "limits", "cpu"]; $cpu_limit)
        | set_if(["resources", "requests", "memory"]; $memory_request)
        | set_if(["resources", "limits", "memory"]; $memory_limit)]
    | [.containers[0].volumeMounts[]?.name] as $mounts
    | if .volumes then .volumes |= map(select(.name as $n | any($mounts[]; . == $n))) else . end
    | del(.initContainers, .readinessGates, .topologySpreadConstraints, .priorityClassName, .priority, .preemptionPolicy)
    | del(.affinity.podAffinity, .affinity.podAntiAffinity)
    | if .affinity == {} then del(.affinity) else . end
    | .restartPolicy = "Never"
    | .activeDeadlineSeconds = 86400
    | .terminationGracePeriodSeconds = 5)
}' <<<"$deploy_json")

if ((PRINT)); then
  printf '%s\n' "$manifest"
  exit 0
fi

[[ -t 0 && -t 1 ]] || die "Needs an interactive terminal"

image=$(jq -r '.spec.containers[0].image' <<<"$manifest")
resources=$(jq -r '.spec.containers[0].resources
  | def fmt: . // {} | to_entries | map("\(.key)=\(.value)") | join(" ") | if . == "" then "-" else . end;
  "requests: \(.requests | fmt), limits: \(.limits | fmt)"' <<<"$manifest")
pvcs=$(jq -r '[.spec.volumes[]? | select(.persistentVolumeClaim) | .persistentVolumeClaim.claimName] | join(" ")' <<<"$manifest")

info "Context ${B}$CTX${RST}${BLU}, namespace ${B}$NS${RST}${BLU}, deployment ${B}$DEPLOY${RST}${BLU}, container ${B}$CONTAINER${RST}"
info "Pod ${B}$POD${RST}${BLU} ${DIM}($image)${RST}"
info "Resources ${DIM}$resources${RST}"
[[ -z "$pvcs" ]] || warn "Mounts PVCs ${B}$pvcs${RST}${YLW}: writes change live data, RWO volumes on another node won't attach"
[[ "$(jq -r '.spec.hostNetwork // false' <<<"$manifest")" != true ]] || warn "Uses hostNetwork: processes you start bind on the node"

cleanup_hint() {
  printf '\n%s\n%s\n' "${YLW}🧹 Delete the pod when done:${RST}" "${B}kubectl --context $CTX -n $NS delete pod $POD${RST}"
}

create=1
existing=$(k get pod "$POD" -o json --ignore-not-found)
if [[ -n "$existing" ]]; then
  IFS='|' read -r phase terminating src_deploy src_container pod_image < <(jq -r '[
    .status.phase,
    (.metadata.deletionTimestamp != null),
    (.metadata.annotations["deploy-shell/deployment"] // ""),
    (.metadata.annotations["deploy-shell/container"] // ""),
    .spec.containers[0].image
  ] | map(tostring) | join("|")' <<<"$existing")
  if [[ "$src_deploy" != "$DEPLOY" ]]; then
    die "Pod ${B}$POD${RST}${RED} exists but wasn't created by this script for $DEPLOY. Not touching it."
  fi

  if [[ "$terminating" == true ]]; then
    info "⏳ Existing pod is terminating, waiting for it to go..."
    k wait --for=delete "pod/$POD" --timeout=60s >/dev/null || die "Pod ${B}$POD${RST}${RED} still terminating after 60s"
  else
    warn "Pod ${B}$POD${RST}${YLW} already exists (phase: ${B}$phase${RST}${YLW}, container: ${B}$src_container${RST}${YLW})"
    [[ "$pod_image" == "$image" ]] || warn "Its image differs from the deployment: ${B}$pod_image${RST}"
    can_reuse=0
    if [[ "$phase" == Running && "$src_container" == "$CONTAINER" ]]; then
      can_reuse=1
      [[ -z "$CPU$MEMORY$CPU_REQUEST$CPU_LIMIT$MEMORY_REQUEST$MEMORY_LIMIT" ]] ||
        warn "Reusing keeps the existing pod's resources; resource flags apply only on recreate"
      read -rp "${CYN}❓ [r]euse / [d]elete and recreate / [q]uit? ${RST}" choice || choice=q
    else
      read -rp "${CYN}❓ Can't reuse (not running or other container). [d]elete and recreate / [q]uit? ${RST}" choice || choice=q
    fi
    case "$choice" in
      r | R)
        ((can_reuse)) || die "Can't reuse this pod"
        ok "Reusing existing pod"
        trap cleanup_hint EXIT
        create=0
        ;;
      d | D) ;;
      *)
        info "👋 Nothing changed"
        exit 0
        ;;
    esac
  fi
fi

if ((create)); then
  # Server-side validation with a generated name, so a bad manifest fails before the old pod is deleted.
  info "🔎 Validating pod spec..."
  jq '.metadata |= (del(.name) + {generateName: (.name + "-")})' <<<"$manifest" |
    k create --dry-run=server -o name -f - >/dev/null ||
    die "Pod spec rejected by the API server (see error above)"

  if [[ -n "$existing" ]] && k get pod "$POD" -o name --ignore-not-found | grep -q .; then
    info "🗑️  Deleting existing pod..."
    k delete pod "$POD" --wait=true
    ok "Deleted"
  fi

  info "🚀 Creating pod..."
  k create -f - <<<"$manifest" || die "Can't create pod (see error above)"
  trap cleanup_hint EXIT
fi

info "⏳ Waiting for pod to be ready..."
deadline=$((SECONDS + 180))
while ((SECONDS < deadline)); do
  status=$(k get pod "$POD" \
    -o jsonpath='{.status.phase}|{.status.conditions[?(@.type=="Ready")].status}|{.status.containerStatuses[0].state.waiting.reason}') ||
    die "Can't read pod ${B}$POD${RST}${RED} (see error above)"
  IFS='|' read -r phase ready reason <<<"$status"
  [[ "$ready" == True ]] && break
  case "$phase|$reason" in
    Failed* | Succeeded*) die "Pod exited (phase $phase); the image may lack sleep. Check: kubectl --context $CTX -n $NS describe pod $POD" ;;
    *ErrImagePull | *ImagePullBackOff | *InvalidImageName | *CreateContainerConfigError | *CreateContainerError)
      die "Pod can't start ($reason). Check: kubectl --context $CTX -n $NS describe pod $POD"
      ;;
  esac
  sleep 2
done
[[ "$ready" == True ]] || die "Pod not ready after 180s (phase: $phase). Check: kubectl --context $CTX -n $NS describe pod $POD"
ok "Pod ready"

info "🐚 Opening shell ${DIM}(exit to leave)${RST}"
k exec -it "$POD" -c "$CONTAINER" -- sh -c 'command -v bash >/dev/null && exec bash || exec sh'
