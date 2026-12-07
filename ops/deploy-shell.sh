#!/usr/bin/env bash
# Opens a shell in a throwaway Job pod cloned from a deployment's pod template.
#
# The pod runs `sleep infinity` with one container's image, env, volume mounts and
# service account. It drops probes, ports, lifecycle hooks, init containers, other
# containers, pod (anti-)affinity, topology spread, readiness gates and priority, and
# gets its own labels so the deployment's Services and controllers ignore it.
# The Job fails after --deadline (activeDeadlineSeconds, default 24h), which deletes its pod,
# and is removed after a cleanup delay of 1% of the deadline, between 1 and 10 minutes
# (ttlSecondsAfterFinished). Unless --evictable is given, the pod is marked not safe to evict,
# so the cluster autoscaler doesn't remove its node before then.
set -euo pipefail

DEFAULT_DEADLINE=24h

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
  --deadline DURATION     how long the Job lives, e.g. 30m, 8h, 1h30m, 2d or seconds
                          (default: $DEFAULT_DEADLINE)
  --cpu VALUE             CPU request and limit (e.g. 500m)
  --memory VALUE          memory request and limit (e.g. 1Gi)
  --cpu-request VALUE     CPU request only
  --cpu-limit VALUE       CPU limit only
  --memory-request VALUE  memory request only
  --memory-limit VALUE    memory limit only
  --evictable             let the cluster autoscaler evict the pod to scale its node down
                          (default: the pod stays until deleted or the deadline)
  --tmux                  open the shell in tmux, installing it with apt-get if missing;
                          a dropped connection then doesn't kill running commands
  --print                 print the Job manifest and exit, without changing the cluster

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

PRINT=0 EVICTABLE=0 USE_TMUX=0
RERUN=$(printf '%q ' "$0" "$@")
CTX='' DEADLINE=$DEFAULT_DEADLINE CPU='' MEMORY='' CPU_REQUEST='' CPU_LIMIT='' MEMORY_REQUEST='' MEMORY_LIMIT=''
set_opt() {
  [[ -n "$2" && "$2" != -* ]] || usage_err "$1 needs a value"
  case "$1" in
    --context) CTX=$2 ;;
    --deadline) DEADLINE=$2 ;;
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
    --evictable) EVICTABLE=1 ;;
    --tmux) USE_TMUX=1 ;;
    --*=*) set_opt "${1%%=*}" "${1#*=}" ;;
    --context | --deadline | --cpu | --memory | --cpu-request | --cpu-limit | --memory-request | --memory-limit)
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
JOB="$DEPLOY-shell"
# The Job name is copied into the pod's job-name label, which allows at most 63 characters.
((${#JOB} <= 63)) || die "Job name ${B}$JOB${RST}${RED} is longer than 63 characters"
CPU_REQUEST=${CPU_REQUEST:-$CPU}
CPU_LIMIT=${CPU_LIMIT:-$CPU}
MEMORY_REQUEST=${MEMORY_REQUEST:-$MEMORY}
MEMORY_LIMIT=${MEMORY_LIMIT:-$MEMORY}
safe_to_evict=false
((EVICTABLE)) && safe_to_evict=true

# "1h30m" -> 5400. Accepts d/h/m/s units or a plain number of seconds.
to_seconds() {
  local rest=$1 total=0 n unit
  [[ "$rest" =~ ^[0-9]+$ ]] && {
    echo $((10#$rest))
    return
  }
  [[ "$rest" =~ ^([0-9]+[dhms])+$ ]] || return 1
  while [[ "$rest" =~ ^([0-9]+)([dhms])(.*)$ ]]; do
    n=$((10#${BASH_REMATCH[1]})) unit=${BASH_REMATCH[2]} rest=${BASH_REMATCH[3]}
    case "$unit" in
      d) total=$((total + n * 86400)) ;;
      h) total=$((total + n * 3600)) ;;
      m) total=$((total + n * 60)) ;;
      s) total=$((total + n)) ;;
    esac
  done
  echo "$total"
}
if ! DEADLINE_SECONDS=$(to_seconds "$DEADLINE") || ((DEADLINE_SECONDS <= 0)); then
  usage_err "--deadline needs a positive duration like 30m, 8h, 1h30m or 2d (got: $DEADLINE)"
fi
# 5400 -> "1h30m"
fmt_duration() {
  local t=$1 out=''
  ((t / 86400)) && out+="$((t / 86400))d"
  ((t % 86400 / 3600)) && out+="$((t % 86400 / 3600))h"
  ((t % 3600 / 60)) && out+="$((t % 3600 / 60))m"
  ((t % 60)) && out+="$((t % 60))s"
  echo "${out:-0s}"
}
# Cleanup delay after the Job finishes: 1% of the deadline, between 1 and 10 minutes.
TTL_SECONDS=$((DEADLINE_SECONDS / 100))
((TTL_SECONDS >= 60)) || TTL_SECONDS=60
((TTL_SECONDS <= 600)) || TTL_SECONDS=600

# Pin the context so every call, and the printed delete command, hit the same cluster.
CTX=${CTX:-$(kubectl config current-context)}
k() { kubectl --context "$CTX" -n "$NS" "$@"; }

deploy_json=$(k get deploy "$DEPLOY" -o json) ||
  die "Can't read deployment ${B}$NS/$DEPLOY${RST}${RED} in context ${B}$CTX${RST}${RED} (see error above)"

containers=$(jq -r '.spec.template.spec.containers[].name' <<<"$deploy_json")
CONTAINER=${CONTAINER:-$(head -n1 <<<"$containers")}
grep -qxF -- "$CONTAINER" <<<"$containers" ||
  die "Container ${B}$CONTAINER${RST}${RED} not in $DEPLOY. Available: $(paste -sd' ' <<<"$containers")"

manifest=$(jq --arg job "$JOB" --arg c "$CONTAINER" --arg deploy "$DEPLOY" \
  --arg cpu_request "$CPU_REQUEST" --arg cpu_limit "$CPU_LIMIT" \
  --arg memory_request "$MEMORY_REQUEST" --arg memory_limit "$MEMORY_LIMIT" \
  --arg safe_to_evict "$safe_to_evict" \
  --argjson deadline "$DEADLINE_SECONDS" --argjson ttl "$TTL_SECONDS" '
def set_if($path; $v): if $v == "" then . else setpath($path; $v) end;
{"app.kubernetes.io/name": "deploy-shell"} as $labels
| {
  apiVersion: "batch/v1",
  kind: "Job",
  metadata: {
    name: $job,
    namespace: .metadata.namespace,
    labels: $labels,
    annotations: {"deploy-shell/deployment": $deploy, "deploy-shell/container": $c}
  },
  spec: {
    backoffLimit: 0,
    activeDeadlineSeconds: $deadline,
    ttlSecondsAfterFinished: $ttl,
    template: {
      metadata: {
        labels: $labels,
        annotations: {"cluster-autoscaler.kubernetes.io/safe-to-evict": $safe_to_evict}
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
        | .terminationGracePeriodSeconds = 5)
    }
  }
}' <<<"$deploy_json")

if ((PRINT)); then
  printf '%s\n' "$manifest"
  exit 0
fi

[[ -t 0 && -t 1 ]] || die "Needs an interactive terminal"

pod_spec=$(jq '.spec.template.spec' <<<"$manifest")
image=$(jq -r '.containers[0].image' <<<"$pod_spec")
resources=$(jq -r '.containers[0].resources
  | def fmt: . // {} | to_entries | map("\(.key)=\(.value)") | join(" ") | if . == "" then "-" else . end;
  "requests: \(.requests | fmt), limits: \(.limits | fmt)"' <<<"$pod_spec")
pvcs=$(jq -r '[.volumes[]? | select(.persistentVolumeClaim) | .persistentVolumeClaim.claimName] | join(" ")' <<<"$pod_spec")

info "Context ${B}$CTX${RST}${BLU}, namespace ${B}$NS${RST}${BLU}, deployment ${B}$DEPLOY${RST}${BLU}, container ${B}$CONTAINER${RST}"
info "Job ${B}$JOB${RST}${BLU} ${DIM}($image)${RST}"
info "Resources ${DIM}$resources${RST}"
info "Deadline ${B}$(fmt_duration "$DEADLINE_SECONDS")${RST}${BLU} ${DIM}(Job removed $(fmt_duration "$TTL_SECONDS") after it ends)${RST}"
[[ -z "$pvcs" ]] || warn "Mounts PVCs ${B}$pvcs${RST}${YLW}: writes change live data, RWO volumes on another node won't attach"
[[ "$(jq -r '.hostNetwork // false' <<<"$pod_spec")" != true ]] || warn "Uses hostNetwork: processes you start bind on the node"

DEADLINE_AT=''
TMUX_READY=0
cleanup_hint() {
  if ((TMUX_READY)); then
    printf '\n%s\n' "${CYN}🪟 Detached from tmux? Your session keeps running. Reattach (pick [r]euse):${RST}"
    printf '%s\n' "${B}$RERUN${RST}"
  fi
  printf '\n%s\n' "${YLW}🧹 Delete the Job (and its pod) when done:${RST}"
  printf '%s\n' "${B}kubectl --context $CTX -n $NS delete job $JOB${RST}"
  [[ -n "$DEADLINE_AT" ]] || return 0
  if [[ "$safe_to_evict" == true ]]; then
    printf '%s\n' "${DIM}Otherwise it self-destructs at $DEADLINE_AT.${RST}"
  else
    printf '%s\n' "${DIM}Otherwise it self-destructs at $DEADLINE_AT, keeping its node busy until then.${RST}"
  fi
}

create=1
job_uid=''
existing=$(k get job "$JOB" -o json --ignore-not-found)
if [[ -n "$existing" ]]; then
  # FailureTarget/SuccessCriteriaMet precede Failed/Complete while the Job's pods are being removed.
  IFS='|' read -r state src_deploy src_container old_uid old_safe_to_evict < <(jq -r --argjson now "$(date +%s)" '[
    (if .metadata.deletionTimestamp then "terminating"
     else ([.status.conditions[]?
            | select((.type | IN("Complete", "Failed", "FailureTarget", "SuccessCriteriaMet")) and .status == "True")
            | "finished (\(.reason // .type))"] | first)
       // (if .status.startTime and .spec.activeDeadlineSeconds
             and (.status.startTime | fromdateiso8601) + .spec.activeDeadlineSeconds <= $now
           then "finished (deadline passed)" else null end)
       // "active"
     end),
    (.metadata.annotations["deploy-shell/deployment"] // ""),
    (.metadata.annotations["deploy-shell/container"] // ""),
    .metadata.uid,
    (.spec.template.metadata.annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"] // "")
  ] | map(tostring) | join("|")' <<<"$existing")
  if [[ "$src_deploy" != "$DEPLOY" ]]; then
    die "Job ${B}$JOB${RST}${RED} exists but wasn't created by this script for $DEPLOY. Not touching it."
  fi

  if [[ "$state" == terminating ]]; then
    info "⏳ Existing Job is terminating, waiting for it to go..."
    k wait --for=delete "job/$JOB" --timeout=60s >/dev/null || die "Job ${B}$JOB${RST}${RED} still terminating after 60s"
  else
    if [[ "$state" == active ]]; then
      live_pods=$(k get pod -l "job-name=$JOB" -o json | jq -r --arg uid "$old_uid" '[.items[]
        | select(.metadata.deletionTimestamp == null and any(.metadata.ownerReferences[]?; .uid == $uid)
                 and (.status.phase == "Running" or .status.phase == "Pending"))] | length') ||
        die "Can't read pods of Job ${B}$JOB${RST}${RED} (see error above)"
      ((live_pods > 0)) || state="pod gone"
    fi
    warn "Job ${B}$JOB${RST}${YLW} already exists (${B}$state${RST}${YLW}, container: ${B}$src_container${RST}${YLW})"
    # "field|existing|requested" for each setting that differs between the existing and the requested Job.
    config_diff=$(jq -rn --argjson old "$existing" --argjson new "$manifest" '
      def dur: if . == null then null else
        [(. / 86400 | floor | select(. > 0) | "\(.)d"), (. % 86400 / 3600 | floor | select(. > 0) | "\(.)h"),
         (. % 3600 / 60 | floor | select(. > 0) | "\(.)m"), (. % 60 | select(. > 0) | "\(.)s")] | join("") end;
      def summary: .spec.activeDeadlineSeconds as $deadline | .spec.template as $t | $t.spec.containers[0] as $c | {
        "container": $c.name,
        "image": $c.image,
        "cpu request": $c.resources.requests.cpu,
        "cpu limit": $c.resources.limits.cpu,
        "memory request": $c.resources.requests.memory,
        "memory limit": $c.resources.limits.memory,
        "safe-to-evict": $t.metadata.annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"],
        "deadline": ($deadline | dur)
      } | map_values(. // "-" | tostring);
      ($old | summary) as $o | ($new | summary) as $n
      | $n | keys_unsorted[] | select($o[.] != $n[.]) | "\(.)|\($o[.])|\($n[.])"')
    if [[ -n "$config_diff" ]]; then
      warn "It differs from the requested config:"
      while IFS='|' read -r field old new; do
        printf '   %-15s %s → %s\n' "$field" "${RED}$old${RST}" "${GRN}${B}$new${RST}"
      done <<<"$config_diff"
    fi
    can_reuse=0
    if [[ "$state" != active ]]; then
      no_reuse_reason=$state
    elif [[ "$src_container" != "$CONTAINER" ]]; then
      no_reuse_reason="made for container $src_container"
    else
      can_reuse=1
      [[ -z "$config_diff" ]] || warn "Reusing keeps the existing config; delete and recreate to apply the requested one"
      read -rp "${CYN}❓ [r]euse / [d]elete and recreate / [q]uit? ${RST}" choice || choice=q
    fi
    if ((!can_reuse)); then
      read -rp "${CYN}❓ Can't reuse ($no_reuse_reason). [d]elete and recreate / [q]uit? ${RST}" choice || choice=q
    fi
    case "$choice" in
      r | R)
        ((can_reuse)) || die "Can't reuse this Job"
        ok "Reusing existing Job"
        create=0
        job_uid=$old_uid
        safe_to_evict=$old_safe_to_evict
        trap cleanup_hint EXIT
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
  # Server-side validation with a generated name, so a bad manifest fails before the old Job is deleted.
  info "🔎 Validating Job spec..."
  jq '.metadata |= (del(.name) + {generateName: (.name + "-")})' <<<"$manifest" |
    k create --dry-run=server -o name -f - >/dev/null ||
    die "Job spec rejected by the API server (see error above)"

  if [[ -n "$existing" ]] && k get job "$JOB" -o name --ignore-not-found | grep -q .; then
    info "🗑️  Deleting existing Job and its pod..."
    k delete job "$JOB" --cascade=foreground --wait=true
    ok "Deleted"
  fi

  [[ "$safe_to_evict" != true ]] || warn "Evictable: the cluster autoscaler may kill the shell to scale its node down"
  info "🚀 Creating Job..."
  job_uid=$(k create -f - -o jsonpath='{.metadata.uid}' <<<"$manifest") || die "Can't create Job (see error above)"
  trap cleanup_hint EXIT
fi

info "⏳ Waiting for pod to be ready..."
POD=''
deadline=$((SECONDS + 180))
while ((SECONDS < deadline)); do
  job_failed=$(k get job "$JOB" -o json | jq -r '
    [.status.conditions[]? | select(.type == "Failed" and .status == "True") | "\(.reason): \(.message)"] | first // ""') ||
    die "Can't read Job ${B}$JOB${RST}${RED} (see error above)"
  [[ -z "$job_failed" ]] || die "Job failed ($job_failed). Check: kubectl --context $CTX -n $NS describe job $JOB"

  status=$(k get pod -l "job-name=$JOB" -o json | jq -r --arg uid "$job_uid" '
    [.items[] | select(.metadata.deletionTimestamp == null and any(.metadata.ownerReferences[]?; .uid == $uid))]
    | first // empty
    | [.metadata.name, .status.phase,
       ([.status.conditions[]? | select(.type == "Ready") | .status] | first // ""),
       (.status.containerStatuses[0].state.waiting.reason // "")]
    | join("|")') || die "Can't read pods of Job ${B}$JOB${RST}${RED} (see error above)"
  IFS='|' read -r POD phase ready reason <<<"$status"
  [[ "${ready:-}" == True ]] && break
  case "${phase:-}|${reason:-}" in
    Failed* | Succeeded*) die "Pod exited (phase $phase); the image may lack sleep. Check: kubectl --context $CTX -n $NS describe pod $POD" ;;
    *ErrImagePull | *ImagePullBackOff | *InvalidImageName | *CreateContainerConfigError | *CreateContainerError)
      die "Pod can't start ($reason). Check: kubectl --context $CTX -n $NS describe pod $POD"
      ;;
  esac
  sleep 2
done
[[ "${ready:-}" == True ]] ||
  die "Pod not ready after 180s (phase: ${phase:-not created}). Check: kubectl --context $CTX -n $NS describe job $JOB"
ok "Pod ${B}$POD${RST}${GRN} ready"

# "Mon 15:48|23h 59m" in local time, from the Job's start time and activeDeadlineSeconds.
deadline=$(k get job "$JOB" -o json | jq -r --argjson now "$(date +%s)" '
  if .status.startTime and .spec.activeDeadlineSeconds then
    ((.status.startTime | fromdateiso8601) + .spec.activeDeadlineSeconds) as $end
    | ([$end - $now, 0] | max) as $left
    | "\($end | strflocaltime("%a %H:%M"))|\($left / 3600 | floor)h \($left % 3600 / 60 | floor)m"
  else "" end') || deadline=''
if [[ -n "$deadline" ]]; then
  DEADLINE_AT=${deadline%|*}
  printf '%s\n' "${RED}${B}💣 Self-destructs at $DEADLINE_AT (in ${deadline#*|})${RST}"
fi

# Runs in the container. Exit codes: 2 = not root, 3 = no apt-get, other = apt-get failed.
# shellcheck disable=SC2016
TMUX_INSTALL='
command -v tmux >/dev/null && exit 0
[ "$(id -u)" = 0 ] || { echo "tmux is missing and the container is not running as root" >&2; exit 2; }
command -v apt-get >/dev/null || { echo "tmux is missing and the image has no apt-get" >&2; exit 3; }
export DEBIAN_FRONTEND=noninteractive DEBCONF_NOWARNINGS=yes
apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends tmux >/dev/null
'
shell_cmd='command -v bash >/dev/null && exec bash || exec sh'
if ((USE_TMUX)); then
  info "🧰 Making sure tmux is installed ${DIM}(apt-get, may take a minute)${RST}"
  if k exec "$POD" -c "$CONTAINER" -- sh -c "$TMUX_INSTALL"; then
    ok "tmux ready"
    TMUX_READY=1
    # shellcheck disable=SC2016
    shell_cmd='export TERM="${TERM:-xterm-256color}"; exec tmux -u new-session -A -s deploy-shell "$(command -v bash || command -v sh)"'
  else
    warn "Couldn't install tmux (see above); opening a plain shell"
  fi
fi

if ((TMUX_READY)); then
  printf '%s\n' "${CYN}🪟 In tmux: detach with ${B}Ctrl-b d${RST}${CYN}; commands keep running if the connection drops.${RST}"
else
  printf '%s\n' "${CYN}💡 kubectl exec can drop mid-command. For long-running commands rerun with ${B}--tmux${RST}${CYN}, or:${RST}"
  printf '%s\n' "${CYN}   ${B}nohup <command> > /tmp/out.log 2>&1 &${RST}${CYN}  then ${B}tail -f /tmp/out.log${RST}${CYN}. Rerun this script and pick [r]euse to reconnect.${RST}"
fi
info "🐚 Opening shell ${DIM}(exit to leave)${RST}"
k exec -it "$POD" -c "$CONTAINER" -- sh -c "$shell_cmd"
