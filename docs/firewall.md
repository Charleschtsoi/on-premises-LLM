# Linux Host Firewall Guide (Office LAN / Wi-Fi)

This stack is designed for a private office LAN or VPN and **must never be exposed to the public internet**.

## Why Port Binding Matters with Docker + UFW

On Linux, Docker writes directly to `iptables` (`DOCKER-USER` / `DOCKER` chains) when a container publishes a port on `0.0.0.0`, which **bypasses standard UFW `INPUT` rules**.

This stack mitigates that in two ways:
1. `ollama`, `litellm`, and `open-webui` publish **zero** host ports—they communicate only over the private `llm_internal` Docker bridge network.
2. Only `caddy` publishes port `${HTTPS_PORT:-443}`, bound explicitly to `${BIND_IP:-127.0.0.1}`.

## Recommended UFW Baseline (Ubuntu / Debian)

Replace `<OFFICE_LAN_CIDR>` (for example, `192.168.1.0/24`) and `<ADMIN_IP>` with your actual local subnet/host addresses before running:

```bash
# 1. Default deny inbound, allow outbound
sudo ufw default deny incoming
sudo ufw default allow outgoing

# 2. Allow SSH only from admin workstations
sudo ufw allow from <ADMIN_IP> to any port 22 proto tcp comment 'SSH admin'

# 3. Allow HTTPS to Caddy only from the office LAN / Wi-Fi subnet
sudo ufw allow from <OFFICE_LAN_CIDR> to any port 443 proto tcp comment 'Local LLM HTTPS'

# 4. Enable UFW and verify
sudo ufw enable
sudo ufw status verbose
```

## Restricting Docker Ingress via `DOCKER-USER`

If you bind `BIND_IP` to a non-loopback LAN address on a multi-homed host, also enforce the LAN allowlist in the `DOCKER-USER` chain (which Docker preserves across restarts) so non-LAN interfaces cannot reach published container ports:

```bash
# Example: allow only <OFFICE_LAN_CIDR> on interface <LAN_IF> to reach port 443
sudo iptables -I DOCKER-USER -i <LAN_IF> -p tcp --dport 443 ! -s <OFFICE_LAN_CIDR> -j DROP
```

## Trusting Caddy's Local Internal CA on Office Devices

Caddy's `tls internal` directive generates a local Root CA inside the `caddy_data` volume. To remove browser self-signed certificate warnings on office laptops without using public internet certificates:

```bash
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-local-root.crt
```

Distribute `caddy-local-root.crt` (public cert only—never the private key) to your team's devices or import it into your OS/browser trust store. For an existing internal enterprise CA, mount your issued certificate and key into Caddy and replace `tls internal` in `caddy/Caddyfile`.
