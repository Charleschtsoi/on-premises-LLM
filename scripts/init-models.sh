#!/usr/bin/env bash
set -euo pipefail

# Load .env if present (without printing any secrets)
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

CHAT_MODEL="${OLLAMA_CHAT_MODEL:-qwen2.5:7b}"
EMBED_MODEL="${OLLAMA_EMBED_MODEL:-nomic-embed-text}"

echo "Pulling local chat model: ${CHAT_MODEL}"
docker compose exec -T ollama ollama pull "${CHAT_MODEL}"

echo "Pulling local embedding model: ${EMBED_MODEL}"
docker compose exec -T ollama ollama pull "${EMBED_MODEL}"

echo "Installed models:"
docker compose exec -T ollama ollama list
