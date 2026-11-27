# ADR-010: Protect `scheduling-api` with Cloud Run IAM Instead of Internal-Only Ingress

* **Status:** Accepted (approved by project owner, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/PLAN.md` §2, §3.5, §3.7, §6, §7, §14 (revision 5), `docs/MILESTONES.md` M10, `docs/API.md` (gateway authentication)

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

1. A nightly WIF check fails if the invoker policy contains any principal other than the gateway service account, including `allUsers` or `allAuthenticatedUsers`.
2. No service-account keys: CI fails if `infra/terraform/` defines a `google_service_account_key`, and a log-based alert fires on any `CreateServiceAccountKey` audit entry. (The project has no GCP Organization, so the org policy that blocks key creation is unavailable.) Who may hold key-admin or token-creator roles is kept to a minimum.
3. Live smoke tests: gateway → `scheduling-api` succeeds; a request without a token and a request with a valid token for another service account are both refused with `403` and do not reach the container.

## Consequences

* **Positive:** Less M10 infrastructure and lower live-debugging risk. The access decision rests on identity, which is checked twice.
* **Negative:** One fewer layer of defence. The residual risks are the IAM-mistake and stolen-token cases above.
* **Compliance note:** HIPAA 164.312(a) and (e) ask for access control and transmission security, not private networking specifically. Treating this design as sufficient is an engineering judgement, to be confirmed with the hospital's security officer before real patient data.
* **Reversal:** Restoring internal ingress (Option A) or adding Private Service Connect is a Terraform-only change with no application changes. It is listed in `docs/ARCHITECTURE.md` (M11) as production hardening and is recommended before real patient data.
