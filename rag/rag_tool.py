#!/usr/bin/env python3
"""
Local RAG embedding, vector storage, retrieval, and grounded Q&A CLI tool.

Stores document chunks and embeddings in a local SQLite vector database
(rag/data/rag_vectors.sqlite3) using the on-premises OpenAI-compatible gateway
(/v1/embeddings and /v1/chat/completions).

Supports .txt, .md, .csv, and .docx (via Python stdlib zipfile + XML) with zero
external dependencies and zero cloud API calls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import ssl
import struct
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

SUPPORTED_EXTS = {".txt", ".md", ".csv", ".docx"}


def load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def make_ssl_context(insecure: bool) -> ssl.SSLContext | None:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def http_json(
    url: str,
    api_key: str,
    payload: dict[str, Any],
    ssl_ctx: ssl.SSLContext | None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, context=ssl_ctx, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_text(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext in {".txt", ".md", ".csv"}:
        return file_path.read_text(encoding="utf-8", errors="replace")
    if ext == ".docx":
        with zipfile.ZipFile(file_path) as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs = []
        for p in root.iter():
            if p.tag.endswith("}p"):
                texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                if texts:
                    paragraphs.append("".join(texts))
        return "\n".join(paragraphs)
    raise ValueError(f"Unsupported file extension: {ext}")


def chunk_text(text: str, chunk_size: int = 700, overlap: int = 120) -> list[str]:
    cleaned = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    if not cleaned:
        return []
    chunks: list[str] = []
    start = 0
    n = len(cleaned)
    while start < n:
        end = min(start + chunk_size, n)
        if end < n:
            # Prefer breaking on a paragraph or sentence boundary near the end
            split_at = cleaned.rfind("\n\n", start + chunk_size // 2, end)
            if split_at == -1:
                split_at = cleaned.rfind("\n", start + chunk_size // 2, end)
            if split_at == -1:
                split_at = cleaned.rfind(". ", start + chunk_size // 2, end)
            if split_at != -1:
                end = split_at + 1
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT UNIQUE NOT NULL,
            sha256 TEXT NOT NULL,
            embed_model TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            chunk_index INTEGER NOT NULL,
            content TEXT NOT NULL,
            dims INTEGER NOT NULL,
            embedding BLOB NOT NULL
        )
        """
    )
    conn.execute("PRAGMA foreign_keys = ON")
    conn.commit()
    return conn


def get_embeddings(
    embed_url: str,
    api_key: str,
    embed_model: str,
    texts: list[str],
    ssl_ctx: ssl.SSLContext | None,
) -> list[list[float]]:
    data = http_json(
        embed_url,
        api_key,
        {"model": embed_model, "input": texts},
        ssl_ctx=ssl_ctx,
    )
    ordered = sorted(data["data"], key=lambda item: item.get("index", 0))
    return [item["embedding"] for item in ordered]


def cmd_ingest(args: argparse.Namespace, base_url: str, api_key: str, ssl_ctx: ssl.SSLContext | None) -> int:
    docs_dir = Path(args.dir)
    if not docs_dir.exists():
        print(f"ERROR: Directory not found: {docs_dir}", file=sys.stderr)
        return 2

    files = sorted(
        p for p in docs_dir.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS
    )
    if not files:
        print(f"No supported documents ({', '.join(sorted(SUPPORTED_EXTS))}) found in {docs_dir}")
        return 1

    conn = open_db(Path(args.db))
    embed_url = f"{base_url}/embeddings"
    ingested = 0
    skipped = 0
    total_chunks = 0

    for file_path in files:
        rel = str(file_path.relative_to(docs_dir))
        file_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        row = conn.execute(
            "SELECT id, sha256, embed_model FROM documents WHERE source = ?",
            (rel,),
        ).fetchone()
        if row and row[1] == file_hash and row[2] == args.embed_model and not args.force:
            skipped += 1
            print(f"  [SKIP] {rel} (unchanged)")
            continue

        text = extract_text(file_path)
        chunks = chunk_text(text, chunk_size=args.chunk_size, overlap=args.overlap)
        if not chunks:
            print(f"  [SKIP] {rel} (empty)")
            continue

        t0 = time.perf_counter()
        vectors = get_embeddings(embed_url, api_key, args.embed_model, chunks, ssl_ctx)
        elapsed = time.perf_counter() - t0

        with conn:
            if row:
                conn.execute("DELETE FROM chunks WHERE doc_id = ?", (row[0],))
                conn.execute(
                    "UPDATE documents SET sha256 = ?, embed_model = ?, updated_at = datetime('now') WHERE id = ?",
                    (file_hash, args.embed_model, row[0]),
                )
                doc_id = row[0]
            else:
                cur = conn.execute(
                    "INSERT INTO documents (source, sha256, embed_model, updated_at) VALUES (?, ?, ?, datetime('now'))",
                    (rel, file_hash, args.embed_model),
                )
                doc_id = cur.lastrowid

            conn.executemany(
                "INSERT INTO chunks (doc_id, chunk_index, content, dims, embedding) VALUES (?, ?, ?, ?, ?)",
                [
                    (doc_id, idx, chunk, len(vec), pack_vector(vec))
                    for idx, (chunk, vec) in enumerate(zip(chunks, vectors))
                ],
            )

        ingested += 1
        total_chunks += len(chunks)
        print(f"  [OK]   {rel} -> {len(chunks)} chunks ({len(vectors[0])} dims, {elapsed:.2f}s)")

    doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    chunk_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    print(f"\nIngest complete: {ingested} updated, {skipped} skipped | DB total: {doc_count} docs, {chunk_count} chunks ({args.db})")
    return 0


def retrieve_top_k(
    conn: sqlite3.Connection,
    embed_url: str,
    api_key: str,
    embed_model: str,
    query: str,
    top_k: int,
    ssl_ctx: ssl.SSLContext | None,
) -> list[dict[str, Any]]:
    q_vec = get_embeddings(embed_url, api_key, embed_model, [query], ssl_ctx)[0]
    rows = conn.execute(
        """
        SELECT d.source, c.chunk_index, c.content, c.embedding
        FROM chunks c
        JOIN documents d ON d.id = c.doc_id
        """
    ).fetchall()
    scored = []
    for source, idx, content, blob in rows:
        vec = unpack_vector(blob)
        if len(vec) != len(q_vec):
            continue
        score = cosine_similarity(q_vec, vec)
        scored.append({"source": source, "chunk_index": idx, "score": score, "content": content})
    scored.sort(key=lambda r: r["score"], reverse=True)
    return scored[:top_k]


def cmd_search(args: argparse.Namespace, base_url: str, api_key: str, ssl_ctx: ssl.SSLContext | None) -> int:
    conn = open_db(Path(args.db))
    hits = retrieve_top_k(
        conn, f"{base_url}/embeddings", api_key, args.embed_model, args.query, args.top_k, ssl_ctx
    )
    if not hits:
        print("No chunks found in vector DB. Run `ingest` first.")
        return 1
    for rank, h in enumerate(hits, 1):
        preview = h["content"].replace("\n", " ")[:180]
        print(f"{rank}. [{h['score']:.4f}] {h['source']}#chunk{h['chunk_index']}")
        print(f"   {preview}...")
    return 0


def cmd_ask(args: argparse.Namespace, base_url: str, api_key: str, ssl_ctx: ssl.SSLContext | None) -> int:
    conn = open_db(Path(args.db))
    hits = retrieve_top_k(
        conn, f"{base_url}/embeddings", api_key, args.embed_model, args.question, args.top_k, ssl_ctx
    )
    if not hits:
        print("No chunks found in vector DB. Run `ingest` first.")
        return 1

    context_blocks = [
        f"[Source: {h['source']}#chunk{h['chunk_index']}]\n{h['content']}"
        for h in hits
    ]
    context = "\n\n---\n\n".join(context_blocks)

    payload = {
        "model": args.chat_model,
        "temperature": 0.0,
        "max_tokens": 256,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Answer ONLY using the provided office document excerpts. "
                    "Cite the source filename in brackets. "
                    "If the answer is not in the excerpts, say: NOT_IN_CONTEXT."
                ),
            },
            {
                "role": "user",
                "content": f"Context:\n{context}\n\nQuestion: {args.question}",
            },
        ],
    }
    t0 = time.perf_counter()
    resp = http_json(f"{base_url}/chat/completions", api_key, payload, ssl_ctx=ssl_ctx)
    elapsed = time.perf_counter() - t0
    answer = resp["choices"][0]["message"]["content"].strip()

    print("Retrieved sources:")
    for h in hits:
        print(f"  - {h['source']}#chunk{h['chunk_index']} (cosine={h['score']:.4f})")
    print(f"\nAnswer ({elapsed:.2f}s):\n{answer}")
    return 0


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    load_dotenv(repo_root / ".env")

    https_port = os.environ.get("HTTPS_PORT", "443")
    public_host = os.environ.get("PUBLIC_HOST", "localhost")
    default_base = (
        f"https://{public_host}/v1"
        if https_port == "443"
        else f"https://{public_host}:{https_port}/v1"
    )

    parser = argparse.ArgumentParser(
        description="Local RAG document embedder, SQLite vector store, and grounded Q&A tool."
    )
    parser.add_argument("--base-url", default=default_base, help="OpenAI-compatible gateway URL")
    parser.add_argument("--embed-model", default="local-embed", help="Embedding model alias")
    parser.add_argument("--chat-model", default="local-chat", help="Chat model alias")
    parser.add_argument(
        "--db",
        default=str(repo_root / "rag" / "data" / "rag_vectors.sqlite3"),
        help="Path to local SQLite vector database",
    )
    parser.add_argument("--insecure", action="store_true", help="Skip TLS cert verification (for Caddy tls internal)")

    sub = parser.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="Chunk and embed office documents into the local vector DB")
    p_ing.add_argument("--dir", default=str(repo_root / "rag" / "sample_docs"), help="Folder of office docs")
    p_ing.add_argument("--chunk-size", type=int, default=700, help="Characters per chunk")
    p_ing.add_argument("--overlap", type=int, default=120, help="Character overlap between chunks")
    p_ing.add_argument("--force", action="store_true", help="Re-embed unchanged documents")

    p_search = sub.add_parser("search", help="Semantic vector search over embedded office documents")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--top-k", type=int, default=3, help="Number of chunks to retrieve")

    p_ask = sub.add_parser("ask", help="Retrieve top-k chunks and answer grounded on local docs")
    p_ask.add_argument("question", help="Question to answer")
    p_ask.add_argument("--top-k", type=int, default=3, help="Number of chunks to retrieve")

    args = parser.parse_args()
    api_key = os.environ.get("RAG_API_KEY") or os.environ.get("LITELLM_MASTER_KEY")
    if not api_key:
        print("ERROR: Set RAG_API_KEY or LITELLM_MASTER_KEY (e.g. in .env).", file=sys.stderr)
        return 2

    ssl_ctx = make_ssl_context(args.insecure)
    base = args.base_url.rstrip("/")

    if args.command == "ingest":
        return cmd_ingest(args, base, api_key, ssl_ctx)
    if args.command == "search":
        return cmd_search(args, base, api_key, ssl_ctx)
    if args.command == "ask":
        return cmd_ask(args, base, api_key, ssl_ctx)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
