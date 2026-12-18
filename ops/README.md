# Ops scripts

Helper scripts run by hand, not by CI.

| Script | Purpose |
|---|---|
| [`deploy_shell.py`](./deploy_shell.py) | Open a shell in a throwaway Job pod cloned from a deployment |

## deploy_shell.py

Starts a Job whose pod uses a deployment's pod template (same image, env, volume mounts and service account) and runs `sleep infinity`, then opens a shell in it. Use it to run one-off commands (e.g. Django management commands) without touching the running pods.

Requires `kubectl`, Python 3.11+ and an interactive terminal. The script uses only the Python standard library. Run it directly, which uses [uv](https://docs.astral.sh/uv/) through its shebang, or with `python3 ops/deploy_shell.py`.

```bash
./ops/deploy_shell.py <namespace> <deployment> [container]
./ops/deploy_shell.py --cpu 500m --memory 1Gi <namespace> <deployment>
./ops/deploy_shell.py --print <namespace> <deployment>   # print the Job manifest only
```

| Option | Sets |
|---|---|
| `--context NAME` | kube context (default: current context) |
| `--deadline DURATION` | how long the Job lives, e.g. `30m`, `8h`, `1h30m`, `2d` or seconds (default: `24h`) |
| `--cpu` / `--memory` | request and limit |
| `--cpu-request` / `--memory-request` | request only |
| `--cpu-limit` / `--memory-limit` | limit only |
| `--evictable` | let the cluster autoscaler evict the pod to scale its node down (default: the pod stays until deleted or the deadline) |
| `--tmux` | open the shell in tmux, installing it with `apt-get` if missing |
| `--print` | print the Job manifest and exit, without changing the cluster |

Resources not given keep the deployment's values. The `*-request` / `*-limit` options take precedence over `--cpu` / `--memory`.

The Job is named `deploy-shell-<deployment>`. If it already exists, the script asks whether to reuse it or delete and recreate it. It refuses to touch a Job with that name that it didn't create for the same deployment.

### Long-running commands

`kubectl exec` sessions can drop (network blips, idle timeouts, laptop sleep), and a dropped session kills the command running in it. For anything long (migrations, imports, backfills), use `--tmux`:

```bash
./ops/deploy_shell.py --tmux <namespace> <deployment>
```

- If the image has no tmux, the script installs it with `apt-get` (Debian/Ubuntu images, container running as root, network access to the package mirrors). If that fails, it opens a plain shell.
- Detach with `Ctrl-b d`. Commands in the session keep running after a detach or a dropped connection.
- Rerun the same command and pick `[r]euse` to get back into the same session.
- tmux is installed in the container's filesystem only, so a recreated Job installs it again.

Without tmux, detach long commands with `nohup`:

```bash
nohup python manage.py <command> > /tmp/out.log 2>&1 &
tail -f /tmp/out.log
```

The Job keeps running after a disconnect. Rerun the script and pick `[r]euse` to get back in.

### What differs from the app pods

- Init containers, other containers, probes, ports, and the template's labels and annotations are not copied. The pod gets no Service traffic, migrations don't run, and injected sidecars (e.g. Vault, workload identity) are missing.
- Pod (anti-)affinity, topology spread constraints, readiness gates and priority class are dropped so the pod can schedule next to the app pods.
- PVCs mounted by the container are mounted in the shell pod too. Writes change live data, and an RWO volume attached on another node won't attach.
- The image needs `sleep` and `sh`. For distroless images, use `kubectl debug` instead.

### Cleanup and deadline

- The Job fails when the deadline passes (`--deadline`, default 24h), which deletes its pod. Kubernetes removes the Job after a cleanup delay of 1% of the deadline, rounded to whole minutes and between 1 and 10 minutes (10 minutes for the default), so nothing is left behind.
- The script shows the deadline when the shell opens, and prints it with the delete command when you exit (or says that it passed). `kubectl delete job deploy-shell-<deployment> --cascade=foreground` removes the Job and its pod, and returns once the pod is gone.
- The pod has the annotation `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"`, so the cluster autoscaler doesn't remove its node while the shell runs. A forgotten shell keeps its node up until the deadline. `--evictable` sets the annotation to `"true"`; the autoscaler may then kill the shell to scale the node down.

### Tests

The tests in `tests/` run the script against a fake `kubectl` in a pseudo-terminal, so they need no cluster:

```bash
uv run --with pytest pytest ops/tests -q
```

`tests/fixtures/` holds deployments captured from a cluster (env values and annotations redacted) and the manifests the script builds from them.
