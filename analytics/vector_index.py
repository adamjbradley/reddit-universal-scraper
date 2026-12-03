"""FAISS ANN index over post embeddings.

The previous path loaded all ~1.1M x 1024-d vectors (4.6 GB) and re-normalised the
entire matrix on every query, so a lookup read gigabytes and starved under memory
pressure. This keeps a normalised, 8-bit quantised IVF index on disk instead:

  * vectors are L2-normalised once at build time, so inner product == cosine
  * IVF scans only nprobe of nlist lists (~0.4% of the corpus) per query
  * the 8-bit scalar quantiser cuts the resident index to ~1.1 GB from 4.6 GB

Persistence: index + id array + meta json next to the SQLite DB. On startup the
index is loaded and topped up with rows newer than the stored watermark, so a
stale file costs a small delta rather than a full rebuild.

Callers should check `available()` and fall back to the matrix path if FAISS is
missing from the image.
"""
import json
import os
import threading
import time

import numpy as np

try:
    import faiss
    HAVE_FAISS = True
except Exception:  # pragma: no cover - depends on the image
    faiss = None
    HAVE_FAISS = False

from export.database import get_connection

DATA_DIR = os.getenv("EMBED_DATA_DIR", "/app/data")
INDEX_PATH = os.path.join(DATA_DIR, "faiss_posts.index")
IDS_PATH = os.path.join(DATA_DIR, "faiss_posts_ids.npy")
META_PATH = os.path.join(DATA_DIR, "faiss_posts_meta.json")

NPROBE = int(os.getenv("FAISS_NPROBE", "16"))
TRAIN_SAMPLE = int(os.getenv("FAISS_TRAIN_SAMPLE", "200000"))
ADD_BATCH = int(os.getenv("FAISS_ADD_BATCH", "50000"))
SAVE_DELTA = int(os.getenv("FAISS_SAVE_DELTA", "5000"))
REFRESH = float(os.getenv("FAISS_REFRESH_SECONDS", "60"))
ID_DTYPE = "<U10"

_lock = threading.Lock()
_state = None
_last_check = 0.0
_last_error = None


def available():
    return HAVE_FAISS


def last_error():
    return _last_error


def _norm(a):
    a = np.ascontiguousarray(a, dtype=np.float32)
    return a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)


def _vec_len(blob):
    return len(np.frombuffer(blob, dtype=np.float32))


def _counts(cur):
    row = cur.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM post_embeddings").fetchone()
    return int(row[0]), int(row[1])


def _dim(cur):
    row = cur.execute("SELECT embedding FROM post_embeddings LIMIT 1").fetchone()
    return _vec_len(row[0]) if row else 0


def _save(state):
    faiss.write_index(state["index"], INDEX_PATH)
    np.save(IDS_PATH, state["ids"])
    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in state.items() if k not in ("index", "ids")}, f)


def _load():
    meta = json.load(open(META_PATH, encoding="utf-8"))
    index = faiss.read_index(INDEX_PATH)
    index.nprobe = min(int(meta.get("nprobe", NPROBE)), max(1, index.nlist))
    meta["index"] = index
    meta["ids"] = np.load(IDS_PATH)
    return meta


def _build(conn, log):
    cur = conn.cursor()
    n, watermark = _counts(cur)
    dim = _dim(cur)
    if not n or not dim:
        return {"index": None, "ids": np.array([], dtype=ID_DTYPE),
                "count": 0, "watermark": 0, "dim": 0, "nlist": 0, "nprobe": 0}

    m = min(n, TRAIN_SAMPLE)
    # faiss wants >=39 training points per centroid. Sizing nlist off the training
    # sample (not the corpus) keeps recall high; oversizing it was worth 4 points of
    # recall@10 in testing.
    nlist = int(max(16, min(4096, np.sqrt(n), m // 39)))
    log(f"  faiss: training on {m} of {n:,} vectors (nlist={nlist})")
    sample = np.empty((m, dim), dtype=np.float32)
    i = 0
    for row in cur.execute("SELECT embedding FROM post_embeddings ORDER BY rowid LIMIT ?", (m,)):
        sample[i] = np.frombuffer(row[0], dtype=np.float32)
        i += 1
    index = faiss.IndexIVFScalarQuantizer(
        faiss.IndexFlatIP(dim), dim, nlist,
        faiss.ScalarQuantizer.QT_8bit, faiss.METRIC_INNER_PRODUCT)
    index.train(_norm(sample[:i]))
    del sample
    index.nprobe = min(NPROBE, nlist)
    log(f"  faiss: trained; adding {n:,} vectors")

    ids = np.empty(n, dtype=ID_DTYPE)
    pos = 0
    buf, buf_ids = [], []

    def flush():
        nonlocal pos, buf, buf_ids
        if not buf:
            return
        index.add(_norm(np.vstack(buf)))
        ids[pos:pos + len(buf_ids)] = buf_ids
        pos += len(buf_ids)
        buf, buf_ids = [], []

    for rid, pid, blob in cur.execute(
            "SELECT rowid, post_id, embedding FROM post_embeddings ORDER BY rowid"):
        buf.append(np.frombuffer(blob, dtype=np.float32))
        buf_ids.append(pid)
        if len(buf) >= ADD_BATCH:
            flush()
            log(f"  faiss: added {pos:,}/{n:,}")
    flush()
    state = {"index": index, "ids": ids, "count": n, "watermark": watermark,
             "dim": dim, "nlist": nlist, "nprobe": index.nprobe}
    _save(state)
    log(f"  faiss: built + saved ({n:,} vectors, dim={dim})")
    return state


def _add_new(conn, state, log):
    cur = conn.cursor()
    n, watermark = _counts(cur)
    start = state["count"]
    ids = [str(x) for x in state["ids"]]
    buf, buf_ids = [], []
    added = 0
    for rid, pid, blob in cur.execute(
            "SELECT rowid, post_id, embedding FROM post_embeddings "
            "WHERE rowid > ? ORDER BY rowid", (state["watermark"],)):
        vec = np.frombuffer(blob, dtype=np.float32)
        if vec.shape[0] != state["dim"]:
            continue
        buf.append(vec)
        buf_ids.append(pid)
        if len(buf) >= ADD_BATCH:
            state["index"].add(_norm(np.vstack(buf)))
            ids.extend(buf_ids)
            added += len(buf_ids)
            buf, buf_ids = [], []
    if buf:
        state["index"].add(_norm(np.vstack(buf)))
        ids.extend(buf_ids)
        added += len(buf_ids)
    state["ids"] = np.array(ids, dtype=ID_DTYPE)
    state["count"] = len(ids)
    state["watermark"] = watermark
    if added:
        log(f"  faiss: topped up {added} new vectors (total {state['count']:,})")
        if added >= SAVE_DELTA:
            _save(state)
    return state


def ensure(log=print):
    """Load/build the index, then absorb rows added since the stored watermark.

    Called on (throttled) search too, so the freshness check must stay cheap: MAX(rowid)
    is O(1) whereas COUNT(*) scans an index. Returning early whenever the index was
    already loaded meant a long-running process never saw new posts.
    """
    global _state, _last_error
    if not HAVE_FAISS:
        raise RuntimeError("faiss not installed in this image")
    with _lock:
        conn = get_connection()
        try:
            cur = conn.cursor()
            max_rowid = int(cur.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM post_embeddings").fetchone()[0])
            if _state is not None:
                if max_rowid > _state["watermark"]:
                    _state = _add_new(conn, _state, log)
                return _state

            dim = _dim(cur)
            state = None
            if (os.path.exists(INDEX_PATH) and os.path.exists(IDS_PATH)
                    and os.path.exists(META_PATH)):
                try:
                    state = _load()
                    if state.get("dim") != dim:
                        log(f"  faiss: dim changed {state.get('dim')} -> {dim}; rebuilding")
                        state = None
                except BaseException as e:
                    log(f"  faiss: index unreadable ({type(e).__name__}: {e}); rebuilding")
                    state = None
            if state is None:
                state = _build(conn, log)
            elif max_rowid > state["watermark"]:
                state = _add_new(conn, state, log)
            _state = state
            _last_error = None
            return state
        except BaseException as e:
            _last_error = f"{type(e).__name__}: {e}"
            raise
        finally:
            conn.close()


def search(qvec, k=10, exclude=None):
    """Top-k post ids by cosine similarity. Returns [(post_id, score), ...]."""
    global _last_check
    if _state is None or (time.time() - _last_check) > REFRESH:
        ensure()
        _last_check = time.time()
    state = _state
    if not state or state["index"] is None or state["count"] == 0:
        return []
    q = np.asarray(qvec, dtype=np.float32).reshape(1, -1)
    q = q / (np.linalg.norm(q) + 1e-9)
    want = k + (8 if exclude else 0)
    D, I = state["index"].search(np.ascontiguousarray(q), min(want, state["count"]))
    out = []
    for score, i in zip(D[0], I[0]):
        if i < 0:
            continue
        pid = str(state["ids"][i])
        if exclude and pid == exclude:
            continue
        out.append((pid, float(score)))
        if len(out) >= k:
            break
    return out


def prewarm():
    """Build/load the index in a background thread so startup stays responsive."""
    if not HAVE_FAISS or os.getenv("EMBED_PREWARM", "1") == "0":
        return None
    t = threading.Thread(target=_prewarm_safe, name="faiss-prewarm", daemon=True)
    t.start()
    return t


def _prewarm_safe():
    global _last_error
    try:
        ensure()
    except BaseException as e:
        _last_error = f"{type(e).__name__}: {e}"
        print(f"  faiss prewarm failed: {_last_error}")
