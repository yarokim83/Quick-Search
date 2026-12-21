"""Sidecar SQLite FTS5 trigram (positional C index) + exact QC equipment index.

Provides sub-20ms exact substring, phrase, boolean, and BM25-ranked document search
with zero duplicate body storage (content='', contentless_delete=1) and zero impact
on catalog.sqlite write locks or backup size.
"""

from collections import Counter
import os
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path

from catalog import DB, clean

TRI_DB = DB.parent / 'docs_trigram.sqlite'
TRI_TMP_DB = DB.parent / 'docs_trigram.sqlite.building'
SCHEMA_VERSION = '1'
MMAP_SIZE = 2147418112  # ~2 GiB (safe on 64-bit Windows/macOS)
CACHE_KB = -65536       # 64 MiB page cache per thread

QC_PREFIX = r'(?<![a-z0-9])q/?c[ \t]*[-‐‑–]?[ \t]*'
QC_NUMBER = re.compile(QC_PREFIX + r'([0-9]{3})(?![a-z0-9])(?:호기?)?')

_STATE_LOCK = threading.Lock()
_BUILD_LOCK = threading.Lock()
_TLS = threading.local()
_GEN = 0
_READY = False
_BUILDING = False
_PROGRESS = {'done': 0, 'total': 0, 'started_at': 0.0, 'finished_at': 0.0, 'error': ''}


def _open_ro_conn(path, mmap_size=MMAP_SIZE):
    c = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=30)
    c.execute('PRAGMA query_only=ON')
    c.execute(f'PRAGMA cache_size={CACHE_KB}')
    c.execute('PRAGMA temp_store=MEMORY')
    try:
        c.execute(f'PRAGMA mmap_size={mmap_size}')
    except sqlite3.DatabaseError:
        pass
    return c


def get_catalog_ro_conn():
    """Return a thread-local persistent read-only connection to catalog.sqlite with mmap."""
    conn = getattr(_TLS, 'cat_conn', None)
    path_str = str(DB)
    if conn is not None and getattr(_TLS, 'cat_path', None) == path_str:
        return conn
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    conn = _open_ro_conn(DB)
    _TLS.cat_conn = conn
    _TLS.cat_path = path_str
    return conn


def get_trigram_ro_conn():
    """Return a thread-local persistent read-only connection to docs_trigram.sqlite, or None if not ready."""
    if not is_ready():
        return None
    with _STATE_LOCK:
        cur_gen = _GEN
    conn = getattr(_TLS, 'tri_conn', None)
    if conn is not None and getattr(_TLS, 'tri_gen', -1) == cur_gen:
        return conn
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _TLS.tri_conn = None
    try:
        conn = _open_ro_conn(TRI_DB, mmap_size=MMAP_SIZE)
        _TLS.tri_conn = conn
        _TLS.tri_gen = cur_gen
        return conn
    except sqlite3.Error:
        return None


def _close_tls_tri():
    conn = getattr(_TLS, 'tri_conn', None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _TLS.tri_conn = None
        _TLS.tri_gen = -1


def check_existing_ready():
    """Check once whether a valid pre-built docs_trigram.sqlite already exists on disk."""
    global _READY
    if not TRI_DB.is_file():
        with _STATE_LOCK:
            _READY = False
        return False
    try:
        c = _open_ro_conn(TRI_DB, mmap_size=0)
        try:
            row = c.execute("SELECT value FROM meta WHERE key='version'").fetchone()
            ok = bool(row and row[0] == SCHEMA_VERSION)
        finally:
            c.close()
    except sqlite3.Error:
        ok = False
    with _STATE_LOCK:
        _READY = ok
    return ok


def is_ready():
    with _STATE_LOCK:
        return _READY


def get_gen():
    with _STATE_LOCK:
        return _GEN


def get_status():
    with _STATE_LOCK:
        return {
            'ready': _READY,
            'building': _BUILDING,
            'gen': _GEN,
            'done': _PROGRESS['done'],
            'total': _PROGRESS['total'],
            'error': _PROGRESS['error'],
        }


def _init_schema(c):
    c.executescript('''
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS indexed_docs(
            doc_id INTEGER PRIMARY KEY,
            size INTEGER,
            mtime INTEGER,
            indexed_at REAL,
            status TEXT
        );
        CREATE TABLE IF NOT EXISTS doc_equipment(
            num TEXT NOT NULL,
            doc_id INTEGER NOT NULL,
            body_count INTEGER NOT NULL,
            in_name INTEGER NOT NULL,
            in_path INTEGER NOT NULL,
            PRIMARY KEY (num, doc_id)
        ) WITHOUT ROWID;
        CREATE VIRTUAL TABLE IF NOT EXISTS docs_tri USING fts5(
            name, path, body,
            tokenize='trigram case_sensitive 0',
            content='',
            contentless_delete=1
        );
    ''')


def _extract_equipment_rows(doc_id, name_clean, path_clean, body_clean):
    counts = Counter()
    if body_clean and ('qc' in body_clean or 'q/c' in body_clean):
        for m in QC_NUMBER.finditer(body_clean):
            num = m.group(1)
            if counts[num] < 3:
                counts[num] += 1
    name_hits = set()
    if 'qc' in name_clean or 'q/c' in name_clean:
        for m in QC_NUMBER.finditer(name_clean):
            name_hits.add(m.group(1))
    path_hits = set()
    if 'qc' in path_clean or 'q/c' in path_clean:
        for m in QC_NUMBER.finditer(path_clean):
            path_hits.add(m.group(1))
    all_nums = set(counts) | name_hits | path_hits
    return [
        (num, doc_id, min(3, counts.get(num, 0)), 1 if num in name_hits else 0, 1 if num in path_hits else 0)
        for num in all_nums
    ]


def _normalize_for_tri(text):
    if not text:
        return ''
    return unicodedata.normalize('NFKC', text).lower()


def _supports_contentless_delete():
    mem = sqlite3.connect(':memory:')
    try:
        mem.execute(
            "CREATE VIRTUAL TABLE _chk USING fts5(x, tokenize='trigram case_sensitive 0', content='', contentless_delete=1)"
        )
        return True
    except sqlite3.Error:
        return False
    finally:
        mem.close()


def build_full(yield_sleep=0.002):
    """Build docs_trigram.sqlite atomically into a temp file and swap it into place."""
    global _READY, _BUILDING, _GEN
    if not _supports_contentless_delete():
        with _STATE_LOCK:
            _PROGRESS['error'] = 'SQLite FTS5 trigram contentless_delete unsupported'
        return False
    if not _BUILD_LOCK.acquire(blocking=False):
        return False
    with _STATE_LOCK:
        _BUILDING = True
        _PROGRESS.update({'done': 0, 'total': 0, 'started_at': time.time(), 'finished_at': 0.0, 'error': ''})

    try:
        TRI_DB.parent.mkdir(parents=True, exist_ok=True)
        for stale in (TRI_TMP_DB, Path(str(TRI_TMP_DB) + '-wal'), Path(str(TRI_TMP_DB) + '-shm')):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass

        src = _open_ro_conn(DB, mmap_size=MMAP_SIZE)
        dst = sqlite3.connect(TRI_TMP_DB, timeout=30)
        try:
            dst.execute('PRAGMA page_size=8192')
            dst.execute('PRAGMA journal_mode=OFF')
            dst.execute('PRAGMA synchronous=OFF')
            dst.execute('PRAGMA temp_store=MEMORY')
            dst.execute('PRAGMA cache_size=-131072')
            _init_schema(dst)

            total = src.execute('SELECT count(*) FROM docs WHERE present=1').fetchone()[0]
            with _STATE_LOCK:
                _PROGRESS['total'] = total

            # Process in primary-key chunks so src reader never blocks WAL checkpointing too long
            # and GIL yields between chunks so live typing stays responsive during initial build.
            last_id = 0
            done = 0
            batch_size = 500
            while True:
                rows = src.execute(
                    '''
                    SELECT id, path, size, mtime, indexed_at, status,
                           CASE WHEN status IN ('ready', 'partial') THEN body ELSE '' END
                    FROM docs
                    WHERE present=1 AND id > ?
                    ORDER BY id
                    LIMIT ?
                    ''',
                    (last_id, batch_size),
                ).fetchall()
                if not rows:
                    break
                tri_batch = []
                meta_batch = []
                eq_batch = []
                for doc_id, path, size, mtime, indexed_at, status, body in rows:
                    last_id = doc_id
                    name_clean = _normalize_for_tri(path.rsplit('/', 1)[-1])
                    path_clean = _normalize_for_tri(path)
                    body_clean = _normalize_for_tri(body) if body else ''
                    tri_batch.append((doc_id, name_clean, path_clean, body_clean))
                    meta_batch.append((doc_id, size, mtime, indexed_at, status))
                    eq_rows = _extract_equipment_rows(doc_id, name_clean, path_clean, body_clean)
                    if eq_rows:
                        eq_batch.extend(eq_rows)

                dst.execute('BEGIN')
                dst.executemany(
                    'INSERT INTO docs_tri(rowid, name, path, body) VALUES (?, ?, ?, ?)',
                    tri_batch,
                )
                dst.executemany(
                    'INSERT INTO indexed_docs(doc_id, size, mtime, indexed_at, status) VALUES (?, ?, ?, ?, ?)',
                    meta_batch,
                )
                if eq_batch:
                    dst.executemany(
                        'INSERT OR REPLACE INTO doc_equipment(num, doc_id, body_count, in_name, in_path) VALUES (?, ?, ?, ?, ?)',
                        eq_batch,
                    )
                dst.execute('COMMIT')

                done += len(rows)
                with _STATE_LOCK:
                    _PROGRESS['done'] = done
                if yield_sleep > 0:
                    time.sleep(yield_sleep)

            dst.execute('BEGIN')
            dst.execute("INSERT INTO docs_tri(docs_tri) VALUES('optimize')")
            dst.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', ('version', SCHEMA_VERSION))
            dst.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', ('built_at', str(time.time())))
            dst.execute('COMMIT')
            dst.execute('PRAGMA journal_mode=WAL')
            dst.execute('PRAGMA synchronous=NORMAL')
        finally:
            dst.close()
            src.close()

        # Swap atomically; on Windows, close our own TLS handle before replacing if it exists.
        _close_tls_tri()
        if TRI_DB.exists():
            # Clean stale WAL/SHM from previous DB before atomic replace
            for ext in ('-wal', '-shm'):
                Path(str(TRI_DB) + ext).unlink(missing_ok=True)
            for attempt in range(8):
                try:
                    os.replace(TRI_TMP_DB, TRI_DB)
                    break
                except PermissionError:
                    time.sleep(0.25 * (attempt + 1))
            else:
                os.replace(TRI_TMP_DB, TRI_DB)
        else:
            os.replace(TRI_TMP_DB, TRI_DB)

        with _STATE_LOCK:
            _GEN += 1
            _READY = True
            _PROGRESS['finished_at'] = time.time()
        return True
    except Exception as exc:
        with _STATE_LOCK:
            _PROGRESS['error'] = str(exc)[:300]
        try:
            TRI_TMP_DB.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    finally:
        with _STATE_LOCK:
            _BUILDING = False
        _BUILD_LOCK.release()


def sync_incremental(doc_ids=None):
    """Incrementally update docs_trigram.sqlite for changed/new/deleted docs."""
    global _GEN
    if not is_ready():
        return 0
    if not _BUILD_LOCK.acquire(blocking=False):
        return 0
    try:
        src = _open_ro_conn(DB, mmap_size=MMAP_SIZE)
        dst = sqlite3.connect(TRI_DB, timeout=30)
        try:
            dst.execute('PRAGMA journal_mode=WAL')
            dst.execute('PRAGMA synchronous=NORMAL')
            dst.execute('PRAGMA temp_store=MEMORY')
            if doc_ids is not None:
                ids = list(dict.fromkeys(doc_ids))
                if not ids:
                    return 0
                ph = ','.join('?' for _ in ids)
                src_rows = {
                    r[0]: r for r in src.execute(
                        f'''
                        SELECT id, path, size, mtime, indexed_at, status,
                               CASE WHEN status IN ('ready', 'partial') THEN body ELSE '' END
                        FROM docs WHERE present=1 AND id IN ({ph})
                        ''',
                        ids,
                    ).fetchall()
                }
                to_delete = [did for did in ids if did not in src_rows]
                to_upsert = list(src_rows.values())
            else:
                existing = {
                    r[0]: (r[1], r[2], r[3], r[4])
                    for r in dst.execute('SELECT doc_id, size, mtime, indexed_at, status FROM indexed_docs').fetchall()
                }
                present_ids = set()
                to_upsert_ids = []
                for doc_id, size, mtime, indexed_at, status in src.execute(
                    'SELECT id, size, mtime, indexed_at, status FROM docs WHERE present=1'
                ):
                    present_ids.add(doc_id)
                    if existing.get(doc_id) != (size, mtime, indexed_at, status):
                        to_upsert_ids.append(doc_id)
                to_delete = [did for did in existing if did not in present_ids]
                to_upsert = []
                for i in range(0, len(to_upsert_ids), 500):
                    batch = to_upsert_ids[i:i + 500]
                    ph = ','.join('?' for _ in batch)
                    to_upsert.extend(src.execute(
                        f'''
                        SELECT id, path, size, mtime, indexed_at, status,
                               CASE WHEN status IN ('ready', 'partial') THEN body ELSE '' END
                        FROM docs WHERE present=1 AND id IN ({ph})
                        ''',
                        batch,
                    ).fetchall())

            if not to_delete and not to_upsert:
                return 0

            dst.execute('BEGIN')
            for did in to_delete:
                dst.execute('DELETE FROM docs_tri WHERE rowid=?', (did,))
                dst.execute('DELETE FROM indexed_docs WHERE doc_id=?', (did,))
                dst.execute('DELETE FROM doc_equipment WHERE doc_id=?', (did,))
            for doc_id, path, size, mtime, indexed_at, status, body in to_upsert:
                dst.execute('DELETE FROM docs_tri WHERE rowid=?', (doc_id,))
                dst.execute('DELETE FROM doc_equipment WHERE doc_id=?', (doc_id,))
                name_clean = _normalize_for_tri(path.rsplit('/', 1)[-1])
                path_clean = _normalize_for_tri(path)
                body_clean = _normalize_for_tri(body) if body else ''
                dst.execute(
                    'INSERT INTO docs_tri(rowid, name, path, body) VALUES (?, ?, ?, ?)',
                    (doc_id, name_clean, path_clean, body_clean),
                )
                dst.execute(
                    'INSERT OR REPLACE INTO indexed_docs(doc_id, size, mtime, indexed_at, status) VALUES (?, ?, ?, ?, ?)',
                    (doc_id, size, mtime, indexed_at, status),
                )
                eq_rows = _extract_equipment_rows(doc_id, name_clean, path_clean, body_clean)
                if eq_rows:
                    dst.executemany(
                        'INSERT OR REPLACE INTO doc_equipment(num, doc_id, body_count, in_name, in_path) VALUES (?, ?, ?, ?, ?)',
                        eq_rows,
                    )
            dst.execute('COMMIT')
        finally:
            dst.close()
            src.close()

        with _STATE_LOCK:
            _GEN += 1
        return len(to_delete) + len(to_upsert)
    except Exception:
        return 0
    finally:
        _BUILD_LOCK.release()


def schedule_build_if_needed():
    """On startup: load existing sidecar DB immediately, or build it in a background thread."""
    if check_existing_ready():
        threading.Thread(target=sync_incremental, daemon=True).start()
        return True
    threading.Thread(target=build_full, daemon=True).start()
    return False


def _fts_quote(s):
    return '"' + s.replace('"', '""') + '"'


def query_equipment(equipment_pairs, scope='all'):
    """Exact regex-parity lookup for QC equipment numbers via doc_equipment (<0.2ms)."""
    if not equipment_pairs:
        return None
    conn = get_trigram_ro_conn()
    if conn is None:
        return None
    result = None
    body_only = (scope == 'body')
    for num, _ in equipment_pairs:
        sql = (
            'SELECT doc_id, body_count, in_name, in_path FROM doc_equipment WHERE num=? AND body_count > 0'
            if body_only
            else 'SELECT doc_id, body_count, in_name, in_path FROM doc_equipment WHERE num=?'
        )
        cur = {}
        for doc_id, bc, in_n, in_p in conn.execute(sql, (num,)):
            sc = bc if body_only else (bc + 8 * in_n + 2 * in_p)
            cur[doc_id] = sc
        if result is None:
            result = cur
        else:
            inter = {}
            for doc_id, sc in result.items():
                if doc_id in cur:
                    inter[doc_id] = sc + cur[doc_id]
            result = inter
        if not result:
            return {}
    return result


def query_trigram(required_substrs, phrases, excludes, or_groups, scope='all'):
    """Run positional trigram FTS5 query with native BM25 ranking inside SQLite C engine.

    Returns:
        tuple(dict[int, float] | None, list[str], list[str], list[list[str]])
        - scores_by_id: dict mapping doc_id -> positive BM25 score, or None if trigram can't serve positives
        - remaining_substrs: short (<3 char) required substrings still to verify
        - remaining_excludes: short (<3 char) excludes still to verify
        - remaining_or_groups: OR groups containing any <3 char alternative
    """
    conn = get_trigram_ro_conn()
    if conn is None:
        return None, list(required_substrs), list(excludes), list(or_groups)

    col_prefix = 'body:' if scope == 'body' else ''
    pos_parts = []
    rem_substrs = []
    for s in required_substrs:
        if len(s) >= 3:
            pos_parts.append(col_prefix + _fts_quote(s))
        else:
            rem_substrs.append(s)

    for ph in phrases:
        if len(ph) >= 3:
            pos_parts.append(col_prefix + _fts_quote(ph))
        else:
            rem_substrs.append(ph)

    rem_or_groups = []
    for grp in or_groups:
        if grp and all(len(alt) >= 3 for alt in grp):
            expr = ' OR '.join(col_prefix + _fts_quote(alt) for alt in grp)
            pos_parts.append(f'({expr})')
        else:
            rem_or_groups.append(grp)

    if not pos_parts:
        return None, list(required_substrs), list(excludes), list(or_groups)

    match_expr = ' AND '.join(pos_parts)
    rem_excludes = []
    neg_parts = []
    for ex in excludes:
        if len(ex) >= 3:
            neg_parts.append(col_prefix + _fts_quote(ex))
        else:
            rem_excludes.append(ex)
    if neg_parts:
        match_expr = f'({match_expr}) NOT (' + ' OR '.join(neg_parts) + ')'

    bm25_sql = 'bm25(docs_tri, 0.0, 0.0, 1.0)' if scope == 'body' else 'bm25(docs_tri, 10.0, 3.0, 1.0)'
    try:
        rows = conn.execute(
            f'SELECT rowid, {bm25_sql} FROM docs_tri WHERE docs_tri MATCH ?',
            (match_expr,),
        ).fetchall()
    except sqlite3.Error:
        return None, list(required_substrs), list(excludes), list(or_groups)

    # FTS5 bm25() returns negative values where more negative = better match.
    scores = {doc_id: max(0.0, -float(score)) for doc_id, score in rows}
    return scores, rem_substrs, rem_excludes, rem_or_groups
