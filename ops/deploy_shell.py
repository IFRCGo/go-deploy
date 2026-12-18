#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Opens a shell in a throwaway Job pod cloned from a deployment's pod template.

The pod runs `sleep infinity` with one container's image, env, volume mounts and
service account. It drops probes, ports, lifecycle hooks, init containers, other
containers, pod (anti-)affinity, topology spread, readiness gates and priority, and
gets its own labels so the deployment's Services and controllers ignore it.
The Job is named deploy-shell-<deployment>.
The Job fails after --deadline (activeDeadlineSeconds, default 24h), which deletes its pod,
and is removed after a cleanup delay of 1% of the deadline, rounded to whole minutes and
between 1 and 10 minutes (ttlSecondsAfterFinished). Unless --evictable is given, the pod is
marked not safe to evict, so the cluster autoscaler doesn't remove its node before then.
"""

import copy
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

DEFAULT_DEADLINE = "24h"
JOB_NAME_MAX = 63
# Every Job this script creates starts with this prefix, so access rules can match them by name.
JOB_PREFIX = "deploy-shell-"
WAIT_TIMEOUT = 180
POLL_INTERVAL = 2
TERMINATING_TIMEOUT = "60s"
SAFE_TO_EVICT = "cluster-autoscaler.kubernetes.io/safe-to-evict"
ANNOTATION_DEPLOYMENT = "deploy-shell/deployment"
ANNOTATION_CONTAINER = "deploy-shell/container"
LABELS = {"app.kubernetes.io/name": "deploy-shell"}
FINISHED_CONDITIONS = ("Complete", "Failed", "FailureTarget", "SuccessCriteriaMet")
POD_START_ERRORS = (
    "ErrImagePull",
    "ImagePullBackOff",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
)
VALUE_OPTIONS = (
    "--context",
    "--deadline",
    "--cpu",
    "--memory",
    "--cpu-request",
    "--cpu-limit",
    "--memory-request",
    "--memory-limit",
)

# Runs in the container. Exit codes: 2 = not root, 3 = no apt-get, other = apt-get failed.
TMUX_INSTALL = """
command -v tmux >/dev/null && exit 0
[ "$(id -u)" = 0 ] || { echo "tmux is missing and the container is not running as root" >&2; exit 2; }
command -v apt-get >/dev/null || { echo "tmux is missing and the image has no apt-get" >&2; exit 3; }
export DEBIAN_FRONTEND=noninteractive DEBCONF_NOWARNINGS=yes
apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends tmux >/dev/null
"""
SHELL_CMD = "command -v bash >/dev/null && exec bash || exec sh"
TMUX_SHELL_CMD = 'export TERM="${TERM:-xterm-256color}"; exec tmux -u new-session -A -s deploy-shell "$(command -v bash || command -v sh)"'
# Puts the terminal back in a usable state after kubectl exec returns, e.g. when a dropped
# connection leaves a tmux screen on it. Entering the alternate screen before leaving it makes
# the leave a no-op on the normal screen (it would otherwise restore an older saved cursor).
# The scroll region reset moves the cursor home, so it runs between cursor save and restore.
# Then it shows the cursor and resets text attributes. Scrollback stays as it is.
TERMINAL_RESTORE = "\x1b[?1049h\x1b[?1049l\x1b7\x1b[r\x1b8\x1b[?25h\x1b[0m"


class C:
    """ANSI styles, empty unless stdout is a terminal and NO_COLOR is unset."""

    B = DIM = RED = GRN = YLW = BLU = CYN = RST = ""

    @classmethod
    def setup(cls, enabled: bool) -> None:
        codes = {
            "B": 1,
            "DIM": 2,
            "RED": 31,
            "GRN": 32,
            "YLW": 33,
            "BLU": 34,
            "CYN": 36,
            "RST": 0,
        }
        for name, code in codes.items():
            setattr(cls, name, f"\033[{code}m" if enabled else "")


class Abort(Exception):
    """Ends the script with an exit code; the message, if any, is already printed."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class UsageError(Exception):
    pass


def out(line: str = "") -> None:
    print(line, flush=True)


def info(msg: str, icon: str = "🔹") -> None:
    out(f"{C.BLU}{icon} {msg}{C.RST}")


def ok(msg: str) -> None:
    out(f"{C.GRN}✅ {msg}{C.RST}")


def warn(msg: str) -> None:
    out(f"{C.YLW}⚠️  {msg}{C.RST}")


def err(msg: str) -> None:
    sys.stdout.flush()
    print(f"{C.RED}❌ {msg}{C.RST}", file=sys.stderr, flush=True)


def die(msg: str) -> Abort:
    err(msg)
    return Abort(1)


def usage_text(prog: str) -> str:
    return f"""Usage: {os.path.basename(prog)} [options] <namespace> <deployment> [container]

  container               defaults to the first container in the pod template

Options:
  --context NAME          kube context (default: current context)
  --deadline DURATION     how long the Job lives, e.g. 30m, 8h, 1h30m, 2d or seconds
                          (default: {DEFAULT_DEADLINE})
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
The Job is named deploy-shell-<deployment>.
"""


@dataclass
class Options:
    help: bool = False
    print: bool = False
    evictable: bool = False
    tmux: bool = False
    values: dict[str, str] = field(default_factory=dict)
    args: list[str] = field(default_factory=list)

    def get(self, flag: str) -> str:
        return self.values.get(flag, "")


def parse_args(argv: list[str]) -> Options:
    """Parses argv like the usage says; raises UsageError on bad input."""
    opts = Options()

    def set_opt(flag: str, value: str) -> None:
        if not value or value.startswith("-"):
            raise UsageError(f"{flag} needs a value")
        if flag not in VALUE_OPTIONS:
            raise UsageError(f"Unknown option {flag}")
        opts.values[flag] = value

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            opts.help = True
            return opts
        elif arg == "--print":
            opts.print = True
        elif arg == "--evictable":
            opts.evictable = True
        elif arg == "--tmux":
            opts.tmux = True
        elif arg.startswith("--") and "=" in arg:
            flag, _, value = arg.partition("=")
            set_opt(flag, value)
        elif arg in VALUE_OPTIONS:
            set_opt(arg, argv[i + 1] if i + 1 < len(argv) else "")
            i += 1
        elif arg.startswith("-"):
            raise UsageError(f"Unknown option {arg}")
        else:
            opts.args.append(arg)
        i += 1
    if not 2 <= len(opts.args) <= 3:
        raise UsageError("Expected <namespace> <deployment> [container]")
    return opts


def parse_duration(text: str) -> int | None:
    """Seconds in "1h30m" (5400). Accepts d/h/m/s units or a plain number of seconds."""
    if re.fullmatch(r"[0-9]+", text):
        return int(text)
    if not re.fullmatch(r"([0-9]+[dhms])+", text):
        return None
    unit_seconds = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(
        int(n) * unit_seconds[u] for n, u in re.findall(r"([0-9]+)([dhms])", text)
    )


def duration_parts(seconds: int) -> list[tuple[int, str]]:
    """Nonzero (count, unit) pairs; hours up to 48h, days only beyond."""
    days = seconds // 86400 if seconds > 48 * 3600 else 0
    rest = seconds - days * 86400
    parts = [
        (days, "d"),
        (rest // 3600, "h"),
        (rest % 3600 // 60, "m"),
        (rest % 60, "s"),
    ]
    return [(n, unit) for n, unit in parts if n]


def fmt_duration(seconds: int) -> str:
    """5400 -> "1h30m", 129600 -> "36h", 216000 -> "2d12h"."""
    return "".join(f"{n}{unit}" for n, unit in duration_parts(seconds)) or "0s"


def fmt_time_left(seconds: int) -> str:
    """45 -> "45s", 3900 -> "1h 5m": seconds only under a minute."""
    if seconds < 60:
        return f"{max(seconds, 0)}s"
    parts = duration_parts(seconds - seconds % 60)
    return " ".join(f"{n}{unit}" for n, unit in parts)


def cleanup_delay(deadline_seconds: int) -> int:
    """Cleanup delay after the Job finishes: 1% of the deadline, rounded to whole minutes,
    between 1 and 10 minutes."""
    minutes = (deadline_seconds // 100 + 30) // 60
    return min(max(minutes, 1), 10) * 60


class Resources(NamedTuple):
    cpu_request: str = ""
    cpu_limit: str = ""
    memory_request: str = ""
    memory_limit: str = ""


NO_OVERRIDES = Resources()


def resolve_resources(opts: Options) -> Resources:
    """The *-request/*-limit flags take precedence over --cpu/--memory."""
    cpu, memory = opts.get("--cpu"), opts.get("--memory")
    return Resources(
        cpu_request=opts.get("--cpu-request") or cpu,
        cpu_limit=opts.get("--cpu-limit") or cpu,
        memory_request=opts.get("--memory-request") or memory,
        memory_limit=opts.get("--memory-limit") or memory,
    )


def dig(obj: Any, *path: str | int) -> Any:
    """obj[a][b]..., or None when a step is missing."""
    for key in path:
        if isinstance(key, int):
            if not isinstance(obj, list) or not -len(obj) <= key < len(obj):
                return None
        elif not isinstance(obj, dict):
            return None
        obj = obj[key] if isinstance(key, int) else obj.get(key)
    return obj


def display_str(value: Any) -> str:
    """A value as shown to the user: strings as they are, anything else as compact JSON."""
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))


def build_manifest(
    deploy: dict[str, Any],
    *,
    job: str,
    deployment: str,
    container: str,
    deadline_seconds: int,
    ttl_seconds: int,
    evictable: bool,
    resources: Resources = NO_OVERRIDES,
) -> dict[str, Any]:
    """The Job manifest: the deployment's pod template reduced to one sleeping container."""
    spec = copy.deepcopy(deploy["spec"]["template"]["spec"])
    containers = []
    for c in spec.get("containers") or []:
        if c.get("name") != container:
            continue
        c["command"] = ["sleep", "infinity"]
        for key in (
            "args",
            "livenessProbe",
            "readinessProbe",
            "startupProbe",
            "ports",
            "lifecycle",
        ):
            c.pop(key, None)
        for kind, name, value in (
            ("requests", "cpu", resources.cpu_request),
            ("limits", "cpu", resources.cpu_limit),
            ("requests", "memory", resources.memory_request),
            ("limits", "memory", resources.memory_limit),
        ):
            if value:
                c.setdefault("resources", {}).setdefault(kind, {})[name] = value
        containers.append(c)
    spec["containers"] = containers
    mounts = {m.get("name") for m in dig(containers, 0, "volumeMounts") or []}
    if spec.get("volumes") is not None:
        spec["volumes"] = [v for v in spec["volumes"] if v.get("name") in mounts]
    for key in (
        "initContainers",
        "readinessGates",
        "topologySpreadConstraints",
        "priorityClassName",
        "priority",
        "preemptionPolicy",
    ):
        spec.pop(key, None)
    if isinstance(spec.get("affinity"), dict):
        spec["affinity"].pop("podAffinity", None)
        spec["affinity"].pop("podAntiAffinity", None)
        if not spec["affinity"]:
            del spec["affinity"]
    spec["restartPolicy"] = "Never"
    spec["terminationGracePeriodSeconds"] = 5
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job,
            "namespace": dig(deploy, "metadata", "namespace"),
            "labels": dict(LABELS),
            "annotations": {
                ANNOTATION_DEPLOYMENT: deployment,
                ANNOTATION_CONTAINER: container,
            },
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": deadline_seconds,
            "ttlSecondsAfterFinished": ttl_seconds,
            "template": {
                "metadata": {
                    "labels": dict(LABELS),
                    "annotations": {SAFE_TO_EVICT: "true" if evictable else "false"},
                },
                "spec": spec,
            },
        },
    }


def dry_run_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """The manifest with a generated name, so validating it can't clash with an existing Job."""
    result = copy.deepcopy(manifest)
    meta = result["metadata"]
    meta["generateName"] = meta.pop("name") + "-"
    return result


def to_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False)


def resources_summary(container: dict[str, Any]) -> str:
    """Like "requests: cpu=1 memory=2Gi, limits: memory=4Gi", "-" for an empty side.
    cpu comes first, then memory, then other resources in their order."""

    def fmt(values: Any) -> str:
        order = {"cpu": 0, "memory": 1}
        items = sorted((values or {}).items(), key=lambda kv: order.get(kv[0], 2))
        return " ".join(f"{k}={display_str(v)}" for k, v in items) or "-"

    res = container.get("resources") or {}
    return f"requests: {fmt(res.get('requests'))}, limits: {fmt(res.get('limits'))}"


def pvc_names(pod_spec: dict[str, Any]) -> list[str]:
    return [
        display_str(v["persistentVolumeClaim"].get("claimName"))
        for v in pod_spec.get("volumes") or []
        if v.get("persistentVolumeClaim")
    ]


def config_summary(job: dict[str, Any]) -> dict[str, str]:
    """The settings shown when an existing Job differs from the requested one."""
    c = dig(job, "spec", "template", "spec", "containers", 0)
    deadline = dig(job, "spec", "activeDeadlineSeconds")
    summary = {
        "container": dig(c, "name"),
        "image": dig(c, "image"),
        "cpu request": dig(c, "resources", "requests", "cpu"),
        "cpu limit": dig(c, "resources", "limits", "cpu"),
        "memory request": dig(c, "resources", "requests", "memory"),
        "memory limit": dig(c, "resources", "limits", "memory"),
        "safe-to-evict": dig(
            job, "spec", "template", "metadata", "annotations", SAFE_TO_EVICT
        ),
        "deadline": fmt_duration(deadline) if isinstance(deadline, int) else None,
    }
    return {
        k: "-" if v is None or v is False else display_str(v)
        for k, v in summary.items()
    }


def config_diff(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(field, existing, requested) for each setting that differs between two Jobs."""
    o, n = config_summary(old), config_summary(new)
    return [(k, o[k], n[k]) for k in n if o[k] != n[k]]


def parse_time(value: str) -> int:
    """RFC 3339 timestamp -> epoch seconds."""
    return int(datetime.fromisoformat(value).timestamp())


def job_state(job: dict[str, Any], now: int) -> str:
    """One of "terminating", "finished (<reason>)" or "active"."""
    if dig(job, "metadata", "deletionTimestamp"):
        return "terminating"
    # FailureTarget/SuccessCriteriaMet precede Failed/Complete while the Job's pods are being removed.
    for cond in dig(job, "status", "conditions") or []:
        if cond.get("type") in FINISHED_CONDITIONS and cond.get("status") == "True":
            reason = cond.get("reason")
            return f"finished ({display_str(cond.get('type') if reason in (None, False) else reason)})"
    start, deadline = (
        dig(job, "status", "startTime"),
        dig(job, "spec", "activeDeadlineSeconds"),
    )
    if start and deadline is not None and parse_time(start) + deadline <= now:
        return "finished (deadline passed)"
    return "active"


def job_failure(job: dict[str, Any]) -> str:
    """The Job's Failed condition as "<reason>: <message>", or ""."""
    for cond in dig(job, "status", "conditions") or []:
        if cond.get("type") == "Failed" and cond.get("status") == "True":
            return (
                f"{display_str(cond.get('reason'))}: {display_str(cond.get('message'))}"
            )
    return ""


def owned_pods(pod_list: dict[str, Any], uid: str) -> list[dict[str, Any]]:
    """Pods of the Job with this uid that aren't being deleted."""
    return [
        pod
        for pod in pod_list.get("items") or []
        if dig(pod, "metadata", "deletionTimestamp") is None
        and any(
            ref.get("uid") == uid
            for ref in dig(pod, "metadata", "ownerReferences") or []
        )
    ]


def count_live_pods(pod_list: dict[str, Any], uid: str) -> int:
    return sum(
        dig(p, "status", "phase") in ("Running", "Pending")
        for p in owned_pods(pod_list, uid)
    )


class PodStatus(NamedTuple):
    name: str = ""
    phase: str = ""
    ready: str = ""
    reason: str = ""


def select_pod(pod_list: dict[str, Any], uid: str) -> PodStatus:
    """Name, phase, Ready status and first container's waiting reason of the Job's pod."""
    pods = owned_pods(pod_list, uid)
    if not pods:
        return PodStatus()
    pod = pods[0]
    ready = next(
        (
            c.get("status")
            for c in dig(pod, "status", "conditions") or []
            if c.get("type") == "Ready"
        ),
        None,
    )
    values = (
        dig(pod, "metadata", "name"),
        dig(pod, "status", "phase"),
        ready,
        dig(pod, "status", "containerStatuses", 0, "state", "waiting", "reason"),
    )
    return PodStatus(*("" if v is None else display_str(v) for v in values))


def pod_problem(status: PodStatus) -> str:
    """One of "exited", "cant-start", or "" for a pod that may still become ready."""
    if status.phase in ("Failed", "Succeeded"):
        return "exited"
    if status.reason in POD_START_ERRORS:
        return "cant-start"
    return ""


def deadline_exceeded(job: dict[str, Any], now: int) -> bool:
    return job_state(job, now) in (
        "finished (DeadlineExceeded)",
        "finished (deadline passed)",
    )


class Deadline(NamedTuple):
    at: str
    left: str
    end: int


def deadline_info(job: dict[str, Any], now: int) -> Deadline | None:
    """("Mon 15:48", "23h 59m", end epoch) in local time, from the Job's start time and
    activeDeadlineSeconds."""
    start, deadline = (
        dig(job, "status", "startTime"),
        dig(job, "spec", "activeDeadlineSeconds"),
    )
    if not start or deadline is None:
        return None
    end = parse_time(start) + deadline
    at = time.strftime("%a %H:%M", time.localtime(end))
    return Deadline(at, fmt_time_left(end - now), end)


def rerun_command(argv: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in argv)


class Kube:
    """kubectl pinned to one context and namespace; its stderr goes to the terminal."""

    def __init__(self, context: str, namespace: str) -> None:
        self.context = context
        self.namespace = namespace

    def argv(self, *args: str) -> list[str]:
        return ["kubectl", "--context", self.context, "-n", self.namespace, *args]

    def run(
        self, *args: str, input: str | None = None, stdout: int | None = subprocess.PIPE
    ) -> subprocess.CompletedProcess[str]:
        return run_kubectl(self.argv(*args), input=input, stdout=stdout)

    def check(
        self, *args: str, input: str | None = None, stdout: int | None = subprocess.PIPE
    ) -> str:
        """Output of a call that ends the script with kubectl's exit code when it fails."""
        result = self.run(*args, input=input, stdout=stdout)
        if result.returncode != 0:
            raise Abort(result.returncode)
        return result.stdout or ""

    def get_json(self, *args: str, what: str) -> dict[str, Any]:
        result = self.run("get", *args, "-o", "json")
        if result.returncode != 0:
            raise die(f"Can't read {what} (see error above)")
        return json.loads(result.stdout)


def run_kubectl(
    argv: list[str],
    input: str | None = None,
    stdout: int | None = subprocess.PIPE,
    stderr: int | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv, input=input, stdout=stdout, stderr=stderr, text=True, check=False
        )
    except FileNotFoundError:
        raise die("kubectl not found on PATH") from None


def run_foreground(argv: list[str]) -> int:
    """Runs an interactive command; Ctrl-C reaches only the command."""
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        proc = subprocess.Popen(argv)
        rc = proc.wait()
    except FileNotFoundError:
        raise die("kubectl not found on PATH") from None
    finally:
        signal.signal(signal.SIGINT, previous)
    if rc == -signal.SIGINT:
        raise KeyboardInterrupt
    return 128 - rc if rc < 0 else rc


def ask(prompt: str) -> str:
    """Reads one answer; EOF reads as "q"."""
    sys.stdout.flush()
    sys.stderr.write(f"{C.CYN}❓ {prompt}{C.RST}")
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line.endswith("\n"):
        return "q"
    return line.strip(" \t\n")


@dataclass
class CleanupHint:
    """Printed when the script exits after creating or reusing the Job."""

    rerun: str
    context: str = ""
    namespace: str = ""
    job: str = ""
    armed: bool = False
    tmux_ready: bool = False
    safe_to_evict: str = ""
    deadline_at: str = ""
    deadline_end: int = 0
    cleanup_seconds: int = 0
    deadline_passed: bool = False

    def print(self) -> None:
        passed = self.deadline_passed or (
            self.deadline_end > 0 and time.time() >= self.deadline_end
        )
        delete = (
            f"{C.B}kubectl --context {self.context} -n {self.namespace} "
            f"delete job {self.job} --cascade=foreground{C.RST}"
        )
        if passed:
            within = fmt_duration(self.cleanup_seconds) if self.cleanup_seconds else ""
            out(
                f"\n{C.YLW}⌛ Deadline passed: Kubernetes removes the Job "
                f"{f'within {within}' if within else 'soon'}. To delete it now:{C.RST}"
            )
            out(delete)
            return
        if self.tmux_ready:
            out(
                f"\n{C.CYN}🪟 Detached from tmux? Your session keeps running. "
                f"Reattach (pick [r]euse):{C.RST}"
            )
            out(f"{C.B}{self.rerun}{C.RST}")
        out(f"\n{C.YLW}🧹 Delete the Job (and its pod) when done:{C.RST}")
        out(delete)
        if not self.deadline_at:
            return
        if self.safe_to_evict == "true":
            out(f"{C.DIM}Otherwise it self-destructs at {self.deadline_at}.{C.RST}")
        else:
            out(
                f"{C.DIM}Otherwise it self-destructs at {self.deadline_at}, "
                f"keeping its node busy until then.{C.RST}"
            )


@dataclass
class Target:
    """The Job this run works on and the manifest requested for it."""

    k: Kube
    deployment: str
    container: str
    job: str
    manifest: dict[str, Any]

    def describe(self, kind: str, name: str) -> str:
        return f"kubectl --context {self.k.context} -n {self.k.namespace} describe {kind} {name}"

    def get_pods(self) -> dict[str, Any]:
        what = f"pods of Job {C.B}{self.job}{C.RST}{C.RED}"
        return self.k.get_json("pod", "-l", f"job-name={self.job}", what=what)


def print_header(t: Target, deadline_seconds: int, ttl_seconds: int) -> None:
    B, RST, BLU, DIM = C.B, C.RST, C.BLU, C.DIM
    pod_spec = t.manifest["spec"]["template"]["spec"]
    first = dig(pod_spec, "containers", 0) or {}
    pvcs = " ".join(pvc_names(pod_spec))
    info(f"Context {B}{t.k.context}{RST}{BLU}, namespace {B}{t.k.namespace}{RST}")
    info(f"Deployment {B}{t.deployment}{RST}{BLU}, container {B}{t.container}{RST}")
    info(f"Job {B}{t.job}{RST}{BLU} {DIM}({display_str(first.get('image'))}){RST}")
    info(f"Resources {DIM}{resources_summary(first)}{RST}")
    info(
        f"Deadline {B}{fmt_duration(deadline_seconds)}{RST}{BLU} "
        f"{DIM}(Job removed {fmt_duration(ttl_seconds)} after it ends){RST}"
    )
    if pvcs:
        warn(
            f"Mounts PVCs {B}{pvcs}{RST}{C.YLW}: writes change live data, "
            "RWO volumes on another node won't attach"
        )
    if pod_spec.get("hostNetwork") is True:
        warn("Uses hostNetwork: processes you start bind on the node")


def handle_existing(t: Target, existing: dict[str, Any], hint: CleanupHint) -> str:
    """Asks what to do with an existing Job; returns its uid to reuse it, "" to recreate it."""
    B, RST, YLW = C.B, C.RST, C.YLW
    annotations = dig(existing, "metadata", "annotations") or {}
    if (annotations.get(ANNOTATION_DEPLOYMENT) or "") != t.deployment:
        raise die(
            f"Job {B}{t.job}{RST}{C.RED} exists but wasn't created by this script "
            f"for {t.deployment}. Not touching it."
        )
    state = job_state(existing, int(time.time()))
    if state == "terminating":
        info("Existing Job is terminating, waiting for it to go...", "⏳")
        waited = t.k.run(
            "wait",
            "--for=delete",
            f"job/{t.job}",
            f"--timeout={TERMINATING_TIMEOUT}",
            stdout=subprocess.DEVNULL,
        )
        if waited.returncode != 0:
            raise die(
                f"Job {B}{t.job}{RST}{C.RED} still terminating after {TERMINATING_TIMEOUT}"
            )
        return ""

    src_container = display_str(annotations.get(ANNOTATION_CONTAINER) or "")
    old_uid = display_str(dig(existing, "metadata", "uid"))
    if state == "active" and count_live_pods(t.get_pods(), old_uid) == 0:
        state = "pod gone"
    warn(
        f"Job {B}{t.job}{RST}{YLW} already exists ({B}{state}{RST}{YLW}, "
        f"container: {B}{src_container}{RST}{YLW})"
    )
    diff = config_diff(existing, t.manifest)
    if diff:
        warn("It differs from the requested config:")
        for name, old, new in diff:
            out(f"   {name:<15} {C.RED}{old}{RST} → {C.GRN}{B}{new}{RST}")

    if state != "active":
        no_reuse_reason = state
    elif src_container != t.container:
        no_reuse_reason = f"made for container {src_container}"
    else:
        no_reuse_reason = ""
        if diff:
            warn(
                "Reusing keeps the existing config; "
                "delete and recreate to apply the requested one"
            )
        choice = ask("[r]euse / [d]elete and recreate / [q]uit? ")
    if no_reuse_reason:
        choice = ask(
            f"Can't reuse ({no_reuse_reason}). [d]elete and recreate / [q]uit? "
        )

    if choice in ("r", "R"):
        if no_reuse_reason:
            raise die("Can't reuse this Job")
        ok("Reusing existing Job")
        hint.safe_to_evict = display_str(
            dig(existing, "spec", "template", "metadata", "annotations", SAFE_TO_EVICT)
            or ""
        )
        hint.armed = True
        return old_uid
    if choice in ("d", "D"):
        return ""
    info("Nothing changed", "👋")
    raise Abort(0)


def create_job(t: Target, replace: bool, evictable: bool, hint: CleanupHint) -> str:
    """Creates the Job, deleting the existing one first if replace; returns its uid."""
    # Server-side validation with a generated name, so a bad manifest fails before the old Job is deleted.
    info("Validating Job spec...", "🔎")
    dry_run = t.k.run(
        "create",
        "--dry-run=server",
        "-o",
        "name",
        "-f",
        "-",
        input=to_json(dry_run_manifest(t.manifest)) + "\n",
        stdout=subprocess.DEVNULL,
    )
    if dry_run.returncode != 0:
        raise die("Job spec rejected by the API server (see error above)")

    if replace:
        found = t.k.run("get", "job", t.job, "-o", "name", "--ignore-not-found")
        if found.returncode == 0 and found.stdout.strip():
            info("Deleting existing Job and its pod...", "🗑️ ")
            t.k.check(
                "delete",
                "job",
                t.job,
                "--cascade=foreground",
                "--wait=true",
                stdout=None,
            )
            ok("Deleted")

    if evictable:
        warn(
            "Evictable: the cluster autoscaler may kill the shell to scale its node down"
        )
    info("Creating Job...", "🚀")
    created = t.k.run(
        "create",
        "-f",
        "-",
        "-o",
        "jsonpath={.metadata.uid}",
        input=to_json(t.manifest) + "\n",
    )
    if created.returncode != 0:
        raise die("Can't create Job (see error above)")
    hint.armed = True
    return created.stdout


def wait_for_pod(t: Target, job_uid: str) -> str:
    """Polls until the Job's pod is ready; returns its name."""
    info("Waiting for pod to be ready...", "⏳")
    status = PodStatus()
    give_up = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < give_up:
        job = t.k.get_json("job", t.job, what=f"Job {C.B}{t.job}{C.RST}{C.RED}")
        failure = job_failure(job)
        if failure:
            raise die(f"Job failed ({failure}).\nCheck: {t.describe('job', t.job)}")

        status = select_pod(t.get_pods(), job_uid)
        if status.ready == "True":
            ok(f"Pod {C.B}{status.name}{C.RST}{C.GRN} ready")
            return status.name
        problem = pod_problem(status)
        if problem == "exited":
            raise die(
                f"Pod exited (phase {status.phase}); the image may lack sleep.\n"
                f"Check: {t.describe('pod', status.name)}"
            )
        if problem == "cant-start":
            raise die(
                f"Pod can't start ({status.reason}).\n"
                f"Check: {t.describe('pod', status.name)}"
            )
        time.sleep(POLL_INTERVAL)
    raise die(
        f"Pod not ready after {WAIT_TIMEOUT}s (phase: {status.phase or 'not created'}).\n"
        f"Check: {t.describe('job', t.job)}"
    )


def show_deadline(t: Target, hint: CleanupHint) -> None:
    result = t.k.run("get", "job", t.job, "-o", "json")
    if result.returncode != 0:
        return
    job = json.loads(result.stdout)
    ttl = dig(job, "spec", "ttlSecondsAfterFinished")
    if isinstance(ttl, int):
        hint.cleanup_seconds = ttl
    deadline = deadline_info(job, int(time.time()))
    if deadline:
        hint.deadline_at, hint.deadline_end = deadline.at, deadline.end
        out(
            f"{C.RED}{C.B}💣 Self-destructs at {deadline.at} (in {deadline.left}){C.RST}"
        )


def restore_terminal() -> None:
    if sys.stdout.isatty():
        sys.stdout.write(TERMINAL_RESTORE)
        sys.stdout.flush()


def check_deadline_passed(t: Target, hint: CleanupHint) -> None:
    """Marks the hint when the Job's deadline ended the shell."""
    result = run_kubectl(
        t.k.argv("get", "job", t.job, "-o", "json"), stderr=subprocess.DEVNULL
    )
    if result.returncode == 0 and deadline_exceeded(
        json.loads(result.stdout), int(time.time())
    ):
        hint.deadline_passed = True


def open_shell(t: Target, pod: str, use_tmux: bool, hint: CleanupHint) -> int:
    B, RST, CYN, DIM = C.B, C.RST, C.CYN, C.DIM
    shell_cmd = SHELL_CMD
    if use_tmux:
        info(
            f"Making sure tmux is installed {DIM}(apt-get, may take a minute){RST}",
            "🧰",
        )
        install = t.k.run(
            "exec", pod, "-c", t.container, "--", "sh", "-c", TMUX_INSTALL, stdout=None
        )
        if install.returncode == 0:
            ok("tmux ready")
            hint.tmux_ready = True
            shell_cmd = TMUX_SHELL_CMD
        else:
            warn("Couldn't install tmux (see above); opening a plain shell")

    if hint.tmux_ready:
        out(
            f"{CYN}🪟 In tmux: detach with {B}Ctrl-b d{RST}{CYN}; "
            f"commands keep running if the connection drops.{RST}"
        )
    else:
        out(
            f"{CYN}💡 kubectl exec can drop mid-command. "
            f"For long-running commands rerun with {B}--tmux{RST}{CYN}, or:{RST}"
        )
        out(
            f"{CYN}   {B}nohup <command> > /tmp/out.log 2>&1 &{RST}{CYN}  "
            f"then {B}tail -f /tmp/out.log{RST}"
        )
        out(f"{CYN}   Rerun this script and pick [r]euse to reconnect.{RST}")
    info(f"Opening shell {DIM}(exit to leave){RST}", "🐚")
    try:
        rc = run_foreground(
            t.k.argv("exec", "-it", pod, "-c", t.container, "--", "sh", "-c", shell_cmd)
        )
    finally:
        restore_terminal()
    if rc != 0:
        check_deadline_passed(t, hint)
    return rc


def usage_error(prog: str, msg: str) -> Abort:
    err(msg)
    sys.stderr.write(usage_text(prog))
    return Abort(1)


def run(prog: str, argv: list[str], hint: CleanupHint) -> int:
    B, RST, RED = C.B, C.RST, C.RED
    try:
        opts = parse_args(argv)
    except UsageError as e:
        raise usage_error(prog, str(e)) from None
    if opts.help:
        sys.stdout.write(usage_text(prog))
        return 0

    ns, deployment = opts.args[0], opts.args[1]
    container = opts.args[2] if len(opts.args) > 2 else ""
    job_name = f"{JOB_PREFIX}{deployment}"
    # The Job name is copied into the pod's job-name label, which allows at most 63 characters.
    if len(job_name) > JOB_NAME_MAX:
        raise die(f"Job name {B}{job_name}{RST}{RED} is longer than 63 characters")
    deadline_text = opts.get("--deadline") or DEFAULT_DEADLINE
    deadline_seconds = parse_duration(deadline_text)
    if deadline_seconds is None or deadline_seconds <= 0:
        raise usage_error(
            prog,
            "--deadline needs a positive duration like 30m, 8h, 1h30m or 2d "
            f"(got: {deadline_text})",
        )
    ttl_seconds = cleanup_delay(deadline_seconds)

    # Pin the context so every call, and the printed delete command, hit the same cluster.
    ctx = opts.get("--context")
    if not ctx:
        result = run_kubectl(["kubectl", "config", "current-context"])
        if result.returncode != 0:
            return result.returncode
        ctx = result.stdout.rstrip("\n")
    k = Kube(ctx, ns)

    result = k.run("get", "deploy", deployment, "-o", "json")
    if result.returncode != 0:
        raise die(
            f"Can't read deployment {B}{ns}/{deployment}{RST}{RED} "
            f"in context {B}{ctx}{RST}{RED} (see error above)"
        )
    deploy = json.loads(result.stdout)

    template_containers = dig(deploy, "spec", "template", "spec", "containers") or []
    containers = [display_str(c.get("name")) for c in template_containers]
    container = container or (containers[0] if containers else "")
    if container not in containers:
        raise die(
            f"Container {B}{container}{RST}{RED} not in {deployment}. "
            f"Available: {' '.join(containers)}"
        )

    manifest = build_manifest(
        deploy,
        job=job_name,
        deployment=deployment,
        container=container,
        deadline_seconds=deadline_seconds,
        ttl_seconds=ttl_seconds,
        evictable=opts.evictable,
        resources=resolve_resources(opts),
    )
    if opts.print:
        sys.stdout.write(to_json(manifest) + "\n")
        return 0

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise die("Needs an interactive terminal")

    t = Target(k, deployment, container, job_name, manifest)
    print_header(t, deadline_seconds, ttl_seconds)
    hint.context, hint.namespace, hint.job = ctx, ns, job_name
    hint.safe_to_evict = "true" if opts.evictable else "false"

    existing_json = k.check("get", "job", job_name, "-o", "json", "--ignore-not-found")
    existing = json.loads(existing_json) if existing_json.strip() else None
    job_uid = handle_existing(t, existing, hint) if existing is not None else ""
    if not job_uid:
        job_uid = create_job(t, existing is not None, opts.evictable, hint)

    pod = wait_for_pod(t, job_uid)
    show_deadline(t, hint)
    return open_shell(t, pod, opts.tmux, hint)


def main() -> int:
    C.setup(sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
    hint = CleanupHint(rerun=rerun_command(sys.argv))
    interrupted = False
    try:
        return run(sys.argv[0], sys.argv[1:], hint)
    except Abort as e:
        return e.code
    except KeyboardInterrupt:
        interrupted = True
        return 130
    finally:
        if hint.armed:
            hint.print()
        if interrupted:
            # Ends through SIGINT, so a calling shell sees the interrupt.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGINT)


if __name__ == "__main__":
    sys.exit(main())
