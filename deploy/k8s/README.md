# Kubernetes

Manifests to run the app on the AKS clusters, as [Kustomize](https://kustomize.io/) overlays
(`kubectl apply -k`, no other tool needed). They follow what the other services have there: a
namespace per service, `app: <name>` labels, `<name>-config` and `<name>-secret` read with
`envFrom`, the image from `swishacr098e18.azurecr.io` with the `regcred` pull secret, a
`LoadBalancer` Service on port 80 and a PodDisruptionBudget.

| Path | What it is |
| --- | --- |
| `base/config/` | The namespace, the service account and the ConfigMap, shared by the app and the job |
| `base/web/` | The Deployment (2 replicas), the Service and the PodDisruptionBudget |
| `base/migrate/` | The Job that runs `manage.py migrate` before a rollout |
| `overlays/<environment>/config/` | What the environment sets: the image's tag, hosts, Microsoft sign-in |
| `overlays/<environment>/web/`, `.../migrate/` | What to apply |
| `components/kubeconfigs/` | Optional: the kubeconfigs the deployments page reads the clusters with |
| `secret.example.yaml` | The keys of `swish-diagnostics-secret`; an example, never applied from here |

## Before the first deploy

1. **The image.** CI only builds it (`.github/workflows/build.yaml`). Push it to
   `swishacr098e18.azurecr.io/swish-diagnostics`, tagged `staging` or `production` (the overlays'
   `newTag`), and copy the `regcred` pull secret into the namespace.
2. **Databases.** This app's own Postgres database (cases, users), and read-only users (`SELECT`
   only) on api-ocpp's, api-gateway's and api-gireve's. The pods need network access to them.
3. **The Secret.** `swish-diagnostics-secret`, with the keys of `secret.example.yaml`.
4. **The host name and TLS.** Point a host name at the Service's load balancer, with TLS ending in
   front of it. Whatever ends TLS must send `X-Forwarded-Proto: https`: the app redirects plain
   HTTP to HTTPS and would otherwise redirect forever. Set the host in the overlay's
   `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS` (marked `TODO`).
5. **Sign-in with Microsoft.** An Entra ID app registration with the redirect URI
   `https://<host>/accounts/microsoft/callback/`; its ids and the groups that grant each role go
   in the overlay (`MICROSOFT_*`, marked `TODO`), its client secret in the Secret. Without them
   only the password login works: `manage createsuperuser` (below).

## Deploying

Migrate first, then roll out: the migration runs once, on the new image, and never at container
start, where two replicas would race.

```bash
ENVIRONMENT=staging   # or production

# 1. The namespace, the settings and the migrate job. A Job can't be changed, so the previous
#    one goes first.
kubectl -n swish-diagnostics delete job swish-diagnostics-migrate --ignore-not-found
kubectl apply -k deploy/k8s/overlays/$ENVIRONMENT/migrate
kubectl -n swish-diagnostics wait --for=condition=complete --timeout=10m job/swish-diagnostics-migrate

# 2. The app. The tag moves with each build, so an unchanged manifest needs the restart to pull
#    the new image; a changed ConfigMap or Secret needs it too.
kubectl apply -k deploy/k8s/overlays/$ENVIRONMENT/web
kubectl -n swish-diagnostics rollout restart deployment/swish-diagnostics
kubectl -n swish-diagnostics rollout status deployment/swish-diagnostics --timeout=5m
```

Any `manage.py` command runs in a pod, e.g. the first superuser, or Django's deployment checks:

```bash
kubectl -n swish-diagnostics exec -it deployment/swish-diagnostics -- entrypoint.sh manage createsuperuser
kubectl -n swish-diagnostics exec deployment/swish-diagnostics -- entrypoint.sh manage check --deploy
```

## Good to know

- **Probes** call `/healthz` over plain HTTP with the header `Host: swish-diagnostics`, which is
  in `DJANGO_ALLOWED_HOSTS` for that reason: the kubelet would otherwise send the pod's IP, and
  Django answers 400 to a host it doesn't know. `/healthz` reads no database, so a database
  outage doesn't restart the pods.
- **Nothing is writable** in the container except `/tmp` (gunicorn's worker files), and it runs as
  uid 1000 without privileges or a service account token.
- **The Service is a public load balancer**, like the other services'. To keep the app on the
  virtual network only, add the annotation in `base/web/service.yaml`'s comment.
- **The deployments page** shows every cluster as "unknown" until the Secret
  `swish-diagnostics-kubeconfigs` exists (keys `staging`, `production`, `csms-production`: one
  read-only kubeconfig each) and the overlay's `components/kubeconfigs` line is uncommented. It
  also needs `GITHUB_TOKEN` in the Secret.
- **Through PgBouncer** (Azure's port 6432 in the services' database URLs), set `PGBOUNCER` to
  `"true"` in the overlay.

## Checking a change

```bash
kustomize build deploy/k8s/overlays/staging/web | kubeconform -strict -summary
kubectl apply -k deploy/k8s/overlays/staging/web --dry-run=server
```
