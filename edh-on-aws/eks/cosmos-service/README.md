# Cosmos 3 server on the EDH GPU pool: values for PAI's chart

Status (2026-12-22): tested live once. See
[Keep a Cosmos server running for live demos](../../docs/run-on-eks.md#keep-a-cosmos-server-running-for-live-demos)
for the steps.

These two files let PAI's own Cosmos chart (`cosmos-on-aws/charts/cosmos3`, unchanged) run on the EDH GPU pool of
the EKS front door, for admins who keep a Cosmos 3 Nano server running and reach it with `kubectl port-forward`.
EDH users generate videos with the catalog entry `cosmos3-nano-generate` instead.

| File | What it does |
|---|---|
| `values-edh-pool.yaml` | Puts the server on the EDH pool (its label and both taints), drops the chart's default node selector, sets Cosmos 3 Nano on one GPU, and loads the weights from Hugging Face |
| `networkpolicy.yaml` | Namespace `cosmos`: no pod in the cluster may connect to the server; outbound only DNS and HTTPS |

- **Access:** only through `kubectl port-forward`, which needs an EKS access entry and listens on 127.0.0.1. The
  Service is cluster-internal (ClusterIP), and the front door's admission policies apply to the namespace
  `edh-jobs` only.
- **The Hugging Face token:** a Kubernetes Secret `hf-token` in the namespace `cosmos`, created from Secrets Manager
  without printing it. The token's account must have accepted the licences of `nvidia/Cosmos-1.0-Guardrail` and
  `nvidia/Cosmos-Guardrail1`.
- **Cost:** the server holds one GPU node of the pool while it runs. Stop it with `helm uninstall cosmos3 -n cosmos`;
  the pool then scales down.
