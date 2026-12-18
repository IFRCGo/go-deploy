"""Tests for ops/deploy_shell.py.

Unit tests cover the pure functions. Scenario tests run the script in a pseudo-terminal
against a fake kubectl that logs its calls and answers from JSON fixtures.
"""

import copy
import importlib.util
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "deploy_shell.py"
FIXTURES = HERE / "fixtures"
NS = "demo"
JOB = "deploy-shell-web"

spec = importlib.util.spec_from_file_location("deploy_shell", SCRIPT)
ds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ds)


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def iso(seconds_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def manifest(deploy: str = "web", **kwargs) -> dict:
    args = {
        "job": f"deploy-shell-{deploy}",
        "deployment": deploy,
        "container": load(f"deploy-{deploy}.json")["spec"]["template"]["spec"][
            "containers"
        ][0]["name"],
        "deadline_seconds": 86400,
        "ttl_seconds": 600,
        "evictable": False,
    }
    args.update(kwargs)
    return ds.build_manifest(load(f"deploy-{deploy}.json"), **args)


def job(
    base: dict | None = None, uid: str = "uid-old", started_ago: int = 3600, **status
) -> dict:
    """A Job as the API server returns it, from a manifest."""
    result = copy.deepcopy(base or manifest())
    start = iso(started_ago)
    result["metadata"]["uid"] = uid
    result["metadata"]["creationTimestamp"] = start
    result["status"] = status or {"active": 1, "startTime": start}
    return result


def condition(
    type_: str, reason: str | None = "DeadlineExceeded", status: str = "True"
) -> dict:
    cond = {
        "type": type_,
        "status": status,
        "message": "Job was active longer than specified deadline",
    }
    if reason is not None:
        cond["reason"] = reason
    return cond


def pod(
    name: str,
    uid: str,
    phase: str,
    ready: str,
    reason: str = "",
    deleting: bool = False,
) -> dict:
    result = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "labels": {"job-name": JOB},
            "ownerReferences": [
                {"apiVersion": "batch/v1", "kind": "Job", "name": JOB, "uid": uid}
            ],
        },
        "status": {"phase": phase, "conditions": [{"type": "Ready", "status": ready}]},
    }
    if reason:
        result["status"]["containerStatuses"] = [
            {"name": "app", "state": {"waiting": {"reason": reason}}}
        ]
    if deleting:
        result["metadata"]["deletionTimestamp"] = iso(0)
    return result


def pod_list(*pods: dict) -> dict:
    return {"apiVersion": "v1", "kind": "List", "items": list(pods)}


OLD_READY = pod("deploy-shell-web-old01", "uid-old", "Running", "True")
NEW_PENDING = pod(
    "deploy-shell-web-new01", "uid-new", "Pending", "False", "ContainerCreating"
)
NEW_READY = pod("deploy-shell-web-new01", "uid-new", "Running", "True")


# --- durations ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("30m", 1800),
        ("8h", 28800),
        ("1h30m", 5400),
        ("2d", 172800),
        ("45s", 45),
        ("1d2h3m4s", 93784),
        ("1h1h", 7200),
        ("90", 90),
        ("007", 7),
        ("0", 0),
        ("0m", 0),
    ],
)
def test_parse_duration(text, seconds):
    assert ds.parse_duration(text) == seconds


@pytest.mark.parametrize(
    "text", ["", "1x", "h", "1.5h", "-5", "1H", " 5", "5 ", "5\n", "m30"]
)
def test_parse_duration_invalid(text):
    assert ds.parse_duration(text) is None


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "0s"),
        (59, "59s"),
        (60, "1m"),
        (5400, "1h30m"),
        (3630, "1h30s"),
        (28800, "8h"),
        (86400, "24h"),
        (90061, "25h1m1s"),
        (129600, "36h"),
        (172800, "48h"),
        (172860, "2d1m"),
        (216000, "2d12h"),
        (259200, "3d"),
    ],
)
def test_fmt_duration(seconds, text):
    assert ds.fmt_duration(seconds) == text


@pytest.mark.parametrize(
    "seconds, text",
    [
        (-5, "0s"),
        (0, "0s"),
        (45, "45s"),
        (59, "59s"),
        (60, "1m"),
        (119, "1m"),
        (300, "5m"),
        (3600, "1h"),
        (3900, "1h 5m"),
        (3959, "1h 5m"),
        (86280, "23h 58m"),
        (172800, "48h"),
        (216300, "2d 12h 5m"),
    ],
)
def test_fmt_time_left(seconds, text):
    assert ds.fmt_time_left(seconds) == text


@pytest.mark.parametrize(
    "deadline, ttl",
    [
        (1, 60),
        (1800, 60),
        (6000, 60),
        (7200, 60),
        (8999, 60),
        (9000, 120),
        (28800, 300),
        (57000, 600),
        (60000, 600),
        (86400, 600),
        (172800, 600),
    ],
)
def test_cleanup_delay(deadline, ttl):
    assert ds.cleanup_delay(deadline) == ttl


# --- arguments ---------------------------------------------------------------


def test_parse_args_values_and_flags():
    opts = ds.parse_args(
        [
            "--cpu=500m",
            "ns",
            "--memory",
            "1Gi",
            "--tmux",
            "deploy",
            "c",
            "--evictable",
            "--print",
        ]
    )
    assert opts.args == ["ns", "deploy", "c"]
    assert opts.values == {"--cpu": "500m", "--memory": "1Gi"}
    assert opts.tmux and opts.evictable and opts.print


def test_parse_args_help_wins_before_validation():
    assert ds.parse_args(["-h"]).help
    assert ds.parse_args(["--tmux", "--help", "--bogus"]).help


@pytest.mark.parametrize(
    "argv, message",
    [
        (["--cpu", "--print", "ns", "d"], "--cpu needs a value"),
        (["--cpu=", "ns", "d"], "--cpu needs a value"),
        (["--deadline=-5", "ns", "d"], "--deadline needs a value"),
        (["ns", "d", "--context"], "--context needs a value"),
        (["--bogus", "ns", "d"], "Unknown option --bogus"),
        (["--bogus=1", "ns", "d"], "Unknown option --bogus"),
        (["--bogus=", "ns", "d"], "--bogus needs a value"),
        (["--print=1", "ns", "d"], "Unknown option --print"),
        (["-x", "ns", "d"], "Unknown option -x"),
        (["--", "ns", "d"], "Unknown option --"),
        (["ns"], "Expected <namespace> <deployment> [container]"),
        (["a", "b", "c", "d"], "Expected <namespace> <deployment> [container]"),
    ],
)
def test_parse_args_errors(argv, message):
    with pytest.raises(ds.UsageError, match=f"^{re.escape(message)}$"):
        ds.parse_args(argv)


def test_resolve_resources_precedence():
    opts = ds.parse_args(
        [
            "--cpu",
            "1",
            "--memory",
            "1Gi",
            "--cpu-limit",
            "2",
            "--memory-request",
            "512Mi",
            "n",
            "d",
        ]
    )
    assert ds.resolve_resources(opts) == ds.Resources("1", "2", "512Mi", "1Gi")
    assert ds.resolve_resources(ds.parse_args(["n", "d"])) == ds.Resources()


def test_rerun_command_quotes_args():
    assert ds.rerun_command(
        ["./ops/deploy_shell.py", "--tmux", "ns", "a b", "it's"]
    ) == ("./ops/deploy_shell.py --tmux ns 'a b' 'it'\"'\"'s'")


# --- manifest ----------------------------------------------------------------


@pytest.mark.parametrize(
    "golden, deploy, kwargs",
    [
        ("manifest-web.json", "web", {}),
        ("manifest-web-sidecar.json", "web", {"container": "sidecar"}),
        ("manifest-worker.json", "worker", {}),
        (
            "manifest-web-evictable.json",
            "web",
            {
                "evictable": True,
                "deadline_seconds": 28800,
                "ttl_seconds": 300,
                "resources": ds.Resources("200m", "200m"),
            },
        ),
        (
            "manifest-worker-resources.json",
            "worker",
            {
                "deadline_seconds": 5400,
                "ttl_seconds": 60,
                "resources": ds.Resources("", "1", "512Mi", "2Gi"),
            },
        ),
    ],
)
def test_manifest_matches_golden(golden, deploy, kwargs):
    """Golden files are the script's --print output for the same deployment and flags."""
    assert (
        ds.to_json(manifest(deploy, **kwargs)) + "\n" == (FIXTURES / golden).read_text()
    )


def test_manifest_shape():
    m = manifest()
    assert m["metadata"] == {
        "name": JOB,
        "namespace": NS,
        "labels": {"app.kubernetes.io/name": "deploy-shell"},
        "annotations": {
            "deploy-shell/deployment": "web",
            "deploy-shell/container": "app",
        },
    }
    assert {
        k: m["spec"][k]
        for k in ("backoffLimit", "activeDeadlineSeconds", "ttlSecondsAfterFinished")
    } == {
        "backoffLimit": 0,
        "activeDeadlineSeconds": 86400,
        "ttlSecondsAfterFinished": 600,
    }
    tmpl = m["spec"]["template"]
    assert tmpl["metadata"]["annotations"] == {
        "cluster-autoscaler.kubernetes.io/safe-to-evict": "false"
    }
    spec = tmpl["spec"]
    assert spec["restartPolicy"] == "Never"
    assert spec["terminationGracePeriodSeconds"] == 5
    (c,) = spec["containers"]
    assert c["command"] == ["sleep", "infinity"]
    for key in (
        "args",
        "livenessProbe",
        "readinessProbe",
        "startupProbe",
        "ports",
        "lifecycle",
    ):
        assert key not in c
    assert (
        c["env"]
        == load("deploy-web.json")["spec"]["template"]["spec"]["containers"][0]["env"]
    )


def test_manifest_drops_scheduling_and_init():
    spec = manifest()["spec"]["template"]["spec"]
    for key in (
        "initContainers",
        "affinity",
        "readinessGates",
        "topologySpreadConstraints",
        "priorityClassName",
        "priority",
        "preemptionPolicy",
    ):
        assert key not in spec
    assert "args" not in spec["containers"][0]


def test_manifest_keeps_node_affinity_and_mounted_volumes():
    affinity = load("deploy-worker.json")["spec"]["template"]["spec"]["affinity"]
    assert "podAffinity" in affinity
    spec = manifest("worker")["spec"]["template"]["spec"]
    assert spec["affinity"] == {"nodeAffinity": affinity["nodeAffinity"]}
    mounts = {m["name"] for m in spec["containers"][0]["volumeMounts"]}
    assert {v["name"] for v in spec["volumes"]} == mounts
    assert ds.pvc_names(spec) == ["worker-data"]


def test_manifest_container_selection_and_volume_pruning():
    deploy = {
        "metadata": {"namespace": "ns"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {"name": "a", "image": "a", "volumeMounts": [{"name": "va"}]},
                        {"name": "b", "image": "b"},
                    ],
                    "volumes": [{"name": "va"}, {"name": "vb"}],
                    "affinity": {"podAffinity": {}, "nodeAffinity": {"x": 1}},
                    "priority": 5,
                    "preemptionPolicy": "Never",
                    "restartPolicy": "Always",
                }
            }
        },
    }
    common = {
        "job": "j",
        "deployment": "d",
        "deadline_seconds": 60,
        "ttl_seconds": 60,
        "evictable": True,
    }
    spec_a = ds.build_manifest(deploy, container="a", **common)["spec"]["template"][
        "spec"
    ]
    assert [c["name"] for c in spec_a["containers"]] == ["a"]
    assert spec_a["volumes"] == [{"name": "va"}]
    assert spec_a["affinity"] == {"nodeAffinity": {"x": 1}}
    assert "priority" not in spec_a and "preemptionPolicy" not in spec_a
    spec_b = ds.build_manifest(
        deploy, container="b", resources=ds.Resources(memory_limit="1Gi"), **common
    )
    spec_b = spec_b["spec"]["template"]["spec"]
    assert spec_b["volumes"] == []
    assert spec_b["containers"][0]["resources"] == {"limits": {"memory": "1Gi"}}
    del deploy["spec"]["template"]["spec"]["volumes"]
    assert (
        "volumes"
        not in ds.build_manifest(deploy, container="a", **common)["spec"]["template"][
            "spec"
        ]
    )
    assert deploy["spec"]["template"]["spec"]["containers"][0].get("command") is None


def test_dry_run_manifest():
    m = manifest()
    dry = ds.dry_run_manifest(m)
    assert "name" not in dry["metadata"]
    assert dry["metadata"]["generateName"] == f"{JOB}-"
    assert m["metadata"]["name"] == JOB


def test_resources_summary():
    c = manifest()["spec"]["template"]["spec"]["containers"][0]
    assert ds.resources_summary(c) == "requests: cpu=1 memory=2Gi, limits: memory=4Gi"
    assert ds.resources_summary({}) == "requests: -, limits: -"
    reordered = {
        "resources": {
            "requests": {"memory": "1Gi", "ephemeral-storage": "1Gi", "cpu": "1"},
            "limits": {"memory": "2Gi", "cpu": "2"},
        }
    }
    assert ds.resources_summary(reordered) == (
        "requests: cpu=1 memory=1Gi ephemeral-storage=1Gi, limits: cpu=2 memory=2Gi"
    )


# --- existing Job --------------------------------------------------------------


def test_config_diff_same():
    assert ds.config_diff(job(), manifest()) == []


def test_config_diff_changes():
    old = job()
    new = manifest(
        evictable=True,
        deadline_seconds=28800,
        resources=ds.Resources(cpu_request="1", cpu_limit="1"),
    )
    assert ds.config_diff(old, new) == [
        ("cpu limit", "-", "1"),
        ("safe-to-evict", "false", "true"),
        ("deadline", "24h", "8h"),
    ]


def test_config_diff_other_image_and_missing_fields():
    old = job()
    c = old["spec"]["template"]["spec"]["containers"][0]
    c["image"] = "old:1"
    del c["resources"]
    del old["spec"]["template"]["metadata"]["annotations"]
    old["spec"]["activeDeadlineSeconds"] = 5400
    assert ds.config_diff(old, manifest()) == [
        ("image", "old:1", "example.org/app:1.0"),
        ("cpu request", "-", "1"),
        ("memory request", "-", "2Gi"),
        ("memory limit", "-", "4Gi"),
        ("safe-to-evict", "-", "false"),
        ("deadline", "1h30m", "24h"),
    ]


NOW = int(time.time())


@pytest.mark.parametrize(
    "conditions, state",
    [
        ([condition("Complete", "Completed")], "finished (Completed)"),
        (
            [condition("Failed", "BackoffLimitExceeded")],
            "finished (BackoffLimitExceeded)",
        ),
        ([condition("FailureTarget")], "finished (DeadlineExceeded)"),
        ([condition("SuccessCriteriaMet", None)], "finished (SuccessCriteriaMet)"),
        ([condition("Failed", None)], "finished (Failed)"),
        ([condition("Failed", status="False")], "active"),
        ([condition("Suspended", "JobSuspended")], "active"),
        (
            [condition("FailureTarget"), condition("Failed", "Other")],
            "finished (DeadlineExceeded)",
        ),
    ],
)
def test_job_state_conditions(conditions, state):
    j = job(active=1, startTime=iso(60), conditions=conditions)
    assert ds.job_state(j, NOW) == state


def test_job_state_terminating_wins():
    j = job(conditions=[condition("Failed")], startTime=iso(60))
    j["metadata"]["deletionTimestamp"] = iso(0)
    assert ds.job_state(j, NOW) == "terminating"


def test_job_state_deadline():
    assert ds.job_state(job(started_ago=86400), NOW) == "finished (deadline passed)"
    assert ds.job_state(job(started_ago=86399 - 60), NOW) == "active"
    no_status = job()
    del no_status["status"]
    assert ds.job_state(no_status, NOW) == "active"


def test_deadline_exceeded():
    assert not ds.deadline_exceeded(job(), NOW)
    assert ds.deadline_exceeded(job(started_ago=86400), NOW)
    assert ds.deadline_exceeded(failed_job(), NOW)
    other = job(failed=1, startTime=iso(60), conditions=[condition("Failed", "X")])
    assert not ds.deadline_exceeded(other, NOW)


def test_job_failure():
    assert ds.job_failure(job()) == ""
    j = job(
        conditions=[
            condition("FailureTarget"),
            condition("Failed", "BackoffLimitExceeded"),
        ]
    )
    j["status"]["conditions"][1]["message"] = (
        "Job has reached the specified backoff limit"
    )
    assert (
        ds.job_failure(j)
        == "BackoffLimitExceeded: Job has reached the specified backoff limit"
    )


def test_pod_selection_by_owner_uid():
    old_terminating = pod(
        "deploy-shell-web-new00", "uid-new", "Running", "True", deleting=True
    )
    pods = pod_list(OLD_READY, old_terminating, NEW_PENDING, NEW_READY)
    assert ds.select_pod(pods, "uid-new") == ds.PodStatus(
        "deploy-shell-web-new01", "Pending", "False", "ContainerCreating"
    )
    assert ds.select_pod(pods, "uid-old") == ds.PodStatus(
        "deploy-shell-web-old01", "Running", "True", ""
    )
    assert (
        ds.select_pod(pod_list(OLD_READY, old_terminating), "uid-new") == ds.PodStatus()
    )
    assert (
        ds.select_pod(
            {"items": [{"metadata": {"ownerReferences": [{"uid": "u"}]}}]}, "u"
        )
        == ds.PodStatus()
    )


def test_count_live_pods():
    done = pod("p", "uid-old", "Succeeded", "False")
    deleting = pod("p", "uid-old", "Running", "True", deleting=True)
    assert ds.count_live_pods(pod_list(OLD_READY, NEW_READY), "uid-old") == 1
    assert ds.count_live_pods(pod_list(done, deleting, NEW_READY), "uid-old") == 0
    assert ds.count_live_pods(pod_list(), "uid-old") == 0


@pytest.mark.parametrize(
    "phase, reason, problem",
    [
        ("Pending", "ContainerCreating", ""),
        ("Running", "", ""),
        ("", "", ""),
        ("Failed", "", "exited"),
        ("Succeeded", "", "exited"),
        ("Pending", "ErrImagePull", "cant-start"),
        ("Pending", "ImagePullBackOff", "cant-start"),
        ("Pending", "InvalidImageName", "cant-start"),
        ("Pending", "CreateContainerConfigError", "cant-start"),
        ("Pending", "CreateContainerError", "cant-start"),
    ],
)
def test_pod_problem(phase, reason, problem):
    assert ds.pod_problem(ds.PodStatus("p", phase, "False", reason)) == problem


@pytest.fixture
def utc_tz(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_deadline_info(utc_tz):
    start = int(datetime(2026, 12, 7, 10, 0, tzinfo=UTC).timestamp())
    j = job(startTime="2026-12-07T10:00:00Z")
    end = start + 86400
    assert ds.deadline_info(j, start + 90) == ("Tue 10:00", "23h 58m", end)
    assert ds.deadline_info(j, end - 45) == ("Tue 10:00", "45s", end)
    assert ds.deadline_info(j, end + 5) == ("Tue 10:00", "0s", end)
    del j["status"]["startTime"]
    assert ds.deadline_info(j, start) is None


# --- scenarios -----------------------------------------------------------------

FAKE_KUBECTL = r'''
"""Fake kubectl: logs argv to $STUB_LOG and answers from the files named by S_* variables."""
import json, os, signal, sys, time
from datetime import UTC, datetime, timedelta

signal.signal(signal.SIGINT, signal.SIG_DFL)
env = os.environ
args = sys.argv[1:]
with open(env["STUB_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
rest, i = [], 0
while i < len(args):
    if args[i] in ("--context", "-n"):
        i += 2
    else:
        rest.append(args[i])
        i += 1


def path(name):
    return os.path.join(env["STUB_STATE"], name)


def write(name, content=""):
    with open(path(name), "w") as f:
        f.write(content)


def next_in_seq(counter, seq):
    n = int(open(path(counter)).read()) if os.path.exists(path(counter)) else 0
    write(counter, str(n + 1))
    items = seq.split(",")
    return items[min(n, len(items) - 1)]


def cat(name):
    sys.stdout.write(open(name).read())


def auto_job():
    src = path("created") if os.path.exists(path("created")) else env["S_EXISTING"]
    job = json.load(open(src))
    if os.path.exists(path("created-uid")):
        job["metadata"]["uid"] = open(path("created-uid")).read()
    status = job.setdefault("status", {})
    start = datetime.now(UTC) - timedelta(seconds=90)
    status.setdefault("startTime", start.strftime("%Y-%m-%dT%H:%M:%SZ"))
    status.setdefault("active", 1)
    print(json.dumps(job))


verb = rest[0]
if verb == "config":
    print("stub-ctx")
elif verb == "get" and rest[1] == "deploy":
    cat(env["S_DEPLOY"])
elif verb == "get" and rest[1] == "job" and "--ignore-not-found" in rest and "json" in rest:
    if env.get("S_EXISTING"):
        cat(env["S_EXISTING"])
elif verb == "get" and rest[1] == "job" and "name" in rest:
    if env.get("S_EXISTING") and not os.path.exists(path("deleted")) and not os.path.exists(path("waited")):
        print(f"job.batch/{rest[2]}")
elif verb == "get" and rest[1] == "job":
    name = next_in_seq("jobpoll", env.get("S_JOB_SEQ", "auto"))
    auto_job() if name == "auto" else cat(name)
elif verb == "get" and rest[1] == "pod":
    cat(next_in_seq("podpoll", env["S_POD_SEQ"]))
elif verb == "create" and "--dry-run=server" in rest:
    write("dryrun-stdin.json", sys.stdin.read())
    if env.get("S_DRYRUN_FAIL"):
        sys.exit(print("Error from server (Invalid): stub dry-run rejection", file=sys.stderr) or 1)
    print("job.batch/deploy-shell-web-abcde")
elif verb == "create":
    data = sys.stdin.read()
    write("create-stdin.json", data)
    if env.get("S_CREATE_FAIL"):
        sys.exit(print("Error from server (AlreadyExists): stub", file=sys.stderr) or 1)
    write("created", data)
    write("created-uid", env.get("S_NEW_UID", "uid-new"))
    sys.stdout.write(env.get("S_NEW_UID", "uid-new"))
elif verb == "delete":
    write("deleted")
    print(f'job.batch "{rest[2]}" deleted')
elif verb == "wait":
    if env.get("S_WAIT_FAIL"):
        sys.exit(print("error: timed out waiting for the condition", file=sys.stderr) or 1)
    write("waited")
elif verb == "exec" and "-it" not in rest:
    sys.exit(int(env.get("S_TMUX_RC", "0")))
elif verb == "exec":
    print("STUB-EXEC-SHELL", flush=True)
    if env.get("S_EXEC_HANG"):
        time.sleep(60)
    sys.exit(int(env.get("S_EXEC_RC", "0")))
else:
    sys.exit(print(f"stub: unhandled {args}", file=sys.stderr) or 99)
'''

# Imports the script, shortens the poll interval, and runs it as if invoked directly.
RUNNER = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("deploy_shell", {script!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.POLL_INTERVAL = 0.01
if "T_WAIT_TIMEOUT" in os.environ:
    mod.WAIT_TIMEOUT = float(os.environ["T_WAIT_TIMEOUT"])
sys.argv = [{script!r}, *sys.argv[1:]]
sys.exit(mod.main())
"""


@dataclass
class Result:
    rc: int
    output: str
    calls: list[str]
    state: Path

    def index(self, prefix: str) -> int:
        """Position of the first kubectl call starting with prefix."""
        return next(i for i, call in enumerate(self.calls) if call.startswith(prefix))

    def called(self, prefix: str) -> bool:
        return any(call.startswith(prefix) for call in self.calls)

    def stdin_of(self, name: str) -> dict:
        return json.loads((self.state / name).read_text())


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        kubectl = bin_dir / "kubectl"
        kubectl.write_text(f"#!{sys.executable}\n{FAKE_KUBECTL}")
        kubectl.chmod(0o755)
        self.runner = tmp_path / "runner.py"
        self.runner.write_text(RUNNER.format(script=str(SCRIPT)))
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "NO_COLOR": "1",
            "S_DEPLOY": str(FIXTURES / "deploy-web.json"),
        }
        self.runs = 0

    def file(self, obj: dict) -> str:
        self.runs += 1
        p = self.tmp / f"fixture-{self.runs}.json"
        p.write_text(json.dumps(obj))
        return str(p)

    def seq(self, *objs: dict) -> str:
        return ",".join(self.file(o) for o in objs)

    def run(
        self,
        *args: str,
        answers: bytes = b"",
        tty: bool = True,
        interrupt_on: str | None = None,
        existing: dict | None = None,
        pods: tuple[dict, ...] = (pod_list(NEW_READY),),
        jobs: tuple[dict | str, ...] = (),
        **env: str,
    ) -> Result:
        self.runs += 1
        state = self.tmp / f"state-{self.runs}"
        state.mkdir()
        log = state / "kubectl.log"
        log.touch()
        full_env = {**self.env, "STUB_LOG": str(log), "STUB_STATE": str(state), **env}
        full_env["S_POD_SEQ"] = self.seq(*pods)
        if existing is not None:
            full_env["S_EXISTING"] = self.file(existing)
        if jobs:
            full_env["S_JOB_SEQ"] = ",".join(
                j if isinstance(j, str) else self.file(j) for j in jobs
            )
        argv = [sys.executable, str(self.runner), *(args or (NS, "web"))]
        if tty:
            rc, output = run_pty(argv, full_env, answers, interrupt_on)
        else:
            proc = subprocess.run(
                argv,
                env=full_env,
                capture_output=True,
                check=False,
                text=True,
                stdin=subprocess.DEVNULL,
            )
            rc, output = proc.returncode, proc.stdout + proc.stderr
        prefix = ["--context", "stub-ctx", "-n", NS]
        calls = []
        for line in log.read_text().splitlines():
            call = json.loads(line)
            calls.append(" ".join(call[4:] if call[:4] == prefix else call))
        return Result(rc, output, calls, state)


def run_pty(
    argv: list[str], env: dict, answers: bytes, interrupt_on: str | None
) -> tuple[int, str]:
    """Runs argv with a pseudo-terminal as stdin/stdout/stderr; sends SIGINT once interrupt_on shows up."""
    master, slave = os.openpty()
    proc = subprocess.Popen(
        argv, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True
    )
    os.close(slave)
    if answers:
        os.write(master, answers)
    output = b""
    interrupted = False
    give_up = time.monotonic() + 30
    try:
        while True:
            if time.monotonic() > give_up:
                os.killpg(proc.pid, signal.SIGKILL)
                raise AssertionError(
                    f"timed out; output so far:\n{output.decode(errors='replace')}"
                )
            ready, _, _ = select.select([master], [], [], 0.1)
            if not ready:
                continue
            try:
                data = os.read(master, 65536)
            except OSError:
                break
            if not data:
                break
            output += data
            if interrupt_on and not interrupted and interrupt_on.encode() in output:
                interrupted = True
                os.killpg(proc.pid, signal.SIGINT)
    finally:
        os.close(master)
    return proc.wait(timeout=10), output.decode().replace("\r\n", "\n")


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


DELETE_HINT = (
    f"kubectl --context stub-ctx -n {NS} delete job {JOB} --cascade=foreground"
)
BUSY = "keeping its node busy until then."
RESTORE = ds.TERMINAL_RESTORE
MAX_COLUMNS = 100


def columns(line: str) -> int:
    """Terminal columns of a line: wide characters and emoji with VS16 take two."""
    width = 0
    for i, ch in enumerate(line):
        if ch == "\ufe0f" or unicodedata.combining(ch):
            continue
        wide = unicodedata.east_asian_width(ch) in "WF"
        width += 2 if wide or line[i + 1 : i + 2] == "\ufe0f" else 1
    return width


def assert_fits(output: str) -> None:
    text = re.sub(r"\x1b(\[[0-9;?]*[a-zA-Z]|[78])", "", output)
    long = [ln for ln in text.splitlines() if columns(ln) > MAX_COLUMNS]
    assert not long, long


def test_columns():
    assert columns("abc") == 3
    assert columns("⚠️  x") == 5
    assert columns("🔹 x") == 4
    assert columns("🗑️  x") == 5


def test_create(h):
    r = h.run(pods=(pod_list(), pod_list(), pod_list(NEW_PENDING), pod_list(NEW_READY)))
    assert r.rc == 0, r.output
    assert r.calls[:5] == [
        "config current-context",
        "get deploy web -o json",
        f"get job {JOB} -o json --ignore-not-found",
        "create --dry-run=server -o name -f -",
        "create -f - -o jsonpath={.metadata.uid}",
    ]
    assert (
        r.calls[5:13]
        == [f"get job {JOB} -o json", f"get pod -l job-name={JOB} -o json"] * 4
    )
    assert r.calls[13:] == [
        f"get job {JOB} -o json",
        f"exec -it deploy-shell-web-new01 -c app -- sh -c {ds.SHELL_CMD}",
    ]
    assert r.stdin_of("create-stdin.json") == manifest()
    assert r.stdin_of("dryrun-stdin.json") == ds.dry_run_manifest(manifest())
    for line in (
        f"🔹 Context stub-ctx, namespace {NS}\n",
        "🔹 Deployment web, container app\n",
        f"🔹 Job {JOB} (example.org/app:1.0)\n",
        "🔹 Resources requests: cpu=1 memory=2Gi, limits: memory=4Gi\n",
        "🔹 Deadline 24h (Job removed 10m after it ends)\n",
        "\n🔎 Validating Job spec...\n",
        "\n🚀 Creating Job...\n",
        "\n⏳ Waiting for pod to be ready...\n",
        "✅ Pod deploy-shell-web-new01 ready",
        "(in 23h 58m)",
        (
            "💡 kubectl exec can drop mid-command. For long-running commands rerun with --tmux, or:\n"
            "   nohup <command> > /tmp/out.log 2>&1 &  then tail -f /tmp/out.log\n"
            "   Rerun this script and pick [r]euse to reconnect.\n"
        ),
        "\n🐚 Opening shell (exit to leave)\n",
        "STUB-EXEC-SHELL\n"
        + RESTORE
        + "\n🧹 Delete the Job (and its pod) when done:\n"
        + DELETE_HINT,
        BUSY,
    ):
        assert line in r.output
    assert "Evictable" not in r.output and "Deadline passed" not in r.output
    assert "\x1b[" not in r.output.replace(RESTORE, "")
    assert_fits(r.output)


@pytest.mark.parametrize("annotations", [{"deploy-shell/deployment": "worker"}, None])
def test_existing_job_of_other_deployment(h, annotations):
    existing = job()
    if annotations is None:
        del existing["metadata"]["annotations"]
    else:
        existing["metadata"]["annotations"].update(annotations)
    r = h.run(answers=b"d\n", existing=existing)
    assert r.rc == 1
    assert (
        f"❌ Job {JOB} exists but wasn't created by this script for web. Not touching it."
        in r.output
    )
    assert not r.called("create") and not r.called("delete")
    assert "Delete the Job" not in r.output


def test_reuse(h):
    r = h.run(answers=b"r\n", existing=job(), pods=(pod_list(OLD_READY),))
    assert r.rc == 0, r.output
    assert f"⚠️  Job {JOB} already exists (active, container: app)" in r.output
    assert "❓ [r]euse / [d]elete and recreate / [q]uit? " in r.output
    assert "✅ Reusing existing Job" in r.output
    assert "differs" not in r.output and "Reusing keeps" not in r.output
    assert not r.called("create") and not r.called("delete")
    assert (
        r.calls[-1] == f"exec -it deploy-shell-web-old01 -c app -- sh -c {ds.SHELL_CMD}"
    )
    assert DELETE_HINT in r.output and BUSY in r.output


def test_delete_and_recreate(h):
    r = h.run(
        answers=b"d\n",
        existing=job(),
        pods=(pod_list(OLD_READY), pod_list(OLD_READY, NEW_READY)),
    )
    assert r.rc == 0, r.output
    dry_run = r.index("create --dry-run=server")
    still_there = r.index(f"get job {JOB} -o name --ignore-not-found")
    delete = r.index(f"delete job {JOB} --cascade=foreground --wait=true")
    create = r.index("create -f -")
    assert dry_run < still_there < delete < create
    assert "\n🗑️  Deleting existing Job and its pod...\n" in r.output
    assert f'job.batch "{JOB}" deleted\n✅ Deleted' in r.output
    assert r.calls[-1].startswith("exec -it deploy-shell-web-new01 ")


def test_dry_run_fails_before_delete(h):
    r = h.run(
        answers=b"d\n", existing=job(), pods=(pod_list(OLD_READY),), S_DRYRUN_FAIL="1"
    )
    assert r.rc == 1
    assert (
        "Error from server (Invalid): stub dry-run rejection\n❌ Job spec rejected by the API server"
        in r.output
    )
    assert not r.called("delete") and not r.called("create -f")
    assert "Delete the Job" not in r.output


def test_create_fails(h):
    r = h.run(S_CREATE_FAIL="1")
    assert r.rc == 1
    assert "❌ Can't create Job (see error above)" in r.output
    assert "Delete the Job" not in r.output


def other_container_job() -> dict:
    existing = job()
    existing["metadata"]["annotations"]["deploy-shell/container"] = "sidecar"
    return existing


def test_other_container_cannot_reuse(h):
    r = h.run(
        answers=b"r\n", existing=other_container_job(), pods=(pod_list(OLD_READY),)
    )
    assert r.rc == 1
    assert "(active, container: sidecar)" in r.output
    assert (
        "❓ Can't reuse (made for container sidecar). [d]elete and recreate / [q]uit? "
        in r.output
    )
    assert "❌ Can't reuse this Job" in r.output
    assert not r.called("create")


def test_other_container_recreate(h):
    r = h.run(
        answers=b"d\n",
        existing=other_container_job(),
        pods=(pod_list(OLD_READY), pod_list(NEW_READY)),
    )
    assert r.rc == 0, r.output
    assert r.called("delete job") and r.called("create -f")


def failed_job() -> dict:
    return job(
        failed=1,
        startTime=iso(3600),
        conditions=[condition("FailureTarget"), condition("Failed")],
    )


def test_failed_job_cannot_reuse(h):
    r = h.run(answers=b"r\n", existing=failed_job())
    assert r.rc == 1
    assert (
        "❓ Can't reuse (finished (DeadlineExceeded)). [d]elete and recreate / [q]uit? "
        in r.output
    )
    assert "❌ Can't reuse this Job" in r.output
    assert not r.called("get pod")


def test_failed_job_recreate(h):
    r = h.run(answers=b"d\n", existing=failed_job())
    assert r.rc == 0, r.output
    assert r.index("create --dry-run") < r.index("delete job") < r.index("create -f")


def test_failure_target_only(h):
    existing = job(
        active=1, startTime=iso(60), conditions=[condition("FailureTarget", None)]
    )
    r = h.run(answers=b"q\n", existing=existing)
    assert "already exists (finished (FailureTarget), container: app)" in r.output
    assert "Can't reuse (finished (FailureTarget))" in r.output
    assert r.rc == 0


def test_deadline_passed(h):
    r = h.run(answers=b"q\n", existing=job(started_ago=90000))
    assert "Can't reuse (finished (deadline passed))" in r.output
    assert not r.called("get pod")


def test_pod_gone(h):
    r = h.run(answers=b"d\n", existing=job(), pods=(pod_list(NEW_READY),))
    assert r.rc == 0, r.output
    assert "already exists (pod gone, container: app)" in r.output
    assert "❓ Can't reuse (pod gone). [d]elete and recreate / [q]uit? " in r.output
    assert r.index("get pod") < r.index("create --dry-run") < r.index("delete job")


def test_terminating(h):
    existing = job()
    existing["metadata"]["deletionTimestamp"] = iso(5)
    r = h.run(existing=existing)
    assert r.rc == 0, r.output
    assert "\n⏳ Existing Job is terminating, waiting for it to go...\n" in r.output
    assert "❓" not in r.output
    wait = r.index(f"wait --for=delete job/{JOB} --timeout=60s")
    assert (
        wait
        < r.index("create --dry-run")
        < r.index(f"get job {JOB} -o name")
        < r.index("create -f")
    )
    assert not r.called("delete")


def test_terminating_timeout(h):
    existing = job()
    existing["metadata"]["deletionTimestamp"] = iso(5)
    r = h.run(existing=existing, S_WAIT_FAIL="1")
    assert r.rc == 1
    assert (
        f"error: timed out waiting for the condition\n❌ Job {JOB} still terminating after 60s"
        in r.output
    )
    assert not r.called("create")


@pytest.mark.parametrize("answers", [b"q\n", b"x\n", b"\n", b"\x04"])
def test_quit_and_eof(h, answers):
    r = h.run(answers=answers, existing=job(), pods=(pod_list(OLD_READY),))
    assert r.rc == 0
    assert "👋 Nothing changed\n" in r.output and "🔹 👋" not in r.output
    assert not r.called("create") and not r.called("delete")
    assert "Delete the Job" not in r.output


def test_job_failed_during_wait(h):
    new_failed = job(
        manifest(),
        uid="uid-new",
        failed=1,
        startTime=iso(60),
        conditions=[condition("Failed", "X")],
    )
    new_failed["status"]["conditions"][0]["message"] = (
        "Job has reached the specified backoff limit"
    )
    r = h.run(jobs=("auto", new_failed), pods=(pod_list(),))
    assert r.rc == 1
    assert (
        f"❌ Job failed (X: Job has reached the specified backoff limit).\n"
        f"Check: kubectl --context stub-ctx -n {NS} describe job {JOB}\n"
    ) in r.output
    assert DELETE_HINT in r.output and "self-destructs" not in r.output


def test_image_pull_error(h):
    pulling = pod(
        "deploy-shell-web-new01", "uid-new", "Pending", "False", "ImagePullBackOff"
    )
    r = h.run(pods=(pod_list(NEW_PENDING), pod_list(pulling)))
    assert r.rc == 1
    assert (
        f"❌ Pod can't start (ImagePullBackOff).\nCheck: kubectl --context stub-ctx -n {NS} "
        "describe pod deploy-shell-web-new01\n"
    ) in r.output
    assert DELETE_HINT in r.output
    assert_fits(r.output)


def test_pod_failed(h):
    r = h.run(
        pods=(pod_list(pod("deploy-shell-web-new01", "uid-new", "Failed", "False")),)
    )
    assert r.rc == 1
    assert "❌ Pod exited (phase Failed); the image may lack sleep." in r.output
    assert DELETE_HINT in r.output


def test_pod_not_ready_timeout(h):
    r = h.run(pods=(pod_list(),), T_WAIT_TIMEOUT="0.3")
    assert r.rc == 1
    assert "❌ Pod not ready after 0.3s (phase: not created).\nCheck: " in r.output
    assert DELETE_HINT in r.output


def test_old_pods_ignored(h):
    r = h.run(pods=(pod_list(OLD_READY, NEW_PENDING), pod_list(OLD_READY, NEW_READY)))
    assert r.rc == 0, r.output
    assert "✅ Pod deploy-shell-web-new01 ready" in r.output
    assert r.calls[-1].startswith("exec -it deploy-shell-web-new01 ")


def test_evictable_create(h):
    r = h.run("--evictable", NS, "web")
    assert r.rc == 0, r.output
    assert (
        "⚠️  Evictable: the cluster autoscaler may kill the shell to scale its node down"
        in r.output
    )
    annotations = r.stdin_of("create-stdin.json")["spec"]["template"]["metadata"][
        "annotations"
    ]
    assert annotations == {"cluster-autoscaler.kubernetes.io/safe-to-evict": "true"}
    assert "Otherwise it self-destructs at " in r.output and BUSY not in r.output


def evictable_job() -> dict:
    return job(manifest(evictable=True))


@pytest.mark.parametrize(
    "flags, existing, diff, busy",
    [
        (["--evictable"], job, "safe-to-evict   false → true", True),
        ([], evictable_job, "safe-to-evict   true → false", False),
        (["--evictable"], evictable_job, None, False),
        (["--cpu", "1"], job, "cpu limit       - → 1", True),
    ],
)
def test_reuse_with_other_config(h, flags, existing, diff, busy):
    r = h.run(
        *flags,
        NS,
        "web",
        answers=b"r\n",
        existing=existing(),
        pods=(pod_list(OLD_READY),),
    )
    assert r.rc == 0, r.output
    if diff:
        assert "⚠️  It differs from the requested config:\n   " + diff in r.output
        assert_fits(r.output)
        assert (
            "⚠️  Reusing keeps the existing config; delete and recreate to apply the requested one"
            in r.output
        )
    else:
        assert "differs" not in r.output
    assert "Evictable:" not in r.output
    assert "Otherwise it self-destructs at " in r.output
    assert (BUSY in r.output) == busy


def test_tmux(h):
    r = h.run("--tmux", NS, "web")
    assert r.rc == 0, r.output
    assert (
        r.calls[-2] == f"exec deploy-shell-web-new01 -c app -- sh -c {ds.TMUX_INSTALL}"
    )
    assert (
        r.calls[-1]
        == f"exec -it deploy-shell-web-new01 -c app -- sh -c {ds.TMUX_SHELL_CMD}"
    )
    assert (
        "\n🧰 Making sure tmux is installed (apt-get, may take a minute)\n✅ tmux ready"
        in r.output
    )
    assert (
        "🪟 In tmux: detach with Ctrl-b d; commands keep running if the connection drops."
        in r.output
    )
    assert "💡" not in r.output
    reattach = (
        "🪟 Detached from tmux? Your session keeps running. Reattach (pick [r]euse):\n"
    )
    assert f"\n{reattach}{SCRIPT} --tmux {NS} web\n\n🧹 Delete the Job" in r.output
    assert f"STUB-EXEC-SHELL\n{RESTORE}\n🪟 Detached" in r.output
    assert_fits(r.output)


def test_tmux_install_fails(h):
    r = h.run("--tmux", NS, "web", S_TMUX_RC="3")
    assert r.rc == 0, r.output
    assert "⚠️  Couldn't install tmux (see above); opening a plain shell" in r.output
    assert (
        r.calls[-1] == f"exec -it deploy-shell-web-new01 -c app -- sh -c {ds.SHELL_CMD}"
    )
    assert (
        "💡 kubectl exec can drop" in r.output and "Detached from tmux" not in r.output
    )


def test_exec_exit_code_passes_through(h):
    r = h.run(S_EXEC_RC="3")
    assert r.rc == 3
    assert r.output.rstrip().endswith(BUSY)
    assert r.calls[-1] == f"get job {JOB} -o json"
    assert "Deadline passed" not in r.output


def expired_job() -> dict:
    return job(
        manifest(),
        uid="uid-new",
        failed=1,
        startTime=iso(86400),
        conditions=[condition("FailureTarget"), condition("Failed")],
    )


@pytest.mark.parametrize("flags", [[], ["--tmux"]])
def test_shell_killed_by_deadline(h, flags):
    r = h.run(
        *flags,
        NS,
        "web",
        S_EXEC_RC="137",
        jobs=("auto", "auto", h.file(expired_job())),
    )
    assert r.rc == 137
    assert r.calls[-1] == f"get job {JOB} -o json"
    assert (
        "💣 Self-destructs at " in r.output
        and f"STUB-EXEC-SHELL\n{RESTORE}\n"
        "⌛ Deadline passed: Kubernetes removes the Job within 10m. To delete it now:\n"
        + DELETE_HINT
        + "\n"
    ) in r.output
    assert r.output.rstrip().endswith(DELETE_HINT)
    for gone in ("Otherwise", "🧹", "Detached from tmux"):
        assert gone not in r.output
    assert_fits(r.output)


def test_deadline_already_passed_on_exit(h):
    # The fake Job started 90s ago, so a 1m deadline is over when the shell exits.
    r = h.run("--deadline", "1m", NS, "web")
    assert r.rc == 0, r.output
    assert "🔹 Deadline 1m (Job removed 1m after it ends)" in r.output
    assert "(in 0s)" in r.output
    assert (
        "⌛ Deadline passed: Kubernetes removes the Job within 1m. To delete it now:\n"
        + DELETE_HINT
    ) in r.output
    assert "Otherwise" not in r.output


def test_cleanup_delay_shown_in_whole_minutes(h):
    r = h.run("--deadline", "2h", NS, "web")
    assert r.rc == 0, r.output
    assert "🔹 Deadline 2h (Job removed 1m after it ends)" in r.output
    assert r.stdin_of("create-stdin.json")["spec"]["ttlSecondsAfterFinished"] == 60
    assert "(in 1h 58m)" in r.output


def test_restore_terminal_only_on_tty(capsys):
    ds.restore_terminal()
    assert capsys.readouterr().out == ""


def test_ctrl_c_in_shell_prints_hint(h):
    r = h.run(interrupt_on="STUB-EXEC-SHELL", S_EXEC_HANG="1")
    assert r.rc == -signal.SIGINT
    assert "Traceback" not in r.output
    assert f"{RESTORE}\n🧹 Delete the Job" in r.output
    assert DELETE_HINT in r.output


def test_ctrl_c_while_waiting_prints_hint(h):
    r = h.run(interrupt_on="Waiting for pod to be ready", pods=(pod_list(NEW_PENDING),))
    assert r.rc == -signal.SIGINT
    assert "Traceback" not in r.output
    assert DELETE_HINT in r.output


def test_ctrl_c_at_prompt_has_no_hint(h):
    r = h.run(interrupt_on="[q]uit? ", existing=job(), pods=(pod_list(OLD_READY),))
    assert r.rc == -signal.SIGINT
    assert "Traceback" not in r.output and "Delete the Job" not in r.output


def test_header_warnings(h):
    deploy = load("deploy-worker.json")
    deploy["spec"]["template"]["spec"]["hostNetwork"] = True
    r = h.run(
        NS,
        "worker",
        answers=b"q\n",
        existing=job(manifest("worker")),
        S_DEPLOY=h.file(deploy),
    )
    assert (
        "⚠️  Mounts PVCs worker-data: writes change live data, RWO volumes on another node won't attach"
        in r.output
    )
    assert "⚠️  Uses hostNetwork: processes you start bind on the node" in r.output
    assert_fits(r.output)


def test_colors_on_terminal(h):
    env = {k: v for k, v in h.env.items() if k != "NO_COLOR"}
    h.env = env
    r = h.run(answers=b"q\n", existing=job(), pods=(pod_list(OLD_READY),))
    assert "\x1b[34m🔹 Context \x1b[1mstub-ctx\x1b[0m" in r.output
    assert "\x1b[36m❓ [r]euse" in r.output


def test_needs_terminal(h):
    r = h.run(tty=False)
    assert r.rc == 1
    assert "❌ Needs an interactive terminal" in r.output
    assert r.calls == ["config current-context", "get deploy web -o json"]


@pytest.mark.parametrize(
    "flags, golden",
    [
        ([], "manifest-web.json"),
        (
            ["--evictable", "--cpu", "200m", "--deadline", "8h"],
            "manifest-web-evictable.json",
        ),
    ],
)
def test_print(h, flags, golden):
    r = h.run("--print", *flags, NS, "web", tty=False)
    assert r.rc == 0
    assert r.output == (FIXTURES / golden).read_text()
    assert r.calls == ["config current-context", "get deploy web -o json"]


def test_context_flag_skips_current_context(h):
    r = h.run("--print", "--context=other", NS, "web", tty=False)
    assert r.calls == [f"--context other -n {NS} get deploy web -o json"]


def test_unknown_container(h):
    r = h.run("--print", NS, "web", "nope", tty=False)
    assert r.rc == 1
    assert "❌ Container nope not in web. Available: app sidecar" in r.output


def run_plain(*args: str) -> subprocess.CompletedProcess:
    """Runs the script with an empty PATH, so any kubectl call fails."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        check=False,
        text=True,
        env={**os.environ, "PATH": "", "NO_COLOR": "1"},
    )


def test_help():
    r = run_plain("-h")
    assert r.returncode == 0
    assert r.stdout.startswith(
        "Usage: deploy_shell.py [options] <namespace> <deployment> [container]\n"
    )
    assert "(default: 24h)" in r.stdout
    assert_fits(r.stdout)


@pytest.mark.parametrize(
    "args, message",
    [
        (["--cpu", "--print", "ns", "d"], "--cpu needs a value"),
        (["ns"], "Expected <namespace> <deployment> [container]"),
        (
            ["--deadline", "0", "ns", "d"],
            "--deadline needs a positive duration like 30m, 8h, 1h30m or 2d (got: 0)",
        ),
        (
            ["--deadline=0m", "ns", "d"],
            "--deadline needs a positive duration like 30m, 8h, 1h30m or 2d (got: 0m)",
        ),
        (["--deadline", "1.5h", "ns", "d"], "(got: 1.5h)"),
    ],
)
def test_usage_errors(args, message):
    r = run_plain(*args)
    assert r.returncode == 1
    assert r.stdout == ""
    assert r.stderr.startswith("❌ ")
    assert message in r.stderr.splitlines()[0]
    assert "\nUsage: deploy_shell.py" in r.stderr


def test_job_name_too_long():
    r = run_plain("ns", "d" * 51)
    assert r.returncode == 1
    assert (
        r.stderr
        == f"❌ Job name deploy-shell-{'d' * 51} is longer than 63 characters\n"
    )
