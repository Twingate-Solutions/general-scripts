#!/bin/bash
# Runs the Twingate Client in a Cursor cloud agent, with the Client's own connections to Twingate
# sent through a customer-hosted proxy. See README.md.
# Needs TWINGATE_SERVICE_KEY, TWINGATE_PROXY_HOST, TWINGATE_PROXY_USER and TWINGATE_PROXY_PASSWORD.
set -e
exec >> /tmp/twingate-relay.log 2>&1
IP=$(hostname -I | awk '{print $1}')

# stunnel: TLS to the proxy.
cat > /tmp/stunnel.conf <<EOF
[proxy]
client = yes
accept = 127.0.0.1:15002
connect = $TWINGATE_PROXY_HOST:443
verifyChain = yes
CAfile = /etc/ssl/certs/ca-certificates.crt
checkHost = $TWINGATE_PROXY_HOST
EOF
stunnel /tmp/stunnel.conf

# redsocks: sends the Client's connections to the proxy.
cat > /tmp/redsocks.conf <<EOF
base { daemon = on; redirector = iptables; }
redsocks { local_ip = $IP; local_port = 15001; ip = 127.0.0.1; port = 15002; type = http-connect; login = "$TWINGATE_PROXY_USER"; password = "$TWINGATE_PROXY_PASSWORD"; }
EOF
redsocks -c /tmp/redsocks.conf

# nft: the Client's traffic to public addresses goes to redsocks.
sudo groupadd -f tgrelay
sudo nft -f - <<EOF
table ip tgrelay {
  chain out {
    type nat hook output priority -100;
    meta skgid tgrelay ip protocol tcp ip daddr != { 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } dnat to $IP:15001
  }
}
EOF

# Twingate Client.
printf '%s' "$TWINGATE_SERVICE_KEY" | sudo twingate setup --headless -
sudo setpriv --regid tgrelay --clear-groups twingate service-start
