# db-bootstrap

Creates, inside one environment's RDS instance, the database and the login role of every service (INFRA-PLAN DB-2, DB-6). RDS is private,
so this runs in the cluster: a Job in `<env>-db-bootstrap`, deployed by the add-on `<env>-db-bootstrap` (`clusters/main/addons.yaml`).

| Database | Role | Password parameter (SecureString, typed by hand) | Service |
|---|---|---|---|
| `product_catalog` | `catalog_user` | `/platform-demo/<env>/product-catalog-db/postgres-password` | product-catalog-service |
| `reviews` | `reviews` | `/platform-demo/<env>/review-db/postgres-password` | review-service |
| `users` | `users` | `/platform-demo/<env>/user-db/postgres-password` | user-service |
| `orders` | `orders` | `/platform-demo/<env>/order-db/postgres-password` | order-service |
| `inventory` | `inventory` | `/platform-demo/<env>/inventory-db/postgres-password` | inventory-service |
| `email` | `email` | `/platform-demo/<env>/email-db/postgres-password` | email-service |
| `payment` | `payment` | `/platform-demo/<env>/payment-db/postgres-password` | payment-service |

The role owns its database (the services create their own tables), and no other service's role may connect to it. The job creates no
tables and drops nothing.

## What the services get

In each service's namespace `<env>-<service>` the chart also puts (`templates/clients.yaml`):

- the Secret `database-credentials`, key `DATABASE_URL`: `postgres://<role>:<password>@<host>:<port>/<database>?sslmode=verify-full&sslrootcert=/etc/database-ca/ca.crt`,
  the password percent-encoded;
- the ConfigMap `database-ca`, key `ca.crt`: the same certificate bundle. The service mounts it at `/etc/database-ca` (`envs/<env>/values/`).

Adding a database: one line in `databases` (with its `service`) and that namespace in the destinations of `gitops/apps/appproject-platform.yaml`.

## What it needs

- From Terraform: `/platform-demo/<env>/rds/{host,port}` and the RDS-managed master secret (found by its tag
  `platform.demo/db=platform-demo-<env>`), readable by the environment's secret stores.
- The seven password parameters above. A missing one keeps the Secrets from being created and the sync from reaching the Job.
- TLS: the job connects with `sslmode=verify-full` against `files/rds-ca-us-east-1.crt`, the public certificate bundle of RDS in
  us-east-1, from `https://truststore.pki.rds.amazonaws.com/us-east-1/us-east-1-bundle.pem`
  (SHA-256 `b1711d12bae51838581281e23b6cb97b1074016873b4dafc80ed14002462dd77`). Another region needs its own file.

## When it runs

It is an Argo CD Sync hook: on every sync of the Application, after its Secrets exist. Running it again is safe: what exists is kept and
every role's password is set to the current value of its parameter. A changed password parameter alone does not start a sync. After
changing one, wait until the Secret is read again (up to `refreshInterval`, 1 h), sync the Application by hand
(`argocd app sync <env>-db-bootstrap --core`), then restart the service.

The passwords reach the server as SCRAM verifiers (psql's `\password`), because the instance logs DDL statements to CloudWatch.

```bash
kubectl -n dev-db-bootstrap logs job/db-bootstrap       # one line per database, then "all databases ready"
```

## Another environment (stage, prod)

Only environments whose database Terraform creates have the add-on. After adding the environment to `data_environments` in the infra
repository: create `clusters/main/values/<env>-db-bootstrap.yaml` (`environment: <env>`) and add the line to `clusters/main/addons.yaml`.
The namespace and the AppProject destination of the job exist already; add the services' namespaces `<env>-<service>` to the
destinations of `gitops/apps/appproject-platform.yaml`.
