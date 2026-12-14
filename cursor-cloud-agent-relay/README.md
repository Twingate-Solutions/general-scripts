# Twingate in Cursor cloud agents with a network allowlist

This setup lets you run the Twingate Client in a Cursor cloud agent when Cursor's network allowlist is enabled. It sends the Client's own connections to Twingate through a proxy that you host.

## Background

When Cursor's network allowlist is enabled, its firewall routes each TLS connection by its hostname (SNI) rather than by the address it was sent to. That breaks connections to Twingate's Relays, which all share one hostname. The Twingate Client can still sign in, but Cursor sends the Client's Relay connections to the wrong place, so the agent can't reach your Resources.

## How it works

With this setup, the Client still runs in the agent, but it sends its own connections to Twingate through a small proxy that you host. Cursor's firewall then only sees connections to your proxy's hostname, and the proxy passes each one on to the Twingate server the Client asked for.

```
Agent → Twingate Client → (Cursor firewall) → your proxy → Twingate Relay → Connector → your Resources
```

The rest of the agent's traffic goes out as it does today.

## 1. Proxy

Set up a forward proxy on a VM with a public DNS name (for example, `proxy.example.com`). It needs to:

- Accept TLS on port 443 with a valid certificate for that name.
- Require a username and password (basic auth). Keep the password secret.
- Allow only `CONNECT` requests, only to TCP ports 443 and 30000-31000, and never to private addresses (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `127.0.0.0/8` and `169.254.0.0/16`, which includes the cloud metadata server).

We also recommend allowing a `CONNECT` tunnel only if the hostname in its TLS handshake (SNI) is under `twingate.com`, `pubnub.com`, `pubnubapi.com`, or `pndsn.com`, so the proxy can't be used as a general-purpose proxy.

Then set these firewall rules on the VM:

- **Inbound:** TCP 443 only from Cursor's cloud agent IPs (`cloudAgents` in https://cursor.com/docs/ips.json). You'll need to update the rule when that list changes. Since the file is JSON, a daily job can rewrite the rule from it.
- **Outbound:** TCP 443 and 30000-31000 to public addresses only.

We've tested this with Squid behind stunnel. If you'd like our configuration, we can share it.

## 2. Twingate

Create a Service Account with access to the Resources the agents need, and generate a Service Key.

## 3. Cursor

### Secrets

Add these secrets for the repository:

| Name | Value |
|---|---|
| `TWINGATE_SERVICE_KEY` | The Service Key JSON |
| `TWINGATE_PROXY_HOST` | `proxy.example.com` |
| `TWINGATE_PROXY_USER` | The proxy username |
| `TWINGATE_PROXY_PASSWORD` | The proxy password |

### Setup script

Copy [`twingate-relay.sh`](twingate-relay.sh) to `.cursor/twingate-relay.sh` on the repository's default branch. When an agent starts, the script:

- Starts stunnel and redsocks, which send connections to your proxy over TLS with the proxy username and password.
- Adds an nft rule that sends TCP connections from the `tgrelay` group to public addresses through redsocks.
- Sets up the Twingate Client with your Service Key and starts it in the `tgrelay` group, so the rule applies only to the Client and the agent's other traffic isn't affected.

The script writes its output to `/tmp/twingate-relay.log`.

### environment.json

If you don't have `.cursor/environment.json` yet, copy [`environment.json`](environment.json) from this folder to `.cursor/environment.json` on the default branch, and replace `proxy.example.com` with your proxy's hostname. If you already have the file, add these to it:

- **`install`:** append `&& curl -fsSL https://binaries.twingate.com/client/linux/install.sh | sudo bash && sudo apt-get update && sudo apt-get install -y nftables redsocks stunnel4`.
- **`start`:** add `bash .cursor/twingate-relay.sh &&` at the beginning, so it runs before anything that needs your Resources.
- **`egressAllowlist`:** add `proxy.example.com`, `binaries.twingate.com`, `packages.twingate.com`, `s3.amazonaws.com`, and `*.ubuntu.com`.

### Network allowlist

Also add `proxy.example.com` to the network allowlist in Cursor's dashboard. In our testing, Builds (when Cursor runs `install`) used `egressAllowlist`, but running agents used the dashboard's allowlist.

New agents should connect to Twingate within a few seconds of starting. They can then reach your Resources the way a laptop can, including over SSH, Git over SSH, and database connections.
