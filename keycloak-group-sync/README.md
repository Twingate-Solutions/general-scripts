# Keycloak → Twingate group sync

One-way sync of Keycloak group membership into Twingate groups, for tenants that sign in with Keycloak.

Twingate's Keycloak integration handles sign-in (OIDC) only. It doesn't provision users or groups. This script keeps Keycloak as the source of truth for group membership: you manage `tg-*` groups in Keycloak, and the matching Twingate groups follow.

> **Support status:** a reference implementation, not an officially supported Twingate integration. Review it, test it in dry-run mode, and own it like any other internal job.

```
Keycloak (source of truth)                         Twingate
┌──────────────────────────┐   every N minutes   ┌──────────────────────────────┐
│ tg-engineering           │   ───────────────►  │ tg-engineering (MANUAL group)│
│ tg-finance               │   read-only Admin   │ tg-finance     (MANUAL group)│
│ other groups (ignored)   │   REST + GraphQL    │ Resources/policies: set by   │
└──────────────────────────┘                     │ admins or Terraform          │
                                                 └──────────────────────────────┘
```

## What it does each run

1. Lists **top-level** Keycloak groups whose name starts with the prefix (default `tg-`).
2. Reads each group's **enabled** members and matches them by email, ignoring case.
3. For the Twingate **MANUAL** group with the same name:
   - creates the group if it's missing
   - adds Keycloak members who already have a Twingate user
   - removes members who are no longer in the Keycloak group

It **does not**:

- **Create Twingate users.** A Keycloak user gets a Twingate user the first time they sign in. Until then they show as `pending`, and the next run after their first sign-in adds them.
- **Delete groups or users.** A Twingate `tg-*` group with no Keycloak match is logged as an `ORPHAN` and left alone.
- **Assign Resources or Security Policies.** Do that in the Admin Console or with Terraform.

Changes are only made with `--apply`. Without it, the script logs the plan and stops.

## Setup

### 1. Keycloak: a read-only service client

In the realm that Twingate signs in against:

1. **Clients → Create client.** Choose OpenID Connect and name it something like `twingate-group-sync`.
2. Turn **Client authentication** On and **Service accounts roles** On. Turn **Standard flow** and **Direct access grants** Off.
3. In **Service accounts roles → Assign role**, filter by clients and add **`realm-management` → `view-users`**. That one role covers listing groups and reading members.
4. Copy the client secret from **Credentials**.

### 2. Twingate: an API token

1. In the Admin Console, go to **Settings → API → Generate Token**.
2. Choose the **Read & Write** permission level. Don't use Provision.
3. Restrict **allowed IP ranges** to wherever the job runs.
4. Set an expiry and put rotation on the calendar.

### 3. Naming convention

Create the groups you want in Twingate in Keycloak with the prefix, for example `tg-engineering`. Then assign Twingate Resources to the Twingate group with the same name.

## Configuration

| Variable | Required | Example | Notes |
|---|---|---|---|
| `KEYCLOAK_URL` | yes | `https://sso.example.com` | Add `/auth` for Keycloak < 17 (WildFly) |
| `KEYCLOAK_REALM` | yes | `corp` | |
| `KEYCLOAK_CLIENT_ID` | yes | `twingate-group-sync` | |
| `KEYCLOAK_CLIENT_SECRET` | yes | | Keep it in a secret store |
| `TWINGATE_NETWORK` | yes | `acme` or `acme.us1` | Everything before `.twingate.com` in the Admin Console URL. Shard-based tenants need both labels (`acme.us1`) |
| `TWINGATE_API_KEY` | yes | | Read & Write token |
| `GROUP_PREFIX` | no | `tg-` | Same as `--prefix` |
| `MAX_REMOVALS` | no | `50` | Same as `--max-removals` |

## Run it

Python 3.9+ with the standard library only; no `pip install` needed.

```bash
# 1. See what it would do (no changes)
python3 keycloak_twingate_group_sync.py -v

# 2. Apply
python3 keycloak_twingate_group_sync.py --apply
```

Sample output:

```
INFO UPDATE tg-engineering  add=1 remove=1 pending=2 skipped=0
INFO     + bob@example.com
INFO     - mallory@example.com
INFO CREATE tg-finance  add=3 remove=0 pending=0 skipped=0
WARNING ORPHAN tg-old is in Twingate but not in Keycloak. Left unchanged.
INFO done: 2 group(s), 4 add(s), 1 removal(s), 2 pending, 1 orphan(s), 0 error(s)
```

Exit codes: `0` success, `1` one or more errors (details logged), `2` bad configuration.

## Schedule it

Every 15–60 minutes is plenty. How often you run it sets how quickly group changes, including removals, reach Twingate.

**cron**

```cron
*/15 * * * * . /etc/kc-tg-sync.env && /usr/bin/python3 /opt/kc-tg-sync/keycloak_twingate_group_sync.py --apply >> /var/log/kc-tg-sync.log 2>&1
```

**Kubernetes CronJob**

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: kc-tg-group-sync
spec:
  schedule: "*/15 * * * *"
  concurrencyPolicy: Forbid          # never let two runs overlap
  jobTemplate:
    spec:
      backoffLimit: 0
      template:
        spec:
          restartPolicy: Never
          containers:
            - name: sync
              image: python:3.12-slim
              command: ["python3", "/app/keycloak_twingate_group_sync.py", "--apply"]
              envFrom:
                - secretRef: { name: kc-tg-sync }      # the six required variables
              volumeMounts:
                - { name: app, mountPath: /app }
          volumes:
            - name: app
              configMap: { name: kc-tg-sync-script }   # kubectl create configmap kc-tg-sync-script --from-file=keycloak_twingate_group_sync.py
```

## Behaviour and gotchas

- **The script owns every MANUAL Twingate group whose name starts with the prefix.** If an admin adds someone to one of those groups by hand, the next run removes them. This mirrors how IdP-synced groups behave. Groups without the prefix, SYNCED groups, and the System groups are never touched.
- **Never use an empty or very broad prefix.** The script refuses an empty one.
- **Users must sign in once before they can be placed in a group.** That's how the Keycloak integration creates users. Tell new users to sign in to the Twingate Client on day one. The next run then grants their group access.
- **Only top-level groups.** Keycloak subgroups aren't synced, and a group's members are its direct members only. To sync a nested team, give it its own top-level `tg-` group.
- **Renaming a Keycloak group creates a new Twingate group.** The old one becomes an orphan and keeps its Resource assignments. Re-point Resources to the new group, or rename the group in Twingate first.
- **Offboarding:** a user who is disabled in or removed from Keycloak is removed from the synced groups. That removes access granted through those groups, but not access granted through other groups such as Everyone. Their Twingate user is **not** deleted, so it still counts toward seats. Delete it in the Admin Console or with the `userDelete` API mutation as part of your offboarding runbook. Disabling the user in Keycloak also blocks new sign-ins.
- **Removal safety cap:** if one run plans more than `--max-removals` removals (default 50), the script skips **all** removals, still applies the adds, and exits `1`. This guards against a Keycloak outage or a permissions mistake emptying your groups. Review the dry run, then rerun with a higher limit (or `0` for no limit).
- **Duplicate group names:** if two MANUAL Twingate groups share a synced name, that group is skipped with an error until you fix the duplicates.
- **Rate limits:** the Twingate API allows 60 reads and 20 writes per minute per account. Each run uses about one read per 50 users per group. It also reads the full user list, at one read per 50 users, but only when someone needs adding. Writes are one per changed group, plus one per extra 100 users. HTTP 429 is retried automatically using `Retry-After`.
- **Batch size:** groups are updated 100 user IDs per call. That's a conservative choice, not a documented limit; adjust `TG_ID_BATCH` if needed.
- **Logs contain email addresses.** Treat them accordingly.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `Keycloak token: HTTP 401` | Wrong client ID or secret, or **Client authentication** is off | Check the client's **Credentials** tab and settings |
| `Keycloak GET /groups: HTTP 403` | The service account is missing `view-users` | Assign `realm-management` → `view-users` under **Service accounts roles** |
| `Keycloak ...: HTTP 404` | Wrong realm, or Keycloak < 17 without `/auth` in `KEYCLOAK_URL` | Fix `KEYCLOAK_REALM`, or append `/auth` |
| `Twingate API: HTTP 401` | Bad or expired token, or the job's IP address isn't in the token's allowed ranges | Regenerate the token or update its allowed IP ranges |
| A Keycloak group never appears in the plan | Not top-level, or the prefix doesn't match (it's case-sensitive) | Move it to the top level, or fix the name or prefix |
| A user stays `pending` | They haven't signed in to Twingate yet, or their Twingate email differs from their Keycloak email | Have them sign in once; check both emails with `-v` |
| Exit `1` with "removals planned, above --max-removals" | More removals than the cap in one run | Review the dry run, then rerun with a higher `--max-removals` |
| "Twingate MANUAL groups have this name" | Two Twingate groups share a synced name | Rename or delete the duplicate in the Admin Console |

## Testing done

The script was run against mock Keycloak and Twingate servers covering:

- dry run vs apply
- pagination on every list, including group members
- 429 retry
- Keycloak token expiry and refresh
- case-insensitive email matching
- disabled and no-email Keycloak users
- users who haven't signed in yet
- orphan groups, and SYNCED and System groups left untouched
- duplicate group names
- `ok: false` mutation errors
- the removal cap
- a second run making no changes

All GraphQL operations validate against the Twingate Admin API schema (2026-11 snapshot). Do a dry run against your own tenant before the first `--apply`.

## References

- Twingate API overview, tokens and rate limits: https://www.twingate.com/docs/api-overview
- Twingate API schema: https://www.twingate.com/docs/api
- Twingate Keycloak integration: https://www.twingate.com/docs/keycloak-configuration
- Keycloak Admin REST API: https://www.keycloak.org/docs-api/latest/rest-api/index.html
