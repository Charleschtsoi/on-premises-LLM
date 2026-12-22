# Stage 2 Hardware Requirements & Sizing Guide

This guide sizes a single on-premises Linux server for **Stage 2 production**:
- **Users & concurrency:** ~20 total users, ~5 concurrent requests
- **Workload:** Browser chat + document RAG + OpenAI-compatible API tools
- **Target model:** **14B chat model at 128k max context** (`vLLM` with FP8 KV cache + Automatic Prefix Caching) + local RAG embedding model (`nomic-embed-text` or `bge-m3`)
- **Supporting services on the same host:** Caddy (TLS), Open WebUI, LiteLLM, PostgreSQL (`pgvector` + LiteLLM metadata), Microsoft Presidio (CPU PII guardrail), Prometheus, and nightly local backups

---

## 1. GPU & VRAM Sizing (The Primary Bottleneck)

### VRAM Math for a 14B Model at 128k Context
1. **Model weights:**
   - **INT4 / AWQ (`W4A16`):** ~8–9 GB
   - **FP8 (`W8A8`):** ~14 GB *(recommended balance of speed and quality on Ada/Hopper/Blackwell GPUs)*
   - **BF16 / FP16:** ~28 GB
2. **KV cache (typical 14B GQA model: ~48 layers, 8 KV heads, 128 head dim):**
   - **FP16/BF16 KV cache:** ~192 KB/token → **~24 GB** for one full 128k request
   - **FP8 KV cache (`--kv-cache-dtype fp8`):** ~96 KB/token → **~12 GB** for one full 128k request (~3 GB for a 32k RAG prompt)
   - *Note:* vLLM's **Automatic Prefix Caching (APC)** reuses shared system prompts and repeated RAG document prefixes instead of duplicating KV blocks across requests.
3. **Runtime / CUDA graph overhead + local embedding model:** ~5–7 GB total (or run the embedding model on CPU to save ~2 GB VRAM).

### GPU Tiers Compared

| Tier | Example GPU(s) | Usable VRAM for FP8 KV Cache (with 14B FP8/INT4) | Fit for 14B + 128k + ~5 Concurrent | Notes |
| --- | --- | --- | --- | --- |
| **Too Small (Avoid for 128k)** | 1× 24 GB (RTX 4090, L4, RTX A5000) | ~10–12 GB (~100k–125k tokens) | **Not recommended** at 128k | Fits only ~1 full-128k request; 5 concurrent RAG users will queue/preempt unless capped at 16k–32k context. |
| **Tier A — Recommended Minimum** | **1× 48 GB** (RTX 6000 Ada, NVIDIA L40S) | **~28–33 GB** (~290k–340k tokens) | **Good fit** for typical office RAG | Comfortably serves 128k max context when 5 concurrent users average ~16k–48k tokens each (or 2 simultaneous full-128k requests). |
| **Tier B — Heavy 128k / Growth Headroom** | **1× 80–96 GB** (H100 80GB, A100 80GB, RTX PRO 6000 96GB) or **2× 48 GB** (`--tensor-parallel-size 2`) | **~60–75+ GB** (~625k–780k+ tokens) | **Full headroom** | Handles 5 simultaneous near-128k requests without queueing, plus room for a 32B model or a Stage 3 safety model (Llama Guard 4 12B). |

### Practical GPU Selection Caveats
- **Native FP8 support:** Prefer **Ada Lovelace, Hopper, or Blackwell** GPUs (RTX 6000 Ada, L40S, H100, RTX PRO 6000) for hardware-accelerated FP8 weights and `--kv-cache-dtype fp8`. Older Ampere cards (e.g., RTX A6000 48 GB) lack native FP8 Tensor Cores and rely on INT4/AWQ weights.
- **Cooling & form factor:** Data-center cards like **L40S / H100 PCIe** are **passively cooled** and require a rackmount server chassis with high-CFM front-to-back airflow. For a quiet office tower/workstation, choose an **actively cooled blower GPU** (e.g., RTX 6000 Ada / RTX PRO 6000 Workstation).
- **Single GPU vs. 2× GPUs:** Prefer **1× 48 GB or 1× 80–96 GB** over 2× smaller GPUs when possible—it avoids tensor-parallel PCIe communication overhead. If using 2 GPUs with `--tensor-parallel-size 2`, confirm the model's attention-head count is divisible by 2 and use PCIe Gen4/5 x16 (or NVLink).

---

## 2. Host System Specification (Single Linux Server)

| Component | Minimum (Tier A) | Recommended (Tier B / Growth) | Why It Matters |
| --- | --- | --- | --- |
| **CPU** | 12–16 cores (modern x86_64: AMD EPYC / Ryzen or Intel Xeon) | 16–32 cores | Runs **Microsoft Presidio** PII NER (CPU), PostgreSQL + `pgvector`, Open WebUI RAG parsing/chunking, LiteLLM, Caddy, and Prometheus without stalling inference. |
| **System RAM** | **64 GB** (ECC preferred) | **128 GB** (ECC) | Holds OS, Postgres shared buffers, Presidio NLP models, Open WebUI/LiteLLM, and prevents swapping when loading multi-GB model weights. |
| **Primary Storage** | **1 TB NVMe SSD** (RAID-1 mirror recommended) | **2 TB NVMe SSD** (RAID-1 / ZFS mirror) | Fast model cold-starts, Docker images (~25–40 GB), model checkpoints (~30–100 GB), Postgres + `pgvector`, and uploaded RAG documents. Enable **Linux LUKS** full-disk encryption at rest. |
| **Backup Storage** | Separate on-site **1–2 TB** NAS share or encrypted USB/local drive | Dedicated on-site NAS with 30-day snapshot retention | Nightly `pg_dump` + Open WebUI volume backups (must not live only on the same failing disk). |
| **Network** | **1 Gbps wired Ethernet** (static LAN IP) | **2.5 / 10 Gbps wired Ethernet** | Never host the server itself over Wi-Fi; wired Ethernet avoids latency jitter and dropped SSE streams for 20 users. |
| **Power & UPS** | 850–1000 W PSU + **UPS** (1000–1500 VA) | 1200–1600 W redundant PSU + **UPS** | A UPS with graceful shutdown prevents PostgreSQL and NVMe corruption during office power blips. |
| **OS & Drivers** | Ubuntu 24.04 LTS (or 22.04 LTS), Docker Engine + Compose v2, NVIDIA Driver + **NVIDIA Container Toolkit** | Same | Standard Linux GPU container stack for `vLLM`. |

---

## 3. Pre-Rollout Hardware Verification Checklist (When GPU Arrives)

Before onboarding all 20 users onto Stage 2:
1. Verify GPU passthrough inside Docker:
   ```bash
   docker run --rm --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi
   ```
2. Start Stage 2 `vLLM` and check its startup log for:
   ```text
   GPU KV cache size: <N> tokens, Maximum concurrency for 131,072 tokens per request: <X>x
   ```
   Confirm `GPU KV cache size` comfortably covers your target concurrent RAG context.
3. Run the local eval & concurrency benchmark from an office LAN laptop:
   ```bash
   python3 eval/run_eval.py --base-url https://<PUBLIC_HOST>/v1 --concurrency 5 --requests 10
   ```
   Verify `10/10` success, acceptable p95 TTFT, and check Prometheus `vllm:kv_cache_usage_perc` stays safely below `0.85` under 5 concurrent requests.
