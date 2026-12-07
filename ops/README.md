# Ops scripts

Helper scripts run by hand, not by CI.

| Script | Purpose |
|---|---|
| [`deploy-shell.sh`](./deploy-shell.sh) | Open a shell in a throwaway pod cloned from a deployment |

## deploy-shell.sh

Starts a pod from a deployment's pod template (same image, env, volume mounts and service account) that runs `sleep infinity`, then opens a shell in it. Use it to run one-off commands (e.g. Django management commands) without touching the running pods.

Requires `kubectl` and `jq`, and an interactive terminal.

```bash
./ops/deploy-shell.sh <namespace> <deployment> [container]
./ops/deploy-shell.sh --cpu 500m --memory 1Gi <namespace> <deployment>
./ops/deploy-shell.sh --print <namespace> <deployment>   # print the pod manifest only
```

| Option | Sets |
|---|---|
| `--context NAME` | kube context (default: current context) |
| `--cpu` / `--memory` | request and limit |
| `--cpu-request` / `--memory-request` | request only |
| `--cpu-limit` / `--memory-limit` | limit only |
| `--print` | print the pod manifest and exit, without changing the cluster |

Resources not given keep the deployment's values. The `*-request` / `*-limit` options take precedence over `--cpu` / `--memory`.

The pod is named `<deployment>-shell`. If it already exists, the script asks whether to reuse it or delete and recreate it. It refuses to touch a pod with that name that it didn't create for the same deployment.

### What differs from the app pods

- Init containers, other containers, probes, ports, and the template's labels and annotations are not copied. The pod gets no Service traffic, migrations don't run, and injected sidecars (e.g. Vault, workload identity) are missing.
- Pod (anti-)affinity, topology spread constraints, readiness gates and priority class are dropped so the pod can schedule next to the app pods.
- PVCs mounted by the container are mounted in the shell pod too. Writes change live data, and an RWO volume attached on another node won't attach.
- The image needs `sleep` and `sh`. For distroless images, use `kubectl debug` instead.
- Kubernetes stops the pod after 24h, but the pod object stays until deleted. The script prints the delete command when you exit the shell.
