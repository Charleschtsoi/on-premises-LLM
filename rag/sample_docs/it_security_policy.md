# Internal IT Security Policy (Sample)

**Document ID:** POL-IT-01  
**Effective Date:** 2026-01-01  
**Owner:** Security Lead

## 1. Local AI & Data Handling
- Confidential office documents, client records, and internal source code must only be processed on the on-premises LLM service.
- Do not paste internal documents into public cloud AI tools.
- All audit logs must store operational metadata only (user, timestamp, model, status) and never record prompt or response bodies.

## 2. Credentials & API Keys
- Internal API keys expire every **90 days** and must be rotated before expiry.
- Secrets and `.env` files must never be committed to Git repositories.
- Any exception to key rotation or network policy requires written approval from the **Security Lead**.

## 3. Network Access
- The on-premises LLM service is restricted to the office LAN and approved VPN subnets over HTTPS (port 443).
- Direct exposure of backend inference or database ports to the public internet is prohibited.
