# Cosmos 3 server on the EDH GPU pool

These two files let the PAI Toolchain's own Cosmos chart, `cosmos-on-aws/charts/cosmos3`, run unchanged on the EDH
GPU pool of the EKS front door. They are for administrators who keep a Cosmos 3 Nano server running and reach it
with `kubectl port-forward`. EDH users generate videos with the EDH Catalog job `cosmos3-nano-generate` instead.
[Keep a Cosmos server running for live demos](../../docs/run-on-eks.md#keep-a-cosmos-server-running-for-live-demos)
has the steps.

`values-edh-pool.yaml` puts the server on the EDH pool, with the pool's label and both taints, and drops the chart's
default node selector. It sets Cosmos 3 Nano on one GPU and loads the weights from Hugging Face.

`networkpolicy.yaml` covers the namespace `cosmos`. No pod in the cluster may connect to the server, and outbound
traffic is limited to DNS and HTTPS.

Access goes only through `kubectl port-forward`, which needs an EKS access entry and listens on 127.0.0.1. The
Service is cluster-internal (ClusterIP), and the front door's admission policies apply to the namespace `edh-jobs`
only.

The server reads the Hugging Face token from a Kubernetes Secret `hf-token` in the namespace `cosmos`, created from
Secrets Manager without printing it. The token's account must have accepted the licences of
`nvidia/Cosmos-1.0-Guardrail` and `nvidia/Cosmos-Guardrail1`.

The server holds one GPU node of the pool while it runs. Stop it with this command, and the pool then scales down:

```bash
helm uninstall cosmos3 -n cosmos
```
