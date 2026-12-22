# On-Premises LLM Service

A self-hosted, on-premises LLM platform for a small team (~20 users, ~5 concurrent requests) providing **browser chat**, **document RAG**, and an **OpenAI-compatible API** over office LAN / Wi-Fi.

> **Privacy rule:** Prompts, uploaded documents, embeddings, chat history, and logs stay strictly on our own machine. Zero prompts, files, or telemetry are sent to external cloud APIs, and logs store operational metadata only (never prompt/response text).

**Contents:** [Why This Stack?](#why-this-stack) · [Architecture & Repo Map](#architecture--repository-layout) · [Quickstart](#quickstart-run-in-3-minutes) · [Integrate Your App](#integrate-your-app) · [Eval & Local RAG Tools](#test--verify-eval--sample-office-rag) · [Roadmap & Deep-Dive Docs](#roadmap--deep-dive-docs)

---

## Why This Stack?

Every component was chosen to keep operations simple on **one Linux host** while giving internal apps a stable API that survives the Stage 1 (CPU) → Stage 2 (GPU) upgrade without client changes:

| Component | Chosen Tool | Why We Chose It | When to Swap / Add Alternatives |
| --- | --- | --- | --- |
| **HTTPS Edge & Firewall** | **Caddy** + **Linux UFW** | Automatic local HTTPS (`tls internal`), security headers, and `X-Correlation-ID` in ~20 lines. Only Caddy publishes port `443`, preventing Docker from bypassing UFW. | Use **Nginx/HAProxy** if standardized internally; add **WireGuard/Headscale** for off-office VPN. |
| **Browser UI & Team RAG** | **Open WebUI** | Built-in login, `Pending` approval queue, RBAC/Groups for private RAG Knowledge Bases, and metadata-only audit logging (`AUDIT_LOG_LEVEL=METADATA`). | Consider **Dify** if non-developers need visual workflow builders; **LibreChat** as a chat-focused alternative. |
| **API Gateway & Governance** | **LiteLLM Proxy** | Single OpenAI-compatible `/v1` endpoint with stable aliases (`local-chat`, `local-embed`), `store_prompts_in_spend_logs: false`, and Stage 2 per-user keys, rate limits, and local **Microsoft Presidio** PII masking. | Add **NeMo Guardrails / Llama Guard 4** only for untrusted users or autonomous agent tool calls. |
| **Inference & Embeddings** | **Ollama** (Stage 1 CPU) → **vLLM** (Stage 2 GPU) | Ollama (`OLLAMA_NO_CLOUD=1`) runs quantized pilot models cleanly on CPU/Apple Silicon now; **vLLM** unlocks 14B @ 128k context with FP8 KV cache, continuous batching, and Prometheus `/metrics` once GPU arrives. | Use **SGLang** if your target model benchmarks faster there; pick **`bge-m3`** over `nomic-embed-text` for mixed English/Chinese docs. |
| **Database & Vectors** | **SQLite / Chroma** (Stage 1) → **PostgreSQL + `pgvector`** (Stage 2) | Zero DB setup for Stage 1 pilot; Stage 2 unifies LiteLLM keys, Open WebUI, and ACL-filtered RAG vectors in one secured, backed-up Postgres instance. | Move to **Qdrant** or **Weaviate** only past ~100k+ chunks or heavy multi-app hybrid search. |

---

## Architecture & Repository Layout

```text
Office LAN / Wi-Fi Clients
  ├─ Browser users ────────────────┐
  └─ OpenAI-compatible API apps ───┤
                                   ▼
                     Host Firewall (Linux UFW)
                     (allow office LAN → :443 only)
                                   │
                                   ▼
                   Caddy Reverse Proxy (HTTPS/TLS)
                   [only LAN-exposed container port]
                      │                        │
                      ▼                        ▼
          Open WebUI (Chat + RAG)        LiteLLM Gateway (/v1/*)
          - Login + Pending queue        - Stable aliases: local-chat, local-embed
          - RBAC / Groups / KB ACLs      - Virtual keys & quotas (Stage 2)
          - Metadata-only audit log      - Presidio PII guardrail (Stage 2)
                      │                        │
                      └───────────►────────────┘
                                   │
                                   ▼
                 Local Inference & Embeddings (internal only)
                 - Stage 1: Ollama (CPU pilot, OLLAMA_NO_CLOUD=1)
                 - Stage 2: vLLM (GPU, 14B, 128k, FP8 KV cache, APC)
```

```text
.
├── compose.yaml              # Stage 1 stack (Caddy, Open WebUI, LiteLLM, Ollama)
├── .env.example              # Copy to .env (untracked) and set secrets / BIND_IP
├── caddy/Caddyfile           # Local HTTPS termination, security headers, routing
├── litellm/config.yaml       # Model aliases (local-chat, local-embed) & no-prompt-logging
├── scripts/init-models.sh    # Pulls configured chat & embedding models into Ollama
├── eval/
│   ├── run_eval.py           # Zero-dependency quality, RAG, and concurrency benchmark
│   └── cases.jsonl           # Editable starter eval test cases
├── rag/
│   ├── rag_tool.py           # Zero-dependency CLI embedder + local SQLite vector store
│   └── sample_docs/          # Sample office policies for RAG testing
└── docs/
    ├── architecture.md       # Full 3-stage plan, design concerns, tools landscape, references
    ├── firewall.md           # Linux UFW + DOCKER-USER allowlist & Caddy CA trust guide
    └── hardware-stage2.md    # Stage 2 GPU/VRAM/CPU/RAM/storage sizing for 14B @ 128k
```

---

## Quickstart (Run in 3 Minutes)

### Prerequisites
- Linux host (or macOS/WSL2 for local testing) with Docker Engine, Docker Compose v2+, `openssl`, and `curl`.

### 1. Configure `.env` (never committed)
```bash
cp .env.example .env
chmod 600 .env
```
Generate two fresh secrets and paste them into `.env` (`LITELLM_MASTER_KEY` and `WEBUI_SECRET_KEY`):
```bash
echo "sk-$(openssl rand -hex 32)"
openssl rand -base64 32
```
- **Local test:** keep `BIND_IP=127.0.0.1` and `PUBLIC_HOST=localhost`.
- **Office LAN / Wi-Fi:** set `BIND_IP` to this machine's LAN IP, set `PUBLIC_HOST` to your LAN IP or internal hostname, and apply [docs/firewall.md](docs/firewall.md).

### 2. Start services and pull local models
```bash
docker compose up -d
./scripts/init-models.sh
docker compose ps   # wait until ollama, litellm, and open-webui show (healthy)
```

### 3. First login & team onboarding (Open WebUI)
1. Visit `https://<PUBLIC_HOST>` (accept Caddy's local cert, or trust `root.crt` per [docs/firewall.md](docs/firewall.md)).
2. Register the **first user**—it becomes **Admin** and locks open registration (`DEFAULT_USER_ROLE=pending`).
3. Create **Groups** in **Admin Panel → Users → Groups** to isolate department RAG Knowledge Bases.
4. Upload sample docs from `rag/sample_docs/` into **Workspace → Knowledge** and ask a question in chat.

### 4. Stop or restart cleanly
```bash
docker compose down    # stops containers; preserves model & chat volumes
docker compose up -d   # starts again
```

---

## Integrate Your App

Any tool or SDK that speaks the OpenAI API works with **zero custom code**. Always target the stable LiteLLM aliases so your app never breaks when Stage 2 upgrades Ollama → vLLM.

| Setting | Value |
| --- | --- |
| **Base URL** | `https://<PUBLIC_HOST>/v1` |
| **Chat model alias** | `local-chat` |
| **Embedding model alias** | `local-embed` |
| **Auth header** | `Authorization: Bearer <API_KEY>` *(Stage 1: `LITELLM_MASTER_KEY`; Stage 2: per-app virtual key)* |
| **Tracing header** | Every response returns `X-Correlation-ID` for log lookup |

### Trusting the Local TLS Certificate in SDKs
Export Caddy's public root certificate once (never copy private keys):
```bash
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-local-root.crt
```
Then point your runtime at it (no `--insecure` needed):
- **Python (`openai` / `httpx` / `requests`):** `export SSL_CERT_FILE=/path/to/caddy-local-root.crt`
- **Node.js / TypeScript:** `export NODE_EXTRA_CA_CERTS=/path/to/caddy-local-root.crt`
- **curl:** `curl --cacert ./caddy-local-root.crt ...`

### Python (`openai` SDK — Streamed Chat & Embeddings)
```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://localhost/v1",          # or https://<PUBLIC_HOST>/v1
    api_key=os.environ["LLM_API_KEY"],
)

# 1. Streamed chat completion
stream = client.chat.completions.create(
    model="local-chat",
    stream=True,
    messages=[{"role": "user", "content": "Summarize our backup policy in one sentence."}],
)
for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)

# 2. Local embedding vector (for RAG)
emb = client.embeddings.create(model="local-embed", input="Quarterly server maintenance")
print(f"\nEmbedding dims: {len(emb.data[0].embedding)}")
```

### Node.js / TypeScript (`openai` SDK)
```js
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "https://localhost/v1",
  apiKey: process.env.LLM_API_KEY,
});

const res = await client.chat.completions.create({
  model: "local-chat",
  messages: [{ role: "user", content: "Say hello in one short sentence." }],
});
console.log(res.choices[0].message.content);
```

### `curl` & IDE / Workflow Tools
- **`curl` smoke test:**
  ```bash
  curl --cacert ./caddy-local-root.crt https://localhost/v1/chat/completions \
    -H "Authorization: Bearer ${LITELLM_MASTER_KEY}" \
    -H "Content-Type: application/json" \
    -d '{"model":"local-chat","stream":true,"messages":[{"role":"user","content":"Hello"}]}'
  ```
- **VS Code (Continue / Cline) & n8n:** Choose provider **OpenAI Compatible**, set Base URL to `https://<PUBLIC_HOST>/v1`, Model to `local-chat`, and paste your API key.

---

## Test & Verify (Eval & Sample Office RAG)

Both tools use **Python 3 standard library only** (zero `pip install`, zero cloud calls) and automatically read `.env`:

### 1. Model quality, RAG grounding & concurrency benchmark
```bash
python3 eval/run_eval.py --insecure --concurrency 5 --requests 5
```
- Runs [eval/cases.jsonl](eval/cases.jsonl) (chat, JSON formatting, RAG grounding, RAG abstention), checks `local-embed` cosine separation, and benchmarks 5 concurrent streamed requests (TTFT p50/p95, E2E p50/p95, throughput).
- Saves a metadata-only report to `eval/reports/latest.json` (gitignored) for comparing Stage 1 (CPU) vs. Stage 2 (GPU 14B/128k).

### 2. Local office-document RAG embedder & CLI Q&A
```bash
# Chunk & embed sample office docs (.txt, .md, .csv, .docx) into rag/data/rag_vectors.sqlite3
python3 rag/rag_tool.py --insecure ingest --dir rag/sample_docs

# Semantic search & grounded Q&A with source citations
python3 rag/rag_tool.py --insecure search "How often do API keys expire?"
python3 rag/rag_tool.py --insecure ask "What approval is needed for a GPU server over HKD 50,000?"
```

---

## Roadmap & Deep-Dive Docs

| Stage | Scope | Status |
| --- | --- | --- |
| **Stage 1 — Minimum LAN Pilot** | Caddy TLS, hardened Open WebUI, LiteLLM gateway, local-only Ollama (CPU pilot), eval tool, sample office RAG tool, firewall guide | **Done & verified** |
| **Stage 2 — 20-User Production** | GPU **vLLM** (14B @ 128k, FP8 KV cache, APC), **PostgreSQL + `pgvector`**, per-user LiteLLM keys/quotas, local **Presidio** PII guardrail, **Prometheus** `/metrics`, nightly backups | Planned |
| **Stage 3 — Enterprise Ceiling** | Only if triggered: SSO (OIDC/SAML or Keycloak), NeMo Guardrails / Llama Guard 4, HA / `llm-d` multi-replica routing, SeaweedFS S3 | Deferred |

**Deep-dive documentation:**
- [docs/architecture.md](docs/architecture.md) — Full 3-stage plan, firewall/DB/embedding/vector-DB concerns, open-source tools landscape, and verified references
- [docs/firewall.md](docs/firewall.md) — Linux UFW + `DOCKER-USER` LAN allowlist and Caddy local Root CA distribution
- [docs/hardware-stage2.md](docs/hardware-stage2.md) — Stage 2 GPU/VRAM/CPU/RAM/NVMe sizing guide for 14B @ 128k context
