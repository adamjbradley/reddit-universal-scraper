"""Embeddings + semantic search with a pluggable backend.

Default: fastembed bge-small-en-v1.5 (offline, 384-d). If VOYAGE_API_KEY is set,
switches to Voyage voyage-finance-2 (finance-tuned, 1024-d, API). Vectors are stored
as float32 BLOBs and searched with numpy brute-force cosine (sub-100ms at this scale).

Switching backend changes the vector dimension, so embed_backfill detects a model
change and re-embeds everything (the Voyage free tier easily absorbs it).
"""
import os
import threading

import numpy as np

from export.database import get_connection

try:
    from analytics import vector_index
except Exception:  # pragma: no cover - namespace/import quirks
    vector_index = None

_VOYAGE_KEY = os.getenv("VOYAGE_API_KEY", "").strip()
_USE_VOYAGE = bool(_VOYAGE_KEY)
_VOYAGE_MODEL = "voyage-finance-2"
# Offline model is configurable: bge-small (fast default) or e.g.
# mixedbread-ai/mxbai-embed-large-v1 (slower, higher retrieval quality).
_FE_MODEL = os.getenv("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
_CACHE_DIR = "/app/data/models"

# TEI (text-embeddings-inference): GPU server running the SAME gte-large model.
# Set TEI_URL (e.g. http://tei:80) to activate; Voyage still takes precedence.
_TEI_URL = os.getenv("TEI_URL", "").strip().rstrip("/")
_USE_TEI = bool(_TEI_URL) and not _USE_VOYAGE
_TEI_DIM = int(os.getenv("TEI_DIM", "1024"))  # thenlper/gte-large

_MODEL = None


def active_model():
    if _USE_VOYAGE:
        return _VOYAGE_MODEL
    if _USE_TEI:
        return f"tei:{_FE_MODEL}"
    return _FE_MODEL


def _active_dim():
    if _USE_VOYAGE:
        return 1024
    if _USE_TEI:
        return _TEI_DIM
    try:
        from fastembed import TextEmbedding
        for m in TextEmbedding.list_supported_models():
            if m["model"] == _FE_MODEL:
                return m["dim"]
    except Exception:
        pass
    return 384


def _fe():
    global _MODEL
    if _MODEL is None:
        from fastembed import TextEmbedding
        _MODEL = TextEmbedding(model_name=_FE_MODEL, cache_dir=_CACHE_DIR)
    return _MODEL


def _voyage_embed(texts, input_type):
    import requests
    out = []
    for i in range(0, len(texts), 128):  # Voyage caps batch size
        chunk = texts[i:i + 128]
        r = requests.post(
            "https://api.voyageai.com/v1/embeddings",
            headers={"Authorization": f"Bearer {_VOYAGE_KEY}"},
            json={"input": chunk, "model": _VOYAGE_MODEL, "input_type": input_type},
            timeout=60,
        )
        r.raise_for_status()
        data = sorted(r.json()["data"], key=lambda d: d["index"])
        out.extend(np.asarray(d["embedding"], dtype=np.float32) for d in data)
    return out


def _tei_embed(texts):
    import requests
    out = []
    for i in range(0, len(texts), 128):
        r = requests.post(
            f"{_TEI_URL}/embed",
            json={"inputs": texts[i:i + 128], "truncate": True},
            timeout=120,
        )
        r.raise_for_status()
        out.extend(np.asarray(v, dtype=np.float32) for v in r.json())
    return out


def _embed(texts, input_type="document"):
    texts = list(texts)
    if _USE_VOYAGE:
        return _voyage_embed(texts, input_type)
    if _USE_TEI:
        return _tei_embed(texts)
    return [np.asarray(v, dtype=np.float32) for v in _fe().embed(texts)]


def _to_blob(vec):
    return np.asarray(vec, dtype=np.float32).tobytes()


def _from_blob(b):
    return np.frombuffer(b, dtype=np.float32)


def ensure_table():
    conn = get_connection()
    conn.execute("CREATE TABLE IF NOT EXISTS post_embeddings (post_id TEXT PRIMARY KEY, embedding BLOB)")
    conn.commit()
    conn.close()


def embed_backfill(batch=128):
    """Embed posts lacking a vector. If the active backend's dimension differs from the
    stored vectors (i.e. the model was switched), clears and re-embeds everything so all
    vectors share one dimension."""
    ensure_table()
    conn = get_connection()
    cur = conn.cursor()
    sample = cur.execute("SELECT embedding FROM post_embeddings LIMIT 1").fetchone()
    if sample is not None and len(_from_blob(sample["embedding"])) != _active_dim():
        old_dim = len(_from_blob(sample["embedding"]))
        cur.execute("DELETE FROM post_embeddings")
        conn.commit()
        print(f"  embedding dim {old_dim} -> {_active_dim()} ({active_model()}): re-embedding all posts")
    total = 0
    while True:
        cur.execute("""SELECT id, title, selftext FROM posts
                       WHERE id NOT IN (SELECT post_id FROM post_embeddings) LIMIT ?""", (batch,))
        rows = cur.fetchall()
        if not rows:
            break
        texts = [f"{r['title'] or ''} {r['selftext'] or ''}".strip()[:2000] for r in rows]
        vecs = _embed(texts, input_type="document")
        for r, v in zip(rows, vecs):
            cur.execute("INSERT OR REPLACE INTO post_embeddings(post_id, embedding) VALUES(?, ?)",
                        (r["id"], _to_blob(v)))
        conn.commit()
        total += len(rows)
        print(f"  embedded {total} posts ({active_model()})")
    conn.close()
    return {"embedded": total, "model": active_model()}


_MATRIX_CACHE = None      # dict: ids, mat, filled, max_rowid, dim — see _load_matrix
_MATRIX_LOCK = threading.Lock()


def _matrix_stats(cur):
    return cur.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM post_embeddings").fetchone()


def _empty_cache(dim=0):
    return {"ids": [], "mat": None, "filled": 0, "max_rowid": 0, "dim": dim}


def _load_matrix(force=False):
    """All embeddings as one float32 matrix, cached per process, grown in place.

    The table is ~1.1M rows x 1024-d (~4.6 GB). Reading it on every call made
    semantic_search take minutes and blow past callers' timeouts. Caching it is
    not enough on its own: the scheduler keeps embedding new posts, so keying on
    row count would invalidate constantly and reload all 4.6 GB every few
    minutes. Instead the matrix is over-allocated and topped up incrementally —
    only rows with rowid > the cached watermark are fetched, so steady state is
    a few inserts, not a full rescan. Rows stream into the preallocated array;
    collecting them in a list first would double peak memory to ~9 GB.
    """
    global _MATRIX_CACHE
    with _MATRIX_LOCK:
        conn = get_connection()
        try:
            cur = conn.cursor()
            count, _ = _matrix_stats(cur)
            cache = None if force else _MATRIX_CACHE

            if cache is not None:
                if count < cache["filled"]:
                    cache = None                      # rows removed / model reset
                elif count == cache["filled"]:
                    return cache["ids"][:cache["filled"]], cache["mat"][:cache["filled"]]

            if cache is None:
                if not count:
                    _MATRIX_CACHE = _empty_cache()
                    return [], None
                first = cur.execute("SELECT embedding FROM post_embeddings LIMIT 1").fetchone()
                dim = _from_blob(first["embedding"]).shape[0]
                cap = int(count * 1.10) + 1000        # headroom for new posts
                cache = {"ids": [None] * cap,
                         "mat": np.empty((cap, dim), dtype=np.float32),
                         "filled": 0, "max_rowid": 0, "dim": dim}
                rows = cur.execute("SELECT rowid, post_id, embedding FROM post_embeddings "
                                   "ORDER BY rowid")
            else:
                rows = cur.execute("SELECT rowid, post_id, embedding FROM post_embeddings "
                                   "WHERE rowid > ? ORDER BY rowid", (cache["max_rowid"],))

            for rid, pid, blob in rows:
                vec = _from_blob(blob)
                if vec.shape[0] != cache["dim"]:
                    continue                          # mixed dims mid-backfill
                if cache["filled"] >= cache["mat"].shape[0]:
                    newcap = max(cache["mat"].shape[0] * 2, cache["filled"] + 1)
                    bigger = np.empty((newcap, cache["dim"]), dtype=np.float32)
                    bigger[:cache["filled"]] = cache["mat"][:cache["filled"]]
                    cache["mat"] = bigger
                    cache["ids"].extend([None] * (newcap - len(cache["ids"])))
                i = cache["filled"]
                cache["mat"][i] = vec
                cache["ids"][i] = pid
                cache["filled"] = i + 1
                cache["max_rowid"] = rid

            _MATRIX_CACHE = cache
            return cache["ids"][:cache["filled"]], cache["mat"][:cache["filled"]]
        finally:
            conn.close()


def prewarm_matrix():
    """Warm the search index in the background so the first query isn't a cold load.

    Prefers the FAISS index (loads a ~1.1 GB quantised index) and only falls back to
    the full matrix when FAISS is unavailable. Disable with EMBED_PREWARM=0.
    """
    if os.getenv("EMBED_PREWARM", "1") == "0":
        return None
    if vector_index is not None and vector_index.available():
        return vector_index.prewarm()
    t = threading.Thread(target=lambda: _load_matrix(), name="embed-prewarm", daemon=True)
    t.start()
    return t


def _topk(qvec, ids, M, k, exclude=None):
    q = np.asarray(qvec, dtype=np.float32)
    q = q / (np.linalg.norm(q) + 1e-9)
    Mn = M / (np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
    sims = Mn @ q
    out = []
    for i in np.argsort(-sims):
        if exclude and ids[i] == exclude:
            continue
        out.append((ids[i], float(sims[i])))
        if len(out) >= k:
            break
    return out


def _fetch_posts(pairs):
    conn = get_connection()
    cur = conn.cursor()
    res = []
    for pid, sim in pairs:
        row = cur.execute("""SELECT id, subreddit, title, score, num_comments, permalink,
                                    created_utc, sentiment_score FROM posts WHERE id=?""", (pid,)).fetchone()
        if row:
            d = dict(row)
            d["similarity"] = round(sim, 3)
            res.append(d)
    conn.close()
    return res


def semantic_search(query, k=10):
    qv = _embed([query], input_type="query")[0]
    if vector_index is not None and vector_index.available():
        try:
            pairs = vector_index.search(qv, k)
            return {"query": query, "model": active_model(), "results": _fetch_posts(pairs)}
        except BaseException as e:
            print(f"  faiss search failed ({type(e).__name__}: {e}); matrix fallback")
    ids, M = _load_matrix()
    if not ids:
        return {"query": query, "results": [], "model": active_model()}
    return {"query": query, "model": active_model(), "results": _fetch_posts(_topk(qv, ids, M, k))}


def similar_posts(post_id, k=10):
    conn = get_connection()
    row = conn.execute("SELECT embedding FROM post_embeddings WHERE post_id=?", (post_id,)).fetchone()
    conn.close()
    if not row:
        return {"post_id": post_id, "results": [], "error": "post not embedded"}
    qv = _from_blob(row["embedding"])
    if vector_index is not None and vector_index.available():
        try:
            pairs = vector_index.search(qv, k, exclude=post_id)
            return {"post_id": post_id, "results": _fetch_posts(pairs)}
        except BaseException as e:
            print(f"  faiss search failed ({type(e).__name__}: {e}); matrix fallback")
    ids, M = _load_matrix()
    if not ids:
        return {"post_id": post_id, "results": []}
    return {"post_id": post_id, "results": _fetch_posts(_topk(qv, ids, M, k, exclude=post_id))}


def summarize_ticker(ticker, window_days=7, k=15):
    """RAG retrieval: the most thesis-relevant recent posts mentioning the ticker."""
    from datetime import datetime, timedelta
    t = ticker.upper().lstrip("$")
    since = (datetime.now() - timedelta(days=window_days)).isoformat()
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT DISTINCT source_id FROM ticker_mentions
                   WHERE ticker=? AND source_type='post' AND created_utc>=?""", (t, since))
    candidate = {r["source_id"] for r in cur.fetchall()}
    conn.close()
    if not candidate:
        return {"ticker": t, "window_days": window_days, "posts": []}
    qv = _embed([f"{t} stock bull case bear case price target catalyst earnings"], input_type="query")[0]
    # Fetch only the candidate vectors — masking the full matrix (~4.6 GB) to score a
    # few hundred posts was the expensive part of this endpoint.
    sub_ids, vecs = [], []
    cand = list(candidate)
    conn = get_connection()
    try:
        cur = conn.cursor()
        for i in range(0, len(cand), 900):
            chunk = cand[i:i + 900]
            sql = ("SELECT post_id, embedding FROM post_embeddings WHERE post_id IN (%s)"
                   % ",".join("?" * len(chunk)))
            for r in cur.execute(sql, chunk):
                sub_ids.append(r["post_id"])
                vecs.append(_from_blob(r["embedding"]))
    finally:
        conn.close()
    if not sub_ids:
        return {"ticker": t, "window_days": window_days, "posts": []}
    pairs = _topk(qv, sub_ids, np.vstack(vecs), k)
    conn = get_connection()
    cur = conn.cursor()
    posts = []
    for pid, sim in pairs:
        row = cur.execute("""SELECT title, selftext, score, sentiment_score, permalink, subreddit, created_utc
                             FROM posts WHERE id=?""", (pid,)).fetchone()
        if row:
            d = dict(row)
            d["relevance"] = round(sim, 3)
            d["selftext"] = (d.get("selftext") or "")[:800]
            posts.append(d)
    conn.close()
    return {"ticker": t, "window_days": window_days, "model": active_model(),
            "post_count": len(posts), "posts": posts}
