#!/usr/bin/env python3
"""BOM-proof atomic editor (edit-gauntlet SPEC implementation, Python).

Guarantees: UTF-8 output without BOM (reading strips BOM), per-file
newline preservation, atomic writes (temp file in same directory +
rename, no temp leftovers), .pre-edit.bak backups unless disabled,
JSON parse-check before any write, count and hash guards that leave
the target byte-identical on failure. Batch validates every op in
memory first (all-or-nothing across files) and prints a unified diff
per changed file. Serve is JSONL on stdin/stdout (async pool allowed).
"""
import os
import sys

# Heavy stdlib modules (argparse, difflib, hashlib, json, re, tempfile) are
# imported lazily inside the branches that need them: measured on this host,
# importing all of them at startup cost tens of ms per cold invocation
# (tempfile alone measured ~27ms over the `python -c pass` floor).

ENC = "utf-8"
BOM = b"\xef\xbb\xbf"
_UTF16_LE_BOM = b"\xff\xfe"
_UTF16_BE_BOM = b"\xfe\xff"
WRITE_OPS = ("replace", "json-set", "write", "append", "toml-set", "env-set", "regex")


class OpError(Exception):
    pass


class _CliError(Exception):
    """Command-line parse failure: main() reports it via fail() (rc 2)."""


def sniff_encoding(raw):
    if raw.startswith(_UTF16_LE_BOM):
        return "utf-16-le"
    if raw.startswith(_UTF16_BE_BOM):
        return "utf-16-be"
    if raw.startswith(BOM):
        return "utf-8"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        if b"\x00" in raw[:8192]:
            return "utf-8"
        return "latin-1"
    return "utf-8"


def has_bom(raw):
    return raw.startswith(BOM) or raw.startswith(_UTF16_LE_BOM) or raw.startswith(_UTF16_BE_BOM)


def decode_raw(raw, enc=None):
    if enc is None:
        enc = sniff_encoding(raw)
    if enc == "utf-16-le":
        body = raw[len(_UTF16_LE_BOM):] if raw.startswith(_UTF16_LE_BOM) else raw
        return body.decode("utf-16-le"), enc
    if enc == "utf-16-be":
        body = raw[len(_UTF16_BE_BOM):] if raw.startswith(_UTF16_BE_BOM) else raw
        return body.decode("utf-16-be"), enc
    if enc == "latin-1":
        return raw.decode("latin-1"), enc
    body = raw[len(BOM):] if raw.startswith(BOM) else raw
    return body.decode("utf-8"), enc


def _clean_decode_msg(exc):
    enc = str(getattr(exc, "encoding", "") or "").lower()
    if enc.startswith("latin"):
        return "cannot encode as latin-1 text"
    if enc.startswith("utf-16") or enc.startswith("utf16"):
        return "cannot decode as utf-16 text"
    return "cannot decode as utf-8 text"


def decode_once(raw):
    """Single-decode sniff+decode: (text, enc). Raises UnicodeDecodeError
    exactly where sniff_encoding reports utf-8/utf-16 and decode_raw
    would fail (BOM8-invalid body, NUL8k-invalid, truncated UTF-16)."""
    if raw.startswith(_UTF16_LE_BOM):
        return raw[len(_UTF16_LE_BOM):].decode("utf-16-le"), "utf-16-le"
    if raw.startswith(_UTF16_BE_BOM):
        return raw[len(_UTF16_BE_BOM):].decode("utf-16-be"), "utf-16-be"
    if raw.startswith(BOM):
        return decode_raw(raw, "utf-8")
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        if b"\x00" in raw[:8192]:
            raise
        return raw.decode("latin-1"), "latin-1"


def _decode_fail_msg(raw, path):
    if raw.startswith(_UTF16_LE_BOM) or raw.startswith(_UTF16_BE_BOM):
        return f"{path}: cannot decode as utf-16 text"
    return f"{path}: cannot decode as utf-8 text"


def decode_strict(raw, path):
    try:
        return decode_once(raw)
    except UnicodeDecodeError:
        raise OpError(_decode_fail_msg(raw, path))


def encode_text(text, enc):
    if text.startswith("\ufeff"):
        text = text[1:]
    if enc == "utf-16-le":
        return _UTF16_LE_BOM + text.encode("utf-16-le")
    if enc == "utf-16-be":
        return _UTF16_BE_BOM + text.encode("utf-16-be")
    if enc == "latin-1":
        try:
            return text.encode("latin-1")
        except UnicodeEncodeError:
            raise OpError("cannot encode as latin-1 text")
    return text.encode("utf-8")


def decode_clean(raw, path):
    try:
        text, enc = decode_once(raw)
    except UnicodeDecodeError:
        if not (raw.startswith(_UTF16_LE_BOM) or raw.startswith(_UTF16_BE_BOM)) and b"\x00" in raw[:8192]:
            raise OpError(f"{path}: binary file (refusing to decode as text)")
        raise OpError(_decode_fail_msg(raw, path))
    if enc == "utf-8" and b"\x00" in raw[:8192]:
        raise OpError(f"{path}: binary file (refusing to decode as text)")
    if enc.startswith("utf-16") and "\x00" in text:
        raise OpError(f"{path}: binary file (refusing to decode as text)")
    return text, enc


def read_text(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    text, _enc = decode_strict(raw, path)
    return text, raw


def dominant_nl(text):
    # Equivalent to '"\r\n" in text' but the find("\r") scan is much
    # faster on multi-MB text; step across rare lone CRs.
    i = text.find("\r")
    while i >= 0:
        if text[i + 1:i + 2] == "\n":
            return "\r\n"
        i = text.find("\r", i + 1)
    return "\n"


def to_file_nl(fragment, nl):
    f = fragment.replace("\r\n", "\n").replace("\r", "\n")
    return f.replace("\n", nl) if nl == "\r\n" else f


_sha256_impl = None


def sha256_hex(raw):
    global _sha256_impl
    if _sha256_impl is None:
        try:
            from _hashlib import openssl_sha256 as _f
        except ImportError:
            import hashlib as _h

            _f = _h.sha256
        _sha256_impl = _f
    return _sha256_impl(raw).hexdigest()


_LOCK_THREAD_LOCKS = {}
_LOCK_THREAD_GUARD = None
_LOCK_MOD = None
_LOCK_DIR_READY = False


def _lock_dir():
    base = os.environ.get("TEMP") or os.environ.get("TMP") or os.environ.get("TMPDIR")
    if not base:
        base = "/tmp" if os.name != "nt" else os.path.abspath(".")
    return os.path.join(base, "forgers-locks")


_LOCK_SHA = None


def _lock_key(path):
    global _LOCK_SHA
    ap = os.path.abspath(path)
    if os.name == "nt":
        ap = os.path.normcase(ap)
    raw = os.fsencode(ap)
    if _LOCK_SHA is None:
        try:
            from _sha2 import sha256 as _sha2_fn
        except ImportError:
            _sha2_fn = None
        if _sha2_fn is not None:
            _LOCK_SHA = lambda b: _sha2_fn(b).hexdigest()
        else:
            _LOCK_SHA = sha256_hex
    return _LOCK_SHA(raw)


def _lock_offset(key):
    return int(key[:12], 16) + 1


def _lock_file():
    global _LOCK_DIR_READY
    d = _lock_dir()
    if not _LOCK_DIR_READY:
        os.makedirs(d, exist_ok=True)
        _LOCK_DIR_READY = True
    return os.path.join(d, "targets.lock")


def _os_lock(fd, key):
    global _LOCK_MOD
    if _LOCK_MOD is None:
        if os.name == "nt":
            import msvcrt

            _LOCK_MOD = msvcrt
        else:
            import fcntl

            _LOCK_MOD = fcntl
    mod = _LOCK_MOD
    off = _lock_offset(key)
    if os.name == "nt":
        import time

        deadline = time.monotonic() + 60.0
        delay = 0.001
        while True:
            os.lseek(fd, off, os.SEEK_SET)
            try:
                mod.locking(fd, mod.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise OpError(f"{key[:12]}: timed out waiting for file lock")
                time.sleep(delay)
                if delay < 0.008:
                    delay *= 2
    else:
        mod.lockf(fd, mod.LOCK_EX, 1, off)


def _os_unlock(fd, key):
    mod = _LOCK_MOD
    if mod is None:
        return
    off = _lock_offset(key)
    if os.name == "nt":
        os.lseek(fd, off, os.SEEK_SET)
        mod.locking(fd, mod.LK_UNLCK, 1)
    else:
        mod.lockf(fd, mod.LOCK_UN, 1, off)


class _PathLocks:
    """Cross-process exclusive locks serializing read-modify-write per target.

    Each target maps to one byte of a shared lock file under
    %TEMP%/forgers-locks at offset (first 48 bits of sha256 of the
    normcased absolute target path) + 1, held with an OS byte-range lock.
    The OS drops the lock when the process exits or is killed, so no stale
    lock can remain. Multiple paths are acquired in sorted key order (no
    deadlock); threads inside one process take a per-key mutex first because
    Windows locks are per-process.
    """

    __slots__ = ("_keys", "_tls", "_fd", "_locked")

    def __init__(self, paths):
        self._keys = sorted({_lock_key(p) for p in paths if p is not None})
        self._tls = []
        self._fd = None
        self._locked = []

    def __enter__(self):
        if not self._keys:
            return self
        global _LOCK_THREAD_GUARD
        th = sys.modules.get("threading")
        try:
            if th is not None and th.active_count() > 1:
                if _LOCK_THREAD_GUARD is None:
                    _LOCK_THREAD_GUARD = th.Lock()
                for key in self._keys:
                    with _LOCK_THREAD_GUARD:
                        tl = _LOCK_THREAD_LOCKS.get(key)
                        if tl is None:
                            tl = _LOCK_THREAD_LOCKS[key] = th.Lock()
                    tl.acquire()
                    self._tls.append(tl)
            fd = os.open(_lock_file(), os.O_RDWR | os.O_CREAT, 0o666)
            self._fd = fd
            for key in self._keys:
                _os_lock(fd, key)
                self._locked.append(key)
        except BaseException:
            self._release()
            raise
        return self

    def _release(self):
        fd = self._fd
        if fd is not None:
            self._fd = None
            while self._locked:
                key = self._locked.pop()
                try:
                    _os_unlock(fd, key)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        while self._tls:
            self._tls.pop().release()

    def __exit__(self, exc_type, exc, tb):
        self._release()
        return False


def _mkstemp(dir_path):
    # tempfile.mkstemp equivalent (same naming scheme) without importing
    # tempfile, whose import cost ~27ms over the interpreter floor here.
    for _ in range(100):
        candidate = os.path.join(dir_path, f".edit-{os.getpid()}-{os.urandom(6).hex()}.tmp")
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        return fd, candidate
    raise OSError("cannot create temp file")


def write_atomic(path, text, backup=True, sync=True, enc="utf-8", orig_bytes=None):
    if os.path.islink(path):
        if not os.path.exists(path):
            raise OpError(f"{path}: dangling symlink (refusing to write)")
        target = os.path.realpath(path)
    else:
        # No final-component link to resolve: an absolute logical path
        # names the same file through any symlinked parent directory,
        # and temp+rename/backup beside it land in the same place.
        target = os.path.abspath(path)
    data = encode_text(text, enc)
    assert not data.startswith(BOM), "refusing to emit a BOM"
    d = os.path.dirname(target)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    try:
        st_nlink = os.stat(target).st_nlink
        existed = True
    except OSError:
        st_nlink = 1
        existed = False
    if backup and existed:
        # orig_bytes: caller already holds the target's current bytes
        # (batch/standalone state), so the backup needs no re-read.
        if orig_bytes is None:
            with open(target, "rb") as fh:
                orig_bytes = fh.read()
        with open(target + ".pre-edit.bak", "wb") as fh:
            fh.write(orig_bytes)
    if st_nlink > 1:
        # Hardlinked target: write in place so every link keeps the same
        # inode (temp+rename would silently break the link set).
        with open(target, "r+b") as fh:
            fh.seek(0)
            fh.truncate(0)
            fh.write(data)
            fh.flush()
            if sync:
                os.fsync(fh.fileno())
        return
    fd, tmp = _mkstemp(d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if sync:
                os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _strip_jsonc(text):
    """Strict-JSON view of JSONC text: comments removed, trailing commas dropped.

    Strings are copied verbatim (comment markers inside strings survive).
    Used only to parse-check JSONC; the stored bytes keep their comments.
    """
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j == -1 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
        else:
            out.append(c)
            i += 1
    stripped = "".join(out)
    out = []
    i = 0
    n = len(stripped)
    while i < n:
        c = stripped[i]
        if c == '"':
            j = i + 1
            while j < n:
                if stripped[j] == "\\":
                    j += 2
                    continue
                if stripped[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(stripped[i:j])
            i = j
        elif c == ",":
            j = i + 1
            while j < n and stripped[j] in " \t\r\n":
                j += 1
            if j < n and stripped[j] in "}]":
                i += 1
            else:
                out.append(c)
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def check_json(path, text):
    if path.lower().endswith(".json"):
        import json

        try:
            json.loads(text)
        except json.JSONDecodeError as e:
            try:
                json.loads(_strip_jsonc(text))
                return
            except Exception:
                pass
            raise OpError(f"{path}: invalid JSON ({e.msg} line {e.lineno} col {e.colno})")


def frag_text(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    text, _enc = decode_strict(raw, path)
    return text


def fail(msg):
    print(f"edit.py: error: {msg}", file=sys.stderr)
    return 2


def _write_stdout(text):
    # Write LF-terminated bytes directly: sys.stdout text mode on Windows
    # translates "\n" to CRLF, which makes batch diffs unapplyable by git.
    data = text.encode("utf-8") if isinstance(text, str) else text
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        try:
            buf.write(data)
            buf.flush()
            return
        except Exception:
            pass
    sys.stdout.write(data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else text)
    sys.stdout.flush()


def parse_count(spec):
    if spec is None:
        return ("eq", 1)
    if isinstance(spec, bool):
        raise OpError(f"invalid count spec {spec!r}")
    if isinstance(spec, int):
        return ("eq", spec)
    s = str(spec).strip()
    if s.lower() == "any":
        return ("any", 0)
    if s.startswith(">="):
        return ("min", int(s[2:].strip()))
    return ("eq", int(s))


def count_ok(found, spec):
    kind, n = spec
    if kind == "any":
        return True
    if kind == "min":
        return found >= n
    return found == n


def apply_replace(text, old, new, count_spec, nl):
    if old == "":
        raise OpError("replace: old must not be empty")
    old = to_file_nl(old, nl)
    new = to_file_nl(new, nl)
    found = text.count(old)
    if not count_ok(found, count_spec):
        kind, n = count_spec
        want = "any" if kind == "any" else (f">={n}" if kind == "min" else str(n))
        raise OpError(f"count guard failed (expected {want}, found {found})")
    return text.replace(old, new), found


def _compile_regex(pattern):
    import re

    try:
        return re.compile(_translate_re_backrefs(pattern))
    except re.error as e:
        raise OpError(f"unsupported regex construct: {e}")


def _parse_repl_tokens(repl, rx):
    tokens = []
    lit = []
    i = 0
    n = len(repl)

    def flush():
        if lit:
            tokens.append(("lit", "".join(lit)))
            lit.clear()

    while i < n:
        c = repl[i]
        if c != "\\":
            lit.append(c)
            i += 1
            continue
        if i + 1 >= n:
            raise OpError("unsupported regex construct: trailing backslash")
        nxt = repl[i + 1]
        if nxt == "\\":
            lit.append("\\")
            i += 2
            continue
        if nxt in "123456789":
            g = int(nxt)
            if g > rx.groups:
                raise OpError(f"unsupported regex construct: \\{g}")
            flush()
            tokens.append(("group", g))
            i += 2
            continue
        if nxt == "g":
            if i + 2 < n and repl[i + 2] == "<":
                j = repl.find(">", i + 3)
                if j == -1:
                    raise OpError("unsupported regex construct: \\g<")
                name = repl[i + 3:j]
                if name.isdigit():
                    g = int(name)
                    if g > rx.groups:
                        raise OpError(f"unsupported regex construct: \\g<{name}>")
                    flush()
                    tokens.append(("group", g))
                elif name in rx.groupindex:
                    flush()
                    tokens.append(("name", name))
                else:
                    raise OpError(f"unsupported regex construct: \\g<{name}>")
                i = j + 1
                continue
            raise OpError("unsupported regex construct: \\g")
        raise OpError(f"unsupported regex construct: \\{nxt}")
    flush()
    return tokens


def apply_regex(text, pattern, repl, count_spec, nl):
    if pattern is None or repl is None:
        raise OpError("regex needs pattern and new")
    if not isinstance(pattern, str):
        pattern = str(pattern)
    if not isinstance(repl, str):
        repl = str(repl)
    if pattern == "":
        raise OpError("regex: pattern must not be empty")
    pat = to_file_nl(pattern, nl)
    repl_t = to_file_nl(repl, nl)
    rx = _compile_regex(pat)
    tokens = _parse_repl_tokens(repl_t, rx)

    def _fn(m):
        parts = []
        for kind, val in tokens:
            if kind == "lit":
                parts.append(val)
            else:
                got = m.group(val)
                parts.append(got if got is not None else "")
        return "".join(parts)

    if len(tokens) == 1 and tokens[0][0] == "lit" and "\\" not in tokens[0][1]:
        cur, made = rx.subn(tokens[0][1], text)
    else:
        cur, made = rx.subn(_fn, text)
    if not count_ok(made, count_spec):
        kind, n = count_spec
        want = "any" if kind == "any" else (f">={n}" if kind == "min" else str(n))
        raise OpError(f"count guard failed (expected {want}, found {made})")
    return cur, made


_INT_RE = None
_FLOAT_RE = None


def parse_value(raw, type_name):
    """SPEC auto: true/false->bool, integer->int, float->float, null->null, else str."""
    global _INT_RE, _FLOAT_RE

    type_name = type_name or "auto"
    if not isinstance(raw, str):
        if type_name == "str":
            if isinstance(raw, bool):
                return "true" if raw else "false"
            if raw is None:
                return "null"
            return str(raw)
        if type_name == "int":
            return int(raw)
        if type_name == "float":
            return float(raw)
        if type_name == "bool":
            return bool(raw)
        return raw
    if type_name == "str":
        return raw
    low = raw.lower()
    if type_name == "bool":
        if low in ("true", "1"):
            return True
        if low in ("false", "0"):
            return False
        raise OpError(f"invalid bool value {raw!r}")
    if type_name == "int":
        return int(raw)
    if type_name == "float":
        return float(raw)
    # auto
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if _INT_RE is None:
        import re as _re

        _INT_RE = _re.compile(r"^[+-]?\d+$")
        _FLOAT_RE = _re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
    if _INT_RE.match(raw):
        return int(raw)
    if _FLOAT_RE.match(raw) and ("." in raw or "e" in low):
        return float(raw)
    return raw


def _json_path_exists(obj, keys):
    cur = obj
    for seg in keys:
        if isinstance(cur, dict):
            if seg not in cur:
                return False
            cur = cur[seg]
        elif isinstance(cur, list):
            if not str(seg).isdigit():
                return False
            idx = int(seg)
            if idx >= len(cur):
                return False
            cur = cur[idx]
        else:
            return False
    return True


def _json_skip_ws(text, i):
    # Whitespace plus JSONC comments (// and /* */) between tokens. Strict
    # JSON contains neither, so this is a no-op for plain JSON spans.
    n = len(text)
    while i < n:
        if text[i] in " \t\r\n":
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j == -1 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        break
    return i


def _json_value_end(text, i):
    n = len(text)
    if i >= n:
        raise ValueError("unexpected end of JSON")
    c = text[i]
    if c == '"':
        i += 1
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                return i + 1
            i += 1
        raise ValueError("unterminated string")
    if c in "{[":
        depth = 0
        while i < n:
            ch = text[i]
            if ch == '"':
                i = _json_value_end(text, i)
                continue
            if text.startswith("//", i):
                j = text.find("\n", i)
                i = n if j == -1 else j
                continue
            if text.startswith("/*", i):
                j = text.find("*/", i + 2)
                i = n if j == -1 else j + 2
                continue
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise ValueError("unterminated container")
    j = i
    while (
        j < n
        and text[j] not in " \t\r\n,}]"
        and not text.startswith("//", j)
        and not text.startswith("/*", j)
    ):
        j += 1
    return j


def _json_find_span(text, keys):
    """Locate (start,end) of the value for dotted keys in raw JSON text.

    Scanner respects strings/escapes and bracket nesting. For duplicate
    object keys the last occurrence wins, matching json.loads semantics.
    Returns None when the path cannot be located in the text.
    """
    try:
        import json as _json

        pos = _json_skip_ws(text, 0)
        if pos >= len(text) or text[pos] not in "{[":
            return None
        cur = pos
        for seg_index, seg in enumerate(keys):
            last = seg_index == len(keys) - 1
            if text[cur] == "{":
                i = _json_skip_ws(text, cur + 1)
                if i < len(text) and text[i] == "}":
                    return None
                found = None
                while i < len(text):
                    i = _json_skip_ws(text, i)
                    if i < len(text) and text[i] == "}":
                        break
                    if i >= len(text) or text[i] != '"':
                        return None
                    ks = i
                    ke = _json_value_end(text, i)
                    try:
                        kstr = _json.loads(text[ks:ke])
                    except Exception:
                        return None
                    i = _json_skip_ws(text, ke)
                    if i >= len(text) or text[i] != ":":
                        return None
                    i = _json_skip_ws(text, i + 1)
                    vs = i
                    ve = _json_value_end(text, i)
                    if kstr == seg:
                        found = (vs, ve)
                    i = _json_skip_ws(text, ve)
                    if i < len(text) and text[i] == ",":
                        i += 1
                        continue
                    if i < len(text) and text[i] == "}":
                        break
                    return None
                if found is None:
                    return None
                if last:
                    return found
                cur = found[0]
                if cur >= len(text) or text[cur] not in "{[":
                    return None
            elif text[cur] == "[":
                if not str(seg).isdigit():
                    return None
                want = int(seg)
                i = _json_skip_ws(text, cur + 1)
                if i < len(text) and text[i] == "]":
                    return None
                found = None
                idx = 0
                while i < len(text):
                    i = _json_skip_ws(text, i)
                    if i < len(text) and text[i] == "]":
                        break
                    vs = i
                    ve = _json_value_end(text, i)
                    if idx == want:
                        found = (vs, ve)
                        break
                    i = _json_skip_ws(text, ve)
                    if i < len(text) and text[i] == ",":
                        i += 1
                        idx += 1
                        continue
                    return None
                if found is None:
                    return None
                if last:
                    return found
                cur = found[0]
                if cur >= len(text) or text[cur] not in "{[":
                    return None
            else:
                return None
        return None
    except Exception:
        return None


def apply_json_set(text, key, value, type_name):
    import json

    nl = dominant_nl(text)
    strict = True
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        try:
            obj = json.loads(_strip_jsonc(text))
            strict = False
        except Exception:
            raise OpError(f"invalid JSON ({e.msg} line {e.lineno} col {e.colno})")
    if not isinstance(obj, dict):
        raise OpError("top level is not a JSON object")
    keys = str(key).split(".")
    val = parse_value(value, type_name)
    if _json_path_exists(obj, keys):
        span = _json_find_span(text, keys)
        if span is not None:
            start, end = span
            compact = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
            return text[:start] + compact + text[end:]
        if not strict:
            raise OpError("cannot set key in JSONC file: comments would be lost by a structured rewrite")
    elif not strict:
        raise OpError("cannot create key in JSONC file: comments would be lost by a structured rewrite")
    cur = obj
    for k in keys[:-1]:
        if isinstance(cur, dict):
            nxt = cur.get(k)
            if not isinstance(nxt, (dict, list)):
                nxt = {}
                cur[k] = nxt
            cur = nxt
        elif isinstance(cur, list) and k.isdigit():
            idx = int(k)
            while len(cur) <= idx:
                cur.append({})
            if not isinstance(cur[idx], (dict, list)):
                cur[idx] = {}
            cur = cur[idx]
        else:
            raise OpError(f"cannot descend into {type(cur).__name__} at {k!r}")
    last = keys[-1]
    if isinstance(cur, dict):
        cur[last] = val
    elif isinstance(cur, list) and last.isdigit():
        idx = int(last)
        while len(cur) <= idx:
            cur.append(None)
        cur[idx] = val
    else:
        raise OpError(f"cannot set {last!r} on {type(cur).__name__}")
    out = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    return to_file_nl(out, nl)


def core_check(files):
    lines = []
    bad = 0
    for path in files:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as e:
            lines.append(f"{path}: ERROR {e}")
            bad += 1
            continue
        bom = has_bom(raw)
        try:
            text, enc = decode_once(raw)
            decodable = True
        except UnicodeDecodeError:
            text = None
            enc = "utf-8"
            decodable = False
        if decodable:
            nl = "CRLF" if "\r\n" in text else "LF"
        else:
            nl = "CRLF" if b"\r\n" in raw else "LF"
        js = "-"
        if decodable and enc != "latin-1" and path.lower().endswith(".json"):
            import json

            try:
                json.loads(text)
                js = "ok"
            except json.JSONDecodeError:
                js = "INVALID"
                bad += 1
        if bom:
            bad += 1
        lines.append(
            f"{path}: bytes={len(raw)} bom={'true' if bom else 'false'} "
            f"nl={nl} json={js} sha256={sha256_hex(raw)[:12]}"
        )
    return "\n".join(lines), bad


def _elide_line(line):
    if len(line) > 200:
        return line[:200] + f"...[+{len(line) - 200} chars]"
    return line


def _core_read_whole(path, head=None, tail=None, lines=None, full=False, meta=None):
    with open(path, "rb") as fh:
        raw = fh.read()
    text, _enc = decode_clean(raw, path)
    ls = text.splitlines()
    if meta is not None:
        meta["sha256"] = sha256_hex(raw)
        meta["raw_len"] = len(raw)
        meta["line_count"] = len(ls)
    if lines:
        a, _, b = str(lines).partition("-")
        start = max(1, int(a)) if a.strip() else 1
        end = int(b) if b.strip() else len(ls)
        ls = ls[start - 1:end]
    elif head is not None:
        ls = ls[:int(head)]
    elif tail is not None:
        n = int(tail)
        ls = ls[-n:] if n > 0 else []
    if not full:
        ls = [_elide_line(line) for line in ls]
    return "\n".join(ls) + ("\n" if ls else "")


class _ReadFallback(Exception):
    """Windowed streaming cannot prove whole-file equivalence; use whole read."""


def _read_header_guard(fh, path):
    """First-8KB guard shared by streaming reads (mirrors decode_clean tiers)."""
    fh.seek(0)
    head8 = fh.read(8192)
    if head8.startswith(_UTF16_LE_BOM) or head8.startswith(_UTF16_BE_BOM):
        raise _ReadFallback
    if b"\x00" in head8:
        raise OpError(f"{path}: binary file (refusing to decode as text)")
    fh.seek(0)


def _decode_window(data):
    if data.startswith(BOM):
        data = data[len(BOM):]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _ReadFallback


def _stream_prefix(fh, need_nl):
    chunks = []
    nl = 0
    for raw_line in fh:
        chunks.append(raw_line)
        nl += raw_line.count(b"\n")
        if nl >= need_nl:
            break
    return b"".join(chunks)


def _stream_window(fh, win_start, win_end):
    """Chunked forward window: validate every read byte with an incremental
    UTF-8 decoder, count newlines per chunk in C, retain only chunks from
    the window-start line onward. _ReadFallback on any exotic break byte
    before the window end, preserving whole-read splitlines semantics."""
    import codecs

    fh.seek(0)
    dec = codecs.getincrementaldecoder("utf-8")("strict")
    kept = []
    nl = 0
    pos = 0
    start_byte = None
    end_byte = None
    while True:
        chunk = fh.read(262144)
        if not chunk:
            break
        try:
            dec.decode(chunk)
        except UnicodeDecodeError:
            raise _ReadFallback
        if _exotic_breaks_present(chunk):
            raise _ReadFallback
        c = chunk.count(b"\n")
        if start_byte is None and nl + c >= win_start - 1:
            p = 0
            for _ in range((win_start - 1) - nl):
                p = chunk.find(b"\n", p) + 1
            start_byte = pos + p
            kept.append(chunk[p:])
        elif start_byte is not None:
            kept.append(chunk)
        if win_end is not None and end_byte is None and nl + c >= win_end:
            p = 0
            for _ in range(win_end - nl):
                p = chunk.find(b"\n", p) + 1
            end_byte = pos + p
            break
        nl += c
        pos += len(chunk)
    try:
        dec.decode(b"", final=True)
    except UnicodeDecodeError:
        raise _ReadFallback
    if start_byte is None:
        return []
    if end_byte is not None and end_byte <= start_byte:
        return []
    data = b"".join(kept)
    if end_byte is not None:
        data = data[:end_byte - start_byte]
    return _decode_window(data).splitlines()


def _stream_tail(fh, n):
    if n <= 0:
        return b""
    fh.seek(0, 2)
    size = fh.tell()
    data = b""
    pos = size
    while pos > 0:
        step = 65536 if pos > 65536 else pos
        pos -= step
        fh.seek(pos)
        data = fh.read(step) + data
        if data.count(b"\n") > n:
            break
    if pos > 0:
        # Align to just after a newline byte (never inside a UTF-8
        # multibyte sequence); the n+1 newline condition above guarantees
        # at least n complete lines remain after the partial fragment.
        idx = data.find(b"\n")
        data = data[idx + 1:]
    return data


def core_read(path, head=None, tail=None, lines=None, full=False, meta=None):
    if meta is not None:
        return _core_read_whole(path, head, tail, lines, full=full, meta=meta)
    # Window bounds with exactly the whole-read parse semantics.
    win_start = 1
    win_end = None  # None = to EOF
    tail_n = None
    if lines:
        a, _, b = str(lines).partition("-")
        win_start = max(1, int(a)) if a.strip() else 1
        win_end = int(b) if b.strip() else None
    elif head is not None:
        win_end = int(head)
    elif tail is not None:
        tail_n = int(tail)
    if tail_n is not None and tail_n < 0:
        return _core_read_whole(path, head, tail, lines, full=full)
    try:
        with open(path, "rb") as fh:
            _read_header_guard(fh, path)
            if tail_n is not None:
                text = _decode_window(_stream_tail(fh, tail_n))
                ls_all = text.splitlines()
                ls = ls_all[-tail_n:] if tail_n > 0 else []
            else:
                if win_end is not None and win_end < 0:
                    text = _decode_window(_stream_prefix(fh, float("inf")))
                    ls = text.splitlines()[win_start - 1:win_end]
                elif win_end == 0:
                    ls = []
                else:
                    ls = _stream_window(fh, win_start, win_end)
    except _ReadFallback:
        return _core_read_whole(path, head, tail, lines, full=full)
    if not full:
        ls = [_elide_line(line) for line in ls]
    return "\n".join(ls) + ("\n" if ls else "")


_IDENTITY_TABLE = bytes(range(256))
_EXOTIC_DEL = bytes(b for b in range(256) if b not in (0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0xC2, 0x85, 0xE2, 0x80, 0xA8, 0xA9))
_EXOTIC_DEL_NCR = bytes(b for b in range(256) if b not in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0xC2, 0x85, 0xE2, 0x80, 0xA8, 0xA9))
_EXOTIC_SINGLES = b"\x0b\x0c\x1c\x1d\x1e"
_EXOTIC_SINGLES_CR = b"\x0b\x0c\x1c\x1d\x1e\r"


def _exotic_breaks_present(raw, include_cr=True):
    # One C translate pass keeps only exotic-candidate bytes; multi-byte
    # U+0085/U+2028/U+2029 sequences are then confirmed with `in` probes.
    kept = raw.translate(_IDENTITY_TABLE, delete=_EXOTIC_DEL if include_cr else _EXOTIC_DEL_NCR)
    if not kept:
        return False
    singles = _EXOTIC_SINGLES_CR if include_cr else _EXOTIC_SINGLES
    for b in singles:
        if b in kept:
            return True
    return b"\xc2\x85" in raw or b"\xe2\x80\xa8" in raw or b"\xe2\x80\xa9" in raw


def _re_bytes_ok(pattern):
    """Conservative allowlist for whole-content bytes-regex grep: no anchors,
    no boundary/space classes, no lookarounds, no DOTALL/MULTILINE flags, no
    literal newline/carriage-return in the pattern. Anything else falls back
    to the per-line str oracle."""
    if not pattern.isascii() or "\n" in pattern or "\r" in pattern:
        return False
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        c = pattern[i]
        if c == "\\":
            if i + 1 >= n:
                return False
            nxt = pattern[i + 1]
            if nxt in "AZbBsSnrN":
                return False
            if nxt == "x" and pattern[i + 2:i + 4].lower() in ("0a", "0d"):
                return False
            i += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif not in_class and c in "^$":
            return False
        elif not in_class and c == "(" and pattern[i + 1:i + 2] == "?":
            nxt = pattern[i + 2:i + 3]
            if nxt in ("=", "!", "("):
                return False
            if nxt == "<" and pattern[i + 3:i + 4] in ("=", "!"):
                return False
            if nxt == "#":
                return False
            if nxt not in ("P", ":"):
                j = i + 2
                flags = []
                while j < n and pattern[j] not in ":)":
                    flags.append(pattern[j])
                    j += 1
                flags = "".join(flags)
                if "s" in flags or "m" in flags or "(" in flags:
                    return False
        i += 1
    return True


_RE_BYTES_CACHE = {}


def _bytes_rx(pat, icase):
    key = (pat, icase)
    r = _RE_BYTES_CACHE.get(key)
    if r is None:
        import re

        r = re.compile(pat.encode("ascii"), re.IGNORECASE if icase else 0)
        if len(_RE_BYTES_CACHE) < 64:
            _RE_BYTES_CACHE[key] = r
    return r


_O_BINARY = getattr(os, "O_BINARY", 0)


def _read_file_raw(path):
    # os.open + os.read skips Python's buffered-file object setup; on a tree
    # of hundreds of small files (grep -r) that overhead dominated the scan.
    fd = os.open(path, os.O_RDONLY | _O_BINARY)
    try:
        first = os.read(fd, 262144)
        if len(first) < 262144:
            return first
        # Large file: rewind and read it in one fstat-sized syscall so a
        # whole-file grep does not pay a chunked-read + join copy.
        remaining = os.fstat(fd).st_size
        os.lseek(fd, 0, 0)
        b = os.read(fd, remaining)
        chunks = [b]
        while True:
            b = os.read(fd, 4194304)
            if not b:
                break
            chunks.append(b)
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)
    finally:
        os.close(fd)


def _grep_scan(args):
    path, rx, needle, max_hits, fast_read = args
    try:
        if fast_read:
            raw = _read_file_raw(path)
        else:
            with open(path, "rb") as fh:
                raw = fh.read()
    except OSError:
        return [], []
    if needle is not None and needle.isascii() and "\n" not in needle and "\r" not in needle \
            and not raw.startswith(_UTF16_LE_BOM) and not raw.startswith(_UTF16_BE_BOM) \
            and not raw.startswith(BOM) and b"\x00" not in raw[:8192] \
            and not _exotic_breaks_present(raw):
        if not raw:
            return [], []
        nb = needle.encode("ascii")
        hits = []
        n = len(raw)
        pos = 0
        counted_to = 0
        line_no = 1
        while pos <= n:
            idx = raw.find(nb, pos)
            if idx < 0 or idx >= n:
                break
            line_no += raw.count(b"\n", counted_to, idx)
            counted_to = idx
            ls = raw.rfind(b"\n", 0, idx) + 1
            le = raw.find(b"\n", idx)
            if le < 0:
                le = n
            lb = raw[ls:le]
            try:
                line = lb.decode("utf-8")
            except UnicodeDecodeError:
                line = lb.decode("latin-1")
            hits.append((path, line_no, line))
            if len(hits) >= max_hits:
                break
            pos = le + 1
        return hits, []
    if rx is not None:
        pat = rx.pattern
        if pat.isascii() and _re_bytes_ok(pat) and raw.isascii() \
                and not raw.startswith(_UTF16_LE_BOM) and not raw.startswith(_UTF16_BE_BOM) \
                and not raw.startswith(BOM) and b"\x00" not in raw[:8192] \
                and raw.count(b"\r") == raw.count(b"\r\n") \
                and not _exotic_breaks_present(raw, include_cr=False):
            import re as _re

            try:
                rxb = _bytes_rx(pat, bool(rx.flags & _re.IGNORECASE))
            except _re.error:
                rxb = None
            if rxb is not None:
                hits = []
                counted_to = 0
                breaks = 0
                last_line = 0
                n = len(raw)
                fell_back = False
                for m in rxb.finditer(raw):
                    g = m.group()
                    if b"\n" in g or b"\r" in g:
                        fell_back = True
                        break
                    s = m.start()
                    breaks += raw.count(b"\n", counted_to, s)
                    counted_to = s
                    ln = breaks + 1
                    if ln == last_line:
                        continue
                    ls = raw.rfind(b"\n", 0, s) + 1
                    if ls >= n:
                        continue
                    le = raw.find(b"\n", s)
                    if le < 0:
                        le = n
                    lb = raw[ls:le]
                    if lb.endswith(b"\r"):
                        lb = lb[:-1]
                    hits.append((path, ln, lb.decode("ascii")))
                    last_line = ln
                    if len(hits) >= max_hits:
                        break
                if not fell_back:
                    return hits, []
    try:
        text, enc = decode_once(raw)
    except UnicodeDecodeError:
        return [], [path]
    if enc == "utf-8":
        if b"\x00" in raw[:8192]:
            return [], [path]
    elif enc != "latin-1":
        if "\x00" in text:
            return [], [path]
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        if (needle in line) if needle is not None else rx.search(line):
            hits.append((path, i, line))
            if len(hits) >= max_hits:
                break
    return hits, []


def _translate_re_backrefs(pattern):
    # Python re has \1..\9 but no \k<name> / \k'name' spellings; translate
    # those to (?P=name) outside character classes. Escaped pairs (including
    # a literal backslash) pass through untouched.
    out = []
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n:
            nxt = pattern[i + 1]
            if not in_class and nxt == "k" and i + 2 < n and pattern[i + 2] in "<'":
                close = ">" if pattern[i + 2] == "<" else "'"
                j = pattern.find(close, i + 3)
                if j != -1:
                    name = pattern[i + 3:j]
                    if name.isidentifier():
                        out.append(f"(?P={name})")
                        i = j + 1
                        continue
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if c == "[" and not in_class:
            in_class = True
        elif c == "]" and in_class:
            in_class = False
        out.append(c)
        i += 1
    return "".join(out)


def _compile_glob_segs(slow):
    import fnmatch
    import re

    out = []
    for s in slow:
        if s == "**":
            out.append(None)
        elif s == "*":
            out.append((0, ""))
        elif "*" not in s and "?" not in s and "[" not in s:
            out.append((1, s))
        elif s.startswith("*.") and "*" not in s[1:] and "?" not in s and "[" not in s:
            out.append((2, s[1:]))
        elif s.endswith("*") and "*" not in s[:-1] and "?" not in s and "[" not in s:
            out.append((3, s[:-1]))
        else:
            out.append((4, re.compile(fnmatch.translate(s))))
    return out


def _glob_match_segs(psegs, tsegs):
    memo = {}

    def seg_ok(m, text):
        k = m[0]
        if k == 0:
            return True
        if k == 1:
            return text == m[1]
        if k == 2:
            return text.endswith(m[1])
        if k == 3:
            return text.startswith(m[1])
        return m[1].match(text) is not None

    def rec(i, j):
        key = (i, j)
        if key in memo:
            return memo[key]
        if i >= len(psegs):
            res = j >= len(tsegs)
        elif psegs[i] is None:
            res = False
            for k in range(j, len(tsegs) + 1):
                if rec(i + 1, k):
                    res = True
                    break
        elif j >= len(tsegs):
            res = False
        elif not seg_ok(psegs[i], tsegs[j]):
            res = False
        else:
            res = rec(i + 1, j + 1)
        memo[key] = res
        return res

    return rec(0, 0)


def _walk_files_rel(base):
    if os.path.basename(os.path.normpath(base)).lower() == ".git":
        return
    stack = [(base, "")]
    while stack:
        d, prefix = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() != ".git":
                        stack.append((e.path, prefix + e.name + "/"))
                    continue
                if not e.is_file():
                    continue
            except OSError:
                continue
            yield e.path, prefix + e.name


def core_glob(patterns, root="."):
    if patterns is None:
        return []
    if isinstance(patterns, str):
        patterns = [patterns]
    results = set()
    for raw in patterns:
        pat = str(raw).replace("\\", "/")
        if pat == "":
            continue
        is_abs = pat.startswith("/") or (len(pat) >= 2 and pat[0].isalpha() and pat[1] == ":")
        if is_abs:
            segs = pat.split("/")
            gi = None
            for idx, s in enumerate(segs):
                if "*" in s or "?" in s or "[" in s:
                    gi = idx
                    break
            if gi is None:
                prefix = segs[:-1]
                suffix = segs[-1:]
            else:
                prefix = segs[:gi]
                suffix = segs[gi:]
            suffix = [s for s in suffix if s != ""]
            if not suffix:
                continue
            nonempty = [s for s in prefix if s != ""]
            if pat.startswith("//"):
                base = "//" + "/".join(nonempty)
            elif pat.startswith("/"):
                base = "/" + "/".join(nonempty)
            else:
                base = "/".join(nonempty)
                if base.endswith(":"):
                    base += "/"
            if base == "":
                base = "/"
            slow = _compile_glob_segs([s.lower() for s in suffix])
            for full, rel in _walk_files_rel(base):
                tsegs = [s.lower() for s in rel.split("/")]
                if _glob_match_segs(slow, tsegs):
                    results.add(full.replace("\\", "/"))
        else:
            p = pat
            while p.startswith("./"):
                p = p[2:]
            segs = [s for s in p.split("/") if s != "" and s != "."]
            if not segs:
                continue
            ups = 0
            while segs and segs[0] == "..":
                ups += 1
                segs.pop(0)
            if not segs:
                continue
            base = str(root) if root else "."
            if ups:
                base = os.path.normpath(os.path.join(base, *([".."] * ups)))
                prefix_out = "../" * ups
            else:
                prefix_out = ""
            slow = _compile_glob_segs([s.lower() for s in segs])
            for full, rel in _walk_files_rel(base):
                tsegs = [s.lower() for s in rel.split("/")]
                if _glob_match_segs(slow, tsegs):
                    results.add(prefix_out + rel)
    return sorted(results)


def _expand_grep_paths(paths, glob_pat=None):
    import fnmatch
    import re

    out = []
    g_lower = str(glob_pat).lower() if glob_pat else None
    g_re = re.compile(fnmatch.translate(g_lower)) if g_lower is not None else None
    for p in paths:
        sp = str(p)
        if os.path.isdir(sp):
            if os.path.basename(os.path.normpath(sp)).lower() == ".git":
                continue
            collected = []
            for full, rel in _walk_files_rel(sp):
                collected.append((rel, full, os.path.basename(full)))
            collected.sort(key=lambda t: t[0])
            for rel, full, fn in collected:
                if g_re is not None and not (
                    g_re.match(fn.lower()) is not None
                    or g_re.match(rel.lower()) is not None
                ):
                    continue
                out.append(full)
        else:
            out.append(sp)
    return out


def _grep_scan_parallel(jobs):
    """Scan files on a few raw worker threads. Whole-file scans are I/O
    bound (open/read per file), so contiguous slices go to each worker;
    using _thread directly avoids importing concurrent.futures/logging,
    which cost more than the scans on a grep -r of small files."""
    import _thread

    n = len(jobs)
    workers = 8 if n < 64 else 16
    if workers > n:
        workers = n
    step = (n + workers - 1) // workers
    parts = [(i, i + step if i + step < n else n) for i in range(0, n, step)]
    results = [None] * n
    err = [None]
    lock = _thread.allocate_lock()
    remaining = [len(parts)]

    def run(start, stop):
        try:
            r = [_grep_scan(j) for j in jobs[start:stop]]
        except BaseException as e:
            lock.acquire()
            if err[0] is None:
                err[0] = e
            lock.release()
        else:
            lock.acquire()
            results[start:stop] = r
            lock.release()
        lock.acquire()
        remaining[0] -= 1
        lock.release()

    started = 0
    for start, stop in parts:
        try:
            _thread.start_new_thread(run, (start, stop))
            started += 1
        except Exception:
            break
    for start, stop in parts[started:]:
        run(start, stop)
    while True:
        lock.acquire()
        done = remaining[0] <= 0
        lock.release()
        if done:
            break
        import time

        time.sleep(0.0002)
    if err[0] is not None:
        raise err[0]
    return results


def core_grep(pattern, files, ignore_case=False, max_matches=200, full=False, glob_pat=None):
    pat = str(pattern)
    # Literal fast path: a pattern with no regex metacharacters (and no
    # case folding, whose Unicode semantics differ from str casing) is a
    # plain substring search; it never imports re.
    _META = ".^$*+?{}[]|()\\"
    needle = pat if (not ignore_case and not any(c in _META for c in pat)) else None
    rx = None
    if needle is None:
        import re

        try:
            rx = re.compile(_translate_re_backrefs(pat), re.IGNORECASE if ignore_case else 0)
        except re.error as e:
            raise OpError(f"unsupported regex construct: {e}")
    files = _expand_grep_paths(list(files), glob_pat)
    max_matches = int(max_matches)
    cap = max_matches if max_matches > 0 else None
    per_file = (cap + 1) if cap is not None else float("inf")
    fast_read = len(files) >= 4
    jobs = [(p, rx, needle, per_file, fast_read) for p in files]
    skipped = []
    if len(files) >= 4:
        results = _grep_scan_parallel(jobs)
    else:
        results = [_grep_scan(j) for j in jobs]
    out = []
    truncated = False
    for hits, skip in results:
        skipped.extend(skip)
        for p, i, line in hits:
            if cap is not None and len(out) >= cap:
                truncated = True
                continue
            content = line if full else _elide_line(line)
            out.append(f"{p}:{i}:{content}")
    return "\n".join(out), len(out), skipped, truncated


def core_hash(files):
    lines = []
    for path in files:
        with open(path, "rb") as fh:
            lines.append(f"{sha256_hex(fh.read())}  {path}")
    return "\n".join(lines)


def core_run(op):
    import subprocess

    timeout = op.get("timeout", 120)
    try:
        timeout = int(timeout) if timeout is not None else 120
    except (TypeError, ValueError):
        timeout = 120
    argv = op.get("argv")
    if argv:
        cmd = list(argv)
        shell = False
    elif op.get("cmd") is not None or op.get("command") is not None:
        cmd_str = op.get("cmd") if op.get("cmd") is not None else op.get("command")
        if os.name == "nt":
            cmd = ["powershell", "-NoProfile", "-Command", str(cmd_str)]
            shell = False
        else:
            cmd = str(cmd_str)
            shell = True
    else:
        raise OpError("run: needs argv or cmd")
    # never inherit our stdin: in serve mode it is the control channel
    has_input = "input" in op and op.get("input") is not None
    input_data = op.get("input") if has_input else None
    if input_data is not None and not isinstance(input_data, str):
        input_data = str(input_data)
    r = subprocess.run(
        cmd,
        shell=shell,
        cwd=op.get("cwd"),
        capture_output=True,
        stdin=subprocess.DEVNULL if input_data is None else None,
        input=input_data,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    out = r.stdout or ""
    if r.stderr:
        out += ("[stderr]\n" + r.stderr) if out else r.stderr
    if len(out) > 8000:
        out = out[:8000] + "\n...[truncated]"
    if r.returncode != 0:
        raise OpError(f"exit {r.returncode}: {out.strip()}")
    return out if out.strip() else "exit 0 (no output)"


def op_hash_prefix(op):
    for k in ("hash", "expect_hash", "expected_hash", "hash_prefix"):
        v = op.get(k)
        if v:
            return str(v)
    return None


def op_path(op):
    for k in ("path", "file"):
        v = op.get(k)
        if v is not None and str(v) != "":
            return str(v)
    return None


def state_for(path, cache):
    key = os.path.abspath(path)
    if key in cache:
        return cache[key]
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        raw = None
    if raw is not None:
        text, enc = decode_clean(raw, path)
        st = {
            "path": path,
            "existed": True,
            "inmem": True,
            "original_text": text,
            "original_raw": raw,
            "current": text,
            "enc": enc,
            "backup": True,
            "sync": True,
        }
    else:
        st = {
            "path": path,
            "existed": False,
            "inmem": False,
            "original_text": "",
            "original_raw": None,
            "current": "",
            "enc": "utf-8",
            "backup": True,
            "sync": True,
        }
    cache[key] = st
    return st


def check_op_hash(state, op):
    prefix = op_hash_prefix(op)
    if not prefix:
        return
    want = prefix.lower()
    candidates = []
    if state["original_raw"] is not None:
        candidates.append(sha256_hex(state["original_raw"]))
    if state["inmem"]:
        candidates.append(sha256_hex(encode_text(state["current"], state.get("enc", "utf-8"))))
    if not candidates:
        raise OpError(f"{state['path']}: hash guard failed (file does not exist, expected prefix {prefix})")
    if not any(c.startswith(want) for c in candidates):
        raise OpError(
            f"{state['path']}: hash guard failed (expected prefix {prefix}, "
            f"actual {candidates[0][:12]})"
        )


def _op_text(op):
    if "text" in op and op["text"] is not None:
        t = op["text"]
    elif op.get("from"):
        return frag_text(str(op["from"]))
    elif op.get("from_file"):
        return frag_text(str(op["from_file"]))
    else:
        raise OpError("missing text")
    if isinstance(t, bytes):
        decoded, _enc = decode_strict(t, "text")
        return decoded
    if not isinstance(t, str):
        raise OpError("text must be a string")
    return t


def _split_lines_keep(text):
    lines = []
    i = 0
    while i < len(text):
        j = text.find("\n", i)
        if j == -1:
            lines.append(text[i:])
            break
        lines.append(text[i:j + 1])
        i = j + 1
    return lines


def _line_parts(line):
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _toml_split_dotted(s):
    parts = []
    cur = []
    in_b = in_l = False
    i = 0
    while i < len(s):
        c = s[i]
        if in_b:
            cur.append(c)
            if c == "\\" and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 2
                continue
            if c == '"':
                in_b = False
        elif in_l:
            cur.append(c)
            if c == "'":
                in_l = False
        elif c == '"':
            in_b = True
            cur.append(c)
        elif c == "'":
            in_l = True
            cur.append(c)
        elif c == ".":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur).strip())
    return parts


def _toml_unquote(seg):
    seg = seg.strip()
    if len(seg) >= 2 and seg[0] == '"' and seg[-1] == '"':
        import json

        try:
            return json.loads(seg)
        except Exception:
            return seg[1:-1]
    if len(seg) >= 2 and seg[0] == "'" and seg[-1] == "'":
        return seg[1:-1]
    return seg


def _toml_segments(s):
    return [_toml_unquote(p) for p in _toml_split_dotted(str(s))]


def _toml_render_key(seg):
    import re

    if re.fullmatch(r"[A-Za-z0-9_-]+", str(seg)):
        return str(seg)
    import json

    return json.dumps(str(seg), ensure_ascii=False)


def _toml_render_section(segs):
    return ".".join(_toml_render_key(s) for s in segs)


def _toml_serialize(val):
    if val is None:
        raise OpError("null has no TOML representation")
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        import json

        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_toml_serialize(v) for v in val) + "]"
    if isinstance(val, dict):
        inner = ", ".join(f"{_toml_render_key(k)} = {_toml_serialize(v)}" for k, v in val.items())
        return "{" + inner + "}"
    raise OpError(f"toml-set: unsupported value type {type(val).__name__}")


def _toml_parse_key_at(core, pos):
    import json
    import re

    segs = []
    n = len(core)
    while True:
        while pos < n and core[pos] in " \t":
            pos += 1
        if pos >= n:
            return None
        if core[pos] == '"':
            j = pos + 1
            while j < n:
                if core[j] == "\\":
                    j += 2
                    continue
                if core[j] == '"':
                    break
                j += 1
            if j >= n:
                return None
            try:
                segs.append(json.loads(core[pos:j + 1]))
            except Exception:
                segs.append(core[pos + 1:j])
            pos = j + 1
        elif core[pos] == "'":
            j = core.find("'", pos + 1)
            if j == -1:
                return None
            segs.append(core[pos + 1:j])
            pos = j + 1
        else:
            m = re.match(r"[A-Za-z0-9_-]+", core[pos:])
            if not m:
                return None
            segs.append(m.group(0))
            pos += m.end()
        while pos < n and core[pos] in " \t":
            pos += 1
        if pos < n and core[pos] == ".":
            pos += 1
            continue
        break
    return segs, pos


def _toml_value_end(core, start):
    i = start
    n = len(core)
    in_str = None
    while i < n:
        c = core[i]
        if in_str == '"':
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = None
            i += 1
            continue
        if in_str == "'":
            if c == "'":
                in_str = None
            i += 1
            continue
        if c in "\"'":
            in_str = c
        elif c == "#":
            break
        i += 1
    end = i
    while end > start and core[end - 1] in " \t":
        end -= 1
    return end


def apply_toml_set(text, key, value, type_name):
    import re

    val = parse_value(value, type_name)
    serialized = _toml_serialize(val)
    if key is None or str(key) == "":
        raise OpError("toml-set needs key")
    key_segs = _toml_segments(str(key))
    if not key_segs or any(s == "" for s in key_segs):
        raise OpError(f"toml-set: invalid key {key!r}")
    target_section = key_segs[:-1]
    final_key = key_segs[-1]
    nl = dominant_nl(text) if text else "\n"
    lines = _split_lines_keep(text)
    cores = []
    endings = []
    for ln in lines:
        c, e = _line_parts(ln)
        cores.append(c)
        endings.append(e)
    headers = []
    infos = [None] * len(lines)
    cur_section = []
    for idx, core in enumerate(cores):
        stripped = core.strip()
        if stripped == "" or stripped.startswith("#"):
            continue
        lstripped = core.lstrip(" \t")
        if lstripped.startswith("[["):
            close = lstripped.find("]]")
            if close != -1:
                rest = lstripped[close + 2:].strip()
                if rest == "" or rest.startswith("#"):
                    segs = _toml_segments(lstripped[2:close])
                    headers.append((idx, segs, True))
                    cur_section = segs
                    continue
        elif lstripped.startswith("["):
            close = lstripped.find("]")
            if close != -1:
                rest = lstripped[close + 1:].strip()
                if rest == "" or rest.startswith("#"):
                    segs = _toml_segments(lstripped[1:close])
                    headers.append((idx, segs, False))
                    cur_section = segs
                    continue
        pos = len(core) - len(core.lstrip(" \t"))
        parsed = _toml_parse_key_at(core, pos)
        if parsed is not None:
            ksegs, kend = parsed
            p = kend
            while p < len(core) and core[p] in " \t":
                p += 1
            if p < len(core) and core[p] == "=":
                infos[idx] = (list(cur_section), ksegs, p)
    if target_section:
        for _idx, segs, is_array in headers:
            if is_array and segs == target_section:
                raise OpError(
                    f"toml-set: array table [[{_toml_render_section(target_section)}]] target is unsupported"
                )
    for idx, info in enumerate(infos):
        if info is not None and info[0] + info[1] == key_segs:
            core = cores[idx]
            eq = info[2]
            vstart = eq + 1
            while vstart < len(core) and core[vstart] in " \t":
                vstart += 1
            vend = _toml_value_end(core, vstart)
            lines[idx] = core[:vstart] + serialized + core[vend:] + endings[idx]
            return "".join(lines)
    insert_line = f"{_toml_render_key(final_key)} = {serialized}"
    if target_section:
        found_idx = None
        for hidx, segs, is_array in headers:
            if not is_array and segs == target_section:
                found_idx = hidx
                break
        if found_idx is None:
            prefix = "".join(lines)
            if prefix and not prefix.endswith("\n"):
                prefix += nl
            return prefix + f"[{_toml_render_section(target_section)}]{nl}{insert_line}{nl}"
        boundary = len(lines)
        for hidx, _segs, _arr in headers:
            if hidx > found_idx:
                boundary = hidx
                break
    else:
        boundary = headers[0][0] if headers else len(lines)
    if boundary > 0 and lines[boundary - 1] and not lines[boundary - 1].endswith("\n"):
        lines[boundary - 1] += nl
    lines.insert(boundary, insert_line + nl)
    return "".join(lines)


def _env_serialize(val):
    if isinstance(val, bool):
        s = "true" if val else "false"
    elif val is None:
        s = "null"
    elif isinstance(val, int):
        s = str(val)
    elif isinstance(val, float):
        s = repr(val)
    elif isinstance(val, str):
        s = val
    else:
        s = str(val)
    if "\n" in s or "\r" in s:
        raise OpError("env-set: newline in value is not supported")
    if any(ch.isspace() for ch in s) or "#" in s or '"' in s:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _env_value_end(core, start):
    rest = core[start:]
    if rest.startswith('"'):
        i = 1
        while i < len(rest):
            if rest[i] == "\\":
                i += 2
                continue
            if rest[i] == '"':
                return start + i + 1
            i += 1
        return len(core)
    if rest.startswith("'"):
        j = rest.find("'", 1)
        return len(core) if j == -1 else start + j + 1
    i = 0
    while i < len(rest):
        if rest[i] == "#" and i > 0 and rest[i - 1] in " \t":
            end = start + i
            while end > start and core[end - 1] in " \t":
                end -= 1
            return end
        i += 1
    return len(core)


def apply_env_set(text, key, value, type_name):
    import re

    key_str = str(key) if key is not None else ""
    if "." in key_str:
        raise OpError("env-set: key must be a variable name without dots")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_str):
        raise OpError(f"env-set: invalid variable name {key_str!r}")
    val = parse_value(value, type_name)
    serialized = _env_serialize(val)
    nl = dominant_nl(text) if text else "\n"
    lines = _split_lines_keep(text)
    pat = re.compile(r"^(\s*(?:export[ \t]+)?" + re.escape(key_str) + r"[ \t]*=)(.*)$")
    for idx, line in enumerate(lines):
        core, ending = _line_parts(line)
        m = pat.match(core)
        if not m:
            continue
        vstart = len(m.group(1))
        while vstart < len(core) and core[vstart] in " \t":
            vstart += 1
        vend = _env_value_end(core, vstart)
        lines[idx] = core[:vstart] + serialized + core[vend:] + ending
        return "".join(lines)
    prefix = "".join(lines)
    if prefix and not prefix.endswith("\n"):
        prefix += nl
    return prefix + f"{key_str}={serialized}{nl}"


def apply_op_to_state(state, op, cache=None, actions=None):
    """Apply one write op in memory. Returns replacement count or None."""
    kind = op.get("op") or op.get("kind")
    if kind == "set":
        kind = "json-set"
    if state.get("deleted") or state.get("renamed_away"):
        raise OpError(f"{state['path']}: file was deleted or renamed earlier in this batch")
    if kind == "delete":
        path = state["path"]
        if os.path.isdir(path) and not os.path.islink(path):
            raise OpError(f"{path}: is a directory")
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        check_op_hash(state, op)
        backup_val = op.get("backup") is not False and not op.get("no_backup")
        state["delete_backup"] = backup_val
        if op.get("backup") is False:
            state["backup"] = False
        if op.get("sync") is False:
            state["sync"] = False
        snapshot = state["current"]
        state["deleted"] = True
        state["tombstone"] = True
        if actions is not None:
            actions.append(
                {
                    "type": "delete",
                    "path": path,
                    "backup": backup_val,
                    "state": state,
                    "snapshot_text": snapshot,
                }
            )
        return None
    if kind == "rename":
        path = state["path"]
        if os.path.isdir(path) and not os.path.islink(path):
            raise OpError(f"{path}: is a directory")
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        dest_raw = op.get("to") or op.get("dest") or op.get("new_path") or op.get("destination")
        if dest_raw is None or str(dest_raw) == "":
            raise OpError(f"{path}: rename needs to")
        dest = str(dest_raw)
        check_op_hash(state, op)
        if os.path.abspath(dest) == os.path.abspath(path):
            raise OpError(f"{dest}: rename destination exists (same as source)")
        if cache is None:
            cache = {os.path.abspath(path): state}
        dest_state = state_for(dest, cache)
        revived = bool(dest_state.get("deleted") or dest_state.get("renamed_away"))
        if not revived and (dest_state["inmem"] or dest_state["existed"] or os.path.lexists(dest)):
            raise OpError(f"{dest}: rename destination exists")
        snapshot = state["current"]
        dest_state["deleted"] = False
        dest_state["renamed_away"] = False
        dest_state["tombstone"] = False
        dest_state["current"] = snapshot
        dest_state["inmem"] = True
        dest_state["enc"] = state.get("enc", "utf-8")
        dest_state["renamed_from"] = path
        dest_state["rename_snapshot"] = snapshot
        dest_state["revived"] = revived
        dest_state["backup"] = state.get("backup", True)
        state["renamed_away"] = True
        state["tombstone"] = True
        if actions is not None:
            actions.append(
                {
                    "type": "rename",
                    "from": path,
                    "to": dest,
                    "src_state": state,
                    "dst_state": dest_state,
                    "snapshot_text": snapshot,
                }
            )
        return None
    if kind not in WRITE_OPS:
        raise OpError(f"unknown op {kind!r}")
    if op.get("backup") is False:
        state["backup"] = False
    if op.get("sync") is False:
        state["sync"] = False
    path = state["path"]
    check_op_hash(state, op)
    nl = dominant_nl(state["current"]) if state["current"] else "\n"
    found = None
    if kind == "write":
        text = _op_text(op)
        cur = to_file_nl(text.lstrip("\ufeff") if text.startswith("\ufeff") else text, nl)
        state["current"] = cur
        state["inmem"] = True
    elif kind == "append":
        frag = _op_text(op)
        if frag.startswith("\ufeff"):
            frag = frag[1:]
        state["current"] = state["current"] + to_file_nl(frag, nl)
        state["inmem"] = True
    elif kind == "replace":
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        old = op.get("old")
        new = op.get("new")
        if old is None and op.get("old_file"):
            old = frag_text(str(op["old_file"]))
        if new is None and op.get("new_file"):
            new = frag_text(str(op["new_file"]))
        if old is None or new is None:
            raise OpError(f"{path}: replace needs old and new")
        if not isinstance(old, str):
            old = str(old)
        if not isinstance(new, str):
            new = str(new)
        try:
            cur, found = apply_replace(state["current"], old, new, parse_count(op.get("count", "1")), nl)
        except OpError as e:
            raise OpError(f"{path}: {e}")
        state["current"] = cur
    elif kind == "regex":
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        pattern = op.get("pattern")
        if pattern is None:
            pattern = op.get("old")
        new = op.get("new")
        if new is None:
            new = op.get("repl")
        if new is None:
            new = op.get("replacement")
        if pattern is None or new is None:
            raise OpError(f"{path}: regex needs pattern and new")
        if not isinstance(pattern, str):
            pattern = str(pattern)
        if not isinstance(new, str):
            new = str(new)
        try:
            cur, found = apply_regex(state["current"], pattern, new, parse_count(op.get("count", "1")), nl)
        except OpError as e:
            raise OpError(f"{path}: {e}")
        state["current"] = cur
    elif kind == "json-set":
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        if op.get("key") is None:
            raise OpError(f"{path}: json-set needs key")
        try:
            state["current"] = apply_json_set(
                state["current"], op["key"], op.get("value"), op.get("type", "auto")
            )
        except OpError as e:
            raise OpError(f"{path}: {e}")
    elif kind == "toml-set":
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        if op.get("key") is None:
            raise OpError(f"{path}: toml-set needs key")
        try:
            state["current"] = apply_toml_set(
                state["current"], op["key"], op.get("value"), op.get("type", "auto")
            )
        except OpError as e:
            raise OpError(f"{path}: {e}")
    elif kind == "env-set":
        if not state["inmem"]:
            raise OpError(f"{path}: file does not exist")
        if op.get("key") is None:
            raise OpError(f"{path}: env-set needs key")
        try:
            state["current"] = apply_env_set(
                state["current"], op["key"], op.get("value"), op.get("type", "auto")
            )
        except OpError as e:
            raise OpError(f"{path}: {e}")
    check_json(path, state["current"])
    if state.get("enc", "utf-8") == "latin-1":
        encode_text(state["current"], "latin-1")
    return found


def normalize_op(op):
    op = dict(op)
    p = op_path(op)
    if p is not None:
        op["file"] = p
    h = op_hash_prefix(op)
    if h:
        op["expect_hash"] = h
    return op


def _execute_events(actions):
    """Run delete/rename filesystem effects in recorded op order."""
    for ev in actions:
        if ev["type"] == "delete":
            p = ev["path"]
            if not os.path.lexists(p):
                continue
            if ev["backup"]:
                os.replace(p, p + ".pre-edit.bak")
            else:
                os.unlink(p)
        elif ev["type"] == "rename":
            src = ev["from"]
            dst = ev["to"]
            parent = os.path.dirname(dst)
            if parent:
                os.makedirs(parent, exist_ok=True)
            src_state = ev["src_state"]
            need_write = (not os.path.lexists(src)) or ev["snapshot_text"] != src_state.get(
                "original_text", ""
            )
            if need_write:
                write_atomic(
                    src,
                    ev["snapshot_text"],
                    backup=src_state.get("backup", True),
                    sync=src_state.get("sync", True),
                    enc=src_state.get("enc", "utf-8"),
                    orig_bytes=src_state.get("original_raw"),
                )
            os.replace(src, dst)


def core_file_op(op):
    op = normalize_op(op)
    kind = "json-set" if op.get("op") == "set" else op.get("op")
    op["op"] = kind
    path = op.get("file")
    if not path and kind == "rename":
        path = op.get("from")
        if path:
            op["path"] = path
            op["file"] = path
    if not path:
        raise OpError(f"{kind}: missing file/path")
    lock_paths = [path]
    if kind == "rename":
        dest_raw = op.get("to") or op.get("dest") or op.get("new_path") or op.get("destination")
        if dest_raw:
            lock_paths.append(str(dest_raw))
    with _PathLocks(lock_paths):
        return _core_file_op_locked(op, kind, path)


def _core_file_op_locked(op, kind, path):
    cache = {}
    state = state_for(path, cache)
    if kind in ("delete", "rename"):
        actions = []
        apply_op_to_state(state, op, cache=cache, actions=actions)
        _execute_events(actions)
        _serve_cache_drop(path)
        if kind == "delete":
            suffix = " (backup at " + path + ".pre-edit.bak)" if state.get("delete_backup") else ""
            return f"deleted {path}{suffix}"
        dest = op.get("to") or op.get("dest") or op.get("new_path") or op.get("destination")
        if dest:
            _serve_cache_drop(str(dest))
        return f"renamed {path} -> {dest}"
    # backup/sync defaults: absent means true (see apply_op_to_state)
    found = apply_op_to_state(state, op)
    write_atomic(path, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    _serve_cache_drop(path)
    if kind == "write":
        return f"written {path} ({len(encode_text(state['current'], state.get('enc', 'utf-8')))} bytes)"
    if kind == "append":
        return f"appended {path}"
    if kind == "replace":
        return f"{found} replacement(s) in {path}"
    if kind == "regex":
        return f"{found} replacement(s) in {path}"
    return f"set {op.get('key')} in {path}"


def op_files(op):
    files = op.get("files")
    if files is None:
        f = op_path(op)
        if f is not None:
            files = [f]
        else:
            files = []
    if isinstance(files, str):
        files = [files]
    return list(files)


_SERVE_READ_CACHE = {}
_SERVE_FILE_CACHE = {}
_SERVE_FILE_MAX_BYTES = 48 * 1024 * 1024
_SERVE_FILE_MAX_TOTAL = 96 * 1024 * 1024
_SERVE_READ_LOCK = None


def _serve_read_lock():
    global _SERVE_READ_LOCK
    if _SERVE_READ_LOCK is None:
        import threading

        _SERVE_READ_LOCK = threading.Lock()
    return _SERVE_READ_LOCK


def _serve_cache_drop(path):
    ap = os.path.abspath(path)
    lock = _serve_read_lock()
    with lock:
        for k in [k for k in _SERVE_READ_CACHE if os.path.abspath(k[0]) == ap]:
            del _SERVE_READ_CACHE[k]
        _SERVE_FILE_CACHE.pop(ap, None)


def _serve_read_window(p, head, tail, lines, mtime_ns, size):
    """Windowed serve read over a per-file cache of decoded lines. The file
    is read, hashed and split once per (mtime_ns, size); later windows in the
    same serve session only slice the cached line list. Returns None when
    the file is too large to cache (caller falls back to a whole read)."""
    if size > _SERVE_FILE_MAX_BYTES:
        return None
    ap = os.path.abspath(p)
    lock = _serve_read_lock()
    ent = None
    with lock:
        cand = _SERVE_FILE_CACHE.get(ap)
        if cand is not None and cand["mtime_ns"] == mtime_ns and cand["size"] == size:
            _SERVE_FILE_CACHE[ap] = _SERVE_FILE_CACHE.pop(ap)
            ent = cand
    if ent is None:
        with open(p, "rb") as fh:
            raw = fh.read()
        text, _enc = decode_clean(raw, p)
        ls_all = text.splitlines()
        ent = {
            "mtime_ns": mtime_ns,
            "size": len(raw),
            "sha256": sha256_hex(raw),
            "line_count": len(ls_all),
            "lines": ls_all,
        }
        with lock:
            _SERVE_FILE_CACHE.pop(ap, None)
            _SERVE_FILE_CACHE[ap] = ent
            total = sum(e["size"] for e in _SERVE_FILE_CACHE.values())
            while len(_SERVE_FILE_CACHE) > 8 or total > _SERVE_FILE_MAX_TOTAL:
                old = next(iter(_SERVE_FILE_CACHE))
                if old == ap:
                    break
                total -= _SERVE_FILE_CACHE.pop(old)["size"]
    ls = ent["lines"]
    if lines:
        a, _, b = str(lines).partition("-")
        start = max(1, int(a)) if a.strip() else 1
        end = int(b) if b.strip() else len(ls)
        ls = ls[start - 1:end]
    elif head is not None:
        ls = ls[:int(head)]
    elif tail is not None:
        n = int(tail)
        ls = ls[-n:] if n > 0 else []
    out = "\n".join(_elide_line(line) for line in ls) + ("\n" if ls else "")
    meta = {"sha256": ent["sha256"], "raw_len": ent["size"], "line_count": ent["line_count"]}
    return out, meta


def _serve_read(op):
    p = op_path(op)
    if not p:
        raise OpError("read: missing file/path")
    head = op.get("head")
    tail = op.get("tail")
    lines = op.get("lines")
    full = bool(op.get("full", False))
    key = (p, repr(head), repr(tail), repr(lines), full)
    lock = _serve_read_lock()
    if not full:
        with lock:
            entry = _SERVE_READ_CACHE.get(key)
        if entry is not None and entry.get("mtime_ns") is not None:
            try:
                st = os.stat(p)
            except OSError:
                st = None
            if st is not None and st.st_mtime_ns == entry["mtime_ns"] and st.st_size == entry["size"]:
                return (
                    f"UNCHANGED sha256:{entry['sha256'][:12]} "
                    f"bytes:{st.st_size} lines:{entry['line_count']}"
                )
    try:
        st0 = os.stat(p)
        mtime_ns, size = st0.st_mtime_ns, st0.st_size
    except OSError:
        mtime_ns, size = None, None
    meta = {}
    win = None
    if not full and mtime_ns is not None:
        win = _serve_read_window(p, head, tail, lines, mtime_ns, size)
    if win is not None:
        out, meta = win
    else:
        out = core_read(p, head, tail, lines, full=full, meta=meta)
    entry = {
        "sha256": meta.get("sha256"),
        "mtime_ns": mtime_ns,
        "size": size,
        "out": out,
        "line_count": meta.get("line_count", 0),
    }
    with lock:
        if key in _SERVE_READ_CACHE:
            del _SERVE_READ_CACHE[key]
        _SERVE_READ_CACHE[key] = entry
        while len(_SERVE_READ_CACHE) > 64:
            _SERVE_READ_CACHE.pop(next(iter(_SERVE_READ_CACHE)))
    return out


def execute_op(op, _serve=False):
    kind = op.get("op") or op.get("kind")
    if kind == "set":
        kind = "json-set"
    if kind == "ping":
        return "pong"
    if kind == "echo":
        if "text" in op and op["text"] is not None:
            return str(op["text"])
        if "echo" in op:
            return str(op["echo"])
        return str(op.get("message", ""))
    if kind == "glob":
        pats = op.get("patterns")
        if pats is None:
            pats = op.get("pattern")
        if pats is None:
            pats = []
        if isinstance(pats, str):
            pats = [pats]
        root = op.get("root") or "."
        return "\n".join(core_glob(pats, root))
    if kind == "regex" and (op.get("dry_run") or op.get("dry-run")):
        op2 = normalize_op(op)
        p = op_path(op2)
        if not p:
            raise OpError("regex: missing file/path")
        cache = {}
        state = state_for(p, cache)
        apply_op_to_state(state, op2, cache=cache)
        return unified_diff(p, state["original_text"], state["current"])
    if kind in ("delete", "rename"):
        return core_file_op(op)
    if kind in WRITE_OPS:
        return core_file_op(op)
    if kind == "read":
        if _serve:
            return _serve_read(op)
        p = op_path(op)
        if not p:
            raise OpError("read: missing file/path")
        return core_read(p, op.get("head"), op.get("tail"), op.get("lines"), full=bool(op.get("full", False)))
    if kind == "grep":
        ignore = bool(op.get("ignore_case") or op.get("i") or op.get("case_insensitive"))
        maxm = op.get("max", op.get("max_matches", 200))
        out, count, _, truncated = core_grep(
            op.get("pattern", ""), op_files(op), ignore, maxm,
            full=bool(op.get("full", False)), glob_pat=op.get("glob"),
        )
        if truncated and out:
            cap_n = int(maxm)
            out = out + f"\n# capped at {cap_n} matches (max=0 for all)"
        return out if out else "0 matches"
    if kind == "hash":
        return core_hash(op_files(op))
    if kind == "check":
        text, bad = core_check(op_files(op))
        if bad:
            raise OpError(text)
        return text
    if kind == "run":
        return core_run(op)
    raise OpError(f"unknown op {kind!r}")


_NO_NL_MARKER = "\\ No newline at end of file"


def _fmt_range(start, stop):
    beginning = start + 1
    length = stop - start
    if length == 1:
        return str(beginning)
    if length == 0:
        beginning -= 1
    return f"{beginning},{length}"


def _diff_content(prefix, content, full):
    if not full and len(content) > 200:
        content = content[:200] + f"...[+{len(content) - 200} chars]"
    return prefix + content


def unified_diff(path, old, new, full=False):
    if old == new:
        return ""
    import difflib

    # Every diff line is terminated with the file's dominant newline (LF for
    # new files) so CRLF diffs stay git-apply clean. Lines carry a trailing
    # -newline flag so a missing final newline yields git's marker line.
    nl = dominant_nl(old) if old else "\n"
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    old_has_nl = (not old) or old.endswith("\n")
    new_has_nl = (not new) or new.endswith("\n")
    n_old = len(old_lines)
    n_new = len(new_lines)

    # Trim the common line prefix/suffix before matching on large inputs.
    # Without this a one-line edit in a 200k-line file feeds every identical
    # line through SequenceMatcher (chain_b dominates; ~390ms). Three context
    # lines stay inside the matched window so grouped opcodes keep the same
    # hunks. Small inputs keep the untrimmed difflib path so their alignment
    # stays byte-identical on repeated lines.
    lo = 0
    suf = 0
    hi_o = n_old
    hi_n = n_new
    if n_old + n_new > 20000:
        ol = old_lines
        nw = new_lines
        lim = n_old if n_old < n_new else n_new
        pre = 0
        while pre < lim and ol[pre] == nw[pre]:
            pre += 1
        if pre == lim and lim and (
            (lim - 1 == n_old - 1 and not old_has_nl)
            != (lim - 1 == n_new - 1 and not new_has_nl)
        ):
            pre -= 1
        rem = lim - pre
        if rem and n_old and n_new and old_has_nl != new_has_nl:
            rem = 0
        while suf < rem and ol[n_old - 1 - suf] == nw[n_new - 1 - suf]:
            suf += 1
        lo = pre - 3 if pre > 3 else 0
        hi_o = n_old - suf + 3
        if hi_o > n_old:
            hi_o = n_old
        hi_n = n_new - suf + 3
        if hi_n > n_new:
            hi_n = n_new

    def _items(lines, start, stop, has_nl, n):
        items = [(line, True) for line in lines[start:stop]]
        if items and stop == n and not has_nl:
            items[-1] = (lines[n - 1], False)
        return items

    matcher = difflib.SequenceMatcher(
        None,
        _items(old_lines, lo, hi_o, old_has_nl, n_old),
        _items(new_lines, lo, hi_n, new_has_nl, n_new),
    )
    out = [f"--- {path}", f"+++ {path}"]
    lf_terminated = set()

    def _add(text, no_nl_content=False):
        if no_nl_content:
            # The patch-stream terminator after a no-newline final content
            # line must be a bare LF: a CRLF there would put a stray \r
            # into the content git reads and the hunk would not apply.
            lf_terminated.add(len(out))
        out.append(text)

    for group in matcher.get_grouped_opcodes(3):
        first, last = group[0], group[-1]
        out.append(
            f"@@ -{_fmt_range(first[1] + lo, last[2] + lo)} "
            f"+{_fmt_range(first[3] + lo, last[4] + lo)} @@"
        )
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for off, i in enumerate(range(i1, i2)):
                    i += lo
                    j = j1 + off + lo
                    at_eof_no_nl = (
                        i == n_old - 1
                        and j == n_new - 1
                        and not old_has_nl
                        and not new_has_nl
                    )
                    _add(_diff_content(" ", old_lines[i], full), no_nl_content=at_eof_no_nl)
                    if at_eof_no_nl:
                        out.append(_NO_NL_MARKER)
            if tag in ("replace", "delete"):
                for i in range(i1 + lo, i2 + lo):
                    at_eof_no_nl = i == n_old - 1 and not old_has_nl
                    _add(_diff_content("-", old_lines[i], full), no_nl_content=at_eof_no_nl)
                    if at_eof_no_nl:
                        out.append(_NO_NL_MARKER)
            if tag in ("replace", "insert"):
                for j in range(j1 + lo, j2 + lo):
                    at_eof_no_nl = j == n_new - 1 and not new_has_nl
                    _add(_diff_content("+", new_lines[j], full), no_nl_content=at_eof_no_nl)
                    if at_eof_no_nl:
                        out.append(_NO_NL_MARKER)
    if not out:
        return ""
    return "".join(
        line + ("\n" if idx in lf_terminated else nl) for idx, line in enumerate(out)
    )


def _join_diff(out, nl, lf_terminated):
    return "".join(
        line + ("\n" if idx in lf_terminated else nl) for idx, line in enumerate(out)
    )


def _deletion_diff(path, text, full=False):
    nl = dominant_nl(text) if text else "\n"
    lines = text.splitlines()
    if lines:
        out = [f"--- a/{path}", "+++ /dev/null", f"@@ -1,{len(lines)} +0,0 @@"]
    else:
        out = [f"--- a/{path}", "+++ /dev/null", "@@ -0,0 +0,0 @@"]
    for line in lines:
        out.append(_diff_content("-", line, full))
    lf_terminated = set()
    if lines and not text.endswith("\n"):
        lf_terminated.add(len(out) - 1)
        out.append(_NO_NL_MARKER)
    return _join_diff(out, nl, lf_terminated)


def _creation_diff(path, text, full=False):
    nl = dominant_nl(text) if text else "\n"
    lines = text.splitlines()
    if lines:
        out = ["--- /dev/null", f"+++ b/{path}", f"@@ -0,0 +1,{len(lines)} @@"]
    else:
        out = ["--- /dev/null", f"+++ b/{path}", "@@ -0,0 +0,0 @@"]
    for line in lines:
        out.append(_diff_content("+", line, full))
    lf_terminated = set()
    if lines and not text.endswith("\n"):
        lf_terminated.add(len(out) - 1)
        out.append(_NO_NL_MARKER)
    return _join_diff(out, nl, lf_terminated)


def op_batch(args):
    import json

    try:
        if getattr(args, "ops", None) == "-":
            raw_text = decode_strict(sys.stdin.buffer.read(), "batch payload")[0]
        elif getattr(args, "ops", None):
            raw_text = frag_text(args.ops)
        else:
            return fail("batch needs --ops FILE-or-dash")
        payload = json.loads(raw_text)
    except Exception as e:
        return fail(f"batch: cannot load payload: {e}")
    mode = "sequential"
    dry_run = bool(getattr(args, "dry_run", False))
    if isinstance(payload, dict):
        ops = payload.get("ops")
        mode = str(payload.get("mode") or "sequential")
        if payload.get("dry_run"):
            dry_run = True
        if payload.get("dry-run"):
            dry_run = True
    elif isinstance(payload, list):
        ops = payload
        mode = str(getattr(args, "mode", None) or "sequential")
    else:
        return fail("batch: payload must be an object {mode,dry_run,ops} or a list of ops")
    full_diff = bool(getattr(args, "full", False)) or (
        isinstance(payload, dict) and bool(payload.get("full"))
    )
    if not isinstance(ops, list):
        return fail("batch: ops must be a list")
    diff_enabled = not getattr(args, "no_diff", False) and not (
        isinstance(payload, dict) and payload.get("diff") is False
    )
    lock_paths = []
    if not dry_run:
        for op in ops:
            if not isinstance(op, dict):
                continue
            kind = op.get("op") or op.get("kind")
            p = op_path(op)
            if p is None and kind == "rename":
                p = op.get("from")
            if p is None:
                p = getattr(args, "file", None)
            if p is not None:
                lock_paths.append(p)
            if kind == "rename":
                d = op.get("to") or op.get("dest") or op.get("new_path") or op.get("destination")
                if d:
                    lock_paths.append(str(d))
    with _PathLocks(lock_paths):
        return _batch_apply(ops, args, mode, dry_run, full_diff, diff_enabled)


def _batch_apply(ops, args, mode, dry_run, full_diff, diff_enabled):
    import json

    # validate EVERY op in memory first; write nothing on any failure
    cache = {}
    order = []
    seen_abs = set()
    actions = []
    for i, op in enumerate(ops):
        label = f"op {i} (index {i})"
        if not isinstance(op, dict):
            return fail(f"batch {label} failed: op must be an object; nothing written")
        op = dict(op)
        if op.get("op") == "set":
            op["op"] = "json-set"
        path = op_path(op)
        if path is None and (op.get("op") or op.get("kind")) == "rename":
            path = op.get("from")
        if path is None:
            path = getattr(args, "file", None)
        if path is None:
            return fail(f"batch {label} failed: missing path/file; nothing written")
        if getattr(args, "no_backup", False) and "backup" not in op:
            op["backup"] = False
        if getattr(args, "no_fsync", False) and "sync" not in op:
            op["sync"] = False
        if getattr(args, "hash_prefix", None) and not op_hash_prefix(op):
            op["hash"] = args.hash_prefix
        try:
            state = state_for(path, cache)
            _ap = os.path.abspath(path)
            if _ap not in seen_abs:
                seen_abs.add(_ap)
                order.append(state)
            apply_op_to_state(state, op, cache=cache, actions=actions)
            if (op.get("op") or op.get("kind")) == "rename":
                dest_raw = op.get("to") or op.get("dest") or op.get("new_path") or op.get("destination")
                if dest_raw:
                    dstate = cache.get(os.path.abspath(str(dest_raw)))
                    if dstate is not None and dstate not in order:
                        order.append(dstate)
        except OpError as e:
            return fail(f"batch {label} failed: {e}; nothing written")
        except (KeyError, ValueError, TypeError, OSError, json.JSONDecodeError) as e:
            return fail(f"batch {label} failed: {type(e).__name__}: {e}; nothing written")
    diffs = []
    if actions:
        # NOTES: parallel mode with any delete/rename executes sequentially
        # in op order (see execution below) so moves never race writes.
        if diff_enabled:
            for ev in actions:
                if ev["type"] == "delete":
                    st = ev["state"]
                    if st.get("renamed_from"):
                        content = ev["snapshot_text"]
                    elif st["existed"]:
                        content = st["original_text"]
                    else:
                        continue
                    diffs.append(_deletion_diff(ev["path"], content, full=full_diff))
                else:
                    sst = ev["src_state"]
                    dst_state = ev["dst_state"]
                    if sst.get("renamed_from"):
                        diffs.append(_deletion_diff(ev["from"], ev["snapshot_text"], full=full_diff))
                    elif sst["existed"]:
                        diffs.append(_deletion_diff(ev["from"], sst["original_text"], full=full_diff))
                    diffs.append(_creation_diff(ev["to"], dst_state["current"], full=full_diff))
        involved = {
            id(s)
            for s in order
            if s.get("deleted")
            or s.get("renamed_away")
            or s.get("renamed_from")
            or s.get("tombstone")
            or s.get("revived")
        }
        for state in order:
            if id(state) in involved or not state["inmem"]:
                continue
            if state["current"] != state["original_text"] or not state["existed"]:
                if diff_enabled:
                    diffs.append(
                        unified_diff(state["path"], state["original_text"], state["current"], full=full_diff)
                    )
        if not dry_run:
            try:
                _execute_events(actions)
                for st in order:
                    if st.get("deleted") or st.get("renamed_away"):
                        continue
                    if not st["inmem"]:
                        continue
                    if st.get("renamed_from") and st["current"] == st.get("rename_snapshot"):
                        continue
                    if st["current"] != st["original_text"] or not st["existed"]:
                        # A destination created by rename in this batch did
                        # not exist before it: no backup, like a new file.
                        dest_backup = st["backup"] and not (
                            st.get("renamed_from") and not st.get("revived")
                        )
                        write_atomic(
                            st["path"],
                            st["current"],
                            backup=dest_backup,
                            sync=st["sync"],
                            enc=st.get("enc", "utf-8"),
                            orig_bytes=st.get("original_raw"),
                        )
            except (OSError, OpError) as e:
                return fail(f"batch: write failed: {e}")
        _write_stdout("".join(diffs))
        return 0
    changed = []
    for state in order:
        if not state["inmem"]:
            continue
        if state["current"] != state["original_text"] or not state["existed"]:
            changed.append(state)
            if diff_enabled:
                diffs.append(unified_diff(state["path"], state["original_text"], state["current"], full=full_diff))
    if not dry_run and changed:
        def _write_one(st):
            write_atomic(st["path"], st["current"], backup=st["backup"], sync=st["sync"], enc=st.get("enc", "utf-8"), orig_bytes=st.get("original_raw"))
            return st["path"]

        try:
            if mode == "parallel" and len(changed) > 1:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=min(8, len(changed))) as ex:
                    list(ex.map(_write_one, changed))
            else:
                for st in changed:
                    _write_one(st)
        except (OSError, OpError) as e:
            return fail(f"batch: write failed: {e}")
    _write_stdout("".join(diffs))
    return 0


def _source_text(args):
    if getattr(args, "text", None) is not None:
        return args.text
    if getattr(args, "text_pos", None) is not None:
        return args.text_pos
    if getattr(args, "from_file", None):
        return frag_text(args.from_file)
    return None


def _standalone_write_op(args, kind, text):
    op = {
        "op": kind,
        "path": args.file,
        "text": text,
        "hash": getattr(args, "hash_prefix", None),
        "backup": not getattr(args, "no_backup", False),
        "sync": not getattr(args, "no_fsync", False),
    }
    cache = {}
    state = state_for(args.file, cache)
    found = apply_op_to_state(state, op)
    return state, found


def op_write(args):
    text = _source_text(args)
    if text is None:
        return fail("write needs --from FILE or --text TEXT")
    try:
        with _PathLocks([args.file]):
            state, _ = _standalone_write_op(args, "write", text)
            write_atomic(args.file, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    except OpError as e:
        return fail(f"{e}; file untouched")
    _bom_note = "no BOM" if state.get("enc", "utf-8") == "utf-8" else "with BOM"
    print(f"{args.file}: written ({len(encode_text(state['current'], state.get('enc', 'utf-8')))} bytes, {_bom_note})")
    return 0


def op_append(args):
    text = _source_text(args)
    if text is None:
        return fail("append needs --from FILE or --text TEXT")
    try:
        with _PathLocks([args.file]):
            state, _ = _standalone_write_op(args, "append", text)
            write_atomic(args.file, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(f"{args.file}: appended {len(text.encode(ENC))} bytes")
    return 0


def op_replace(args):
    old = getattr(args, "old", None)
    new = getattr(args, "new", None)
    extra = getattr(args, "old_new", None) or []
    if old is None and len(extra) >= 1:
        old = extra[0]
    if new is None and len(extra) >= 2:
        new = extra[1]
    if old is None and getattr(args, "old_file", None):
        old = frag_text(args.old_file)
    if new is None and getattr(args, "new_file", None):
        new = frag_text(args.new_file)
    if old is None or new is None:
        return fail("replace needs OLD NEW (or --old/--new)")
    op = {
        "op": "replace",
        "path": args.file,
        "old": old,
        "new": new,
        "count": getattr(args, "count", "1"),
        "hash": getattr(args, "hash_prefix", None),
        "backup": not getattr(args, "no_backup", False),
        "sync": not getattr(args, "no_fsync", False),
    }
    dry = getattr(args, "dry_run", False)
    try:
        with _PathLocks([] if dry else [args.file]):
            cache = {}
            state = state_for(args.file, cache)
            found = apply_op_to_state(state, op)
            if dry:
                print(f"{args.file}: dry-run OK, {found} replacement(s) would apply")
                return 0
            write_atomic(args.file, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(f"{args.file}: {found} replacement(s) applied")
    return 0


def op_regex(args):
    pattern = getattr(args, "pattern", None)
    repl = getattr(args, "repl", None)
    extra = getattr(args, "pattern_repl", None) or []
    if pattern is None and len(extra) >= 1:
        pattern = extra[0]
    if repl is None and len(extra) >= 2:
        repl = extra[1]
    if pattern is None or repl is None:
        return fail("regex needs PATTERN REPL")
    op = {
        "op": "regex",
        "path": args.file,
        "pattern": pattern,
        "new": repl,
        "count": getattr(args, "count", "1"),
        "hash": getattr(args, "hash_prefix", None),
        "backup": not getattr(args, "no_backup", False),
        "sync": not getattr(args, "no_fsync", False),
    }
    dry = getattr(args, "dry_run", False)
    try:
        with _PathLocks([] if dry else [args.file]):
            cache = {}
            state = state_for(args.file, cache)
            found = apply_op_to_state(state, op)
            if dry:
                _write_stdout(unified_diff(args.file, state["original_text"], state["current"]))
                return 0
            write_atomic(args.file, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(f"{args.file}: {found} replacement(s) applied")
    return 0


def op_glob(args):
    pats = getattr(args, "patterns", None) or []
    root = getattr(args, "root", None) or "."
    results = core_glob(pats, root)
    if not results:
        return 1
    _write_stdout("\n".join(results) + "\n")
    return 0


def op_json_set(args):
    op = {
        "op": "json-set",
        "path": args.file,
        "key": args.key,
        "value": args.value,
        "type": getattr(args, "type_name", None) or getattr(args, "type", "auto"),
        "hash": getattr(args, "hash_prefix", None),
        "backup": not getattr(args, "no_backup", False),
        "sync": not getattr(args, "no_fsync", False),
    }
    dry = getattr(args, "dry_run", False)
    try:
        with _PathLocks([] if dry else [args.file]):
            cache = {}
            state = state_for(args.file, cache)
            apply_op_to_state(state, op)
            if dry:
                print(f"{args.file}: dry-run OK, would set {args.key}")
                return 0
            write_atomic(args.file, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(f"{args.file}: set {args.key}")
    return 0


def _op_typed_set(args, kind):
    op = {
        "op": kind,
        "path": args.file,
        "key": args.key,
        "value": args.value,
        "type": getattr(args, "type_name", None) or getattr(args, "type", "auto"),
        "hash": getattr(args, "hash_prefix", None),
        "backup": not getattr(args, "no_backup", False),
        "sync": not getattr(args, "no_fsync", False),
    }
    dry = getattr(args, "dry_run", False)
    try:
        with _PathLocks([] if dry else [args.file]):
            cache = {}
            state = state_for(args.file, cache)
            apply_op_to_state(state, op)
            if dry:
                print(f"{args.file}: dry-run OK, would set {args.key}")
                return 0
            write_atomic(args.file, state["current"], backup=state["backup"], sync=state["sync"], enc=state.get("enc", "utf-8"), orig_bytes=state.get("original_raw"))
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(f"{args.file}: set {args.key}")
    return 0


def op_toml_set(args):
    return _op_typed_set(args, "toml-set")


def op_env_set(args):
    return _op_typed_set(args, "env-set")


def op_delete(args):
    op = {
        "op": "delete",
        "path": args.file,
        "backup": not getattr(args, "no_backup", False),
        "hash": getattr(args, "hash_prefix", None),
    }
    try:
        out = core_file_op(op)
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(out)
    return 0


def op_rename(args):
    src = getattr(args, "from_path", None) or getattr(args, "file", None)
    op = {
        "op": "rename",
        "path": src,
        "to": args.to_path,
        "hash": getattr(args, "hash_prefix", None),
    }
    try:
        out = core_file_op(op)
    except OpError as e:
        return fail(f"{e}; file untouched")
    print(out)
    return 0


def op_strip_bom(args):
    for path in args.files:
        with _PathLocks([path]):
            with open(path, "rb") as fh:
                raw = fh.read()
            if has_bom(raw):
                text, _enc = decode_strict(raw, path)
                write_atomic(path, text, backup=False, enc="utf-8")
                print(f"{path}: BOM stripped")
            else:
                print(f"{path}: no BOM")
    return 0


def op_check(args):
    text, bad = core_check(args.files)
    print(text)
    return 1 if bad else 0


def op_read(args):
    try:
        _write_stdout(core_read(args.file, args.head, args.tail, args.lines, full=getattr(args, "full", False)))
    except OpError as e:
        return fail(str(e))
    return 0


def op_grep(args):
    out, count, skipped, truncated = core_grep(
        args.pattern, args.files, args.ignore_case, args.max,
        full=getattr(args, "full", False), glob_pat=getattr(args, "glob", None),
    )
    if out:
        _write_stdout(out + "\n")
    for p in skipped:
        print(f"edit.py: skipped binary {p}", file=sys.stderr)
    if truncated:
        cap_n = int(args.max) if getattr(args, "max", None) else 200
        print(f"# grep capped at {cap_n} matches (use --max=0 for all matches)", file=sys.stderr)
    return 0 if count else 1


def op_hash(args):
    try:
        print(core_hash(args.files))
    except OSError as e:
        return fail(str(e))
    return 0


def load_ops(source):
    import json

    if source == "-":
        data = decode_strict(sys.stdin.buffer.read(), "ops payload")[0]
    else:
        data = frag_text(source)
    t = data.strip()
    if t.startswith("{"):
        payload = json.loads(t)
        if isinstance(payload, dict) and isinstance(payload.get("ops"), list):
            return payload["ops"]
    if t.startswith("["):
        ops = json.loads(t)
        if not isinstance(ops, list):
            raise OpError("ops JSON must be a list")
        return ops
    return [json.loads(l) for l in t.splitlines() if l.strip()]


def _run_one(i_op):
    import time

    i, op = i_op
    t0 = time.perf_counter()
    try:
        out = execute_op(op)
        return (i, op.get("op", "?"), True, out, round((time.perf_counter() - t0) * 1000))
    except Exception as e:
        if isinstance(e, UnicodeDecodeError):
            return (i, op.get("op", "?"), False, f"OpError: {_clean_decode_msg(e)}", round((time.perf_counter() - t0) * 1000))
        return (i, op.get("op", "?"), False, f"{type(e).__name__}: {e}", round((time.perf_counter() - t0) * 1000))


def op_exec(args):
    try:
        ops = load_ops(args.ops)
    except Exception as e:
        return fail(f"cannot load ops: {e}")
    if args.mode == "parallel":
        seen = {}
        for i, op in enumerate(ops):
            if op.get("op") in WRITE_OPS or op.get("op") in ("delete", "rename"):
                check_paths = [op_path(op)]
                if op.get("op") == "rename":
                    check_paths.append(op.get("to") or op.get("dest"))
                for f in check_paths:
                    if f in seen:
                        return fail(f"parallel mode: ops {seen[f]} and {i} both write {f}; refused before executing anything")
                    seen[f] = i
    results = [None] * len(ops)
    ok_count = 0
    if args.mode == "sequential":
        stopped = False
        for i, op in enumerate(ops):
            if stopped:
                results[i] = (i, op.get("op", "?"), False, "SKIPPED (earlier failure)", 0)
                continue
            r = _run_one((i, op))
            results[i] = r
            print(f"[{i}] {r[1]} {'OK' if r[2] else 'FAIL'} {r[4]}ms", flush=True)
            if r[2]:
                ok_count += 1
            elif not args.continue_on_error:
                stopped = True
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = {ex.submit(_run_one, (i, op)): i for i, op in enumerate(ops)}
            for fut in as_completed(futs):
                r = fut.result()
                results[r[0]] = r
                print(f"[{r[0]}] {r[1]} {'OK' if r[2] else 'FAIL'} {r[4]}ms", flush=True)
                if r[2]:
                    ok_count += 1
    for r in results:
        if r and not r[2]:
            print(f"  op{r[0]} {r[1]}: {r[3][:400]}")
    print(f"exec: {ok_count}/{len(ops)} ok mode={args.mode}")
    return 0 if ok_count == len(ops) else 1


def op_serve(args):
    import json
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    lock = threading.Lock()

    def emit(obj):
        with lock:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def handle(req):
        t0 = time.perf_counter()
        try:
            out = execute_op(req, _serve=True)
            return {"id": req.get("id"), "ok": True, "out": out, "ms": round((time.perf_counter() - t0) * 1000, 1)}
        except Exception as e:
            if isinstance(e, UnicodeDecodeError):
                err = f"OpError: {_clean_decode_msg(e)}"
            else:
                err = f"{type(e).__name__}: {e}"
            return {
                "id": req.get("id"),
                "ok": False,
                "error": err,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
            }

    pool = ThreadPoolExecutor(max_workers=8)
    try:
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            try:
                line = decode_strict(line, "serve")[0].strip()
            except OpError as e:
                emit({"id": None, "ok": False, "error": f"OpError: {e}", "ms": 0})
                continue
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                emit({"id": None, "ok": False, "error": "bad json request", "ms": 0})
                continue
            if not isinstance(req, dict):
                emit({"id": None, "ok": False, "error": "bad json request", "ms": 0})
                continue
            if req.get("async"):
                fut = pool.submit(handle, req)
                fut.add_done_callback(lambda f: emit(f.result()))
            else:
                emit(handle(req))
    finally:
        pool.shutdown(wait=True)
    return 0


class _NS:
    """Attribute bag with the fields the op_* functions read (argparse-shaped)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


_VALUE_ALIASES = {"hash": "hash_prefix", "expect_hash": "hash_prefix", "max_matches": "max"}


def _is_known_flag_token(t, value_flags, bool_flags):
    if t in ("-h", "--help") or t in bool_flags or t in value_flags:
        return True
    if any(t.startswith(f + "=") for f in value_flags):
        return True
    return any(t.startswith(b + "=") for b in bool_flags if b.startswith("--"))


def _split_flags(tokens, value_flags, bool_flags, literal_slots=0, max_pos=None):
    """Parse simple argv into (positionals, opts); None means 'use argparse'.

    Flag-collision rules (SPEC v6.1): the first standalone '--' ends flag
    parsing and every later token is a positional verbatim. For fixed-arity
    commands (literal_slots = positional arity), an unknown dash token is
    consumed as the next positional literal while a literal slot is
    unfilled; known flags (exact names, --name=value forms, known short
    flags) still parse as flags anywhere. Once the slots are filled, an
    unknown dash token is a strict-tail error (_CliError, rc 2). Variadic
    commands pass literal_slots=0 (grep passes 1 for PATTERN only), so
    unknown dash tokens refuse rc 2 until '--'. Single '-' is a positional.
    -h/--help and missing-value forms return None so argparse decides.
    """
    pos, opts = [], {}

    def _append_pos(tok):
        if max_pos is not None and len(pos) >= max_pos:
            raise _CliError(f"unexpected extra positional {tok}")
        pos.append(tok)

    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            for extra_tok in tokens[i + 1:]:
                _append_pos(extra_tok)
            break
        if t in ("-h", "--help"):
            return None
        if t == "-i" and "-i" in bool_flags:
            opts["ignore_case"] = True
            i += 1
            continue
        if t in bool_flags:
            opts[t[2:].replace("-", "_")] = True
            i += 1
            continue
        matched = False
        for f in value_flags:
            raw_key = f[2:].replace("-", "_")
            key = _VALUE_ALIASES.get(raw_key, raw_key)
            if t == f:
                if i + 1 >= len(tokens) or _is_known_flag_token(tokens[i + 1], value_flags, bool_flags):
                    return None
                opts[key] = tokens[i + 1]
                i += 2
                matched = True
                break
            if t.startswith(f + "="):
                opts[key] = t[len(f) + 1:]
                i += 1
                matched = True
                break
        if matched:
            continue
        if any(t.startswith(b + "=") for b in bool_flags if b.startswith("--")):
            return None
        if t.startswith("-") and t != "-":
            if literal_slots is None or len(pos) < literal_slots:
                _append_pos(t)
                i += 1
                continue
            raise _CliError(f"unknown flag {t}")
        _append_pos(t)
        i += 1
    return pos, opts


def _fast_replace(rest):
    res = _split_flags(
        rest,
        {"--count", "--hash", "--hash-prefix", "--expect-hash", "--old", "--new", "--old-file", "--new-file"},
        {"--dry-run", "--no-backup", "--no-fsync"},
        literal_slots=3, max_pos=3,
    )
    if res is None:
        return None
    pos, opts = res
    if not pos:
        return None
    return op_replace, _NS(
        file=pos[0], old_new=pos[1:], old=opts.get("old"), new=opts.get("new"),
        old_file=opts.get("old_file"), new_file=opts.get("new_file"),
        count=opts.get("count", "1"), dry_run=bool(opts.get("dry_run", False)),
        no_backup=bool(opts.get("no_backup", False)), no_fsync=bool(opts.get("no_fsync", False)),
        hash_prefix=opts.get("hash_prefix"),
    )


def _fast_set(rest):
    res = _split_flags(
        rest,
        {"--type", "--hash", "--hash-prefix", "--expect-hash"},
        {"--dry-run", "--no-backup", "--no-fsync"},
        literal_slots=3, max_pos=3,
    )
    if res is None:
        return None
    pos, opts = res
    if len(pos) != 3:
        return None
    type_name = opts.get("type", "auto")
    if type_name not in ("auto", "str", "int", "bool", "float"):
        return None
    return op_json_set, _NS(
        file=pos[0], key=pos[1], value=pos[2], type_name=type_name,
        dry_run=bool(opts.get("dry_run", False)),
        no_backup=bool(opts.get("no_backup", False)), no_fsync=bool(opts.get("no_fsync", False)),
        hash_prefix=opts.get("hash_prefix"),
    )


def _fast_read(rest):
    res = _split_flags(rest, {"--head", "--tail", "--lines"}, {"--full"}, literal_slots=1, max_pos=1)
    if res is None:
        return None
    pos, opts = res
    if len(pos) != 1:
        return None
    head = tail = None
    try:
        if "head" in opts:
            head = int(opts["head"])
        if "tail" in opts:
            tail = int(opts["tail"])
    except ValueError:
        return None
    return op_read, _NS(file=pos[0], head=head, tail=tail, lines=opts.get("lines"), full=bool(opts.get("full", False)))


def _fast_grep(rest):
    res = _split_flags(rest, {"--max", "--max-matches", "--glob"}, {"--ignore-case", "--case-insensitive", "-i", "--full"}, literal_slots=1)
    if res is None:
        return None
    pos, opts = res
    if len(pos) < 2:
        return None
    try:
        maxv = int(opts.get("max", "200"))
    except ValueError:
        return None
    ignore = bool(opts.get("ignore_case") or opts.get("case_insensitive"))
    return op_grep, _NS(pattern=pos[0], files=pos[1:], ignore_case=ignore, max=maxv, full=bool(opts.get("full", False)), glob=opts.get("glob"))


def _fast_glob(rest):
    res = _split_flags(rest, {"--root"}, set(), literal_slots=0)
    if res is None:
        return None
    pos, opts = res
    if not pos:
        return None
    return op_glob, _NS(patterns=pos, root=opts.get("root", "."))


def _fast_regex(rest):
    res = _split_flags(
        rest,
        {"--count", "--hash", "--hash-prefix", "--expect-hash", "--pattern", "--repl", "--new"},
        {"--dry-run", "--no-backup", "--no-fsync"},
        literal_slots=3, max_pos=3,
    )
    if res is None:
        return None
    pos, opts = res
    if not pos:
        return None
    extra = pos[1:]
    pattern = opts.get("pattern")
    if pattern is None and len(extra) >= 1:
        pattern = extra[0]
    repl = opts.get("repl", opts.get("new"))
    if repl is None and len(extra) >= 2:
        repl = extra[1]
    return op_regex, _NS(
        file=pos[0], pattern=pattern, repl=repl, pattern_repl=extra,
        count=opts.get("count", "1"), dry_run=bool(opts.get("dry_run", False)),
        no_backup=bool(opts.get("no_backup", False)), no_fsync=bool(opts.get("no_fsync", False)),
        hash_prefix=opts.get("hash_prefix"),
    )


def _fast_files(rest, fn):
    res = _split_flags(rest, set(), set())
    if res is None:
        return None
    pos, _opts = res
    if not pos:
        return None
    return fn, _NS(files=pos)


def _fast_batch(rest):
    res = _split_flags(
        rest,
        {"--ops", "--mode", "--hash", "--hash-prefix", "--expect-hash"},
        {"--dry-run", "--no-backup", "--no-fsync", "--no-diff", "--full"},
        literal_slots=1, max_pos=1,
    )
    if res is None:
        return None
    pos, opts = res
    if len(pos) > 1 or "ops" not in opts:
        return None
    mode = opts.get("mode", "sequential")
    if mode not in ("sequential", "parallel"):
        return None
    return op_batch, _NS(
        file=pos[0] if pos else None, ops=opts["ops"], mode=mode,
        dry_run=bool(opts.get("dry_run", False)),
        no_backup=bool(opts.get("no_backup", False)), no_fsync=bool(opts.get("no_fsync", False)),
        hash_prefix=opts.get("hash_prefix"), no_diff=bool(opts.get("no_diff", False)),
        full=bool(opts.get("full", False)),
    )


def _fast_typed_set(rest, fn):
    res = _split_flags(
        rest,
        {"--type", "--hash", "--hash-prefix", "--expect-hash"},
        {"--dry-run", "--no-backup", "--no-fsync"},
        literal_slots=3, max_pos=3,
    )
    if res is None:
        return None
    pos, opts = res
    if len(pos) != 3:
        return None
    type_name = opts.get("type", "auto")
    if type_name not in ("auto", "str", "int", "bool", "float"):
        return None
    return fn, _NS(
        file=pos[0], key=pos[1], value=pos[2], type_name=type_name,
        dry_run=bool(opts.get("dry_run", False)),
        no_backup=bool(opts.get("no_backup", False)), no_fsync=bool(opts.get("no_fsync", False)),
        hash_prefix=opts.get("hash_prefix"),
    )


def _fast_delete(rest):
    res = _split_flags(rest, {"--hash", "--hash-prefix", "--expect-hash"}, {"--no-backup", "--no-fsync"}, literal_slots=1, max_pos=1)
    if res is None:
        return None
    pos, opts = res
    if len(pos) != 1:
        return None
    return op_delete, _NS(
        file=pos[0], no_backup=bool(opts.get("no_backup", False)),
        no_fsync=bool(opts.get("no_fsync", False)), hash_prefix=opts.get("hash_prefix"),
    )


def _fast_rename(rest):
    res = _split_flags(rest, {"--hash", "--hash-prefix", "--expect-hash"}, set(), literal_slots=2, max_pos=2)
    if res is None:
        return None
    pos, opts = res
    if len(pos) != 2:
        return None
    return op_rename, _NS(from_path=pos[0], to_path=pos[1], hash_prefix=opts.get("hash_prefix"))


def _fast_write_like(rest, fn):
    res = _split_flags(
        rest,
        {"--from", "--text", "--hash", "--hash-prefix", "--expect-hash"},
        {"--no-backup", "--no-fsync"},
        literal_slots=2, max_pos=2,
    )
    if res is None:
        return None
    pos, opts = res
    if not pos:
        return None
    return fn, _NS(
        file=pos[0], text_pos=pos[1] if len(pos) > 1 else None,
        text=opts.get("text"), from_file=opts.get("from"),
        no_backup=bool(opts.get("no_backup", False)), no_fsync=bool(opts.get("no_fsync", False)),
        hash_prefix=opts.get("hash_prefix"),
    )


def _fast_strip_bom(rest):
    res = _split_flags(rest, set(), set(), literal_slots=None, max_pos=None)
    if res is None:
        return None
    pos, _opts = res
    if not pos:
        return None
    return op_strip_bom, _NS(files=pos)


def _fast_dispatch(argv):
    """Return (fn, namespace) for simple argv forms, else None (argparse)."""
    if not argv:
        return None
    cmd, rest = argv[0], argv[1:]
    if cmd == "replace":
        return _fast_replace(rest)
    if cmd in ("set", "json-set"):
        return _fast_set(rest)
    if cmd == "toml-set":
        return _fast_typed_set(rest, op_toml_set)
    if cmd == "env-set":
        return _fast_typed_set(rest, op_env_set)
    if cmd == "delete":
        return _fast_delete(rest)
    if cmd == "rename":
        return _fast_rename(rest)
    if cmd == "read":
        return _fast_read(rest)
    if cmd == "grep":
        return _fast_grep(rest)
    if cmd == "glob":
        return _fast_glob(rest)
    if cmd == "regex":
        return _fast_regex(rest)
    if cmd == "hash":
        return _fast_files(rest, op_hash)
    if cmd == "check":
        return _fast_files(rest, op_check)
    if cmd == "write":
        return _fast_write_like(rest, op_write)
    if cmd == "append":
        return _fast_write_like(rest, op_append)
    if cmd == "strip-bom":
        return _fast_strip_bom(rest)
    if cmd == "batch":
        return _fast_batch(rest)
    if cmd == "serve" and not rest:
        return op_serve, _NS()
    return None


def main(argv=None):
    tokens = list(sys.argv[1:] if argv is None else argv)
    try:
        fast = _fast_dispatch(tokens)
    except _CliError as e:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        return fail(str(e))
    if fast is None:
        return _main_argparse(tokens)
    fn, args = fast
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        return fn(args)
    except FileNotFoundError as e:
        return fail(str(e))
    except OpError as e:
        return fail(str(e))
    except OSError as e:
        return fail(str(e))
    except UnicodeDecodeError as e:
        return fail(_clean_decode_msg(e))
    except Exception as e:
        import json as _json

        if isinstance(e, _json.JSONDecodeError):
            return fail(f"JSON parse error, file untouched: {e}")
        raise


def _add_hash_flags(p):
    p.add_argument("--hash", dest="hash_prefix", default=None, help="sha256 prefix guard")
    p.add_argument("--hash-prefix", dest="hash_prefix", default=None)
    p.add_argument("--expect-hash", dest="hash_prefix", default=None)


def _add_write_flags(p):
    p.add_argument("--no-backup", action="store_true")
    p.add_argument("--no-fsync", action="store_true")
    _add_hash_flags(p)


def _main_argparse(argv=None):
    import argparse

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    p = argparse.ArgumentParser(description="BOM-proof atomic editor (gauntlet SPEC).")
    sub = p.add_subparsers(dest="op", required=True)

    s = sub.add_parser("strip-bom")
    s.add_argument("files", nargs="+")
    s.set_defaults(fn=op_strip_bom)

    w = sub.add_parser("write")
    w.add_argument("file")
    w.add_argument("text_pos", nargs="?", default=None)
    w.add_argument("--from", dest="from_file")
    w.add_argument("--text")
    _add_write_flags(w)
    w.set_defaults(fn=op_write)

    a = sub.add_parser("append")
    a.add_argument("file")
    a.add_argument("text_pos", nargs="?", default=None)
    a.add_argument("--from", dest="from_file")
    a.add_argument("--text")
    _add_write_flags(a)
    a.set_defaults(fn=op_append)

    r = sub.add_parser("replace")
    r.add_argument("file")
    r.add_argument("old_new", nargs="*", help="OLD NEW (positional form)")
    r.add_argument("--old")
    r.add_argument("--new")
    r.add_argument("--old-file")
    r.add_argument("--new-file")
    r.add_argument("--count", default="1", help="N, >=N, or any (default 1)")
    r.add_argument("--dry-run", action="store_true")
    _add_write_flags(r)
    r.set_defaults(fn=op_replace)

    j = sub.add_parser("json-set", aliases=["set"])
    j.add_argument("file")
    j.add_argument("key")
    j.add_argument("value")
    j.add_argument("--type", dest="type_name", default="auto", choices=["auto", "str", "int", "bool", "float"])
    j.add_argument("--dry-run", action="store_true")
    _add_write_flags(j)
    j.set_defaults(fn=op_json_set)

    ts = sub.add_parser("toml-set")
    ts.add_argument("file")
    ts.add_argument("key")
    ts.add_argument("value")
    ts.add_argument("--type", dest="type_name", default="auto", choices=["auto", "str", "int", "bool", "float"])
    ts.add_argument("--dry-run", action="store_true")
    _add_write_flags(ts)
    ts.set_defaults(fn=op_toml_set)

    es = sub.add_parser("env-set")
    es.add_argument("file")
    es.add_argument("key")
    es.add_argument("value")
    es.add_argument("--type", dest="type_name", default="auto", choices=["auto", "str", "int", "bool", "float"])
    es.add_argument("--dry-run", action="store_true")
    _add_write_flags(es)
    es.set_defaults(fn=op_env_set)

    dl = sub.add_parser("delete")
    dl.add_argument("file")
    _add_write_flags(dl)
    dl.set_defaults(fn=op_delete)

    rn = sub.add_parser("rename")
    rn.add_argument("from_path")
    rn.add_argument("to_path")
    _add_hash_flags(rn)
    rn.set_defaults(fn=op_rename)

    b = sub.add_parser("batch")
    b.add_argument("file", nargs="?", default=None, help="legacy single-file batch only")
    b.add_argument("--ops", required=True, help="payload JSON file, or - for stdin")
    b.add_argument("--mode", choices=["sequential", "parallel"], default="sequential")
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--no-diff", action="store_true")
    b.add_argument("--full", action="store_true", help="do not elide long diff lines")
    _add_write_flags(b)
    b.set_defaults(fn=op_batch)

    c = sub.add_parser("check")
    c.add_argument("files", nargs="+")
    c.set_defaults(fn=op_check)

    rd = sub.add_parser("read")
    rd.add_argument("file")
    rd.add_argument("--head", type=int)
    rd.add_argument("--tail", type=int)
    rd.add_argument("--lines", help="A-B 1-based inclusive")
    rd.add_argument("--full", action="store_true")
    rd.set_defaults(fn=op_read)

    g = sub.add_parser("grep")
    g.add_argument("pattern")
    g.add_argument("files", nargs="+")
    g.add_argument("-i", "--ignore-case", "--case-insensitive", dest="ignore_case", action="store_true")
    g.add_argument("--full", action="store_true")
    g.add_argument("--max", type=int, default=200)
    g.add_argument("--max-matches", dest="max", type=int, default=200)
    g.add_argument("--glob", default=None, help="fnmatch on file name or walked-root-relative path")
    g.set_defaults(fn=op_grep)

    gl = sub.add_parser("glob")
    gl.add_argument("patterns", nargs="+")
    gl.add_argument("--root", default=".")
    gl.set_defaults(fn=op_glob)

    rxp = sub.add_parser("regex")
    rxp.add_argument("file")
    rxp.add_argument("pattern_repl", nargs="*", help="PATTERN REPL (positional form)")
    rxp.add_argument("--pattern", default=None)
    rxp.add_argument("--repl", "--new", dest="repl", default=None)
    rxp.add_argument("--count", default="1", help="N, >=N, or any (default 1)")
    rxp.add_argument("--dry-run", action="store_true")
    _add_write_flags(rxp)
    rxp.set_defaults(fn=op_regex)

    hh = sub.add_parser("hash")
    hh.add_argument("files", nargs="+")
    hh.set_defaults(fn=op_hash)

    ex = sub.add_parser("exec")
    ex.add_argument("--ops", required=True, help="JSON list or JSONL ops file, or - for stdin")
    ex.add_argument("--mode", choices=["sequential", "parallel"], default="sequential")
    ex.add_argument("--workers", type=int, default=8)
    ex.add_argument("--continue-on-error", action="store_true")
    ex.set_defaults(fn=op_exec)

    sv = sub.add_parser("serve")
    sv.set_defaults(fn=op_serve)

    args = p.parse_args(argv)
    import json

    try:
        return args.fn(args)
    except FileNotFoundError as e:
        return fail(str(e))
    except json.JSONDecodeError as e:
        return fail(f"JSON parse error, file untouched: {e}")
    except OpError as e:
        return fail(str(e))
    except OSError as e:
        return fail(str(e))
    except UnicodeDecodeError as e:
        return fail(_clean_decode_msg(e))


if __name__ == "__main__":
    sys.exit(main())
