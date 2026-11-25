#!/usr/bin/env python3
"""
keycloak_twingate_group_sync.py

One-way sync of Keycloak group membership into Twingate groups.

Twingate's Keycloak integration covers OIDC authentication only. It does not
provision users or groups (no SCIM). This script lets Keycloak stay the source
of truth for group membership anyway.

Each run:
  1. Reads top-level Keycloak groups whose name starts with GROUP_PREFIX (default "tg-").
  2. Reads each group's enabled members, keyed by email.
  3. Makes the Twingate MANUAL group with the same name match: creates it if it
     is missing, adds missing members, and removes members who are no longer in
     the Keycloak group.

It does NOT:
  - Create Twingate users. Keycloak users get a Twingate user the first time they
    sign in. Until then they are reported as "pending" and picked up on a later run.
  - Delete Twingate groups or users. Groups left behind are reported as orphans.
  - Assign Resources or Security Policies. Do that in the Admin Console or Terraform.

Dry run by default. Pass --apply to make changes.

Requires Python 3.9+ and the standard library only.

Reference implementation. Not an officially supported Twingate integration.
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger("kc-tg-sync")

# --- Tunables -----------------------------------------------------------------
HTTP_TIMEOUT = 60            # seconds per request
MAX_ATTEMPTS = 6             # per request, including the first try
RETRYABLE_STATUS = {502, 503, 504}  # retried for reads only; 429 is retried for everything
KC_PAGE_SIZE = 100           # Keycloak "max" per page
TG_PAGE_SIZE = 50            # Twingate "first" per page
TG_ID_BATCH = 100            # user IDs per groupCreate/groupUpdate call (conservative; no documented max)

REQUIRED_ENV = (
    "KEYCLOAK_URL",            # e.g. https://sso.example.com (add /auth for Keycloak < 17)
    "KEYCLOAK_REALM",
    "KEYCLOAK_CLIENT_ID",
    "KEYCLOAK_CLIENT_SECRET",
    "TWINGATE_NETWORK",        # labels before .twingate.com: "acme", or "acme.us1" for shard-based tenants
    "TWINGATE_API_KEY",        # Read & Write token
)


# --- HTTP plumbing -------------------------------------------------------------
class SyncError(Exception):
    """A failure the run should report."""


class HttpError(SyncError):
    def __init__(self, what: str, code: int, detail: str):
        super().__init__(f"{what}: HTTP {code}: {detail}")
        self.code = code


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    value = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return max(float(value), 1.0) if value else None
    except ValueError:  # HTTP-date form; fall back to exponential backoff
        return None


def _request(build, *, idempotent: bool, what: str):
    """Send a request built by `build()` and return parsed JSON.

    HTTP 429 is always retried, honouring Retry-After: the request was rejected
    before it was processed, so this is safe even for mutations. 502/503/504 and
    network errors are retried only for idempotent calls (reads).
    """
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(build(), timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            retry = exc.code == 429 or (idempotent and exc.code in RETRYABLE_STATUS)
            if not retry or attempt == MAX_ATTEMPTS:
                detail = exc.read().decode("utf-8", "replace")[:300]
                raise HttpError(what, exc.code, detail) from None
            delay = _retry_after(exc) or min(2 ** attempt, 60)
        except OSError as exc:  # URLError, timeouts, connection resets
            if not idempotent or attempt == MAX_ATTEMPTS:
                raise SyncError(f"{what}: {getattr(exc, 'reason', exc)}") from None
            delay = min(2 ** attempt, 60)
        log.warning("%s: transient failure, retry %d/%d in %.0fs",
                    what, attempt, MAX_ATTEMPTS - 1, delay)
        time.sleep(delay)
    raise SyncError(f"{what}: retries exhausted")  # unreachable; keeps linters happy


def _chunks(items: list, size: int | None = None) -> list[list]:
    size = size or TG_ID_BATCH
    return [items[i:i + size] for i in range(0, len(items), size)]


# --- Keycloak (Admin REST API, read-only) --------------------------------------
class KeycloakClient:
    """Reads groups and members with a client-credentials service account.

    The client's service account needs the realm-management role `view-users`,
    which covers listing groups and reading group members.
    """

    def __init__(self, base_url: str, realm: str, client_id: str, client_secret: str):
        self.base = base_url.rstrip("/")
        self.realm = urllib.parse.quote(realm, safe="")
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None

    def _fetch_token(self) -> None:
        url = f"{self.base}/realms/{self.realm}/protocol/openid-connect/token"
        form = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }).encode()
        payload = _request(
            lambda: urllib.request.Request(
                url, data=form, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"}),
            idempotent=True, what="Keycloak token")
        self._token = payload["access_token"]

    def _get(self, path: str, params: dict) -> list:
        url = f"{self.base}/admin/realms/{self.realm}{path}?{urllib.parse.urlencode(params)}"
        for already_refreshed in (False, True):
            if self._token is None:
                self._fetch_token()
            try:
                return _request(
                    lambda: urllib.request.Request(url, headers={
                        "Authorization": f"Bearer {self._token}",
                        "Accept": "application/json"}),
                    idempotent=True, what=f"Keycloak GET {path}")
            except HttpError as exc:
                # Service-account tokens are short-lived (5 min by default). Refresh once.
                if exc.code == 401 and not already_refreshed:
                    self._token = None
                    continue
                raise
        raise SyncError(f"Keycloak GET {path}: unauthorized after token refresh")

    def _paged(self, path: str, params: dict | None = None):
        first = 0
        while True:
            page = self._get(path, {**(params or {}), "first": first, "max": KC_PAGE_SIZE})
            yield from page
            if len(page) < KC_PAGE_SIZE:
                return
            first += KC_PAGE_SIZE

    def groups_with_prefix(self, prefix: str) -> list[dict]:
        """Top-level groups only. Subgroups are not synced (see README)."""
        return [g for g in self._paged("/groups", {"briefRepresentation": "true"})
                if g.get("name", "").startswith(prefix)]

    def member_emails(self, group_id: str) -> tuple[set[str], list[str]]:
        """Return (lower-cased emails of enabled direct members, skipped members)."""
        emails: set[str] = set()
        skipped: list[str] = []
        path = f"/groups/{urllib.parse.quote(group_id, safe='')}/members"
        for user in self._paged(path, {"briefRepresentation": "true"}):
            email = (user.get("email") or "").strip().lower()
            if not user.get("enabled", True):
                skipped.append(f"{user.get('username')} (disabled in Keycloak)")
            elif not email:
                skipped.append(f"{user.get('username')} (no email in Keycloak)")
            else:
                emails.add(email)
        return emails, skipped


# --- Twingate (GraphQL Admin API) ----------------------------------------------
GROUPS_QUERY = """
query SyncGroups($after: String, $first: Int!, $prefix: String!) {
  groups(after: $after, first: $first,
         filter: {name: {startsWith: $prefix}, type: {in: [MANUAL]}}) {
    pageInfo { hasNextPage endCursor }
    edges { node {
      id
      name
      users(first: $first) {
        pageInfo { hasNextPage endCursor }
        edges { node { id email } }
      }
    } }
  }
}"""

GROUP_USERS_QUERY = """
query GroupUsers($id: ID!, $after: String, $first: Int!) {
  group(id: $id) {
    users(after: $after, first: $first) {
      pageInfo { hasNextPage endCursor }
      edges { node { id email } }
    }
  }
}"""

USERS_QUERY = """
query Users($after: String, $first: Int!) {
  users(after: $after, first: $first) {
    pageInfo { hasNextPage endCursor }
    edges { node { id email } }
  }
}"""

CREATE_GROUP = """
mutation CreateGroup($name: String!, $userIds: [ID]) {
  groupCreate(name: $name, userIds: $userIds) { ok error entity { id } }
}"""

UPDATE_MEMBERS = """
mutation UpdateMembers($id: ID!, $added: [ID], $removed: [ID]) {
  groupUpdate(id: $id, addedUserIds: $added, removedUserIds: $removed) { ok error }
}"""


def _member_key(node: dict) -> str:
    email = (node.get("email") or "").strip().lower()
    # A member with no email can never match Keycloak, so it is treated as "not in Keycloak".
    return email or f"(no email) {node['id']}"


class TwingateClient:
    def __init__(self, url: str, api_key: str):
        self.url = url
        self.api_key = api_key

    def gql(self, query: str, variables: dict | None = None, *, mutation: bool = False) -> dict:
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        payload = _request(
            lambda: urllib.request.Request(self.url, data=body, method="POST", headers={
                "X-API-KEY": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json"}),
            idempotent=not mutation, what="Twingate API")
        if payload.get("errors"):
            raise SyncError(f"Twingate API errors: {payload['errors']}")
        return payload["data"]

    def _mutate(self, query: str, variables: dict, op: str) -> dict:
        result = self.gql(query, variables, mutation=True)[op]
        if not result["ok"]:  # HTTP 200 with ok=false is a real failure
            raise SyncError(f"{op} failed: {result.get('error')}")
        return result

    def _paginate(self, query: str, extract, variables: dict, after: str | None = None):
        while True:
            conn = extract(self.gql(query, {**variables, "after": after, "first": TG_PAGE_SIZE}))
            for edge in conn["edges"]:
                yield edge["node"]
            if not conn["pageInfo"]["hasNextPage"]:
                return
            after = conn["pageInfo"]["endCursor"]

    def managed_groups(self, prefix: str) -> dict[str, list[dict]]:
        """MANUAL groups whose name starts with prefix: name -> [{id, members: {email: user_id}}]."""
        groups: dict[str, list[dict]] = {}
        for node in self._paginate(GROUPS_QUERY, lambda d: d["groups"], {"prefix": prefix}):
            if not node["name"].startswith(prefix):
                continue
            users = node["users"]
            members = {_member_key(e["node"]): e["node"]["id"] for e in users["edges"]}
            if users["pageInfo"]["hasNextPage"]:  # nested connections page independently
                for user in self._paginate(GROUP_USERS_QUERY, lambda d: d["group"]["users"],
                                           {"id": node["id"]}, users["pageInfo"]["endCursor"]):
                    members[_member_key(user)] = user["id"]
            groups.setdefault(node["name"], []).append({"id": node["id"], "members": members})
        return groups

    def user_ids_by_email(self) -> dict[str, str]:
        return {(u["email"] or "").strip().lower(): u["id"]
                for u in self._paginate(USERS_QUERY, lambda d: d["users"], {})
                if u.get("email")}

    def create_group(self, name: str, user_ids: list[str]) -> str:
        first, rest = user_ids[:TG_ID_BATCH], user_ids[TG_ID_BATCH:]
        result = self._mutate(CREATE_GROUP, {"name": name, "userIds": first}, "groupCreate")
        group_id = result["entity"]["id"]
        if rest:
            self.update_members(group_id, rest, [])
        return group_id

    def update_members(self, group_id: str, add: list[str], remove: list[str]) -> None:
        # Adds and removes share a call where possible to save write quota (20/min).
        for added, removed in itertools.zip_longest(_chunks(add), _chunks(remove)):
            self._mutate(UPDATE_MEMBERS, {"id": group_id, "added": added, "removed": removed},
                         "groupUpdate")


# --- Plan and apply ------------------------------------------------------------
@dataclass
class GroupPlan:
    name: str
    group_id: str | None = None                          # None means "create"
    add: dict[str, str] = field(default_factory=dict)     # email -> Twingate user ID
    remove: dict[str, str] = field(default_factory=dict)  # email -> Twingate user ID
    pending: list[str] = field(default_factory=list)      # in Keycloak, no Twingate user yet
    skipped: list[str] = field(default_factory=list)      # Keycloak members that can't be matched


def build_plan(kc: KeycloakClient, tg: TwingateClient, prefix: str):
    """Read both sides and work out the changes. Makes no changes."""
    errors: list[str] = []
    kc_groups = sorted(kc.groups_with_prefix(prefix), key=lambda g: g["name"])
    tg_groups = tg.managed_groups(prefix)
    directory: dict[str, str] | None = None  # loaded only if someone needs adding
    plans: list[GroupPlan] = []

    for group in kc_groups:
        name = group["name"]
        matches = tg_groups.get(name, [])
        if len(matches) > 1:
            errors.append(f"{name}: {len(matches)} Twingate MANUAL groups have this name. "
                          "Skipped. Rename or delete the duplicates.")
            continue

        desired, skipped = kc.member_emails(group["id"])
        current = matches[0]["members"] if matches else {}
        plan = GroupPlan(name=name, group_id=matches[0]["id"] if matches else None,
                         skipped=skipped)

        missing = sorted(desired - current.keys())
        if missing and directory is None:
            directory = tg.user_ids_by_email()
        for email in missing:
            if email in directory:
                plan.add[email] = directory[email]
            else:
                plan.pending.append(email)
        for key in sorted(current.keys() - desired):
            plan.remove[key] = current[key]
        plans.append(plan)

    kc_names = {g["name"] for g in kc_groups}
    orphans = sorted(name for name in tg_groups if name not in kc_names)
    return plans, orphans, errors


def apply_plans(tg: TwingateClient, plans: list[GroupPlan], max_removals: int) -> list[str]:
    errors: list[str] = []
    total_removals = sum(len(p.remove) for p in plans)
    removals_allowed = max_removals == 0 or total_removals <= max_removals
    if not removals_allowed:
        errors.append(f"{total_removals} removals planned, above --max-removals {max_removals}. "
                      "Skipped every removal and applied adds only. Check the plan, then rerun "
                      "with a higher limit.")

    for plan in plans:
        add = list(plan.add.values())
        remove = list(plan.remove.values()) if removals_allowed else []
        try:
            if plan.group_id is None:
                plan.group_id = tg.create_group(plan.name, add)
                log.info("created %s with %d member(s)", plan.name, len(add))
            elif add or remove:
                tg.update_members(plan.group_id, add, remove)
                log.info("updated %s: +%d -%d", plan.name, len(add), len(remove))
        except SyncError as exc:  # keep going; one bad group shouldn't block the rest
            errors.append(f"{plan.name}: {exc}")
    return errors


def log_plan(plans: list[GroupPlan], orphans: list[str]) -> None:
    for p in plans:
        action = "CREATE" if p.group_id is None else ("UPDATE" if p.add or p.remove else "OK")
        log.info("%-6s %s  add=%d remove=%d pending=%d skipped=%d",
                 action, p.name, len(p.add), len(p.remove), len(p.pending), len(p.skipped))
        for email in p.add:
            log.info("    + %s", email)
        for email in p.remove:
            log.info("    - %s", email)
        for email in p.pending:
            log.debug("    ~ %s (no Twingate user yet; added after first sign-in)", email)
        for reason in p.skipped:
            log.debug("    ! %s", reason)
    for name in orphans:
        log.warning("ORPHAN %s is in Twingate but not in Keycloak. Left unchanged.", name)


# --- Entry point ---------------------------------------------------------------
def _tenant_url(network: str) -> str:
    host = network.strip().removeprefix("https://").split("/")[0]
    host = host if host.endswith(".twingate.com") else f"{host}.twingate.com"
    return f"https://{host}/api/graphql/"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="One-way sync of Keycloak group membership into Twingate groups.")
    parser.add_argument("--apply", action="store_true",
                        help="Make changes. Without this flag the script only logs the plan.")
    parser.add_argument("--prefix", default=os.environ.get("GROUP_PREFIX", "tg-"),
                        help="Only Keycloak groups starting with this are synced (default: tg-).")
    parser.add_argument("--max-removals", type=int,
                        default=int(os.environ.get("MAX_REMOVALS", "50")),
                        help="Skip all removals if a run plans more than this. 0 = no limit.")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Also log pending and skipped users.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    if not args.prefix.strip():
        log.error("--prefix must not be empty: the script would take over every MANUAL group.")
        return 2
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        log.error("missing environment variables: %s", ", ".join(missing))
        return 2

    kc = KeycloakClient(os.environ["KEYCLOAK_URL"], os.environ["KEYCLOAK_REALM"],
                        os.environ["KEYCLOAK_CLIENT_ID"], os.environ["KEYCLOAK_CLIENT_SECRET"])
    tg = TwingateClient(_tenant_url(os.environ["TWINGATE_NETWORK"]), os.environ["TWINGATE_API_KEY"])

    try:
        plans, orphans, errors = build_plan(kc, tg, args.prefix)
    except SyncError as exc:
        log.error("planning failed, no changes made: %s", exc)
        return 1

    log_plan(plans, orphans)
    if args.apply:
        errors += apply_plans(tg, plans, args.max_removals)
    else:
        log.info("dry run: no changes made. Rerun with --apply to apply this plan.")

    for message in errors:
        log.error(message)
    log.info("done: %d group(s), %d add(s), %d removal(s), %d pending, %d orphan(s), %d error(s)",
             len(plans), sum(len(p.add) for p in plans), sum(len(p.remove) for p in plans),
             sum(len(p.pending) for p in plans), len(orphans), len(errors))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
