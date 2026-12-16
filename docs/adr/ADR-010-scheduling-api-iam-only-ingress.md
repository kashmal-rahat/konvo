# ADR-010: Protect `scheduling-api` with Cloud Run IAM Instead of Internal-Only Ingress

* **Status:** Accepted (approved by project owner, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §2, §3.5, §3.7, §6, §7, §14 (revision 5), `docs/history/MILESTONES.md` M10, `docs/API.md` (gateway authentication)

## Context and Problem Statement

`conversation-gateway` is public. `scheduling-api` must only ever be called by the gateway. Revision 4 of the plan protected it three ways:

1. **Network:** internal-only ingress.
2. **Cloud Run IAM:** only the gateway service account holds `roles/run.invoker`.
3. **In-service check:** `scheduling-api` verifies the caller's Google ID token, service account and audience (M4).

Current Cloud Run docs (read 2026-11-27, `docs.cloud.google.com/run/docs/securing/ingress` and `/run/docs/securing/private-networking`) say that when Cloud Run calls an internal-ingress Cloud Run service, the traffic "must route through a VPC network that's considered internal". The source must use Direct VPC egress or a connector, plus one of: all-traffic egress with Private Google Access, Private Service Connect or an internal load balancer, or Private Google Access with DNS resolving `run.app` to `private.googleapis.com` (`199.36.153.8/30`). No route without VPC egress is documented.

Revision 4 chose the DNS-zone route with `PRIVATE_RANGES_ONLY` egress, because it rejected all-traffic egress on the claim that Private Google Access does not serve `*.rep.googleapis.com` (Gemini and Model Armor). That claim was not re-verified in this review. The DNS-zone route is the most fragile part of the M10 infrastructure: when it is wrong, calls fail with a 403 or 404 that is hard to attribute to DNS, ingress, egress mode or IAM.

## Decision Drivers

* Keep the effective security of the gateway → `scheduling-api` hop during the synthetic-data phase.
* Reduce M10 risk and debugging time against live GCP.
* Keep the network layer easy to add back before real patient data, without application changes.

## Considered Options

### Option A: Keep internal-only ingress + Private Google Access + `run.app` private DNS zone (revision 4)
* **Pros:** Three layers of protection. `scheduling-api` is unreachable from the internet even if IAM is misconfigured.
* **Cons:** Most complex and error-prone networking in the plan. Extra live debugging risk in M10.

### Option B: Ingress `all` + IAM-only invoker + in-service token check; keep VPC egress for private-IP Cloud SQL *(Chosen)*
* **Pros:** Removes the DNS zone, internal ingress and the Private Google Access dependency. Keeps the database private. Two identity layers remain, and Cloud Run rejects unauthorised callers before the container.
* **Cons:** `scheduling-api` has a public URL. A human IAM mistake (for example granting `allUsers`) or a stolen gateway identity token (valid for up to about an hour) would be usable from anywhere, where Option A would still block it at the network.

### Option C: No VPC at all (Option B + Cloud SQL public IP via the Cloud SQL Python Connector)
* **Pros:** Simplest. No subnet or egress configuration.
* **Cons:** The database has a public IP. IAM database login over public IP was not verified (M3 verified it only over private IP, and the current Cloud Run → Cloud SQL page shows password login in its connector sample).

## Decision Outcome

**Chosen option: Option B.**

* Both services keep Direct VPC egress (`PRIVATE_RANGES_ONLY`) on a `/26`+ subnet, used only for private-IP Cloud SQL. No `run.app` DNS zone; no Private Google Access dependency.
* `scheduling-api` runs with ingress `all`. Its invoker policy is **authoritative** in Terraform (`google_cloud_run_v2_service_iam_policy` or `_binding`, never `_member`) and grants `roles/run.invoker` to the gateway service account only.
* The gateway keeps sending a Google ID token in `Authorization: Bearer` with the `scheduling-api` URL as audience, and `scheduling-api` keeps verifying it (`TRUSTED_GATEWAY_SA_EMAIL`, `ID_TOKEN_AUDIENCE`).

### Compensating controls (M10 acceptance criteria)

1. A WIF check in `.github/workflows/nightly.yml` (`infra/scripts/check_invoker_policy.sh`; manual `workflow_dispatch` for now, a daily schedule in production) fails if `scheduling-api` has `invoker_iam_disabled=true`, if its `roles/run.invoker` binding contains any principal other than the gateway service account (including `allUsers` or `allAuthenticatedUsers`), or if any project-level or ancestor (folder/organization) IAM binding grants `run.routes.invoke` to any principal other than the gateway SA (and project Owner / Google-managed Cloud Run service agent).
2. **Least-privilege CI deploy role (M10 review fix B2):** Predefined `roles/run.developer` includes `run.routes.invoke` (verified via `gcloud iam roles describe roles/run.developer`), which would let `riverbend-ci-deploy` invoke `scheduling-api`. Instead of granting project-level `roles/run.developer`, Terraform defines a project custom role (`riverbendCloudRunDeployer`) containing only the Cloud Run deploy/read permissions M11 needs and explicitly omitting `run.routes.invoke` and `run.jobs.run`. Live smoke testing verifies a valid ID token for `riverbend-ci-deploy` receives `403` from Cloud Run before reaching `scheduling-api`.
3. No service-account keys: CI fails if `infra/terraform/` defines a `google_service_account_key`, and a log-based alert fires on any `CreateServiceAccountKey` audit entry. Who may hold key-admin or token-creator roles is kept to a minimum.
   * **Org Policy note (owner decision, 2026-11-28):** Enforcing the organization policy constraint `constraints/iam.disableServiceAccountKeyCreation` on the project is intentionally deferred for now; v1 relies on the CI `google_service_account_key` grep gate and the CRITICAL `CreateServiceAccountKey` Cloud Audit Log alert. Enforcing the org policy remains recommended before handling real patient data.
4. Live smoke tests: gateway → `scheduling-api` succeeds; a request without a token and requests with valid ID tokens for other service accounts (`riverbend-ci-evals`, `riverbend-ci-deploy`) are all refused with `403` and do not reach the container.

## Consequences

* **Positive:** Less M10 infrastructure and lower live-debugging risk. The access decision rests on identity, which is checked twice.
* **Negative:** One fewer layer of defence. The residual risks are the IAM-mistake and stolen-token cases above.
* **Compliance note:** HIPAA 164.312(a) and (e) ask for access control and transmission security, not private networking specifically. Treating this design as sufficient is an engineering judgement, to be confirmed with the hospital's security officer before real patient data.
* **Reversal:** Restoring internal ingress (Option A) or adding Private Service Connect is a Terraform-only change with no application changes. It is listed in `docs/ARCHITECTURE.md` (M11) as production hardening and is recommended before real patient data.
