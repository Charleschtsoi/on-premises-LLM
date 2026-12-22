# Architecture, Design Concerns & Staged Plan

This document holds the full design rationale, 3-stage roadmap, operational concerns (firewall, database, embeddings, vector DB, app integration), open-source tool comparisons, and verified public documentation references for the on-premises LLM service.

For quickstart and developer integration snippets, see the main [README.md](../README.md).

---

## Requirements & Design Constraints

| Area | Requirement | Design Impact |
| --- | --- | --- |
| **Users & concurrency** | ~20 total users, ~5 concurrent requests | Shared multi-user UI with RBAC + gateway rate limits/quotas |
| **Use cases** | Browser chat + document RAG + OpenAI-compatible API tools | Open WebUI + local embedding model + OpenAI-compatible gateway |
| **Target model** | 14B parameters, 128k context (in Stage 2) | Requires GPU + FP8 KV cache + Automatic Prefix Caching in Stage 2 |
| **Hardware** | CPU / Apple Silicon now (Stage 1); GPU(s) added in Stage 2 | Stage 1 uses Ollama (quantized pilot model); Stage 2 swaps to vLLM on GPU |
| **Host OS** | Linux (Docker Compose) | Standard Linux Docker + UFW host firewall + NVIDIA Container Toolkit in Stage 2 |
| **Network** | Office LAN / Wi-Fi (never public internet) | Local HTTPS/TLS reverse proxy (Caddy); internal services isolated from LAN |
| **Downtime** | Off-office-hours restarts are acceptable | Single-host Docker Compose; no multi-node HA or Kubernetes needed |
| **Security & logging** | Host firewall + metadata-only audit logs | UFW LAN allowlist + Caddy TLS + zero prompt/response content in logs |
| **AI governance** | Access control, quotas, audit trail, and PII controls | Open WebUI RBAC + LiteLLM keys/quotas + local Presidio PII guardrail (Stage 2) |

---

## Staged Implementation Plan

### Stage 1 — Minimum Secure LAN Pilot (CPU / Apple Silicon Friendly)

**What we build**
- `compose.yaml` on a private Docker network with 4 services:
  1. **Caddy**: Local HTTPS reverse proxy (`tls internal` or internal CA) on port `443` with security headers and correlation/request ID access logs. The **only** container port published to the LAN.
  2. **Open WebUI**: Hardened for small-team sharing:
     - First account becomes Admin; subsequent signups land in a `Pending` approval queue (`DEFAULT_USER_ROLE=pending`).
     - RBAC and Groups for department/project RAG Knowledge Bases.
     - Metadata-only audit logging (`AUDIT_LOG_LEVEL=METADATA`, `ENABLE_AUDIT_STDOUT=true`, `LOG_FORMAT=json`, `AUDIT_EXCLUDED_PATHS=/chats,/folders`).
     - Privacy & attack-surface lockdown (`ENABLE_COMMUNITY_SHARING=false`, `ENABLE_PROFILE_IMAGE_URL_FORWARDING=false`, `ENABLE_PLUGINS=false`, `ENABLE_CODE_EXECUTION=false`, `ENABLE_CODE_INTERPRETER=false`, `ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS=false`, upload size/type caps).
  3. **LiteLLM Proxy**: Config-only OpenAI-compatible gateway (`store_prompts_in_spend_logs: false`, `turn_off_message_logging: true`), routing chat and embedding requests to the local inference engine.
  4. **Ollama**: Local-only inference (`OLLAMA_NO_CLOUD=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_NUM_PARALLEL=2`, `OLLAMA_CONTEXT_LENGTH=8192`) serving a CPU-friendly pilot chat model + local embedding model for RAG.
- `.env.example`, `.gitignore` (protecting `.env`, secrets, and local volumes), `caddy/Caddyfile`, `litellm/config.yaml`, `scripts/init-models.sh`, `eval/run_eval.py`, `rag/rag_tool.py`, and [docs/firewall.md](firewall.md).

**What we deliberately leave out**
- `vLLM` (deferred until GPU arrives in Stage 2).
- PostgreSQL, per-user LiteLLM virtual keys/quotas, Presidio PII containers, Prometheus, and SSO.

**How we know it works**
- `docker compose config` validates cleanly with zero hardcoded secrets.
- Only Caddy exposes a LAN port; internal services are unreachable directly from outside the Docker network.
- HTTPS access to Open WebUI works; Admin approves a second user; a test document uploads to a RAG Knowledge Base and answers a question locally.
- Streamed `/v1/chat/completions` through LiteLLM succeeds with a valid key and returns HTTP `401` without it.
- Audit logs record request metadata (user, timestamp, model, status) with zero prompt/response text.

---

### Stage 2 — 20-User Production (GPU + Governance + Monitoring + Backup)

**What we build**
- **vLLM (GPU profile)** replacing Ollama for chat inference: serves the **14B model at 128k context** with `--kv-cache-dtype fp8`, Automatic Prefix Caching, `/health_generate`, and `/metrics` (plus local embedding serving for RAG). See [docs/hardware-stage2.md](hardware-stage2.md) for GPU/VRAM sizing.
- **PostgreSQL + `pgvector`** (internal Docker network only) backing:
  - **LiteLLM**: Per-user and per-team virtual keys, `rpm_limit`, `tpm_limit`, `max_parallel_requests`, a dedicated inference-only virtual key for Open WebUI (never LiteLLM's `master_key`), and metadata-only spend/usage logs (`store_prompts_in_spend_logs: false` + retention period).
  - **Open WebUI & shared RAG**: Unified relational + vector storage in one secured, backed-up database.
- **AI Governance (PII Guardrail)**: Local **Microsoft Presidio** Analyzer + Anonymizer Docker containers wired into LiteLLM (`MASK` / `BLOCK` policies on input and/or output, zero external calls).
- **Monitoring**: Single-container **Prometheus** scraping vLLM `/metrics` (`vllm:kv_cache_usage_perc`, `vllm:num_requests_running`, `vllm:time_to_first_token_seconds`, `vllm:request_time_per_output_token_seconds`, prefix cache hit counters).
- **Backups**: `scripts/backup.sh` backing up PostgreSQL and Open WebUI data/RAG files to on-site backup storage, with a documented restore verification procedure.

**What we deliberately leave out**
- Keycloak/SSO (unless an existing corporate IdP is already in place), 12B LLM-based content guardrails, Grafana (optional), multi-node HA, SeaweedFS, and Kubernetes/`llm-d`.

**How we know it works**
- vLLM startup log confirms 14B + 128k KV cache capacity; 5 concurrent streamed requests succeed cleanly.
- Per-user LiteLLM keys enforce rate limits (HTTP `429` on burst) and log token usage in Postgres without storing prompt bodies.
- Synthetic PII in a test prompt is masked/blocked by local Presidio before reaching the LLM.
- Prometheus reports targets `UP` with live KV-cache and latency series.
- Backup script creates a verified archive and passes a restore check.

---

### Stage 3 — Only If a Real Need Appears (Enterprise Ceiling)

Deferred until a concrete user, compliance, or hardware trigger justifies the operational overhead:

- **SSO (OIDC / SAML 2.0 / LDAP)**: Connect Open WebUI and LiteLLM Admin UI to an existing corporate IdP, or deploy **Keycloak** only if user count/turnover outgrows local approval and no IdP exists.
- **Model-backed Guardrails**: Add **NeMo Guardrails** and/or **Llama Guard 4 (12B)** on dedicated GPU capacity if topic/jailbreak moderation or agent tool-call filtering is required beyond Presidio PII.
- **Scale, HA & Object Storage**: Multi-replica prefix-aware routing (**llm-d** on Kubernetes), distributed S3 storage (**SeaweedFS**), and redundant network-edge hardware if off-hours downtime becomes unacceptable or workloads outgrow one GPU host.

**How we know it works**
- Trigger-specific acceptance checks: IdP group-to-RBAC sync + session revocation; guardrail blocks a test injection prompt within latency budget; multi-replica routing survives an engine restart.

---

## Key Design Concerns (Firewall, Database, Embeddings, Vector DB, Integration)

### 1. Firewall Concerns
- **Docker bypassing UFW (`iptables` trap):** Publishing a container port as `4000:4000` binds `0.0.0.0` and injects Docker `iptables` rules that run *before* UFW's `INPUT` chain. **Mitigation:** Never publish internal service ports (`ollama`, `vllm`, `litellm`, `postgres`, `open-webui`); publish only `caddy` on `${BIND_IP}:443` and enforce the office LAN allowlist in both UFW and `DOCKER-USER` (see [docs/firewall.md](firewall.md)).
- **Office Wi-Fi / Guest VLAN separation:** Office Wi-Fi often includes a guest network or IoT VLAN. Allow only the corporate staff VLAN/VPN CIDR to port `443`—never `0.0.0.0/0` or guest Wi-Fi ranges.
- **Outbound egress vs. updates:** During normal operation, the host needs **zero** outbound internet access (prompts and embeddings stay local). If you enforce strict outbound firewall rules, temporarily open egress only during off-hours maintenance windows to pull Docker images or model weights (or mirror images/weights offline).
- **Proxy-level brute-force & TLS hygiene:** Internal TLS (`tls internal` or corporate CA) prevents credential and document sniffing on Wi-Fi. Keep `FORWARDED_ALLOW_IPS` restricted to Caddy so clients cannot spoof `X-Forwarded-For` / `X-Forwarded-Proto` headers, and add proxy rate limiting or `fail2ban` if exposing to larger internal networks.

### 2. Database Concerns
- **SQLite vs. PostgreSQL (Stage 1 vs. Stage 2):**
  - Open WebUI defaults to SQLite (fine for Stage 1 pilot), but with ~20 users uploading RAG documents and concurrent chats, SQLite write locking becomes a bottleneck.
  - LiteLLM **requires PostgreSQL** (`DATABASE_URL`) for per-user virtual keys, teams, budgets, and rate limits.
- **Separation of databases & credentials:** Run **one** internal PostgreSQL container in Stage 2 (never published to the host LAN), but create **separate databases and least-privilege DB users** (`litellm_db` / `litellm_user` and `openwebui_db` / `openwebui_user`) so a misconfiguration in one service cannot read or alter the other's tables.
- **Data at rest & privacy:** Open WebUI stores chat history as plain JSON in the DB and uploaded files under `/app/backend/data/uploads`. Protect disks with Linux **LUKS full-disk encryption**, keep LiteLLM on `store_prompts_in_spend_logs: false` (metadata-only), and set a spend-log retention window (e.g., `30d`–`90d`).
- **Connection pooling & backups:** Size Open WebUI's Postgres pool (`DATABASE_POOL_SIZE` + `DATABASE_POOL_MAX_OVERFLOW`) well below PostgreSQL `max_connections` (default `100`). Run nightly off-hours `pg_dump` + Open WebUI volume backups (`scripts/backup.sh` in Stage 2) to separate on-site storage, and test a restore monthly.

### 3. How to Embed Office Documents
- **Single embedding gateway:** Route **all** embedding calls (Open WebUI, CLI scripts, and internal apps) through LiteLLM's `/v1/embeddings` (`model: local-embed`) so every consumer uses the exact same embedding model and vector dimensions.
- **Model choice (especially for English + Chinese office docs):**
  - `nomic-embed-text` (137M) is fast and strong for English office docs.
  - If your office documents mix **English and Traditional/Simplified Chinese**, use a multilingual embedding model such as **`bge-m3`** (supports 100+ languages and 8k token chunks).
- **Document parsing & chunking:**
  - Plain `.md`, `.txt`, `.csv`, and `.docx` parse cleanly; **scanned PDFs and complex multi-column tables** are the #1 cause of poor RAG quality (require OCR or a dedicated local parser like Docling/Tika if your PDFs are scanned).
  - Use **500–800 character (or ~300–500 token) chunks with 15–20% overlap**, preserving headings/section titles in each chunk so retrieval keeps context.
  - Track a **SHA-256 hash** per file (as [rag/rag_tool.py](../rag/rag_tool.py) does) so re-running ingestion skips unchanged documents and updates only edited ones.
- **The embedding-model lock-in trap:** Vectors from two different embedding models are **not comparable**. If you ever change `local-embed` (e.g., `nomic-embed-text` → `bge-m3`), you must **re-index all documents** into the vector database.

### 4. How to Integrate with a Vector Database
- **Right-sizing the vector DB by stage:**
  - **Stage 1 (Pilot):** Open WebUI uses its built-in ChromaDB for browser RAG, while [rag/rag_tool.py](../rag/rag_tool.py) uses a local SQLite vector store (`rag/data/rag_vectors.sqlite3`) for CLI/script testing. *Important caveat:* these are two separate stores—documents uploaded in Open WebUI are not automatically in the SQLite file.
  - **Stage 2 (Unified Production — Recommended):** Use **PostgreSQL + `pgvector`** inside your single internal Postgres instance. Open WebUI supports `pgvector` natively (including optional `PGVECTOR_PGCRYPTO=true` chunk encryption), and external scripts/apps can query the same vector store—giving you **one** database to secure, monitor, and back up.
  - **Stage 3 (Dedicated Vector DB — Only if needed):** Add **Qdrant** or **Milvus** only if your corpus grows past ~100k+ chunks, requires sub-50ms hybrid dense+sparse filtering across many apps, or outgrows single-node Postgres.
- **Critical security concern — Document-level Access Control (ACL):**
  - Never put HR, Finance, and Engineering documents into one unfiltered vector collection shared by all users—semantic search will leak restricted snippets into unauthorized users' prompts.
  - Always tag every chunk with `group_id` / `department` / `access_level` metadata and enforce **pre-filtering** (filter by the caller's authorized groups *before* top-k similarity search), or isolate sensitive departments into separate Knowledge Bases / collections.

### 5. How Other Applications Can Use This Service Easily
- **Zero-custom-code OpenAI API standard:** Every internal app, coding IDE (VS Code / Continue / Cline), and automation tool (n8n, Python/Node `openai` SDK, LangChain, LlamaIndex) only needs `OPENAI_BASE_URL=https://<PUBLIC_HOST>/v1` and an API key.
- **Stable model aliases:** Always call **`local-chat`** and **`local-embed`**, never raw backend names like `qwen2.5:7b`. When Stage 2 swaps Ollama → vLLM and 7B → 14B/128k, **zero client apps need code changes**.
- **Per-app virtual keys & budgets (Stage 2):** Issue one LiteLLM virtual key per application or user (`rpm_limit`, `tpm_limit`, `max_parallel_requests`) so a runaway script cannot starve browser users, with `X-Correlation-ID` tracing on every request.
- **Shared RAG API for non-browser apps (optional Stage 2 pattern):** Expose one thin internal `POST /rag/query` endpoint behind Caddy + virtual-key auth that handles ACL-filtered retrieval against `pgvector` and calls LiteLLM—so internal apps get grounded answers without re-implementing chunking and vector search.

---

## Open-Source Tools Landscape

| Use Case | Recommended for Our Stack | Open-Source Alternatives | When to Switch / Add |
| --- | --- | --- | --- |
| **Firewall & Network Edge** | **UFW** + **Caddy** (`tls internal`) | **nftables**, **Nginx**, **HAProxy**, **Fail2ban**, **WireGuard**, **Headscale** | Add **Fail2ban** for brute-force blocking; **WireGuard/Headscale** if remote off-office VPN access is needed. |
| **Relational DB & Backups** | **PostgreSQL** (Stage 2) + **`pg_dump`** | **SQLite** (Stage 1 pilot), **Restic** / **BorgBackup** (encrypted deduplicated backups) | Use **Restic/BorgBackup** for encrypted off-host/NAS backup retention. |
| **Document Parsing & OCR** | Built-in Open WebUI parser + stdlib `.docx`/`.md`/`.txt` | **Docling**, **Apache Tika**, **Marker**, **Unstructured**, **PaddleOCR** / **Tesseract** | Add **Docling** or **Apache Tika** (+ OCR) if your office relies heavily on scanned PDFs or complex tables. |
| **Embedding Models & Serving** | **Ollama** (Stage 1) → **vLLM** `/v1/embeddings` (Stage 2); `nomic-embed-text` or **`bge-m3`** | **Hugging Face TEI**, `multilingual-e5-large`, `Qwen3-Embedding` | Pick **`bge-m3`** for mixed English/Chinese docs; add **TEI** only if embedding volume saturates your chat GPU. |
| **Vector Database** | **Chroma** (Open WebUI Stage 1) → **PostgreSQL + `pgvector`** (Stage 2 unified) | **Qdrant**, **Weaviate**, **Milvus**, **SeaweedFS S3 Vectors** | Move to **Qdrant** or **Weaviate** only past ~100k+ chunks or if you need dedicated hybrid BM25+vector search across many apps. |
| **Gateway & AI Governance** | **LiteLLM** + **Open WebUI RBAC** + **Microsoft Presidio** (Stage 2 PII) | **NVIDIA NeMo Guardrails**, **Llama Guard 4**, **One API / New API**, **Keycloak** (SSO) | Add **NeMo Guardrails / Llama Guard 4** only for untrusted users or agent tool calls; **Keycloak** only if no IdP exists and user count outgrows local approval. |
| **App Integration & Workflows** | **OpenAI-compatible `/v1` API** (`local-chat`, `local-embed`) | **Dify** (visual RAG + REST API builder), **n8n**, **Continue / Cline**, **LangChain / LlamaIndex**, **LibreChat / AnythingLLM** | Add **n8n** or **Dify** if non-developers need visual workflows or a ready-made RAG API for internal tools. |
| **Local Evaluation** | [eval/run_eval.py](../eval/run_eval.py) (zero-dependency, offline) | **Promptfoo** (self-hosted), **RAGAS** (offline RAG eval), **lm-evaluation-harness** | Graduate to self-hosted **Promptfoo** or offline **RAGAS** once you maintain 100+ domain RAG test cases. |

---

## Verified Documentation References

- [Online Serving — vLLM](https://docs.vllm.ai/en/latest/serving/online_serving/)
- [Automatic Prefix Caching — vLLM](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching/)
- [Parallelism and Scaling — vLLM](https://docs.vllm.ai/en/latest/serving/parallelism_scaling/)
- [Quantized KV Cache — vLLM](https://docs.vllm.ai/en/latest/features/quantization/quantized_kvcache/)
- [Metrics — vLLM](https://docs.vllm.ai/en/latest/design/metrics/)
- [SGLang Documentation](https://docs.sglang.io/)
- [Local FAQ — Ollama](https://docs.ollama.com/faq)
- [llama.cpp — Hugging Face](https://huggingface.co/docs/inference-endpoints/engines/llama_cpp)
- [LiteLLM AI Gateway](https://docs.litellm.ai/docs/simple_proxy)
- [Virtual Keys — LiteLLM](https://docs.litellm.ai/docs/proxy/virtual_keys)
- [Rate Limits — LiteLLM](https://docs.litellm.ai/docs/proxy/rate_limits)
- [UI Spend Log Settings — LiteLLM](https://docs.litellm.ai/docs/proxy/ui_spend_log_settings)
- [PII and PHI Masking with Presidio — LiteLLM](https://docs.litellm.ai/docs/proxy/guardrails/pii_masking_v2)
- [Share Open WebUI with Your Team](https://docs.openwebui.com/getting-started/sharing)
- [Role-Based Access Control (RBAC) — Open WebUI](https://docs.openwebui.com/features/authentication-access/rbac/)
- [Hardening Open WebUI](https://docs.openwebui.com/getting-started/advanced-topics/hardening/)
- [SSO (OAuth, OIDC, Trusted Header) — Open WebUI](https://docs.openwebui.com/features/authentication-access/auth/sso)
- [Server Administration Guide — Keycloak](https://www.keycloak.org/docs/latest/server_admin/)
- [Overview — NVIDIA NeMo Guardrails](https://docs.nvidia.com/nemo/guardrails/about-nemo-guardrails-library/overview)
- [meta-llama/Llama-Guard-4-12B — Hugging Face](https://huggingface.co/meta-llama/Llama-Guard-4-12B)
- [OWASP Top 10 for Large Language Model Applications](https://owasp.org/projects/top-10-for-large-language-model-applications)
- [Overview — Prometheus](https://prometheus.io/docs/introduction/overview/)
- [SeaweedFS — GitHub](https://github.com/seaweedfs/seaweedfs)
- [llm-d](https://llm-d.ai/)
