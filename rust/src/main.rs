use serde_json::{Map, Value};
use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

type Res<T> = Result<T, String>;
const BOM: &[u8] = b"\xef\xbb\xbf";

// ---------------- SHA-256 (hand-rolled; deps are serde + serde_json only) ----------------
const K256: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn sha256_compress(h: &mut [u32; 8], chunk: &[u8]) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([chunk[4 * i], chunk[4 * i + 1], chunk[4 * i + 2], chunk[4 * i + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh) =
            (h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K256[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }

#[cfg(windows)]
struct BcryptFns {
    open: unsafe extern "system" fn(*mut *mut std::ffi::c_void, *const u16, *const u16, u32) -> i32,
    get_prop: unsafe extern "system" fn(*mut std::ffi::c_void, *const u16, *mut u8, u32, *mut u32, u32) -> i32,
    create: unsafe extern "system" fn(*mut std::ffi::c_void, *mut *mut std::ffi::c_void, *mut u8, u32, *mut u8, u32, u32) -> i32,
    hash_data: unsafe extern "system" fn(*mut std::ffi::c_void, *const u8, u32, u32) -> i32,
    finish: unsafe extern "system" fn(*mut std::ffi::c_void, *mut u8, u32, u32) -> i32,
    destroy: unsafe extern "system" fn(*mut std::ffi::c_void) -> i32,
    close: unsafe extern "system" fn(*mut std::ffi::c_void, u32) -> i32,
}

#[cfg(windows)]
fn bcrypt_fns() -> Option<&'static BcryptFns> {
    static FNS: std::sync::OnceLock<Option<BcryptFns>> = std::sync::OnceLock::new();
    FNS.get_or_init(|| unsafe {
        extern "system" {
            fn LoadLibraryA(name: *const u8) -> *mut std::ffi::c_void;
            fn GetProcAddress(module: *mut std::ffi::c_void, name: *const u8) -> *mut std::ffi::c_void;
        }
        let module = LoadLibraryA(b"bcrypt.dll\0".as_ptr());
        if module.is_null() {
            return None;
        }
        macro_rules! sym {
            ($n:literal, $t:ty) => {{
                let p = GetProcAddress(module, concat!($n, "\0").as_ptr());
                if p.is_null() {
                    return None;
                }
                std::mem::transmute::<*mut std::ffi::c_void, $t>(p)
            }};
        }
        Some(BcryptFns {
            open: sym!("BCryptOpenAlgorithmProvider", unsafe extern "system" fn(*mut *mut std::ffi::c_void, *const u16, *const u16, u32) -> i32),
            get_prop: sym!("BCryptGetProperty", unsafe extern "system" fn(*mut std::ffi::c_void, *const u16, *mut u8, u32, *mut u32, u32) -> i32),
            create: sym!("BCryptCreateHash", unsafe extern "system" fn(*mut std::ffi::c_void, *mut *mut std::ffi::c_void, *mut u8, u32, *mut u8, u32, u32) -> i32),
            hash_data: sym!("BCryptHashData", unsafe extern "system" fn(*mut std::ffi::c_void, *const u8, u32, u32) -> i32),
            finish: sym!("BCryptFinishHash", unsafe extern "system" fn(*mut std::ffi::c_void, *mut u8, u32, u32) -> i32),
            destroy: sym!("BCryptDestroyHash", unsafe extern "system" fn(*mut std::ffi::c_void) -> i32),
            close: sym!("BCryptCloseAlgorithmProvider", unsafe extern "system" fn(*mut std::ffi::c_void, u32) -> i32),
        })
    })
    .as_ref()
}

#[cfg(windows)]
fn sha256_hex_bcrypt(data: &[u8]) -> Option<String> {
    if data.len() > u32::MAX as usize {
        return None;
    }
    let f = bcrypt_fns()?;
    unsafe {
        let alg_name: Vec<u16> = "SHA256".encode_utf16().chain([0]).collect();
        let mut alg: *mut std::ffi::c_void = std::ptr::null_mut();
        if (f.open)(&mut alg, alg_name.as_ptr(), std::ptr::null(), 0) != 0 {
            return None;
        }
        let prop: Vec<u16> = "ObjectLength".encode_utf16().chain([0]).collect();
        let mut obj_len: u32 = 0;
        let mut cb: u32 = 0;
        let prop_ok = (f.get_prop)(alg, prop.as_ptr(), &mut obj_len as *mut u32 as *mut u8, 4, &mut cb, 0) == 0 && obj_len > 0;
        if !prop_ok {
            (f.close)(alg, 0);
            return None;
        }
        let mut obj_buf = vec![0u32; (obj_len as usize + 3) / 4];
        let mut hash: *mut std::ffi::c_void = std::ptr::null_mut();
        if (f.create)(alg, &mut hash, obj_buf.as_mut_ptr() as *mut u8, obj_len, std::ptr::null_mut(), 0, 0) != 0 {
            (f.close)(alg, 0);
            return None;
        }
        let mut ok = true;
        if !data.is_empty() && (f.hash_data)(hash, data.as_ptr(), data.len() as u32, 0) != 0 {
            ok = false;
        }
        let mut digest = [0u8; 32];
        if ok && (f.finish)(hash, digest.as_mut_ptr(), 32, 0) != 0 {
            ok = false;
        }
        (f.destroy)(hash);
        (f.close)(alg, 0);
        if !ok {
            return None;
        }
        let mut out = String::with_capacity(64);
        for b in digest {
            out.push_str(&format!("{:02x}", b));
        }
        Some(out)
    }
}

#[cfg(not(windows))]
fn sha256_hex_bcrypt(_data: &[u8]) -> Option<String> {
    None
}

fn sha256_hex(data: &[u8]) -> String {
    #[cfg(windows)]
    if data.len() >= 8192 {
        if let Some(s) = sha256_hex_bcrypt(data) {
            return s;
        }
    }
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let bitlen = (data.len() as u64).wrapping_mul(8);
    let full = data.len() - data.len() % 64;
    for chunk in data[..full].chunks_exact(64) {
        sha256_compress(&mut h, chunk);
    }
    let rem = &data[full..];
    let mut tail = [0u8; 128];
    tail[..rem.len()].copy_from_slice(rem);
    tail[rem.len()] = 0x80;
    let tail_len = if rem.len() < 56 { 64 } else { 128 };
    tail[tail_len - 8..tail_len].copy_from_slice(&bitlen.to_be_bytes());
    for chunk in tail[..tail_len].chunks_exact(64) {
        sha256_compress(&mut h, chunk);
    }
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(64);
    for v in h {
        for shift in [28u32, 24, 20, 16, 12, 8, 4, 0] {
            out.push(HEX[((v >> shift) & 0xf) as usize] as char);
        }
    }
    out
}

// ---------------- cross-process target locks ----------------
// Read-modify-write on a target file is serialized across processes with an
// OS-released lock: Windows LockFileEx byte lock (Unix flock fallback) on a
// sidecar under %TEMP%\\forgers-locks keyed by sha256 of the canonical
// absolute target path. A killed process closes its handle, so the OS drops
// the lock and no stale lock can remain.

#[cfg(windows)]
#[repr(C)]
struct LockOverlapped {
    internal: usize,
    internal_high: usize,
    offset: u32,
    offset_high: u32,
    h_event: *mut std::ffi::c_void,
}

#[cfg(windows)]
extern "system" {
    fn LockFileEx(h: *mut std::ffi::c_void, flags: u32, reserved: u32, low: u32, high: u32, ov: *mut LockOverlapped) -> i32;
    fn UnlockFileEx(h: *mut std::ffi::c_void, reserved: u32, low: u32, high: u32, ov: *mut LockOverlapped) -> i32;
}

fn lock_key_for_path(path: &str, parent_cache: &mut HashMap<PathBuf, PathBuf>) -> String {
    let p = Path::new(path);
    let parent = p
        .parent()
        .filter(|x| !x.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let canon_parent = match parent_cache.get(parent) {
        Some(c) => Some(c.clone()),
        None => {
            let c = std::fs::canonicalize(parent).ok();
            if let Some(ref cp) = c {
                parent_cache.insert(parent.to_path_buf(), cp.clone());
            }
            c
        }
    };
    let abs: PathBuf = match canon_parent {
        Some(cp) => match p.file_name() {
            Some(name) => cp.join(name),
            None => cp,
        },
        None => {
            if p.is_absolute() {
                p.to_path_buf()
            } else {
                std::env::current_dir()
                    .map(|d| d.join(p))
                    .unwrap_or_else(|_| p.to_path_buf())
            }
        }
    };
    let mut s = abs.to_string_lossy().into_owned();
    #[cfg(windows)]
    {
        s = s.to_lowercase();
    }
    sha256_hex(s.as_bytes())
}

// One shared lock file per process; each target key owns a 1-byte range at a
// 48-bit offset derived from the key. LockFileEx on the same handle at
// different offsets is independent, so acquiring a batch costs one open.
#[cfg(windows)]
fn lock_offset(key: &str) -> u64 {
    u64::from_str_radix(&key[..12], 16).unwrap_or(0) & 0x0000_FFFF_FFFF_FFFF
}

#[cfg(windows)]
static LOCK_HANDLE: std::sync::OnceLock<Result<std::fs::File, String>> = std::sync::OnceLock::new();

#[cfg(windows)]
fn global_lock_handle() -> Res<&'static std::fs::File> {
    let r = LOCK_HANDLE.get_or_init(|| {
        let dir = std::env::temp_dir().join("forgers-locks");
        std::fs::create_dir_all(&dir)
            .map_err(|e| format!("cannot create lock directory {}: {e}", dir.display()))?;
        let lp = dir.join("targets.lock");
        std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .open(&lp)
            .map_err(|e| format!("cannot open lock file {}: {e}", lp.display()))
    });
    match r {
        Ok(f) => Ok(f),
        Err(e) => Err(e.clone()),
    }
}

#[cfg(windows)]
fn lock_byte(file: &std::fs::File, offset: u64) -> std::io::Result<()> {
    use std::os::windows::io::AsRawHandle;
    let mut ov = LockOverlapped {
        internal: 0,
        internal_high: 0,
        offset: offset as u32,
        offset_high: (offset >> 32) as u32,
        h_event: std::ptr::null_mut(),
    };
    // Blocking exclusive lock on the target's byte; released by Drop or by
    // the OS when this process exits or is killed.
    let ok = unsafe {
        LockFileEx(file.as_raw_handle() as *mut std::ffi::c_void, 0x2, 0, 1, 0, &mut ov)
    };
    if ok == 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(windows)]
fn unlock_byte(file: &std::fs::File, offset: u64) {
    use std::os::windows::io::AsRawHandle;
    let mut ov = LockOverlapped {
        internal: 0,
        internal_high: 0,
        offset: offset as u32,
        offset_high: (offset >> 32) as u32,
        h_event: std::ptr::null_mut(),
    };
    unsafe {
        UnlockFileEx(file.as_raw_handle() as *mut std::ffi::c_void, 0, 1, 0, &mut ov);
    }
}

struct TargetLock {
    #[cfg(windows)]
    offset: u64,
    #[cfg(all(unix, not(windows)))]
    file: std::fs::File,
}

impl TargetLock {
    fn acquire(path: &str) -> Res<TargetLock> {
        let mut parent_cache: HashMap<PathBuf, PathBuf> = HashMap::new();
        let key = lock_key_for_path(path, &mut parent_cache);
        Self::acquire_key(&key, path)
    }

    fn acquire_key(key: &str, path: &str) -> Res<TargetLock> {
        #[cfg(windows)]
        {
            let file = global_lock_handle().map_err(|e| format!("{path}: {e}"))?;
            let offset = lock_offset(key);
            lock_byte(file, offset).map_err(|e| format!("{path}: cannot acquire lock: {e}"))?;
            Ok(TargetLock { offset })
        }
        #[cfg(all(unix, not(windows)))]
        {
            let dir = std::env::temp_dir().join("forgers-locks");
            std::fs::create_dir_all(&dir)
                .map_err(|e| format!("{path}: cannot create lock directory {}: {e}", dir.display()))?;
            let lp = dir.join(format!("{key}.lock"));
            let file = std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .create(true)
                .open(&lp)
                .map_err(|e| format!("{path}: cannot open lock file {}: {e}", lp.display()))?;
            use std::os::unix::io::AsRawFd;
            extern "C" {
                fn flock(fd: i32, op: i32) -> i32;
            }
            loop {
                if unsafe { flock(file.as_raw_fd(), 2) } == 0 {
                    break;
                }
                let err = std::io::Error::last_os_error();
                if err.kind() == std::io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(format!("{path}: cannot acquire lock: {err}"));
            }
            Ok(TargetLock { file })
        }
        #[cfg(not(any(windows, unix)))]
        {
            let _ = (key, path);
            Ok(TargetLock {})
        }
    }
}

impl Drop for TargetLock {
    fn drop(&mut self) {
        #[cfg(windows)]
        {
            if let Some(Ok(file)) = LOCK_HANDLE.get() {
                unlock_byte(file, self.offset);
            }
        }
        #[cfg(all(unix, not(windows)))]
        {
            use std::os::unix::io::AsRawFd;
            extern "C" {
                fn flock(fd: i32, op: i32) -> i32;
            }
            unsafe {
                flock(self.file.as_raw_fd(), 8);
            }
        }
    }
}

// Locks a set of target paths in sorted key order (deadlock-free).
struct MultiLock {
    #[allow(dead_code)]
    locks: Vec<TargetLock>,
}

fn acquire_locks<'a, I: IntoIterator<Item = &'a str>>(paths: I) -> Res<MultiLock> {
    let mut entries: Vec<(String, String)> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut parent_cache: HashMap<PathBuf, PathBuf> = HashMap::new();
    for p in paths {
        if p.is_empty() {
            continue;
        }
        let k = lock_key_for_path(p, &mut parent_cache);
        if seen.insert(k.clone()) {
            entries.push((k, p.to_string()));
        }
    }
    entries.sort_by(|a, b| a.0.cmp(&b.0));
    let mut locks = Vec::with_capacity(entries.len());
    for (k, p) in entries {
        locks.push(TargetLock::acquire_key(&k, &p)?);
    }
    Ok(MultiLock { locks })
}

// ---------------- text / file helpers ----------------
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Enc {
    Utf8,
    Utf16Le,
    Utf16Be,
    Latin1,
}

fn sniff_enc(raw: &[u8]) -> Enc {
    if raw.starts_with(&[0xFF, 0xFE]) {
        Enc::Utf16Le
    } else if raw.starts_with(&[0xFE, 0xFF]) {
        Enc::Utf16Be
    } else if raw.starts_with(BOM) {
        Enc::Utf8
    } else if raw[..raw.len().min(8192)].contains(&0) {
        Enc::Utf8
    } else if std::str::from_utf8(raw).is_ok() {
        Enc::Utf8
    } else {
        Enc::Latin1
    }
}

fn has_any_bom(raw: &[u8]) -> bool {
    raw.starts_with(BOM) || raw.starts_with(&[0xFF, 0xFE]) || raw.starts_with(&[0xFE, 0xFF])
}

fn binary_err(path: &str) -> String {
    format!("{path}: binary file (refusing to decode as text)")
}

fn decode_utf16_units(bytes: &[u8], big: bool, path: &str) -> Res<String> {
    if bytes.len() % 2 != 0 {
        return Err(format!("{path}: cannot decode as utf-16 text"));
    }
    let units: Vec<u16> = bytes
        .chunks_exact(2)
        .map(|c| {
            if big {
                u16::from_be_bytes([c[0], c[1]])
            } else {
                u16::from_le_bytes([c[0], c[1]])
            }
        })
        .collect();
    let mut s = String::with_capacity(bytes.len() / 2);
    for r in char::decode_utf16(units) {
        match r {
            Ok(ch) => s.push(ch),
            Err(_) => return Err(format!("{path}: cannot decode as utf-16 text")),
        }
    }
    Ok(s)
}

fn decode_strict(raw: &[u8], path: &str) -> Res<(String, Enc)> {
    let enc = sniff_enc(raw);
    match enc {
        Enc::Utf8 => {
            let bytes = if raw.starts_with(BOM) { &raw[BOM.len()..] } else { raw };
            let text = match std::str::from_utf8(bytes) {
                Ok(s) => s.to_string(),
                Err(_) => return Err(format!("{path}: cannot decode as utf-8 text")),
            };
            Ok((text, enc))
        }
        Enc::Utf16Le => Ok((decode_utf16_units(&raw[2..], false, path)?, enc)),
        Enc::Utf16Be => Ok((decode_utf16_units(&raw[2..], true, path)?, enc)),
        Enc::Latin1 => Ok((raw.iter().map(|&b| b as char).collect(), enc)),
    }
}

fn decode_target(raw: &[u8], path: &str) -> Res<(String, Enc)> {
    let enc = sniff_enc(raw);
    match enc {
        Enc::Utf8 => {
            let upto = raw.len().min(8192);
            if raw[..upto].contains(&0) {
                return Err(binary_err(path));
            }
            decode_strict(raw, path)
        }
        Enc::Utf16Le | Enc::Utf16Be => {
            let (text, e) = decode_strict(raw, path)?;
            if text.contains('\u{0}') {
                return Err(binary_err(path));
            }
            Ok((text, e))
        }
        Enc::Latin1 => decode_strict(raw, path),
    }
}

fn encode_text(text: &str, enc: Enc) -> Res<Vec<u8>> {
    let stripped = text.strip_prefix('\u{feff}').unwrap_or(text);
    match enc {
        Enc::Utf8 => Ok(stripped.as_bytes().to_vec()),
        Enc::Utf16Le => {
            let mut v = vec![0xFFu8, 0xFEu8];
            for u in stripped.encode_utf16() {
                v.extend_from_slice(&u.to_le_bytes());
            }
            Ok(v)
        }
        Enc::Utf16Be => {
            let mut v = vec![0xFEu8, 0xFFu8];
            for u in stripped.encode_utf16() {
                v.extend_from_slice(&u.to_be_bytes());
            }
            Ok(v)
        }
        Enc::Latin1 => {
            let mut v = Vec::with_capacity(stripped.len());
            for ch in stripped.chars() {
                let cp = ch as u32;
                if cp > 0xFF {
                    return Err("cannot encode as latin-1 text".to_string());
                }
                v.push(cp as u8);
            }
            Ok(v)
        }
    }
}

fn validate_encodable(text: &str, enc: Enc, path: &str) -> Res<()> {
    // UTF-8/UTF-16 encodings cannot fail; only Latin-1 needs the check
    // (avoids a full encode copy on every mutating op).
    if enc == Enc::Latin1 {
        for ch in text.chars() {
            if ch as u32 > 0xFF {
                return Err(format!("{path}: cannot encode as latin-1 text"));
            }
        }
    }
    Ok(())
}

fn read_raw(path: &str) -> Res<Vec<u8>> {
    std::fs::read(path).map_err(|e| format!("{path}: {e}"))
}

fn read_text(path: &str) -> Res<(String, Vec<u8>, Enc)> {
    let raw = read_raw(path)?;
    let (text, enc) = decode_target(&raw, path)?;
    Ok((text, raw, enc))
}

fn read_source_text(path: &str) -> Res<String> {
    let raw = read_raw(path)?;
    let (text, _) = decode_strict(&raw, path)?;
    Ok(text)
}

fn dominant_nl(text: &str) -> &'static str {
    if text.contains("\r\n") { "\r\n" } else { "\n" }
}

fn to_file_nl<'a>(fragment: &'a str, nl: &str) -> Cow<'a, str> {
    if !fragment.contains('\r') {
        if nl == "\r\n" && fragment.contains('\n') {
            Cow::Owned(fragment.replace('\n', "\r\n"))
        } else {
            Cow::Borrowed(fragment)
        }
    } else {
        let normalized = fragment.replace("\r\n", "\n").replace('\r', "\n");
        if nl == "\r\n" {
            Cow::Owned(normalized.replace('\n', "\r\n"))
        } else {
            Cow::Owned(normalized)
        }
    }
}

fn is_json_path(path: &str) -> bool {
    path.to_lowercase().ends_with(".json")
}

fn check_json(path: &str, text: &str) -> Res<()> {
    if is_json_path(path) {
        serde_json::from_str::<Value>(text).map_err(|e| format!("{path}: invalid JSON: {e}"))?;
    }
    Ok(())
}

fn check_json_tolerant(path: &str, text: &str) -> Res<()> {
    if is_json_path(path) {
        if serde_json::from_str::<Value>(text).is_ok() {
            return Ok(());
        }
        let masked = jsonc_mask(text);
        serde_json::from_str::<Value>(&masked)
            .map_err(|e| format!("{path}: invalid JSON: {e}"))?;
    }
    Ok(())
}

static TMP_COUNTER: AtomicU64 = AtomicU64::new(0);

#[cfg(windows)]
#[repr(C)]
struct ByHandleFileInformation {
    dw_file_attributes: u32,
    ft_creation_time: [u32; 2],
    ft_last_access_time: [u32; 2],
    ft_last_write_time: [u32; 2],
    dw_volume_serial_number: u32,
    n_file_size_high: u32,
    n_file_size_low: u32,
    n_number_of_links: u32,
    n_file_index_high: u32,
    n_file_index_low: u32,
}

#[cfg(windows)]
extern "system" {
    fn GetFileInformationByHandle(
        file: *const std::ffi::c_void,
        info: *mut ByHandleFileInformation,
    ) -> i32;
}

#[cfg(windows)]
fn multi_link_count(p: &Path) -> Option<u32> {
    use std::os::windows::io::AsRawHandle;
    let f = std::fs::File::open(p).ok()?;
    let mut info = ByHandleFileInformation {
        dw_file_attributes: 0,
        ft_creation_time: [0; 2],
        ft_last_access_time: [0; 2],
        ft_last_write_time: [0; 2],
        dw_volume_serial_number: 0,
        n_file_size_high: 0,
        n_file_size_low: 0,
        n_number_of_links: 0,
        n_file_index_high: 0,
        n_file_index_low: 0,
    };
    let ok = unsafe {
        GetFileInformationByHandle(
            f.as_raw_handle() as *const std::ffi::c_void,
            &mut info as *mut ByHandleFileInformation,
        )
    };
    if ok == 0 {
        return None;
    }
    if info.dw_file_attributes & 0x10 != 0 {
        return None;
    }
    Some(info.n_number_of_links)
}

#[cfg(not(windows))]
fn multi_link_count(p: &Path) -> Option<u32> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let md = std::fs::metadata(p).ok()?;
        if !md.is_file() {
            return None;
        }
        return Some(md.nlink() as u32);
    }
    #[cfg(not(unix))]
    {
        let _ = p;
    }
    #[allow(unreachable_code)]
    None
}

fn is_multi_link(p: &Path) -> bool {
    multi_link_count(p).map_or(false, |n| n > 1)
}

fn write_atomic(path: &str, text: &str, backup: bool, sync: bool, orig: Option<&[u8]>, enc: Enc) -> Res<()> {
    let data_owned = encode_text(text, enc).map_err(|e| format!("{path}: {e}"))?;
    let data = data_owned.as_slice();
    let p = Path::new(path);
    // Follow symlinks: writes land on the resolved target (temp+rename in
    // the target directory, backup beside the target). A dangling symlink
    // is a clean error before anything is touched.
    let effective_buf: PathBuf = match std::fs::symlink_metadata(p) {
        Ok(md) if md.file_type().is_symlink() =>
            std::fs::canonicalize(p).map_err(|e| format!("{path}: cannot resolve symlink target: {e}"))?,
        _ => p.to_path_buf(),
    };
    let effective: &Path = &effective_buf;
    let parent: PathBuf = effective
        .parent()
        .filter(|x| !x.as_os_str().is_empty())
        .map(|x| x.to_path_buf())
        .unwrap_or_else(|| PathBuf::from("."));
    if parent != Path::new(".") && !parent.exists() {
        std::fs::create_dir_all(&parent).map_err(|e| format!("{path}: {e}"))?;
    }
    if backup {
        let bak = format!("{}.pre-edit.bak", effective.display());
        match orig {
            Some(bytes) => {
                std::fs::write(&bak, bytes).map_err(|e| format!("{bak}: {e}"))?;
            }
            None if effective.exists() => {
                let bytes = std::fs::read(effective).map_err(|e| format!("{path}: {e}"))?;
                std::fs::write(&bak, &bytes).map_err(|e| format!("{bak}: {e}"))?;
            }
            None => {}
        }
    }
    if is_multi_link(effective) {
        let mut fh = std::fs::OpenOptions::new()
            .write(true)
            .open(effective)
            .map_err(|e| format!("{path}: {e}"))?;
        if let Err(e) = fh.set_len(0) {
            return Err(format!("{path}: {e}"));
        }
        let r = fh
            .write_all(data)
            .and_then(|_| if sync { fh.sync_all() } else { Ok(()) })
            .and_then(|_| fh.flush());
        drop(fh);
        match r {
            Ok(()) => return Ok(()),
            Err(e) => return Err(format!("{path}: {e}")),
        }
    }
    let mut tmp: PathBuf = PathBuf::new();
    let mut fh: Option<std::fs::File> = None;
    for _ in 0..100 {
        let n = TMP_COUNTER.fetch_add(1, Ordering::SeqCst);
        tmp = parent.join(format!(
            ".edit-{}-{}.tmp",
            std::process::id(),
            n.wrapping_mul(0x9e3779b97f4a7c15)
        ));
        match std::fs::OpenOptions::new().write(true).create_new(true).open(&tmp) {
            Ok(f) => {
                fh = Some(f);
                break;
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(format!("{}: {e}", tmp.display())),
        }
    }
    let mut fh = match fh {
        Some(f) => f,
        None => return Err(format!("{path}: cannot create temp file")),
    };
    let write_res = fh
        .write_all(data)
        .and_then(|_| if sync { fh.sync_all() } else { Ok(()) })
        .and_then(|_| fh.flush());
    drop(fh);
    if let Err(e) = write_res {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("{}: {e}", tmp.display()));
    }
    if let Err(e) = std::fs::rename(&tmp, effective) {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("{path}: {e}"));
    }
    Ok(())
}

fn guard_hash(path: &str, raw: &[u8], cur_text: Option<&str>, enc: Enc, expected: &str) -> Res<()> {
    if !expected.is_empty() {
        let want = expected.to_lowercase();
        let actual = sha256_hex(raw);
        let mut ok = actual.starts_with(&want);
        if !ok {
            if let Some(t) = cur_text {
                if let Ok(enc_bytes) = encode_text(t, enc) {
                    if sha256_hex(&enc_bytes).starts_with(&want) {
                        ok = true;
                    }
                }
            }
        }
        if !ok {
            return Err(format!(
                "hash guard failed for {path} (expected {expected}, actual {})",
                &actual[..12]
            ));
        }
    }
    Ok(())
}

// ---------------- count guard + replace ----------------
#[derive(Clone, Debug)]
enum CountSpec {
    Any,
    Min(i64),
    Eq(i64),
}

fn parse_count(spec: &str) -> Res<CountSpec> {
    let s = spec.trim();
    if s == "any" {
        return Ok(CountSpec::Any);
    }
    if let Some(rest) = s.strip_prefix(">=") {
        let n: i64 = rest
            .trim()
            .parse()
            .map_err(|_| format!("invalid count spec {spec:?}"))?;
        return Ok(CountSpec::Min(n));
    }
    let n: i64 = s
        .parse()
        .map_err(|_| format!("invalid count spec {spec:?}"))?;
    Ok(CountSpec::Eq(n))
}

fn count_ok(found: usize, spec: &CountSpec) -> bool {
    match spec {
        CountSpec::Any => true,
        CountSpec::Min(n) => (found as i64) >= *n,
        CountSpec::Eq(n) => (found as i64) == *n,
    }
}

fn apply_replace(
    text: &str,
    old: &str,
    new: &str,
    spec: &CountSpec,
    spec_str: &str,
    nl: &str,
) -> Res<(String, usize)> {
    if old.is_empty() {
        return Err("empty old string".to_string());
    }
    let old_n = to_file_nl(old, nl);
    let new_n = to_file_nl(new, nl);
    if old_n.is_empty() {
        return Err("empty old string".to_string());
    }
    let old_s: &str = &old_n;
    let mut result = String::with_capacity(text.len());
    let mut found = 0usize;
    let mut last = 0usize;
    for (idx, _) in text.match_indices(old_s) {
        found += 1;
        result.push_str(&text[last..idx]);
        result.push_str(&new_n);
        last = idx + old_s.len();
    }
    if !count_ok(found, spec) {
        return Err(format!("expected {spec_str}, found {found}"));
    }
    result.push_str(&text[last..]);
    Ok((result, found))
}

// ---------------- json-set ----------------
fn parse_int_value(s: &str) -> Res<Value> {
    let t = s.trim();
    if let Ok(i) = t.parse::<i64>() {
        return Ok(Value::from(i));
    }
    if let Ok(u) = t.parse::<u64>() {
        return Ok(Value::from(u));
    }
    Err(format!("invalid int literal: {s:?}"))
}

fn parse_value(raw: &Value, type_name: &str) -> Res<Value> {
    let s = match raw.as_str() {
        Some(v) => v,
        None => return Ok(raw.clone()),
    };
    match type_name {
        "str" => Ok(Value::String(s.to_string())),
        "bool" => {
            let low = s.to_lowercase();
            Ok(Value::Bool(matches!(low.as_str(), "true" | "1" | "on" | "yes")))
        }
        "int" => parse_int_value(s),
        "float" => {
            let f: f64 = s
                .trim()
                .parse()
                .map_err(|_| format!("invalid float literal: {s:?}"))?;
            match Value::from(f) {
                Value::Null => Err(format!("invalid float literal: {s:?}")),
                v => Ok(v),
            }
        }
        "auto" => {
            let low = s.to_lowercase();
            if low == "true" || low == "false" {
                return Ok(Value::Bool(low == "true"));
            }
            if let Ok(v) = parse_int_value(s) {
                return Ok(v);
            }
            if let Ok(f) = s.trim().parse::<f64>() {
                if f.is_finite() {
                    if let v @ Value::Number(_) = Value::from(f) {
                        return Ok(v);
                    }
                }
            }
            if low == "null" {
                return Ok(Value::Null);
            }
            Ok(Value::String(s.to_string()))
        }
        // unknown type names fall through to the raw string (Python behaviour)
        _ => Ok(Value::String(s.to_string())),
    }
}

fn value_to_key_string(v: &Value) -> Res<String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Number(n) => Ok(n.to_string()),
        Value::Bool(b) => Ok(b.to_string()),
        _ => Err("key must be a string".to_string()),
    }
}

// ---------------- surgical json-set scanner (existing-path replace) ----------------
fn json_skip_ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && matches!(b[i], b' ' | b'\t' | b'\n' | b'\r') {
        i += 1;
    }
    i
}

fn json_scan_string(b: &[u8], start: usize) -> Option<usize> {
    if b.get(start) != Some(&b'"') {
        return None;
    }
    let mut i = start + 1;
    while i < b.len() {
        match b[i] {
            b'\\' => i += 2,
            b'"' => return Some(i + 1),
            _ => i += 1,
        }
    }
    None
}

fn json_value_span(b: &[u8], start: usize) -> Option<(usize, usize)> {
    let s = json_skip_ws(b, start);
    let c = *b.get(s)?;
    match c {
        b'"' => Some((s, json_scan_string(b, s)?)),
        b'{' | b'[' => {
            let close = if c == b'{' { b'}' } else { b']' };
            let mut depth = 0usize;
            let mut i = s;
            while i < b.len() {
                match b[i] {
                    b'"' => {
                        i = json_scan_string(b, i)?;
                    }
                    ch if ch == c => {
                        depth += 1;
                        i += 1;
                    }
                    ch if ch == close => {
                        if depth == 0 {
                            return None;
                        }
                        depth -= 1;
                        i += 1;
                        if depth == 0 {
                            return Some((s, i));
                        }
                    }
                    _ => i += 1,
                }
            }
            None
        }
        _ => {
            let mut i = s;
            while i < b.len() && !matches!(b[i], b',' | b'}' | b']' | b' ' | b'\t' | b'\n' | b'\r') {
                i += 1;
            }
            if i == s {
                None
            } else {
                Some((s, i))
            }
        }
    }
}

fn json_member_value_span(b: &[u8], obj_start: usize, want: &str) -> Option<(usize, usize)> {
    let mut i = json_skip_ws(b, obj_start);
    if b.get(i) != Some(&b'{') {
        return None;
    }
    i += 1;
    i = json_skip_ws(b, i);
    if b.get(i) == Some(&b'}') {
        return None;
    }
    let mut found: Option<(usize, usize)> = None;
    loop {
        i = json_skip_ws(b, i);
        let key_start = i;
        let key_end = json_scan_string(b, i)?;
        let key_slice = std::str::from_utf8(b.get(key_start..key_end)?).ok()?;
        let decoded: String = serde_json::from_str(key_slice).ok()?;
        i = json_skip_ws(b, key_end);
        if b.get(i) != Some(&b':') {
            return None;
        }
        i += 1;
        let (vs, ve) = json_value_span(b, i)?;
        if decoded == want {
            found = Some((vs, ve));
        }
        i = json_skip_ws(b, ve);
        match b.get(i) {
            Some(b',') => {
                i += 1;
            }
            Some(b'}') => break,
            _ => return None,
        }
    }
    found
}

fn json_find_path_span(text: &str, keys: &[String]) -> Option<(usize, usize)> {
    let b = text.as_bytes();
    let mut pos = json_skip_ws(b, 0);
    for (idx, key) in keys.iter().enumerate() {
        let (vs, ve) = json_member_value_span(b, pos, key)?;
        if idx + 1 == keys.len() {
            return Some((vs, ve));
        }
        pos = vs;
    }
    None
}

fn json_path_exists(v: &Value, keys: &[String]) -> bool {
    let mut cur = v;
    for k in keys {
        match cur {
            Value::Object(m) => match m.get(k) {
                Some(nxt) => cur = nxt,
                None => return false,
            },
            _ => return false,
        }
    }
    true
}

// JSONC masking: blank comments (outside strings) and trailing commas to
// spaces, preserving byte length/offsets and newlines inside block comments,
// so the strict scanner/parser run on the masked text map onto the original.
fn jsonc_mask(text: &str) -> String {
    let mut b: Vec<u8> = text.as_bytes().to_vec();
    let mut i = 0usize;
    while i < b.len() {
        match b[i] {
            b'"' => {
                i += 1;
                while i < b.len() {
                    if b[i] == b'\\' {
                        i += 2;
                    } else if b[i] == b'"' {
                        i += 1;
                        break;
                    } else {
                        i += 1;
                    }
                }
            }
            b'/' if b.get(i + 1) == Some(&b'/') => {
                while i < b.len() && b[i] != b'\n' && b[i] != b'\r' {
                    b[i] = b' ';
                    i += 1;
                }
            }
            b'/' if b.get(i + 1) == Some(&b'*') => {
                b[i] = b' ';
                if let Some(s) = b.get_mut(i + 1) {
                    *s = b' ';
                }
                i += 2;
                while i < b.len() {
                    if b[i] == b'*' && b.get(i + 1) == Some(&b'/') {
                        b[i] = b' ';
                        if let Some(s) = b.get_mut(i + 1) {
                            *s = b' ';
                        }
                        i += 2;
                        break;
                    }
                    if b[i] != b'\n' && b[i] != b'\r' {
                        b[i] = b' ';
                    }
                    i += 1;
                }
            }
            _ => i += 1,
        }
    }
    let mut i = 0usize;
    while i < b.len() {
        if b[i] == b'"' {
            i += 1;
            while i < b.len() {
                if b[i] == b'\\' {
                    i += 2;
                } else if b[i] == b'"' {
                    i += 1;
                    break;
                } else {
                    i += 1;
                }
            }
            continue;
        }
        if b[i] == b',' {
            let mut j = i + 1;
            while j < b.len() && matches!(b[j], b' ' | b'\t' | b'\n' | b'\r') {
                j += 1;
            }
            if j < b.len() && matches!(b[j], b'}' | b']') {
                b[i] = b' ';
            }
        }
        i += 1;
    }
    String::from_utf8(b).unwrap_or_else(|_| text.to_string())
}

fn apply_jsonc_set(
    text: &str,
    keys: &[String],
    leaf: &Value,
    key: &str,
    strict_err: String,
) -> Res<String> {
    let masked = jsonc_mask(text);
    if masked == text {
        return Err(strict_err);
    }
    let parsed = serde_json::from_str::<Value>(&masked).map_err(|_| strict_err)?;
    if !matches!(parsed, Value::Object(_)) {
        return Err("top level is not a JSON object".to_string());
    }
    if json_path_exists(&parsed, keys) {
        if let Some((s, e)) = json_find_path_span(&masked, keys) {
            if s <= e && e <= text.len() && text.is_char_boundary(s) && text.is_char_boundary(e) {
                if let Ok(new_json) = serde_json::to_string(leaf) {
                    let mut out = String::with_capacity(text.len() - (e - s) + new_json.len());
                    out.push_str(&text[..s]);
                    out.push_str(&new_json);
                    out.push_str(&text[e..]);
                    return Ok(out);
                }
            }
        }
        return Err(format!("cannot surgically set {key} in JSONC file"));
    }
    Err(format!(
        "cannot create {key} in JSONC file (comments would be lost)"
    ))
}

fn apply_json_set(text: &str, key: &str, value: &Value, type_name: &str) -> Res<String> {
    let strict = serde_json::from_str::<Value>(text);
    let keys: Vec<String> = key.split('.').map(|x| x.to_string()).collect();
    let leaf = parse_value(value, type_name)?;
    let parsed = match strict {
        Ok(v) => v,
        Err(e) => {
            return apply_jsonc_set(text, &keys, &leaf, key, e.to_string());
        }
    };
    if !matches!(parsed, Value::Object(_)) {
        return Err("top level is not a JSON object".to_string());
    }
    // Existing path: replace only the value span, preserving every other
    // byte (formatting, key order, trailing-newline absence).
    if json_path_exists(&parsed, &keys) {
        if let Some((s, e)) = json_find_path_span(text, &keys) {
            if s <= e && e <= text.len() && text.is_char_boundary(s) && text.is_char_boundary(e) {
                if let Ok(new_json) = serde_json::to_string(&leaf) {
                    let mut out = String::with_capacity(text.len() - (e - s) + new_json.len());
                    out.push_str(&text[..s]);
                    out.push_str(&new_json);
                    out.push_str(&text[e..]);
                    return Ok(out);
                }
            }
        }
        // Scanner miss on a parsed-existing path: fall through to the
        // structured rewrite rather than failing.
    }
    let mut map = match parsed {
        Value::Object(m) => m,
        _ => return Err("top level is not a JSON object".to_string()),
    };
    // walk down, creating missing intermediate objects and overwriting
    // any existing scalar/array intermediate with an object
    fn set_in(m: &mut Map<String, Value>, keys: &[String], leaf: Value) {
        if keys.is_empty() {
            return;
        }
        if keys.len() <= 1 {
            m.insert(keys[0].clone(), leaf);
            return;
        }
        let entry = m
            .entry(keys[0].clone())
            .or_insert_with(|| Value::Object(Map::new()));
        if !matches!(entry, Value::Object(_)) {
            *entry = Value::Object(Map::new());
        }
        if let Value::Object(nxt) = entry {
            set_in(nxt, &keys[1..], leaf);
        }
    }
    set_in(&mut map, &keys, leaf);
    let mut out = serde_json::to_string_pretty(&Value::Object(map))
        .map_err(|e| e.to_string())?;
    out.push('\n');
    Ok(to_file_nl(&out, dominant_nl(text)).into_owned())
}

// ---------------- toml-set / env-set (line-surgical) ----------------
fn toml_basic_quote(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 || (c as u32) == 0x7f => {
                out.push_str(&format!("\\u{:04X}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn toml_serialize(v: &Value) -> Res<String> {
    match v {
        Value::Null => Err("toml-set: null values are not supported".to_string()),
        Value::Bool(b) => Ok(b.to_string()),
        Value::Number(n) => Ok(n.to_string()),
        Value::String(s) => Ok(toml_basic_quote(s)),
        Value::Array(a) => {
            let mut parts: Vec<String> = Vec::new();
            for el in a {
                parts.push(toml_serialize(el)?);
            }
            Ok(format!("[{}]", parts.join(", ")))
        }
        Value::Object(m) => {
            let mut parts: Vec<String> = Vec::new();
            for (k, val) in m {
                parts.push(format!(
                    "{} = {}",
                    toml_render_segment(k),
                    toml_serialize(val)?
                ));
            }
            Ok(format!("{{{}}}", parts.join(", ")))
        }
    }
}

fn toml_render_segment(s: &str) -> String {
    if !s.is_empty()
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
    {
        s.to_string()
    } else {
        toml_basic_quote(s)
    }
}

fn toml_scan_basic(b: &[u8], start: usize) -> Option<usize> {
    if b.get(start) != Some(&b'"') {
        return None;
    }
    let mut i = start + 1;
    while i < b.len() {
        match b[i] {
            b'\\' => i += 2,
            b'"' => return Some(i + 1),
            _ => i += 1,
        }
    }
    None
}

fn toml_scan_literal(b: &[u8], start: usize) -> Option<usize> {
    if b.get(start) != Some(&b'\'') {
        return None;
    }
    let mut i = start + 1;
    while i < b.len() {
        if b[i] == b'\'' {
            return Some(i + 1);
        }
        i += 1;
    }
    None
}

fn toml_decode_basic(token: &str) -> Option<String> {
    let inner = token.get(1..token.len().saturating_sub(1))?;
    let mut out = String::new();
    let mut chars = inner.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next()? {
            'n' => out.push('\n'),
            't' => out.push('\t'),
            'r' => out.push('\r'),
            'b' => out.push('\u{8}'),
            'f' => out.push('\u{c}'),
            '"' => out.push('"'),
            '\\' => out.push('\\'),
            'u' => {
                let hex: String = chars.by_ref().take(4).collect();
                if hex.len() != 4 {
                    return None;
                }
                out.push(char::from_u32(u32::from_str_radix(&hex, 16).ok()?)?);
            }
            'U' => {
                let hex: String = chars.by_ref().take(8).collect();
                if hex.len() != 8 {
                    return None;
                }
                out.push(char::from_u32(u32::from_str_radix(&hex, 16).ok()?)?);
            }
            other => out.push(other),
        }
    }
    Some(out)
}

fn toml_parse_key_segments(s: &str) -> Option<Vec<String>> {
    let b = s.as_bytes();
    let mut segs: Vec<String> = Vec::new();
    let mut i = 0usize;
    while i < b.len() && matches!(b[i], b' ' | b'\t') {
        i += 1;
    }
    if i >= b.len() {
        return Some(segs);
    }
    loop {
        while i < b.len() && matches!(b[i], b' ' | b'\t') {
            i += 1;
        }
        if i >= b.len() {
            return None;
        }
        if b[i] == b'"' {
            let end = toml_scan_basic(b, i)?;
            segs.push(toml_decode_basic(s.get(i..end)?)?);
            i = end;
        } else if b[i] == b'\'' {
            let end = toml_scan_literal(b, i)?;
            segs.push(s.get(i + 1..end - 1)?.to_string());
            i = end;
        } else {
            let start = i;
            while i < b.len() && !matches!(b[i], b'.' | b' ' | b'\t' | b'\r' | b'\n') {
                i += 1;
            }
            if i == start {
                return None;
            }
            segs.push(s.get(start..i)?.to_string());
        }
        while i < b.len() && matches!(b[i], b' ' | b'\t') {
            i += 1;
        }
        if i >= b.len() {
            break;
        }
        if b[i] == b'.' {
            i += 1;
            continue;
        }
        return None;
    }
    Some(segs)
}

fn split_preserve_lines(text: &str) -> Vec<(String, String)> {
    let b = text.as_bytes();
    let mut out: Vec<(String, String)> = Vec::new();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < b.len() {
        if b[i] == b'\n' {
            let mut content_end = i;
            if content_end > start && b[content_end - 1] == b'\r' {
                content_end -= 1;
            }
            let content = text.get(start..content_end).unwrap_or("").to_string();
            let ending = text.get(content_end..=i).unwrap_or("\n").to_string();
            out.push((content, ending));
            i += 1;
            start = i;
        } else {
            i += 1;
        }
    }
    if start < b.len() {
        out.push((text.get(start..).unwrap_or("").to_string(), String::new()));
    }
    out
}

fn join_preserve_lines(lines: &[(String, String)]) -> String {
    let mut out = String::new();
    for (c, e) in lines {
        out.push_str(c);
        out.push_str(e);
    }
    out
}

fn toml_header(content: &str) -> Option<(Vec<String>, bool)> {
    let t = content.trim_start();
    let b = t.as_bytes();
    if b.get(0) != Some(&b'[') {
        return None;
    }
    let array = b.get(1) == Some(&b'[');
    let start = if array { 2 } else { 1 };
    let mut i = start;
    let mut close: Option<usize> = None;
    while i < b.len() {
        match b[i] {
            b'"' => {
                i = toml_scan_basic(b, i)?;
            }
            b'\'' => {
                i = toml_scan_literal(b, i)?;
            }
            b']' => {
                if array {
                    if b.get(i + 1) == Some(&b']') {
                        close = Some(i);
                        break;
                    } else {
                        i += 1;
                    }
                } else {
                    close = Some(i);
                    break;
                }
            }
            _ => i += 1,
        }
    }
    let close = close?;
    let after = t.get(close + if array { 2 } else { 1 }..)?;
    let after_trim = after.trim_start();
    if !after_trim.is_empty() && !after_trim.starts_with('#') {
        return None;
    }
    let inner = t.get(start..close)?.trim();
    let segs = toml_parse_key_segments(inner)?;
    Some((segs, array))
}

fn toml_key_line(content: &str) -> Option<(Vec<String>, usize, usize, bool)> {
    let b = content.as_bytes();
    let mut i = 0usize;
    let mut eq: Option<usize> = None;
    while i < b.len() {
        match b[i] {
            b'"' => {
                i = toml_scan_basic(b, i)?;
            }
            b'\'' => {
                i = toml_scan_literal(b, i)?;
            }
            b'#' => return None,
            b'=' => {
                eq = Some(i);
                break;
            }
            _ => i += 1,
        }
    }
    let eq = eq?;
    let key_part = content.get(..eq)?.trim();
    if key_part.is_empty() {
        return None;
    }
    let segs = toml_parse_key_segments(key_part)?;
    if segs.is_empty() {
        return None;
    }
    let mut vs = eq + 1;
    while vs < b.len() && matches!(b[vs], b' ' | b'\t') {
        vs += 1;
    }
    let mut depth: i64 = 0;
    let mut j = vs;
    let mut comment: Option<usize> = None;
    while j < b.len() {
        match b[j] {
            b'"' => {
                j = toml_scan_basic(b, j).unwrap_or(b.len());
            }
            b'\'' => {
                j = toml_scan_literal(b, j).unwrap_or(b.len());
            }
            b'[' | b'{' => {
                depth += 1;
                j += 1;
            }
            b']' | b'}' => {
                depth -= 1;
                j += 1;
            }
            b'#' => {
                comment = Some(j);
                break;
            }
            _ => j += 1,
        }
    }
    let multiline = depth > 0;
    let mut ve = comment.unwrap_or(b.len());
    while ve > vs && matches!(b[ve - 1], b' ' | b'\t') {
        ve -= 1;
    }
    Some((segs, vs, ve, multiline))
}

fn toml_next_header(lines: &[(String, String)], from: usize) -> Option<usize> {
    (from..lines.len()).find(|&k| toml_header(&lines[k].0).is_some())
}

fn apply_toml_set(text: &str, key: &str, value: &Value, type_name: &str) -> Res<String> {
    let segs_all =
        toml_parse_key_segments(key).ok_or_else(|| format!("invalid toml key {key:?}"))?;
    if segs_all.is_empty() {
        return Err(format!("invalid toml key {key:?}"));
    }
    let leaf = parse_value(value, type_name)?;
    if matches!(leaf, Value::Null) {
        return Err("toml-set: null values are not supported".to_string());
    }
    let serialized = toml_serialize(&leaf)?;
    let nl: &str = if text.is_empty() {
        "\n"
    } else {
        dominant_nl(text)
    };
    let mut lines = split_preserve_lines(text);
    let n = segs_all.len();
    let mut split: i64 = if n == 1 {
        0
    } else {
        (n - 1) as i64
    };
    while split >= 0 {
        let sp = split as usize;
        if n > 1 && sp == 0 {
            break;
        }
        let section_segs: Vec<String> = segs_all[..sp].to_vec();
        let leaf_segs: Vec<String> = segs_all[sp..].to_vec();
        let (span_start, span_end): (usize, usize) = if section_segs.is_empty() {
            let end = toml_next_header(&lines, 0).unwrap_or(lines.len());
            (0, end)
        } else {
            let mut found: Option<usize> = None;
            for k in 0..lines.len() {
                if let Some((hsegs, harray)) = toml_header(&lines[k].0) {
                    if hsegs == section_segs {
                        if harray {
                            return Err(
                                "toml-set: [[array]] sections are not supported".to_string()
                            );
                        }
                        found = Some(k);
                        break;
                    }
                }
            }
            match found {
                Some(h) => {
                    let end = toml_next_header(&lines, h + 1).unwrap_or(lines.len());
                    (h + 1, end)
                }
                None => {
                    split -= 1;
                    continue;
                }
            }
        };
        for k in span_start..span_end {
            if let Some((ksegs, vs, ve, multiline)) = toml_key_line(&lines[k].0) {
                if ksegs == leaf_segs {
                    if multiline {
                        return Err(
                            "toml-set: multi-line values are not supported".to_string()
                        );
                    }
                    let content = &lines[k].0;
                    if vs > content.len() || ve > content.len() || vs > ve {
                        return Err("toml-set: cannot parse value span".to_string());
                    }
                    let mut new_content =
                        String::with_capacity(content.len() + serialized.len());
                    new_content.push_str(content.get(..vs).unwrap_or(""));
                    new_content.push_str(&serialized);
                    new_content.push_str(content.get(ve..).unwrap_or(""));
                    lines[k].0 = new_content;
                    return Ok(join_preserve_lines(&lines));
                }
            }
        }
        let mut insert_pos = span_end;
        while insert_pos > span_start && lines[insert_pos - 1].0.trim().is_empty() {
            insert_pos -= 1;
        }
        if insert_pos == lines.len()
            && insert_pos > 0
            && lines[insert_pos - 1].1.is_empty()
        {
            lines[insert_pos - 1].1 = nl.to_string();
        }
        let key_rendered: Vec<String> =
            leaf_segs.iter().map(|s| toml_render_segment(s)).collect();
        let new_line = format!("{} = {}", key_rendered.join("."), serialized);
        lines.insert(insert_pos, (new_line, nl.to_string()));
        return Ok(join_preserve_lines(&lines));
    }
    // Missing section: append header + key at EOF (longest-section split).
    let section_segs_last: Vec<String> = segs_all[..n - 1].to_vec();
    if !lines.is_empty() && lines[lines.len() - 1].1.is_empty() {
        let last = lines.len() - 1;
        lines[last].1 = nl.to_string();
    }
    let sec_rendered: Vec<String> = section_segs_last
        .iter()
        .map(|s| toml_render_segment(s))
        .collect();
    lines.push((format!("[{}]", sec_rendered.join(".")), nl.to_string()));
    let last_seg = segs_all[n - 1].clone();
    lines.push((
        format!("{} = {}", toml_render_segment(&last_seg), serialized),
        nl.to_string(),
    ));
    Ok(join_preserve_lines(&lines))
}

fn env_serialize_value(v: &Value) -> Res<String> {
    let s: String = match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => b.to_string(),
        Value::Null => return Err("env-set: null values are not supported".to_string()),
        _ => return Err("env-set: value must be a scalar".to_string()),
    };
    if s.contains('\n') || s.contains('\r') {
        return Err("env-set: newline in value is not supported".to_string());
    }
    let needs_quote = s
        .chars()
        .any(|c| matches!(c, ' ' | '\t' | '#' | '"' | '\''));
    if !needs_quote {
        return Ok(s);
    }
    let escaped = s.replace('\\', "\\\\").replace('"', "\\\"");
    Ok(format!("\"{escaped}\""))
}

fn env_match_eq(content: &str, key: &str) -> Option<usize> {
    let b = content.as_bytes();
    let try_at = |from: usize| -> Option<usize> {
        if content.get(from..)?.starts_with(key) {
            let mut m = from + key.len();
            while m < b.len() && matches!(b[m], b' ' | b'\t') {
                m += 1;
            }
            if b.get(m) == Some(&b'=') {
                return Some(m);
            }
        }
        None
    };
    let mut i = 0usize;
    while i < b.len() && matches!(b[i], b' ' | b'\t') {
        i += 1;
    }
    if let Some(eq) = try_at(i) {
        return Some(eq);
    }
    if content.get(i..).map_or(false, |t| t.starts_with("export")) {
        let j = i + 6;
        if j < b.len() && matches!(b[j], b' ' | b'\t') {
            let mut k = j;
            while k < b.len() && matches!(b[k], b' ' | b'\t') {
                k += 1;
            }
            if let Some(eq) = try_at(k) {
                return Some(eq);
            }
        }
    }
    None
}

fn apply_env_set(text: &str, key: &str, value: &Value) -> Res<String> {
    if key.is_empty()
        || key
            .chars()
            .any(|c| c.is_whitespace() || matches!(c, '=' | '#' | '"' | '\''))
    {
        return Err(format!("env-set: invalid key {key:?}"));
    }
    let serialized = env_serialize_value(value)?;
    let nl: &str = if text.is_empty() {
        "\n"
    } else {
        dominant_nl(text)
    };
    let mut lines = split_preserve_lines(text);
    for line in lines.iter_mut() {
        if let Some(eq) = env_match_eq(&line.0, key) {
            let mut new_content = String::with_capacity(eq + 1 + serialized.len());
            new_content.push_str(line.0.get(..=eq).unwrap_or(""));
            new_content.push_str(&serialized);
            line.0 = new_content;
            return Ok(join_preserve_lines(&lines));
        }
    }
    if !lines.is_empty() && lines[lines.len() - 1].1.is_empty() {
        let last = lines.len() - 1;
        lines[last].1 = nl.to_string();
    }
    lines.push((format!("{key}={serialized}"), nl.to_string()));
    Ok(join_preserve_lines(&lines))
}

// ---------------- check / read / hash cores ----------------
fn core_check(files: &[String]) -> (String, i64) {
    let mut lines: Vec<String> = Vec::new();
    let mut bad: i64 = 0;
    for path in files {
        let raw = match std::fs::read(path) {
            Ok(r) => r,
            Err(e) => {
                lines.push(format!("{path}: ERROR {e}"));
                bad += 1;
                continue;
            }
        };
        let bom = has_any_bom(&raw);
        let decoded = decode_strict(&raw, path);
        let nl = match &decoded {
            Ok((text, _)) => {
                if text.contains("\r\n") { "CRLF" } else { "LF" }
            }
            Err(_) => {
                if raw.windows(2).any(|w| w == b"\r\n") { "CRLF" } else { "LF" }
            }
        };
        let mut js = "-".to_string();
        if is_json_path(path) {
            if let Ok((text, enc)) = &decoded {
                if *enc != Enc::Latin1 {
                match serde_json::from_str::<Value>(text) {
                    Ok(_) => js = "ok".to_string(),
                    Err(_) => {
                        js = "INVALID".to_string();
                        bad += 1;
                    }
                }
                }
            }
        }
        if bom {
            bad += 1;
        }
        let sha = sha256_hex(&raw);
        lines.push(format!(
            "{path}: bytes={} bom={} nl={} json={} sha256={}",
            raw.len(),
            bom,
            nl,
            js,
            &sha[..12]
        ));
    }
    (lines.join("\n"), bad)
}

fn elide_line(line: &str) -> String {
    let count = line.chars().count();
    if count <= 200 {
        line.to_string()
    } else {
        let head: String = line.chars().take(200).collect();
        format!("{head}...[+{} chars]", count - 200)
    }
}

fn push_diff_line(out: &mut String, line: &str, full: bool) {
    if full || line.len() <= 200 {
        out.push_str(line);
        return;
    }
    let count = line.chars().count();
    if count <= 200 {
        out.push_str(line);
        return;
    }
    let cut = line.char_indices().nth(200).map(|(i, _)| i).unwrap_or(line.len());
    out.push_str(&line[..cut]);
    out.push_str(&format!("...[+{} chars]", count - 200));
}

fn core_read(path: &str, head: Option<i64>, tail: Option<i64>, lines: Option<&str>, full: bool) -> Res<String> {
    match streaming_read(path, head, tail, lines, full) {
        StreamRead::Done(r) => r,
        StreamRead::Fallback => {
            let raw = read_raw(path)?;
            read_from_raw(&raw, path, head, tail, lines, full)
        }
    }
}

enum StreamRead {
    Done(Res<String>),
    Fallback,
}

#[derive(Clone, Copy, PartialEq)]
enum WindowSpec {
    Forward { start: i64, end: Option<i64> },
    Tail { n: i64 },
    Whole,
}

// Mirrors read_from_raw window precedence: lines > head > tail > whole.
fn parse_window(lines: Option<&str>, head: Option<i64>, tail: Option<i64>) -> Res<WindowSpec> {
    if let Some(spec) = lines {
        let (a, b) = match spec.split_once('-') {
            Some((x, y)) => (x, y),
            None => (spec, ""),
        };
        let start: i64 = if a.trim().is_empty() {
            1
        } else {
            a.trim()
                .parse()
                .map_err(|_| format!("invalid lines range {spec:?}"))?
        };
        let end: Option<i64> = if b.trim().is_empty() {
            None
        } else {
            Some(
                b.trim()
                    .parse()
                    .map_err(|_| format!("invalid lines range {spec:?}"))?,
            )
        };
        return Ok(WindowSpec::Forward {
            start: start.max(1),
            end,
        });
    }
    if let Some(h) = head {
        return Ok(WindowSpec::Forward {
            start: 1,
            end: Some(h),
        });
    }
    if let Some(t) = tail {
        return Ok(WindowSpec::Tail { n: t });
    }
    Ok(WindowSpec::Whole)
}

fn format_read_lines(lines: &[String], full: bool) -> String {
    let mut out = if full {
        lines.join("\n")
    } else {
        lines
            .iter()
            .map(|l| elide_line(l))
            .collect::<Vec<String>>()
            .join("\n")
    };
    if !lines.is_empty() {
        out.push('\n');
    }
    out
}

fn decode_line(raw: &[u8], strip_bom: bool) -> Result<String, ()> {
    let bytes = raw.strip_suffix(b"\n").unwrap_or(raw);
    let bytes = bytes.strip_suffix(b"\r").unwrap_or(bytes);
    let bytes = if strip_bom {
        bytes.strip_prefix(BOM).unwrap_or(bytes)
    } else {
        bytes
    };
    match std::str::from_utf8(bytes) {
        Ok(s) => Ok(s.to_string()),
        Err(_) => Err(()),
    }
}

// Collect decoded (unelided) lines in [start, end]; stop after end.
// Err(()) on any decode failure so the caller can fall back whole-file.
fn collect_window_forward<R: BufRead>(
    reader: &mut R,
    start: i64,
    end: Option<i64>,
    strip_bom_first: bool,
) -> Result<Vec<String>, ()> {
    let mut out: Vec<String> = Vec::new();
    let mut buf: Vec<u8> = Vec::with_capacity(4096);
    let mut lineno: i64 = 0;
    loop {
        buf.clear();
        match reader.read_until(b'\n', &mut buf) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => return Err(()),
        }
        lineno += 1;
        let in_window = lineno >= start && end.map_or(true, |e| lineno <= e);
        if in_window {
            let text = decode_line(&buf, strip_bom_first && lineno == 1)?;
            out.push(text);
        } else {
            // Validate-only for skipped lines: allocation-free, but any
            // invalid line up to the window end still falls back whole-file.
            let bytes = buf.strip_suffix(b"\n").unwrap_or(&buf);
            let bytes = bytes.strip_suffix(b"\r").unwrap_or(bytes);
            let bytes = if strip_bom_first && lineno == 1 {
                bytes.strip_prefix(BOM).unwrap_or(bytes)
            } else {
                bytes
            };
            if std::str::from_utf8(bytes).is_err() {
                return Err(());
            }
        }
        if let Some(e) = end {
            if lineno >= e {
                break;
            }
        }
    }
    Ok(out)
}

fn collect_all_lines<R: BufRead>(reader: &mut R, strip_bom_first: bool) -> Result<Vec<String>, ()> {
    let mut out: Vec<String> = Vec::new();
    let mut buf: Vec<u8> = Vec::with_capacity(4096);
    let mut lineno: i64 = 0;
    loop {
        buf.clear();
        match reader.read_until(b'\n', &mut buf) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => return Err(()),
        }
        lineno += 1;
        out.push(decode_line(&buf, strip_bom_first && lineno == 1)?);
    }
    Ok(out)
}

fn find_newline_from(bytes: &[u8], from: usize) -> Option<usize> {
    let mut i = from;
    while i + 8 <= bytes.len() {
        let w = u64::from_le_bytes(bytes[i..i + 8].try_into().unwrap());
        let x = w ^ 0x0a0a_0a0a_0a0a_0a0au64;
        let hit = x.wrapping_sub(0x0101_0101_0101_0101) & !x & 0x8080_8080_8080_8080;
        if hit != 0 {
            return Some(i + (hit.trailing_zeros() / 8) as usize);
        }
        i += 8;
    }
    bytes[i..].iter().position(|&b| b == b'\n').map(|p| i + p)
}

// Byte offset just past the count-th newline at/after `from` (len if fewer).
fn byte_offset_after_nlines(bytes: &[u8], from: usize, count: usize) -> usize {
    if count == 0 {
        return from;
    }
    let mut pos = from;
    for _ in 0..count {
        match find_newline_from(bytes, pos) {
            Some(p) => pos = p + 1,
            None => return bytes.len(),
        }
    }
    pos
}

fn count_lines_bytes(bytes: &[u8]) -> usize {
    if bytes.is_empty() {
        return 0;
    }
    let mut n = 0usize;
    let mut i = 0usize;
    while i + 8 <= bytes.len() {
        let w = u64::from_le_bytes(bytes[i..i + 8].try_into().unwrap());
        let x = w ^ 0x0a0a_0a0a_0a0a_0a0au64;
        let hit = x.wrapping_sub(0x0101_0101_0101_0101) & !x & 0x8080_8080_8080_8080;
        n += hit.count_ones() as usize;
        i += 8;
    }
    while i < bytes.len() {
        if bytes[i] == b'\n' {
            n += 1;
        }
        i += 1;
    }
    if bytes[bytes.len() - 1] != b'\n' {
        n += 1;
    }
    n
}

// Start offset of the last n lines within `bytes` (slice-relative).
fn tail_start_offset_slice(bytes: &[u8], n: i64) -> usize {
    if n <= 0 || bytes.is_empty() {
        return 0;
    }
    let want = n as usize;
    let mut end = bytes.len();
    if bytes[end - 1] == b'\n' {
        end -= 1;
    }
    let mut count = 0usize;
    let mut i = end;
    while i > 0 {
        i -= 1;
        if bytes[i] == b'\n' {
            count += 1;
            if count == want {
                return i + 1;
            }
        }
    }
    0
}

fn streaming_read(
    path: &str,
    head: Option<i64>,
    tail: Option<i64>,
    lines: Option<&str>,
    full: bool,
) -> StreamRead {
    let mut file = match std::fs::File::open(path) {
        Ok(f) => f,
        Err(_) => return StreamRead::Fallback,
    };
    // 8KB header guard: UTF-16 tiers and invalid UTF-8 fall back to the
    // whole-file path; NUL in the guard is the binary refusal (same
    // precedence as decode_target: binary before range-parse errors).
    let mut guard = [0u8; 8192];
    let mut n = 0usize;
    while n < guard.len() {
        match file.read(&mut guard[n..]) {
            Ok(0) => break,
            Ok(k) => n += k,
            Err(_) => return StreamRead::Fallback,
        }
    }
    let guard = &guard[..n];
    if guard.starts_with(&[0xFF, 0xFE]) || guard.starts_with(&[0xFE, 0xFF]) {
        return StreamRead::Fallback;
    }
    if guard.contains(&0) {
        return StreamRead::Done(Err(binary_err(path)));
    }
    let strip_bom = guard.starts_with(BOM);
    if std::str::from_utf8(if strip_bom { &guard[BOM.len()..] } else { guard }).is_err() {
        return StreamRead::Fallback;
    }
    let spec = match parse_window(lines, head, tail) {
        Ok(s) => s,
        Err(e) => return StreamRead::Done(Err(e)),
    };
    match spec {
        WindowSpec::Whole => StreamRead::Fallback,
        WindowSpec::Forward { start, end } => {
            if let Some(e) = end {
                if e < start {
                    return StreamRead::Done(Ok(String::new()));
                }
            }
            if file.seek(SeekFrom::Start(0)).is_err() {
                return StreamRead::Fallback;
            }
            let mut reader = BufReader::with_capacity(65536, &file);
            match collect_window_forward(&mut reader, start, end, strip_bom) {
                Ok(ls) => StreamRead::Done(Ok(format_read_lines(&ls, full))),
                Err(()) => StreamRead::Fallback,
            }
        }
        WindowSpec::Tail { n: t } => {
            if t <= 0 {
                return StreamRead::Done(Ok(String::new()));
            }
            let len = match file.metadata() {
                Ok(md) => md.len(),
                Err(_) => return StreamRead::Fallback,
            };
            if len == 0 {
                return StreamRead::Done(Ok(String::new()));
            }
            // Backward 64KB segment scan for the newline ending the
            // (total - t)-th line; a trailing final newline does not
            // start a new line.
            let start_off = match tail_start_offset_file(&mut file, len, t) {
                Ok(v) => v,
                Err(_) => return StreamRead::Fallback,
            };
            if file.seek(SeekFrom::Start(start_off)).is_err() {
                return StreamRead::Fallback;
            }
            let mut reader = BufReader::with_capacity(65536, &file);
            match collect_all_lines(&mut reader, strip_bom && start_off == 0) {
                Ok(mut all) => {
                    let keep = (t as usize).min(all.len());
                    let from = all.len() - keep;
                    let tail_lines: Vec<String> = all.drain(from..).collect();
                    StreamRead::Done(Ok(format_read_lines(&tail_lines, full)))
                }
                Err(()) => StreamRead::Fallback,
            }
        }
    }
}

fn tail_start_offset_file(file: &mut std::fs::File, len: u64, t: i64) -> std::io::Result<u64> {
    if len == 0 || t <= 0 {
        return Ok(0);
    }
    let want = t as u64;
    file.seek(SeekFrom::Start(len - 1))?;
    let mut last = [0u8; 1];
    file.read_exact(&mut last)?;
    let mut end = len;
    if last[0] == b'\n' {
        end -= 1;
    }
    let mut count: u64 = 0;
    let mut pos = end;
    let mut buf = vec![0u8; 65536];
    while pos > 0 {
        let chunk_start = pos.saturating_sub(65536);
        let chunk_len = (pos - chunk_start) as usize;
        file.seek(SeekFrom::Start(chunk_start))?;
        file.read_exact(&mut buf[..chunk_len])?;
        let mut i = chunk_len;
        while i > 0 {
            i -= 1;
            if buf[i] == b'\n' {
                count += 1;
                if count == want {
                    return Ok(chunk_start + i as u64 + 1);
                }
            }
        }
        pos = chunk_start;
    }
    Ok(0)
}

// Windowed extraction from already-read bytes (serve cache-miss path:
// the caller still needs whole-file sha256, but decoding stays
// proportional to the window on the UTF-8 tier).
fn read_from_raw_windowed(
    raw: &[u8],
    path: &str,
    head: Option<i64>,
    tail: Option<i64>,
    lines: Option<&str>,
    full: bool,
) -> Res<String> {
    if sniff_enc(raw) != Enc::Utf8 {
        return read_from_raw(raw, path, head, tail, lines, full);
    }
    if raw[..raw.len().min(8192)].contains(&0) {
        return Err(binary_err(path));
    }
    let spec = parse_window(lines, head, tail)?;
    let bom = if raw.starts_with(BOM) { BOM.len() } else { 0 };
    match spec {
        WindowSpec::Whole => read_from_raw(raw, path, head, tail, lines, full),
        WindowSpec::Forward { start, end } => {
            if let Some(e) = end {
                if e < start {
                    return Ok(String::new());
                }
            }
            let sb = byte_offset_after_nlines(raw, bom, (start - 1).max(0) as usize);
            let eb = match end {
                Some(e) => byte_offset_after_nlines(raw, sb, (e - (start - 1).max(0)).max(0) as usize),
                None => raw.len(),
            };
            match std::str::from_utf8(&raw[sb..eb]) {
                Ok(t) => {
                    let ls: Vec<String> = t.lines().map(|s| s.to_string()).collect();
                    Ok(format_read_lines(&ls, full))
                }
                Err(_) => read_from_raw(raw, path, head, tail, lines, full),
            }
        }
        WindowSpec::Tail { n: t } => {
            if t <= 0 {
                return Ok(String::new());
            }
            let sb = bom + tail_start_offset_slice(&raw[bom..], t);
            match std::str::from_utf8(&raw[sb..]) {
                Ok(text) => {
                    let all: Vec<String> = text.lines().map(|s| s.to_string()).collect();
                    let keep = (t as usize).min(all.len());
                    Ok(format_read_lines(&all[all.len() - keep..], full))
                }
                Err(_) => read_from_raw(raw, path, head, tail, lines, full),
            }
        }
    }
}

fn read_from_raw(raw: &[u8], path: &str, head: Option<i64>, tail: Option<i64>, lines: Option<&str>, full: bool) -> Res<String> {
    let (text, _) = decode_target(raw, path)?;
    let ls: Vec<&str> = text.lines().collect();
    let slice: Vec<&str> = if let Some(spec) = lines {
        let (a, b) = match spec.split_once('-') {
            Some((x, y)) => (x, y),
            None => (spec, ""),
        };
        let start: i64 = if a.trim().is_empty() {
            1
        } else {
            a.trim()
                .parse()
                .map_err(|_| format!("invalid lines range {spec:?}"))?
        };
        let end: i64 = if b.trim().is_empty() {
            ls.len() as i64
        } else {
            b.trim()
                .parse()
                .map_err(|_| format!("invalid lines range {spec:?}"))?
        };
        let s = (start.max(1) - 1).min(ls.len() as i64).max(0) as usize;
        let e = end.clamp(0, ls.len() as i64) as usize;
        if s >= e {
            Vec::new()
        } else {
            ls[s..e].to_vec()
        }
    } else if let Some(h) = head {
        let n = h.max(0).min(ls.len() as i64) as usize;
        ls[..n].to_vec()
    } else if let Some(t) = tail {
        if t <= 0 {
            Vec::new()
        } else {
            let n = (t as usize).min(ls.len());
            ls[ls.len() - n..].to_vec()
        }
    } else {
        ls.clone()
    };
    let shown: Vec<String> = if full {
        slice.iter().map(|l| l.to_string()).collect()
    } else {
        slice.iter().map(|l| elide_line(l)).collect()
    };
    let mut out = shown.join("\n");
    if !slice.is_empty() {
        out.push('\n');
    }
    Ok(out)
}

fn core_hash(files: &[String]) -> Res<String> {
    let mut lines: Vec<String> = Vec::new();
    for path in files {
        let raw = read_raw(path)?;
        lines.push(format!("{}  {}", sha256_hex(&raw), path));
    }
    Ok(lines.join("\n"))
}

// ---------------- small regex engine for grep (no regex crate allowed) ----------------
// Boolean search semantics only (grep needs match / no-match, no captures).
#[derive(Clone, Debug, PartialEq)]
enum ClassKind {
    Digit,
    NotDigit,
    Space,
    NotSpace,
    Word,
    NotWord,
}

#[derive(Clone, Debug)]
enum Node {
    Char(char),
    Any,
    Class { neg: bool, ranges: Vec<(char, char)>, kinds: Vec<ClassKind> },
    Start,
    End,
    WordBoundary(bool),
    Group { inner: Box<Rx>, index: usize, name: Option<String> },
    LookAhead(Box<Rx>, bool),
    LookBehind(Box<Rx>, bool),
    Repeat { node: Box<Node>, min: u32, max: Option<u32>, lazy: bool, possessive: bool },
}

#[derive(Clone, Debug)]
struct Rx {
    alts: Vec<Vec<Node>>,
}

struct RxParser {
    chars: Vec<char>,
    pos: usize,
    ngroups: usize,
    names: HashMap<String, usize>,
}

impl RxParser {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }
    fn peek2(&self) -> Option<char> {
        self.chars.get(self.pos + 1).copied()
    }
    fn bump(&mut self) -> Option<char> {
        let c = self.peek();
        if c.is_some() {
            self.pos += 1;
        }
        c
    }
    fn eat(&mut self, c: char) -> bool {
        if self.peek() == Some(c) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn parse_alt(&mut self, in_group: bool) -> Res<Rx> {
        let mut alts: Vec<Vec<Node>> = Vec::new();
        loop {
            let mut seq: Vec<Node> = Vec::new();
            loop {
                match self.peek() {
                    None => {
                        if in_group {
                            return Err("invalid regex: missing closing )".to_string());
                        }
                        break;
                    }
                    Some('|') | Some(')') => break,
                    _ => {}
                }
                let atom = self.parse_atom()?;
                seq.push(self.parse_quantifier(atom)?);
            }
            alts.push(seq);
            if self.eat('|') {
                continue;
            }
            break;
        }
        Ok(Rx { alts })
    }

    fn parse_quantifier(&mut self, atom: Node) -> Res<Node> {
        let mut node = atom;
        loop {
            let (min, max): (u32, Option<u32>) = match self.peek() {
                Some('*') => {
                    self.bump();
                    (0, None)
                }
                Some('+') => {
                    self.bump();
                    (1, None)
                }
                Some('?') => {
                    self.bump();
                    (0, Some(1))
                }
                Some('{') => match self.try_brace_quantifier() {
                    Some(pair) => pair,
                    None => break,
                },
                _ => break,
            };
            // lazy '?' or possessive '+' suffix directly follows the quantifier;
            // record it (boolean grep ignores both, the capture matcher needs lazy)
            let (lazy, possessive) = match self.peek() {
                Some('?') => {
                    self.bump();
                    (true, false)
                }
                Some('+') => {
                    self.bump();
                    (false, true)
                }
                _ => (false, false),
            };
            node = Node::Repeat { node: Box::new(node), min, max, lazy, possessive };
        }
        Ok(node)
    }

    fn try_brace_quantifier(&mut self) -> Option<(u32, Option<u32>)> {
        // at '{'; parse {n} {n,} {n,m}; on any failure treat '{' as a literal (no quantifier)
        let save = self.pos;
        self.bump();
        let mut a = String::new();
        while matches!(self.peek(), Some(c) if c.is_ascii_digit()) {
            a.push(self.bump().unwrap());
        }
        if a.is_empty() {
            self.pos = save;
            return None;
        }
        if self.eat('}') {
            let n: u32 = a.parse().ok()?;
            return Some((n, Some(n)));
        }
        if !self.eat(',') {
            self.pos = save;
            return None;
        }
        let mut b = String::new();
        while matches!(self.peek(), Some(c) if c.is_ascii_digit()) {
            b.push(self.bump().unwrap());
        }
        if !self.eat('}') {
            self.pos = save;
            return None;
        }
        let n: u32 = a.parse().ok()?;
        if b.is_empty() {
            return Some((n, None));
        }
        let m: u32 = b.parse().ok()?;
        Some((n, Some(m)))
    }

    fn parse_atom(&mut self) -> Res<Node> {
        let c = self.bump().ok_or("invalid regex: unexpected end".to_string())?;
        match c {
            '(' => {
                let mut lookahead: Option<bool> = None;
                let mut lookbehind: Option<bool> = None;
                let mut is_capture = true;
                let mut cap_name: Option<String> = None;
                if self.peek() == Some('?') {
                    // (?...) extensions
                    let save = self.pos;
                    self.bump();
                    match self.peek() {
                        Some(':') => {
                            self.bump();
                            is_capture = false;
                        }
                        Some('=') => {
                            self.bump();
                            lookahead = Some(false);
                            is_capture = false;
                        }
                        Some('!') => {
                            self.bump();
                            lookahead = Some(true);
                            is_capture = false;
                        }
                        Some('<') => {
                            // (?<=...) (?<!...) lookbehind, or (?<name>...) named group
                            self.bump();
                            match self.peek() {
                                Some('=') | Some('!') => {
                                    let neg = self.peek() == Some('!');
                                    self.bump();
                                    lookbehind = Some(neg);
                                    is_capture = false;
                                }
                                _ => {
                                    let mut name = String::new();
                                    while let Some(ch) = self.bump() {
                                        if ch == '>' {
                                            break;
                                        }
                                        name.push(ch);
                                    }
                                    cap_name = Some(name);
                                }
                            }
                        }
                        Some('P') => {
                            self.bump();
                            if self.eat('<') {
                                let mut name = String::new();
                                while let Some(ch) = self.bump() {
                                    if ch == '>' {
                                        break;
                                    }
                                    name.push(ch);
                                }
                                cap_name = Some(name);
                            } else if self.peek() == Some('=') {
                                return Err("unsupported regex construct: backreference".to_string());
                            } else {
                                self.pos = save;
                            }
                        }
                        Some('>') => {
                            return Err("unsupported regex construct: atomic group".to_string());
                        }
                        Some('(') => {
                            return Err("unsupported regex construct: conditional group".to_string());
                        }
                        _ => {
                            // inline flags like (?i) or (?i:...) : skip to ':' or ')'
                            while matches!(self.peek(), Some(ch) if ch.is_ascii_alphabetic() || ch == '-') {
                                self.bump();
                            }
                            if self.eat(':') {
                                // scoped flags: contents parse as a non-capturing group;
                                // flag semantics ignored (case folding is global)
                                is_capture = false;
                            } else if self.eat(')') {
                                return Ok(Node::Group {
                                    inner: Box::new(Rx { alts: vec![Vec::new()] }),
                                    index: 0,
                                    name: None,
                                });
                            } else {
                                self.pos = save;
                            }
                        }
                    }
                }
                // capture numbering follows opening-paren order
                let index = if is_capture && lookahead.is_none() && lookbehind.is_none() {
                    self.ngroups += 1;
                    let idx = self.ngroups;
                    if let Some(nm) = &cap_name {
                        self.names.insert(nm.clone(), idx);
                    }
                    idx
                } else {
                    0
                };
                let inner = self.parse_alt(true)?;
                if !self.eat(')') {
                    return Err("invalid regex: missing closing )".to_string());
                }
                match lookbehind {
                    Some(neg) => Ok(Node::LookBehind(Box::new(inner), neg)),
                    None => match lookahead {
                        Some(neg) => Ok(Node::LookAhead(Box::new(inner), neg)),
                        None => Ok(Node::Group { inner: Box::new(inner), index, name: cap_name }),
                    },
                }
            }
            '[' => self.parse_class(),
            '.' => Ok(Node::Any),
            '^' => Ok(Node::Start),
            '$' => Ok(Node::End),
            '*' | '+' | '?' => Err("invalid regex: nothing to repeat".to_string()),
            '\\' => self.parse_escape(),
            other => Ok(Node::Char(other)),
        }
    }

    fn parse_escape(&mut self) -> Res<Node> {
        let c = self
            .bump()
            .ok_or("invalid regex: trailing backslash".to_string())?;
        let kind_node = |k: ClassKind| Node::Class { neg: false, ranges: Vec::new(), kinds: vec![k] };
        if matches!(c, '1'..='9') {
            return Err("unsupported regex construct: backreference".to_string());
        }
        if c == 'k' && matches!(self.peek(), Some('<') | Some('\'')) {
            return Err("unsupported regex construct: backreference".to_string());
        }
        Ok(match c {
            'd' => kind_node(ClassKind::Digit),
            'D' => kind_node(ClassKind::NotDigit),
            's' => kind_node(ClassKind::Space),
            'S' => kind_node(ClassKind::NotSpace),
            'w' => kind_node(ClassKind::Word),
            'W' => kind_node(ClassKind::NotWord),
            'b' => Node::WordBoundary(true),
            'B' => Node::WordBoundary(false),
            'A' => Node::Start,
            'z' | 'Z' => Node::End,
            'n' => Node::Char('\n'),
            'r' => Node::Char('\r'),
            't' => Node::Char('\t'),
            'f' => Node::Char('\u{c}'),
            'v' => Node::Char('\u{b}'),
            'a' => Node::Char('\u{7}'),
            'x' => {
                let mut hex = String::new();
                for _ in 0..2 {
                    if matches!(self.peek(), Some(ch) if ch.is_ascii_hexdigit()) {
                        hex.push(self.bump().unwrap());
                    }
                }
                match u32::from_str_radix(&hex, 16).ok().and_then(char::from_u32) {
                    Some(ch) => Node::Char(ch),
                    None => Node::Char('x'),
                }
            }
            other => {
                if other.is_ascii_alphabetic() {
                    return Err(format!("unsupported regex construct: \\{other}"));
                }
                Node::Char(other)
            }
        })
    }

    fn parse_class(&mut self) -> Res<Node> {
        let mut neg = false;
        if self.peek() == Some('^') {
            self.bump();
            neg = true;
        }
        let mut ranges: Vec<(char, char)> = Vec::new();
        let mut kinds: Vec<ClassKind> = Vec::new();
        let mut first = true;
        loop {
            let c = self.bump().ok_or("invalid regex: missing closing ]".to_string())?;
            if c == ']' && !first {
                break;
            }
            first = false;
            // one class element: either a \kind, an escaped char, or a plain char
            let lo: Option<char> = if c == '\\' {
                let e = self
                    .bump()
                    .ok_or("invalid regex: trailing backslash".to_string())?;
                match e {
                    'd' => { kinds.push(ClassKind::Digit); None }
                    'D' => { kinds.push(ClassKind::NotDigit); None }
                    's' => { kinds.push(ClassKind::Space); None }
                    'S' => { kinds.push(ClassKind::NotSpace); None }
                    'w' => { kinds.push(ClassKind::Word); None }
                    'W' => { kinds.push(ClassKind::NotWord); None }
                    'n' => Some('\n'),
                    'r' => Some('\r'),
                    't' => Some('\t'),
                    other => Some(other),
                }
            } else {
                Some(c)
            };
            if let Some(lo_c) = lo {
                if self.peek() == Some('-') && self.peek2().map_or(false, |n| n != ']') {
                    self.bump();
                    let hi_raw = self
                        .bump()
                        .ok_or("invalid regex: missing closing ]".to_string())?;
                    let hi: char = if hi_raw == '\\' {
                        match self.bump() {
                            Some('n') => '\n',
                            Some('r') => '\r',
                            Some('t') => '\t',
                            Some(other) => other,
                            None => return Err("invalid regex: trailing backslash".to_string()),
                        }
                    } else {
                        hi_raw
                    };
                    ranges.push((lo_c, hi));
                } else {
                    ranges.push((lo_c, lo_c));
                }
            }
        }
        Ok(Node::Class { neg, ranges, kinds })
    }
}

fn rx_parse_full(pattern: &str) -> Res<(Rx, usize, HashMap<String, usize>)> {
    let mut p = RxParser {
        chars: pattern.chars().collect(),
        pos: 0,
        ngroups: 0,
        names: HashMap::new(),
    };
    let rx = p.parse_alt(false)?;
    if p.pos != p.chars.len() {
        return Err("invalid regex: unexpected )".to_string());
    }
    Ok((rx, p.ngroups, p.names))
}

fn rx_parse(pattern: &str) -> Res<Rx> {
    Ok(rx_parse_full(pattern)?.0)
}

fn char_eq(a: char, b: char, icase: bool) -> bool {
    if a == b {
        return true;
    }
    if !icase {
        return false;
    }
    a.to_lowercase().eq(b.to_lowercase()) || a.to_uppercase().eq(b.to_uppercase())
}

fn kind_matches(c: char, kind: &ClassKind) -> bool {
    match kind {
        ClassKind::Digit => c.is_ascii_digit(),
        ClassKind::NotDigit => !c.is_ascii_digit(),
        ClassKind::Space => c.is_whitespace(),
        ClassKind::NotSpace => !c.is_whitespace(),
        ClassKind::Word => c.is_alphanumeric() || c == '_',
        ClassKind::NotWord => !(c.is_alphanumeric() || c == '_'),
    }
}

fn class_matches(c: char, neg: bool, ranges: &[(char, char)], kinds: &[ClassKind], icase: bool) -> bool {
    let mut hit = ranges.iter().any(|(lo, hi)| *lo <= c && c <= *hi)
        || kinds.iter().any(|k| kind_matches(c, k));
    if !hit && icase {
        for v in c.to_lowercase().chain(c.to_uppercase()) {
            if ranges.iter().any(|(lo, hi)| *lo <= v && v <= *hi) {
                hit = true;
                break;
            }
        }
    }
    if neg { !hit } else { hit }
}

fn is_word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn rx_ends(rx: &Rx, txt: &[char], pos: usize, icase: bool) -> BTreeSet<usize> {
    let mut out: BTreeSet<usize> = BTreeSet::new();
    for alt in &rx.alts {
        let mut cur: BTreeSet<usize> = BTreeSet::new();
        cur.insert(pos);
        for node in alt {
            let mut next: BTreeSet<usize> = BTreeSet::new();
            for p in &cur {
                next.extend(node_ends(node, txt, *p, icase));
            }
            cur = next;
            if cur.is_empty() {
                break;
            }
        }
        out.extend(cur);
    }
    out
}

fn node_ends(node: &Node, txt: &[char], pos: usize, icase: bool) -> BTreeSet<usize> {
    let mut out: BTreeSet<usize> = BTreeSet::new();
    match node {
        Node::Char(c) => {
            if pos < txt.len() && char_eq(txt[pos], *c, icase) {
                out.insert(pos + 1);
            }
        }
        Node::Any => {
            if pos < txt.len() && txt[pos] != '\n' {
                out.insert(pos + 1);
            }
        }
        Node::Class { neg, ranges, kinds } => {
            if pos < txt.len() && class_matches(txt[pos], *neg, ranges, kinds, icase) {
                out.insert(pos + 1);
            }
        }
        Node::Start => {
            if pos == 0 {
                out.insert(pos);
            }
        }
        Node::End => {
            if pos == txt.len() {
                out.insert(pos);
            }
        }
        Node::WordBoundary(want) => {
            let before = pos > 0 && is_word_char(txt[pos - 1]);
            let after = pos < txt.len() && is_word_char(txt[pos]);
            if (before != after) == *want {
                out.insert(pos);
            }
        }
        Node::Group { inner, .. } => {
            out.extend(rx_ends(inner, txt, pos, icase));
        }
        Node::LookAhead(inner, neg) => {
            let exists = !rx_ends(inner, txt, pos, icase).is_empty();
            if exists != *neg {
                out.insert(pos);
            }
        }
        Node::LookBehind(inner, neg) => {
            let mut found = false;
            for s in 0..=pos {
                if rx_ends(inner, txt, s, icase).contains(&pos) {
                    found = true;
                    break;
                }
            }
            if found != *neg {
                out.insert(pos);
            }
        }
        Node::Repeat { node: inner, min, max, .. } => {
            let mut frontier: BTreeSet<usize> = BTreeSet::new();
            frontier.insert(pos);
            let mut seen: HashSet<BTreeSet<usize>> = HashSet::new();
            let mut count: u32 = 0;
            let cap: u32 = 4096 + 4 * (txt.len() as u32 + 2);
            loop {
                if count >= *min {
                    out.extend(frontier.iter().copied());
                }
                if let Some(mx) = max {
                    if count >= *mx {
                        break;
                    }
                }
                if count >= cap {
                    break;
                }
                if !seen.insert(frontier.clone()) {
                    // zero-width cycle: same positions recur forever; if min is
                    // reachable by cycling, frontier positions are valid ends
                    if max.is_none() || count < *min {
                        out.extend(frontier.iter().copied());
                    }
                    break;
                }
                let mut next: BTreeSet<usize> = BTreeSet::new();
                for p in &frontier {
                    next.extend(node_ends(inner, txt, *p, icase));
                }
                if next.is_empty() {
                    break;
                }
                frontier = next;
                count += 1;
            }
        }
    }
    out
}

fn rx_search(rx: &Rx, line: &str, icase: bool) -> bool {
    let txt: Vec<char> = line.chars().collect();
    for start in 0..=txt.len() {
        if !rx_ends(rx, &txt, start, icase).is_empty() {
            return true;
        }
    }
    false
}

// ---------------- capture-aware matcher (regex replace, v6) ----------------
// Priority-ordered ends: alternation left-to-right, greedy/lazy repeats per
// their marker; a sequence fold preserves lexicographic backtracking order.
type Caps = std::rc::Rc<Vec<Option<(usize, usize)>>>;

fn dedup_states(states: Vec<(usize, Caps)>) -> Vec<(usize, Caps)> {
    let mut out: Vec<(usize, Caps)> = Vec::new();
    for st in states {
        if !out.iter().any(|(p, c)| *p == st.0 && *c == st.1) {
            out.push(st);
        }
    }
    out
}

fn rx_ends_cap(rx: &Rx, txt: &[char], pos: usize, caps: &Caps) -> Vec<(usize, Caps)> {
    let mut out: Vec<(usize, Caps)> = Vec::new();
    for alt in &rx.alts {
        let mut cur: Vec<(usize, Caps)> = vec![(pos, caps.clone())];
        for node in alt {
            let mut next: Vec<(usize, Caps)> = Vec::new();
            for (p, c) in &cur {
                next.extend(node_ends_cap(node, txt, *p, c));
            }
            cur = dedup_states(next);
            if cur.is_empty() {
                break;
            }
        }
        out.extend(cur);
    }
    dedup_states(out)
}

fn node_ends_cap(node: &Node, txt: &[char], pos: usize, caps: &Caps) -> Vec<(usize, Caps)> {
    match node {
        Node::Char(c) => {
            if pos < txt.len() && txt[pos] == *c {
                vec![(pos + 1, caps.clone())]
            } else {
                Vec::new()
            }
        }
        Node::Any => {
            if pos < txt.len() && txt[pos] != '\n' {
                vec![(pos + 1, caps.clone())]
            } else {
                Vec::new()
            }
        }
        Node::Class { neg, ranges, kinds } => {
            if pos < txt.len() && class_matches(txt[pos], *neg, ranges, kinds, false) {
                vec![(pos + 1, caps.clone())]
            } else {
                Vec::new()
            }
        }
        Node::Start => {
            if pos == 0 {
                vec![(pos, caps.clone())]
            } else {
                Vec::new()
            }
        }
        Node::End => {
            // Python `$` (no MULTILINE): end of text, or just before a final
            // newline at the end of the text.
            let at_end = pos == txt.len()
                || (pos + 1 == txt.len() && txt[pos] == '\n')
                || (pos + 2 == txt.len() && txt[pos] == '\r' && txt[pos + 1] == '\n');
            if at_end {
                vec![(pos, caps.clone())]
            } else {
                Vec::new()
            }
        }
        Node::WordBoundary(want) => {
            let before = pos > 0 && is_word_char(txt[pos - 1]);
            let after = pos < txt.len() && is_word_char(txt[pos]);
            if (before != after) == *want {
                vec![(pos, caps.clone())]
            } else {
                Vec::new()
            }
        }
        Node::Group { inner, index, .. } => {
            let mut out: Vec<(usize, Caps)> = Vec::new();
            for (end, mut c2) in rx_ends_cap(inner, txt, pos, caps) {
                if *index >= 1 && *index < c2.len() {
                    std::rc::Rc::make_mut(&mut c2)[*index] = Some((pos, end));
                }
                out.push((end, c2));
            }
            out
        }
        Node::LookAhead(inner, neg) => {
            let res = rx_ends_cap(inner, txt, pos, caps);
            if *neg {
                if res.is_empty() {
                    vec![(pos, caps.clone())]
                } else {
                    Vec::new()
                }
            } else if let Some((_, c2)) = res.into_iter().next() {
                vec![(pos, c2)]
            } else {
                Vec::new()
            }
        }
        Node::LookBehind(inner, neg) => {
            let mut found: Option<Caps> = None;
            for s in 0..=pos {
                for (e, c2) in rx_ends_cap(inner, txt, s, caps) {
                    if e == pos {
                        found = Some(c2);
                        break;
                    }
                }
                if found.is_some() {
                    break;
                }
            }
            match (*neg, found) {
                (false, Some(c2)) => vec![(pos, c2)],
                (true, None) => vec![(pos, caps.clone())],
                _ => Vec::new(),
            }
        }
        Node::Repeat { node: inner, min, max, lazy, possessive } => {
            if *possessive {
                return Vec::new(); // refused earlier in apply_regex
            }
            let limit: usize = match max {
                Some(mx) => *mx as usize,
                None => (txt.len() + *min as usize + 2).max(*min as usize),
            };
            // levels[k] = states after exactly k repetitions; a zero-width
            // repetition is kept for that level but never expanded further.
            let mut levels: Vec<Vec<(usize, Caps)>> = vec![vec![(pos, caps.clone())]];
            let mut dead: Vec<Vec<bool>> = vec![vec![false]];
            for k in 0..limit {
                let mut next: Vec<(usize, Caps)> = Vec::new();
                let mut next_dead: Vec<bool> = Vec::new();
                for (idx, (p, c)) in levels[k].iter().enumerate() {
                    if dead[k][idx] {
                        continue;
                    }
                    for (e, c2) in node_ends_cap(inner, txt, *p, c) {
                        if !next.iter().any(|(ep, cp)| *ep == e && *cp == c2) {
                            next.push((e, c2));
                            next_dead.push(e == *p);
                        }
                    }
                }
                if next.is_empty() {
                    break;
                }
                levels.push(next);
                dead.push(next_dead);
            }
            let min_u = *min as usize;
            let mut out: Vec<(usize, Caps)> = Vec::new();
            if *lazy {
                for lvl in levels.iter().skip(min_u) {
                    out.extend(lvl.iter().cloned());
                }
            } else {
                for lvl in levels.iter().skip(min_u).rev() {
                    out.extend(lvl.iter().cloned());
                }
            }
            out
        }
    }
}

fn rx_has_possessive(rx: &Rx) -> bool {
    fn node_has(node: &Node) -> bool {
        match node {
            Node::Repeat { node: inner, possessive, .. } => *possessive || node_has(inner),
            Node::Group { inner, .. } => rx_has_possessive(inner),
            Node::LookAhead(inner, _) | Node::LookBehind(inner, _) => rx_has_possessive(inner),
            _ => false,
        }
    }
    rx.alts.iter().flat_map(|a| a.iter()).any(node_has)
}

enum ReplTok {
    Lit(String),
    Group(usize),
    Name(String),
}

fn parse_repl_tokens(repl: &str, ngroups: usize, names: &HashMap<String, usize>) -> Res<Vec<ReplTok>> {
    let chars: Vec<char> = repl.chars().collect();
    let mut tokens: Vec<ReplTok> = Vec::new();
    let mut lit = String::new();
    let mut i = 0usize;
    while i < chars.len() {
        let c = chars[i];
        if c != '\\' {
            lit.push(c);
            i += 1;
            continue;
        }
        if i + 1 >= chars.len() {
            return Err("unsupported regex construct: trailing backslash".to_string());
        }
        let nxt = chars[i + 1];
        if nxt == '\\' {
            lit.push('\\');
            i += 2;
            continue;
        }
        if ('1'..='9').contains(&nxt) {
            let g = nxt as usize - '0' as usize;
            if g > ngroups {
                return Err(format!("unsupported regex construct: \\{g}"));
            }
            if !lit.is_empty() {
                tokens.push(ReplTok::Lit(std::mem::take(&mut lit)));
            }
            tokens.push(ReplTok::Group(g));
            i += 2;
            continue;
        }
        if nxt == 'g' {
            if i + 2 < chars.len() && chars[i + 2] == '<' {
                let mut j = i + 3;
                while j < chars.len() && chars[j] != '>' {
                    j += 1;
                }
                if j >= chars.len() {
                    return Err("unsupported regex construct: \\g<".to_string());
                }
                let name: String = chars[i + 3..j].iter().collect();
                let is_num = !name.is_empty() && name.chars().all(|c| c.is_ascii_digit());
                if is_num {
                    let g: usize = name.parse().unwrap_or(usize::MAX);
                    if g > ngroups {
                        return Err(format!("unsupported regex construct: \\g<{name}>"));
                    }
                    if !lit.is_empty() {
                        tokens.push(ReplTok::Lit(std::mem::take(&mut lit)));
                    }
                    tokens.push(ReplTok::Group(g));
                } else if names.contains_key(&name) {
                    if !lit.is_empty() {
                        tokens.push(ReplTok::Lit(std::mem::take(&mut lit)));
                    }
                    tokens.push(ReplTok::Name(name));
                } else {
                    return Err(format!("unsupported regex construct: \\g<{name}>"));
                }
                i = j + 1;
                continue;
            }
            return Err("unsupported regex construct: \\g".to_string());
        }
        return Err(format!("unsupported regex construct: \\{nxt}"));
    }
    if !lit.is_empty() {
        tokens.push(ReplTok::Lit(lit));
    }
    Ok(tokens)
}

fn normalize_unsupported(e: String) -> String {
    if let Some(rest) = e.strip_prefix("unsupported regex construct:") {
        format!("unsupported regex construct:{rest}")
    } else if let Some(rest) = e.strip_prefix("invalid regex: ") {
        format!("unsupported regex construct: {rest}")
    } else {
        format!("unsupported regex construct: {e}")
    }
}

fn rx_prefix_literals(rx: &Rx) -> Option<Vec<String>> {
    let mut out = Vec::new();
    for alt in &rx.alts {
        let mut lit = String::new();
        let mut iter = alt.iter();
        let mut nodes: Vec<&Node> = Vec::new();
        for n in &mut iter {
            nodes.push(n);
        }
        let mut i = 0usize;
        while i < nodes.len() {
            match nodes[i] {
                Node::Start | Node::WordBoundary(_) | Node::LookAhead(..) | Node::LookBehind(..) => i += 1,
                _ => break,
            }
        }
        let mut ok = true;
        while i < nodes.len() {
            let n = nodes[i];
            if let Some(c) = node_single_char(n) {
                lit.push(c);
                i += 1;
                continue;
            }
            if let Node::Repeat { node, min, .. } = n {
                if *min >= 1 {
                    if let Some(c) = node_single_char(node) {
                        lit.push(c);
                        break;
                    }
                }
            }
            ok = false;
            break;
        }
        if !ok || lit.is_empty() {
            return None;
        }
        out.push(lit);
    }
    Some(out)
}

// Fast path for linear ASCII patterns: deterministic single-char steps plus
// greedy/lazy single-char repeats, compiled to a small backtracking bytecode
// VM over the UTF-8 bytes. Any construct outside that subset falls back to
// the generic capture matcher below, so semantics stay identical.
#[derive(Clone, Copy)]
enum FInst {
    Char(u8),
    Class(u128),
    Start,
    End,
    Save(usize),
    Jmp(usize),
    Split(usize, usize),
    Match,
}

fn class_ascii_mask(neg: bool, ranges: &[(char, char)], kinds: &[ClassKind]) -> Option<u128> {
    if neg {
        return None;
    }
    let mut mask: u128 = 0;
    for &(lo, hi) in ranges {
        if hi as u32 >= 128 || lo > hi {
            return None;
        }
        for c in lo as u32..=hi as u32 {
            mask |= 1u128 << c;
        }
    }
    for k in kinds {
        if matches!(k, ClassKind::Digit) {
            for c in b'0'..=b'9' {
                mask |= 1u128 << c;
            }
        } else {
            return None;
        }
    }
    Some(mask)
}

fn compile_linear_rx(rx: &Rx) -> Option<Vec<FInst>> {
    if rx.alts.len() != 1 {
        return None;
    }
    fn seq(nodes: &[Node], prog: &mut Vec<FInst>) -> Option<()> {
        for n in nodes {
            match n {
                Node::Char(c) => {
                    if *c as u32 >= 128 {
                        return None;
                    }
                    prog.push(FInst::Char(*c as u8));
                }
                Node::Class { neg, ranges, kinds } => {
                    prog.push(FInst::Class(class_ascii_mask(*neg, ranges, kinds)?));
                }
                Node::Start => prog.push(FInst::Start),
                Node::End => prog.push(FInst::End),
                Node::Group { inner, index, .. } => {
                    if inner.alts.len() != 1 {
                        return None;
                    }
                    if *index >= 1 {
                        prog.push(FInst::Save(2 * index));
                    }
                    seq(&inner.alts[0], prog)?;
                    if *index >= 1 {
                        prog.push(FInst::Save(2 * index + 1));
                    }
                }
                Node::Repeat { node, min, max, lazy, possessive } => {
                    if *possessive || *min > 4096 {
                        return None;
                    }
                    let single = match &**node {
                        Node::Char(c) => {
                            if *c as u32 >= 128 {
                                return None;
                            }
                            FInst::Char(*c as u8)
                        }
                        Node::Class { neg, ranges, kinds } => {
                            FInst::Class(class_ascii_mask(*neg, ranges, kinds)?)
                        }
                        _ => return None,
                    };
                    for _ in 0..*min {
                        prog.push(single);
                    }
                    match max {
                        Some(mx) if *mx == *min => {}
                        Some(mx) => {
                            let extra = (*mx as usize).saturating_sub(*min as usize);
                            if extra > 4096 {
                                return None;
                            }
                            let mut splits: Vec<usize> = Vec::with_capacity(extra);
                            for _ in 0..extra {
                                splits.push(prog.len());
                                prog.push(FInst::Split(0, 0));
                                prog.push(single);
                            }
                            let after = prog.len();
                            for sp in splits {
                                prog[sp] = if *lazy {
                                    FInst::Split(after, sp + 1)
                                } else {
                                    FInst::Split(sp + 1, after)
                                };
                            }
                        }
                        None => {
                            let l1 = prog.len();
                            prog.push(FInst::Split(0, 0));
                            prog.push(single);
                            prog.push(FInst::Jmp(l1));
                            let after = prog.len();
                            prog[l1] = if *lazy {
                                FInst::Split(after, l1 + 1)
                            } else {
                                FInst::Split(l1 + 1, after)
                            };
                        }
                    }
                }
                _ => return None,
            }
        }
        Some(())
    }
    let mut prog: Vec<FInst> = Vec::new();
    seq(&rx.alts[0], &mut prog)?;
    if prog.len() > 100000 {
        return None;
    }
    prog.push(FInst::Match);
    Some(prog)
}

fn fvm_backtrack(
    stack: &mut Vec<(usize, usize, usize)>,
    trail: &mut Vec<(usize, Option<usize>)>,
    slots: &mut [Option<usize>],
    pc: &mut usize,
    sp: &mut usize,
) -> bool {
    match stack.pop() {
        Some((npc, nsp, tlen)) => {
            while trail.len() > tlen {
                let (k, old) = trail.pop().unwrap();
                slots[k] = old;
            }
            *pc = npc;
            *sp = nsp;
            true
        }
        None => false,
    }
}

fn fvm_run(
    prog: &[FInst],
    bytes: &[u8],
    start: usize,
    slots: &mut [Option<usize>],
    budget: &mut u64,
) -> Result<Option<usize>, ()> {
    let mut pc: usize = 0;
    let mut sp: usize = start;
    let mut stack: Vec<(usize, usize, usize)> = Vec::new();
    let mut trail: Vec<(usize, Option<usize>)> = Vec::new();
    loop {
        if *budget == 0 {
            return Err(());
        }
        *budget -= 1;
        let ok = match prog[pc] {
            FInst::Char(b) => {
                if sp < bytes.len() && bytes[sp] == b {
                    sp += 1;
                    pc += 1;
                    continue;
                }
                false
            }
            FInst::Class(mask) => {
                if sp < bytes.len() && bytes[sp] < 128 && (mask >> bytes[sp]) & 1 == 1 {
                    sp += 1;
                    pc += 1;
                    continue;
                }
                false
            }
            FInst::Start => {
                if sp == 0 {
                    pc += 1;
                    continue;
                }
                false
            }
            FInst::End => {
                let len = bytes.len();
                let at_end = sp == len
                    || (sp + 1 == len && bytes[sp] == b'\n')
                    || (sp + 2 == len && bytes[sp] == b'\r' && bytes[sp + 1] == b'\n');
                if at_end {
                    pc += 1;
                    continue;
                }
                false
            }
            FInst::Save(k) => {
                trail.push((k, slots[k]));
                slots[k] = Some(sp);
                pc += 1;
                continue;
            }
            FInst::Jmp(x) => {
                pc = x;
                continue;
            }
            FInst::Split(x, y) => {
                stack.push((y, sp, trail.len()));
                pc = x;
                continue;
            }
            FInst::Match => return Ok(Some(sp)),
        };
        if !ok && !fvm_backtrack(&mut stack, &mut trail, slots, &mut pc, &mut sp) {
            return Ok(None);
        }
    }
}

fn next_char_start(bytes: &[u8], pos: usize) -> usize {
    let mut i = pos + 1;
    while i < bytes.len() && (bytes[i] & 0xC0) == 0x80 {
        i += 1;
    }
    i
}

fn apply_regex_linear(
    text: &str,
    rx: &Rx,
    prog: &[FInst],
    tokens: &[ReplTok],
    names: &HashMap<String, usize>,
    ngroups: usize,
    spec: &CountSpec,
    spec_str: &str,
) -> Option<Res<(String, usize)>> {
    let bytes = text.as_bytes();
    let cands: Option<Vec<usize>> = rx_prefix_literals(rx).map(|lits| {
        let mut offs: Vec<usize> = Vec::new();
        for lit in &lits {
            for (b, _) in text.match_indices(lit.as_str()) {
                offs.push(b);
            }
        }
        offs.sort_unstable();
        offs.dedup();
        offs
    });
    let mut budget: u64 = 20_000_000;
    let mut slots: Vec<Option<usize>> = vec![None; 2 * (ngroups + 1)];
    let mut result = String::with_capacity(text.len());
    let mut last = 0usize;
    let mut search_from = 0usize;
    let mut found = 0usize;
    let mut ci = 0usize;
    loop {
        if search_from > bytes.len() {
            break;
        }
        let mut hit: Option<(usize, usize)> = None;
        match &cands {
            Some(cs) => {
                while ci < cs.len() && cs[ci] < search_from {
                    ci += 1;
                }
                while ci < cs.len() {
                    let s = cs[ci];
                    for v in slots.iter_mut() {
                        *v = None;
                    }
                    match fvm_run(prog, bytes, s, &mut slots, &mut budget) {
                        Ok(Some(e)) => {
                            hit = Some((s, e));
                            break;
                        }
                        Ok(None) => {}
                        Err(()) => return None,
                    }
                    ci += 1;
                }
            }
            None => {
                let mut s = search_from;
                while s <= bytes.len() {
                    for v in slots.iter_mut() {
                        *v = None;
                    }
                    match fvm_run(prog, bytes, s, &mut slots, &mut budget) {
                        Ok(Some(e)) => {
                            hit = Some((s, e));
                            break;
                        }
                        Ok(None) => {}
                        Err(()) => return None,
                    }
                    if s == bytes.len() {
                        break;
                    }
                    s = next_char_start(bytes, s);
                }
            }
        }
        let (s, e) = match hit {
            Some(h) => h,
            None => break,
        };
        found += 1;
        result.push_str(&text[last..s]);
        for tok in tokens {
            match tok {
                ReplTok::Lit(t) => result.push_str(t),
                ReplTok::Group(g) => {
                    if *g == 0 {
                        result.push_str(&text[s..e]);
                    } else if let (Some(Some(gs)), Some(Some(ge))) =
                        (slots.get(2 * g).copied(), slots.get(2 * g + 1).copied())
                    {
                        result.push_str(&text[gs..ge]);
                    }
                }
                ReplTok::Name(nm) => {
                    if let Some(idx) = names.get(nm) {
                        if let (Some(Some(gs)), Some(Some(ge))) =
                            (slots.get(2 * idx).copied(), slots.get(2 * idx + 1).copied())
                        {
                            result.push_str(&text[gs..ge]);
                        }
                    }
                }
            }
        }
        last = e;
        if e > s {
            search_from = e;
        } else if e >= bytes.len() {
            search_from = e + 1;
        } else {
            search_from = next_char_start(bytes, e);
        }
    }
    if !count_ok(found, spec) {
        return Some(Err(format!("count guard failed (expected {spec_str}, found {found})")));
    }
    result.push_str(&text[last..]);
    Some(Ok((result, found)))
}

fn apply_regex(
    text: &str,
    pattern: &str,
    repl: &str,
    spec: &CountSpec,
    spec_str: &str,
    nl: &str,
) -> Res<(String, usize)> {
    if pattern.is_empty() {
        return Err("regex: pattern must not be empty".to_string());
    }
    let pat_n = to_file_nl(pattern, nl);
    let repl_n = to_file_nl(repl, nl);
    let (rx, ngroups, names) = rx_parse_full(&pat_n).map_err(normalize_unsupported)?;
    if rx_has_possessive(&rx) {
        return Err("unsupported regex construct: possessive quantifier".to_string());
    }
    let tokens = parse_repl_tokens(&repl_n, ngroups, &names)?;
    if let Some(prog) = compile_linear_rx(&rx) {
        if let Some(res) = apply_regex_linear(text, &rx, &prog, &tokens, &names, ngroups, spec, spec_str) {
            return res;
        }
    }
    let txt: Vec<char> = text.chars().collect();
    let empty_caps: Caps = std::rc::Rc::new(vec![None; ngroups + 1]);
    let mut matches: Vec<(usize, usize, Caps)> = Vec::new();
    let cand_starts: Option<Vec<usize>> = rx_prefix_literals(&rx).map(|lits| {
        let byte_pos: Vec<usize> = text.char_indices().map(|(b, _)| b).collect();
        let mut offs: Vec<usize> = Vec::new();
        for lit in &lits {
            for (b, _) in text.match_indices(lit.as_str()) {
                offs.push(b);
            }
        }
        offs.sort_unstable();
        offs.dedup();
        offs.into_iter().filter_map(|b| byte_pos.binary_search(&b).ok()).collect()
    });
    let mut search_from = 0usize;
    while search_from <= txt.len() {
        let mut found_match: Option<(usize, usize, Caps)> = None;
        match &cand_starts {
            Some(cands) => {
                for &start in cands.iter().filter(|&&s| s >= search_from) {
                    let ends = rx_ends_cap(&rx, &txt, start, &empty_caps);
                    if let Some((end, caps)) = ends.into_iter().next() {
                        found_match = Some((start, end, caps));
                        break;
                    }
                }
            }
            None => {
                for start in search_from..=txt.len() {
                    let ends = rx_ends_cap(&rx, &txt, start, &empty_caps);
                    if let Some((end, caps)) = ends.into_iter().next() {
                        found_match = Some((start, end, caps));
                        break;
                    }
                }
            }
        }
        let (s, e, caps) = match found_match {
            Some(m) => m,
            None => break,
        };
        matches.push((s, e, caps));
        if e > s {
            search_from = e;
        } else {
            search_from = e + 1;
        }
    }
    let found = matches.len();
    if !count_ok(found, spec) {
        return Err(format!("count guard failed (expected {spec_str}, found {found})"));
    }
    let mut result = String::new();
    let mut last = 0usize;
    for (s, e, caps) in &matches {
        result.extend(&txt[last..*s]);
        for tok in &tokens {
            match tok {
                ReplTok::Lit(t) => result.push_str(t),
                ReplTok::Group(g) => {
                    if *g == 0 {
                        result.extend(&txt[*s..*e]);
                    } else if let Some(Some((gs, ge))) = caps.get(*g) {
                        result.extend(&txt[*gs..*ge]);
                    }
                }
                ReplTok::Name(nm) => {
                    if let Some(idx) = names.get(nm) {
                        if let Some(Some((gs, ge))) = caps.get(*idx) {
                            result.extend(&txt[*gs..*ge]);
                        }
                    }
                }
            }
        }
        last = *e;
    }
    result.extend(&txt[last..]);
    Ok((result, found))
}

fn is_literal_pattern(p: &str) -> bool {
    !p.bytes().any(|b| {
        matches!(
            b,
            b'.' | b'*' | b'+' | b'?' | b'(' | b')' | b'[' | b']' | b'{' | b'}' | b'^' | b'$'
                | b'|' | b'\\'
        )
    })
}

fn node_single_char(n: &Node) -> Option<char> {
    match n {
        Node::Char(c) => Some(*c),
        Node::Class { neg, ranges, kinds } if !*neg && kinds.is_empty() && ranges.len() == 1 && ranges[0].0 == ranges[0].1 => {
            Some(ranges[0].0)
        }
        _ => None,
    }
}

fn seq_longest_literal(nodes: &[Node]) -> String {
    fn flush(cur: &mut String, best: &mut String) {
        if cur.chars().count() > best.chars().count() {
            *best = std::mem::take(cur);
        } else {
            cur.clear();
        }
    }
    fn consider(cand: String, best: &mut String) {
        if cand.chars().count() > best.chars().count() {
            *best = cand;
        }
    }
    let mut best = String::new();
    let mut cur = String::new();
    for n in nodes {
        match n {
            Node::Char(c) => cur.push(*c),
            Node::Class { .. } if node_single_char(n).is_some() => cur.push(node_single_char(n).unwrap()),
            Node::Repeat { node, min, .. } if *min >= 1 => {
                if let Some(c) = node_single_char(node) {
                    cur.push(c);
                    flush(&mut cur, &mut best);
                } else {
                    flush(&mut cur, &mut best);
                    if let Node::Group { inner, .. } = &**node {
                        if inner.alts.len() == 1 {
                            consider(seq_longest_literal(&inner.alts[0]), &mut best);
                        }
                    }
                }
            }
            Node::Group { inner, .. } => {
                flush(&mut cur, &mut best);
                if inner.alts.len() == 1 {
                    consider(seq_longest_literal(&inner.alts[0]), &mut best);
                }
            }
            Node::Start | Node::End | Node::WordBoundary(_) | Node::LookAhead(..) | Node::LookBehind(..) => {}
            _ => flush(&mut cur, &mut best),
        }
    }
    flush(&mut cur, &mut best);
    best
}

fn rx_required_literals(rx: &Rx) -> Option<Vec<String>> {
    let mut out = Vec::new();
    for alt in &rx.alts {
        let lit = seq_longest_literal(alt);
        if lit.is_empty() {
            return None;
        }
        out.push(lit);
    }
    Some(out)
}

fn grep_line_span(text: &str, start: usize) -> (usize, usize) {
    match text[start..].find('\n') {
        Some(r) => {
            let nl = start + r;
            let mut e = nl;
            if e > start && text.as_bytes()[e - 1] == b'\r' {
                e -= 1;
            }
            (e, nl + 1)
        }
        None => (text.len(), text.len()),
    }
}

fn advance_line(text: &str, line_no: &mut usize, line_start: &mut usize, hit: usize) -> (usize, usize, usize, usize) {
    loop {
        let (e, ns) = grep_line_span(text, *line_start);
        if hit < ns || ns >= text.len() {
            return (*line_no, *line_start, e, ns);
        }
        *line_no += 1;
        *line_start = ns;
    }
}

fn core_grep(
    pattern: &str,
    files: &[String],
    ignore_case: bool,
    max_matches: usize,
    full: bool,
    glob_pat: Option<&str>,
) -> Res<(String, usize, Vec<String>, bool)> {
    let literal = !ignore_case && is_literal_pattern(pattern);
    let rx = if literal { None } else { Some(rx_parse(pattern)?) };
    let expanded: Vec<String> = expand_grep_paths(files, glob_pat);
    let files: &[String] = &expanded;
    let mut out: Vec<String> = Vec::new();
    let mut skipped: Vec<String> = Vec::new();
    let mut truncated = false;
    'outer: for path in files {
        let raw = match std::fs::read(path) {
            Ok(r) => r,
            Err(_) => continue,
        };
        let enc = sniff_enc(&raw);
        let text_cow: Cow<'_, str> = if enc == Enc::Utf8 {
            let upto = raw.len().min(8192);
            if raw[..upto].contains(&0) {
                skipped.push(path.clone());
                continue;
            }
            let bytes: &[u8] = if raw.starts_with(BOM) { &raw[BOM.len()..] } else { &raw[..] };
            match std::str::from_utf8(bytes) {
                Ok(s) => Cow::Borrowed(s),
                Err(_) => {
                    skipped.push(path.clone());
                    continue;
                }
            }
        } else if enc == Enc::Latin1 {
            match decode_strict(&raw, path) {
                Ok((t, _)) => Cow::Owned(t),
                Err(_) => {
                    skipped.push(path.clone());
                    continue;
                }
            }
        } else {
            match decode_strict(&raw, path) {
                Ok((t, _)) => {
                    if t.contains('\u{0}') {
                        skipped.push(path.clone());
                        continue;
                    }
                    Cow::Owned(t)
                }
                Err(_) => {
                    skipped.push(path.clone());
                    continue;
                }
            }
        };
        let text: &str = &text_cow;
        let mut handled = false;
        if literal && !pattern.contains('\n') {
            handled = true;
            let mut pos = 0usize;
            let mut line_no = 1usize;
            let mut line_start = 0usize;
            while pos < text.len() {
                let rel = match text[pos..].find(pattern) {
                    Some(r) => r,
                    None => break,
                };
                let hit = pos + rel;
                let (ln, ls, le, ns) = advance_line(text, &mut line_no, &mut line_start, hit);
                if max_matches > 0 && out.len() >= max_matches {
                    truncated = true;
                    break 'outer;
                }
                let line = &text[ls..le];
                let shown = if full { line.to_string() } else { elide_line(line) };
                out.push(format!("{path}:{}:{}", ln, shown));
                pos = ns;
            }
        } else if !literal && !ignore_case {
            if let Some(lits) = rx_required_literals(rx.as_ref().unwrap()) {
                handled = true;
                let mut hits: Vec<usize> = Vec::new();
                for lit in &lits {
                    for (off, _) in text.match_indices(lit.as_str()) {
                        hits.push(off);
                    }
                }
                hits.sort_unstable();
                hits.dedup();
                let mut line_no = 1usize;
                let mut line_start = 0usize;
                let mut last_line = 0usize;
                for hit in hits {
                    let (ln, ls, le, _ns) = advance_line(text, &mut line_no, &mut line_start, hit);
                    if ln == last_line {
                        continue;
                    }
                    last_line = ln;
                    let line = &text[ls..le];
                    if rx_search(rx.as_ref().unwrap(), line, false) {
                        if max_matches > 0 && out.len() >= max_matches {
                            truncated = true;
                            break 'outer;
                        }
                        let shown = if full { line.to_string() } else { elide_line(line) };
                        out.push(format!("{path}:{}:{}", ln, shown));
                    }
                }
            }
        }
        if !handled {
            for (i, line) in text.lines().enumerate() {
                let matched = if literal {
                    line.contains(pattern)
                } else {
                    rx_search(rx.as_ref().unwrap(), line, ignore_case)
                };
                if matched {
                    if max_matches > 0 && out.len() >= max_matches {
                        truncated = true;
                        break 'outer;
                    }
                    let shown = if full { line.to_string() } else { elide_line(line) };
                    out.push(format!("{path}:{}:{}", i + 1, shown));
                }
            }
        }
    }
    let count = out.len();
    Ok((out.join("\n"), count, skipped, truncated))
}

// ---------------- glob + directory grep expansion (v6) ----------------
fn norm_forward(p: &str) -> String {
    let s = p.replace('\\', "/");
    let mut rooted = false;
    let mut unc = false;
    let mut drive: Option<String> = None;
    let mut rest: &str = &s;
    if let Some(r) = rest.strip_prefix("//") {
        rooted = true;
        unc = true;
        rest = r;
    } else if rest.starts_with('/') {
        rooted = true;
        rest = &rest[1..];
    } else if rest.len() >= 2 && rest.as_bytes()[1] == b':' && rest.as_bytes()[0].is_ascii_alphabetic() {
        drive = Some(rest[..2].to_string());
        rest = &rest[2..];
        if let Some(r) = rest.strip_prefix('/') {
            rooted = true;
            rest = r;
        }
    }
    let mut segs: Vec<String> = Vec::new();
    for seg in rest.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                if !segs.is_empty() && segs.last().map(|l| l.as_str()) != Some("..") {
                    segs.pop();
                } else if !rooted || drive.is_some() {
                    segs.push("..".to_string());
                }
            }
            _ => segs.push(seg.to_string()),
        }
    }
    let mut out = String::new();
    if unc {
        out.push_str("//");
    } else if rooted {
        out.push('/');
    }
    if let Some(d) = drive {
        out.push_str(&d);
        if rooted && !unc {
            out.push('/');
        }
    }
    out.push_str(&segs.join("/"));
    if out.is_empty() {
        out.push('.');
    }
    out
}

fn basename_is_git(p: &str) -> bool {
    let n = norm_forward(p);
    match n.rsplit('/').next() {
        Some(last) => last.eq_ignore_ascii_case(".git"),
        None => false,
    }
}

// Recursive file walk: yields (full path as constructed, root-relative path
// with forward slashes). `.git` directories are always skipped; symlinked
// directories are not descended, symlinked files are listed.
fn walk_files_rel(base: &str) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();
    if basename_is_git(base) {
        return out;
    }
    let base_path = PathBuf::from(base);
    fn rec(dir: &Path, base: &Path, out: &mut Vec<(String, String)>) {
        let entries = match std::fs::read_dir(dir) {
            Ok(e) => e,
            Err(_) => return,
        };
        for entry in entries.flatten() {
            let ft = match entry.file_type() {
                Ok(t) => t,
                Err(_) => continue,
            };
            if ft.is_dir() {
                let name = entry.file_name().to_string_lossy().into_owned();
                if name.eq_ignore_ascii_case(".git") {
                    continue;
                }
                rec(&entry.path(), base, out);
            } else {
                let path = entry.path();
                let is_file = if ft.is_symlink() {
                    std::fs::metadata(&path).map(|m| m.is_file()).unwrap_or(false)
                } else {
                    ft.is_file()
                };
                if is_file {
                    if let Ok(rel) = path.strip_prefix(base) {
                        let rel_s = rel.to_string_lossy().replace('\\', "/");
                        out.push((path.to_string_lossy().into_owned(), rel_s));
                    }
                }
            }
        }
    }
    rec(&base_path, &base_path, &mut out);
    out
}

fn walk_files_rel_only(base: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    if basename_is_git(base) {
        return out;
    }
    fn rec(dir: &Path, prefix: &str, out: &mut Vec<String>) {
        let entries = match std::fs::read_dir(dir) {
            Ok(e) => e,
            Err(_) => return,
        };
        for entry in entries.flatten() {
            let ft = match entry.file_type() {
                Ok(t) => t,
                Err(_) => continue,
            };
            let name_os = entry.file_name();
            if ft.is_dir() {
                let name = name_os.to_string_lossy();
                if name.eq_ignore_ascii_case(".git") {
                    continue;
                }
                let child = if prefix.is_empty() {
                    name.into_owned()
                } else {
                    format!("{prefix}/{name}")
                };
                rec(&entry.path(), &child, out);
            } else {
                let is_file = if ft.is_symlink() {
                    std::fs::metadata(entry.path()).map(|m| m.is_file()).unwrap_or(false)
                } else {
                    ft.is_file()
                };
                if is_file {
                    let name = name_os.to_string_lossy();
                    if prefix.is_empty() {
                        out.push(name.into_owned());
                    } else {
                        let mut s = String::with_capacity(prefix.len() + 1 + name.len());
                        s.push_str(prefix);
                        s.push('/');
                        s.push_str(&name);
                        out.push(s);
                    }
                }
            }
        }
    }
    rec(Path::new(base), "", &mut out);
    out
}

#[derive(Clone)]
enum FnTok {
    Star,
    Any,
    Ch(char),
    Cls(bool, Vec<(char, char)>),
}

// Case-insensitive fnmatch over a whole string (`*` spans `/`, as in Python
// fnmatchcase): `*`, `?`, `[...]` with `[!...]` negation.
fn fnmatch_compile(pattern: &str) -> Vec<FnTok> {
    let p: Vec<char> = pattern.to_lowercase().chars().collect();
    let mut toks: Vec<FnTok> = Vec::new();
    let mut i = 0usize;
    while i < p.len() {
        match p[i] {
            '*' => {
                while i < p.len() && p[i] == '*' {
                    i += 1;
                }
                toks.push(FnTok::Star);
            }
            '?' => {
                toks.push(FnTok::Any);
                i += 1;
            }
            '[' => {
                let mut j = i + 1;
                let mut neg = false;
                if j < p.len() && p[j] == '!' {
                    neg = true;
                    j += 1;
                }
                let content_start = j;
                if j < p.len() && p[j] == ']' {
                    j += 1;
                }
                while j < p.len() && p[j] != ']' {
                    j += 1;
                }
                if j >= p.len() {
                    toks.push(FnTok::Ch('['));
                    i += 1;
                } else {
                    let content: Vec<char> = p[content_start..j].to_vec();
                    let mut ranges: Vec<(char, char)> = Vec::new();
                    let mut k = 0usize;
                    while k < content.len() {
                        if k + 2 < content.len() && content[k + 1] == '-' {
                            ranges.push((content[k], content[k + 2]));
                            k += 3;
                        } else {
                            ranges.push((content[k], content[k]));
                            k += 1;
                        }
                    }
                    toks.push(FnTok::Cls(neg, ranges));
                    i = j + 1;
                }
            }
            c => {
                toks.push(FnTok::Ch(c));
                i += 1;
            }
        }
    }
    toks
}

fn fnmatch_match(toks: &[FnTok], t: &[char]) -> bool {
    fn rec(
        toks: &[FnTok],
        t: &[char],
        ti: usize,
        si: usize,
        memo: &mut HashMap<(usize, usize), bool>,
    ) -> bool {
        if let Some(&v) = memo.get(&(ti, si)) {
            return v;
        }
        let res = if ti >= toks.len() {
            si >= t.len()
        } else {
            match &toks[ti] {
                FnTok::Star => rec(toks, t, ti + 1, si, memo) || (si < t.len() && rec(toks, t, ti, si + 1, memo)),
                FnTok::Any => si < t.len() && rec(toks, t, ti + 1, si + 1, memo),
                FnTok::Ch(c) => si < t.len() && t[si] == *c && rec(toks, t, ti + 1, si + 1, memo),
                FnTok::Cls(neg, ranges) => {
                    si < t.len()
                        && (ranges.iter().any(|(lo, hi)| *lo <= t[si] && t[si] <= *hi) != *neg)
                        && rec(toks, t, ti + 1, si + 1, memo)
                }
            }
        };
        memo.insert((ti, si), res);
        res
    }
    rec(&toks, &t, 0, 0, &mut HashMap::new())
}

fn fnmatch_ci(pattern: &str, text: &str) -> bool {
    let toks = fnmatch_compile(pattern);
    let t: Vec<char> = text.to_lowercase().chars().collect();
    fnmatch_match(&toks, &t)
}

fn fnmatch_match_str(toks: &[FnTok], text: &str) -> bool {
    let t: Vec<char> = text.to_lowercase().chars().collect();
    fnmatch_match(toks, &t)
}

fn glob_compile_segs(segs: &[String]) -> Vec<Option<Vec<FnTok>>> {
    segs.iter().map(|s| if s == "**" { None } else { Some(fnmatch_compile(s)) }).collect()
}

fn glob_tsegs(rel: &str) -> Vec<Vec<char>> {
    rel.split('/').map(|s| s.chars().flat_map(|c| c.to_lowercase()).collect()).collect()
}

fn glob_segs_match_c(psegs: &[Option<Vec<FnTok>>], tsegs: &[Vec<char>]) -> bool {
    fn rec(
        psegs: &[Option<Vec<FnTok>>],
        tsegs: &[Vec<char>],
        i: usize,
        j: usize,
        memo: &mut HashMap<(usize, usize), bool>,
    ) -> bool {
        if let Some(&v) = memo.get(&(i, j)) {
            return v;
        }
        let res = if i >= psegs.len() {
            j >= tsegs.len()
        } else if psegs[i].is_none() {
            (j..=tsegs.len()).any(|k| rec(psegs, tsegs, i + 1, k, memo))
        } else if j >= tsegs.len() {
            false
        } else if !fnmatch_match(psegs[i].as_ref().unwrap(), &tsegs[j]) {
            false
        } else {
            rec(psegs, tsegs, i + 1, j + 1, memo)
        };
        memo.insert((i, j), res);
        res
    }
    rec(psegs, tsegs, 0, 0, &mut HashMap::new())
}


fn fnmatch_match_ascii(toks: &[FnTok], text: &str) -> Option<bool> {
    if !text.is_ascii() {
        return None;
    }
    for t in toks {
        match t {
            FnTok::Star | FnTok::Any => {}
            FnTok::Ch(c) => {
                if !c.is_ascii() {
                    return None;
                }
            }
            FnTok::Cls(_, ranges) => {
                for &(lo, hi) in ranges {
                    if !lo.is_ascii() || !hi.is_ascii() {
                        return None;
                    }
                }
            }
        }
    }
    let t = text.as_bytes();
    let nt = toks.len();
    let mut ti = 0usize;
    let mut si = 0usize;
    let mut star: Option<(usize, usize)> = None;
    while si < t.len() {
        if ti < nt {
            match &toks[ti] {
                FnTok::Star => {
                    star = Some((ti, si));
                    ti += 1;
                    continue;
                }
                FnTok::Any => {
                    ti += 1;
                    si += 1;
                    continue;
                }
                FnTok::Ch(c) => {
                    if t[si].to_ascii_lowercase() == *c as u8 {
                        ti += 1;
                        si += 1;
                        continue;
                    }
                }
                FnTok::Cls(neg, ranges) => {
                    let b = t[si].to_ascii_lowercase() as char;
                    let hit = ranges.iter().any(|(lo, hi)| *lo <= b && b <= *hi);
                    if hit != *neg {
                        ti += 1;
                        si += 1;
                        continue;
                    }
                }
            }
        }
        match star {
            Some((st, ss)) => {
                si = ss + 1;
                star = Some((st, ss + 1));
                ti = st + 1;
            }
            None => return Some(false),
        }
    }
    while ti < nt && matches!(toks[ti], FnTok::Star) {
        ti += 1;
    }
    Some(ti == nt)
}

fn seg_match_fast(p: &Option<Vec<FnTok>>, seg: &str) -> bool {
    match p {
        Some(toks) => match fnmatch_match_ascii(toks, seg) {
            Some(v) => v,
            None => fnmatch_match_str(toks, seg),
        },
        None => false,
    }
}

fn glob_segs_match_fast(psegs: &[Option<Vec<FnTok>>], rel: &str) -> bool {
    let count = rel.bytes().filter(|&b| b == b'/').count() + 1;
    let mut arr: [&str; 16] = [""; 16];
    let heap: Vec<&str>;
    let tsegs: &[&str] = if count <= 16 {
        for (k, s) in rel.split('/').enumerate() {
            arr[k] = s;
        }
        &arr[..count]
    } else {
        heap = rel.split('/').collect();
        &heap
    };
    let np = psegs.len() + 1;
    let nt = tsegs.len() + 1;
    fn rec(
        psegs: &[Option<Vec<FnTok>>],
        tsegs: &[&str],
        i: usize,
        j: usize,
        memo: &mut [u8],
        nt: usize,
    ) -> bool {
        let key = i * nt + j;
        let m = memo[key];
        if m != 0 {
            return m == 2;
        }
        let res = if i >= psegs.len() {
            j >= tsegs.len()
        } else if psegs[i].is_none() {
            (j..=tsegs.len()).any(|k| rec(psegs, tsegs, i + 1, k, memo, nt))
        } else if j >= tsegs.len() {
            false
        } else if !seg_match_fast(&psegs[i], tsegs[j]) {
            false
        } else {
            rec(psegs, tsegs, i + 1, j + 1, memo, nt)
        };
        memo[key] = if res { 2 } else { 1 };
        res
    }
    if np * nt <= 256 {
        let mut memo = [0u8; 256];
        rec(psegs, tsegs, 0, 0, &mut memo[..np * nt], nt)
    } else {
        let mut memo = vec![0u8; np * nt];
        rec(psegs, tsegs, 0, 0, &mut memo, nt)
    }
}

fn core_glob(patterns: &[String], root: &str) -> Vec<String> {
    let mut results: BTreeSet<String> = BTreeSet::new();
    for raw in patterns {
        let pat = raw.replace('\\', "/");
        if pat.is_empty() {
            continue;
        }
        let is_abs = pat.starts_with('/')
            || (pat.len() >= 2 && pat.as_bytes()[0].is_ascii_alphabetic() && pat.as_bytes()[1] == b':');
        if is_abs {
            let segs: Vec<&str> = pat.split('/').collect();
            let gi = segs
                .iter()
                .position(|s| s.contains('*') || s.contains('?') || s.contains('['));
            let (prefix, suffix_segs): (Vec<&str>, Vec<&str>) = match gi {
                Some(idx) => (segs[..idx].to_vec(), segs[idx..].to_vec()),
                None => {
                    if segs.is_empty() {
                        continue;
                    }
                    (segs[..segs.len() - 1].to_vec(), segs[segs.len() - 1..].to_vec())
                }
            };
            let slow_src: Vec<String> = suffix_segs
                .iter()
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .collect();
            if slow_src.is_empty() {
                continue;
            }
            let slow = glob_compile_segs(&slow_src);
            let nonempty: Vec<&str> = prefix.iter().filter(|s| !s.is_empty()).copied().collect();
            let mut base = if pat.starts_with("//") {
                format!("//{}", nonempty.join("/"))
            } else if pat.starts_with('/') {
                format!("/{}", nonempty.join("/"))
            } else {
                let mut b = nonempty.join("/");
                if b.ends_with(':') {
                    b.push('/');
                }
                b
            };
            if base.is_empty() {
                base = "/".to_string();
            }
            for (full, rel) in walk_files_rel(&base) {
                if glob_segs_match_fast(&slow, &rel) {
                    results.insert(full.replace('\\', "/"));
                }
            }
        } else {
            let mut p: &str = &pat;
            while let Some(rest) = p.strip_prefix("./") {
                p = rest;
            }
            let mut segs: Vec<String> = p
                .split('/')
                .filter(|s| !s.is_empty() && *s != ".")
                .map(|s| s.to_string())
                .collect();
            if segs.is_empty() {
                continue;
            }
            let mut ups = 0usize;
            while !segs.is_empty() && segs[0] == ".." {
                ups += 1;
                segs.remove(0);
            }
            if segs.is_empty() {
                continue;
            }
            let root_s: &str = if root.is_empty() { "." } else { root };
            let (base, prefix_out): (String, String) = if ups > 0 {
                let mut joined = root_s.replace('\\', "/");
                for _ in 0..ups {
                    joined.push_str("/..");
                }
                (norm_forward(&joined), "../".repeat(ups))
            } else {
                (root_s.to_string(), String::new())
            };
            let slow = glob_compile_segs(&segs);
            for rel in walk_files_rel_only(&base) {
                if glob_segs_match_fast(&slow, &rel) {
                    results.insert(format!("{prefix_out}{rel}"));
                }
            }
        }
    }
    results.into_iter().collect()
}

fn expand_grep_paths(paths: &[String], glob_pat: Option<&str>) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for sp in paths {
        if Path::new(sp).is_dir() {
            if basename_is_git(sp) {
                continue;
            }
            let mut collected = walk_files_rel(sp);
            collected.sort_by(|a, b| a.1.cmp(&b.1));
            let g_toks = glob_pat.map(|g| fnmatch_compile(g));
            for (full, rel) in collected {
                if let Some(gt) = &g_toks {
                    let fname = rel.rsplit('/').next().unwrap_or(&rel);
                    if !fnmatch_match_str(gt, fname) && !fnmatch_match_str(gt, &rel) {
                        continue;
                    }
                }
                out.push(full);
            }
        } else {
            out.push(sp.clone());
        }
    }
    out
}

// ---------------- JSON op field helpers ----------------
fn python_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn op_bool(op: &Value, key: &str, default: bool) -> bool {
    match op.get(key) {
        Some(v) => python_truthy(v),
        None => default,
    }
}

fn op_str_field(op: &Value, keys: &[&str]) -> Option<String> {
    for k in keys {
        if let Some(v) = op.get(*k) {
            match v {
                Value::String(s) => return Some(s.clone()),
                Value::Number(n) => return Some(n.to_string()),
                Value::Bool(b) => return Some(b.to_string()),
                Value::Null => return None,
                _ => return None,
            }
        }
    }
    None
}

fn op_count_spec_str(op: &Value) -> String {
    match op.get("count") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => "1".to_string(),
    }
}

fn op_expect_hash(op: &Value) -> Option<String> {
    for k in ["hash", "expect_hash", "expectHash"] {
        if let Some(v) = op.get(k) {
            match v {
                Value::String(s) if !s.is_empty() => return Some(s.clone()),
                Value::Number(n) => return Some(n.to_string()),
                _ => {}
            }
        }
    }
    None
}

fn op_files(op: &Value) -> Res<Vec<String>> {
    if let Some(arr) = op.get("files").and_then(|v| v.as_array()) {
        let mut out: Vec<String> = Vec::new();
        for v in arr {
            match v {
                Value::String(s) => out.push(s.clone()),
                Value::Number(n) => out.push(n.to_string()),
                _ => return Err("files must be strings".to_string()),
            }
        }
        return Ok(out);
    }
    if let Some(f) = op_str_field(op, &["file", "path"]) {
        return Ok(vec![f]);
    }
    Err("missing files".to_string())
}

fn op_i64_field(op: &Value, key: &str) -> Option<i64> {
    match op.get(key) {
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
        Some(Value::String(s)) => s.trim().parse::<i64>().ok(),
        _ => None,
    }
}

fn op_lines_param(op: &Value) -> Option<String> {
    match op.get("lines") {
        Some(Value::String(s)) => Some(s.clone()),
        Some(Value::Array(a)) if a.len() >= 2 => {
            let x = a[0].as_i64().unwrap_or(1);
            let y = a[1].as_i64().unwrap_or(0);
            Some(format!("{x}-{y}"))
        }
        _ => None,
    }
}

fn op_text(op: &Value) -> Res<String> {
    match op.get("text") {
        None | Some(Value::Null) => {}
        Some(Value::String(s)) => return Ok(s.clone()),
        Some(_) => return Err("text must be a string".to_string()),
    }
    for key in ["from", "from_file"] {
        if let Some(v) = op.get(key) {
            if python_truthy(v) {
                if let Some(from) = op_str_field(op, &[key]) {
                    return Ok(read_source_text(&from)?);
                }
            }
        }
    }
    Err("missing text".to_string())
}

// ---------------- in-memory file ops (shared by batch and serve) ----------------
#[derive(Clone)]
struct FileState {
    path: String,
    orig_raw: Option<Vec<u8>>,
    orig_text: Option<String>,
    cur: Option<String>,
    enc: Enc,
    backup: bool,
    sync: bool,
    deleted: bool,
    created_via_rename: bool,
    baseline_text: Option<String>,
    disk_source: bool,
    rename_nl: Option<&'static str>,
    moved_to: Option<String>,
}

fn load_state(path: &str) -> Res<FileState> {
    match std::fs::read(path) {
        Ok(raw) => {
            let (text, enc) = decode_target(&raw, path)?;
            Ok(FileState {
                path: path.to_string(),
                orig_raw: Some(raw),
                orig_text: Some(text.clone()),
                cur: Some(text),
                enc,
                backup: true,
                sync: true,
                deleted: false,
                created_via_rename: false,
                baseline_text: None,
                disk_source: true,
                rename_nl: None,
                moved_to: None,
            })
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(FileState {
            path: path.to_string(),
            orig_raw: None,
            orig_text: None,
            cur: None,
            enc: Enc::Utf8,
            backup: true,
            sync: true,
            deleted: false,
            created_via_rename: false,
            baseline_text: None,
            disk_source: false,
            rename_nl: None,
            moved_to: None,
        }),
        Err(e) => Err(format!("{path}: {e}")),
    }
}

fn apply_in_memory(st: &mut FileState, op: &Value) -> Res<String> {
    let kind = op_str_field(op, &["op"]).unwrap_or_default();
    if op.get("backup").is_some() {
        st.backup = op_bool(op, "backup", true);
    }
    if op.get("sync").is_some() {
        st.sync = op_bool(op, "sync", true);
    }
    if st.deleted {
        return Err(format!("{}: file deleted", st.path));
    }
    if let Some(exp) = op_expect_hash(op) {
        if let Some(raw) = &st.orig_raw {
            guard_hash(&st.path, raw, st.cur.as_deref(), st.enc, &exp)?;
        }
    }
    match kind.as_str() {
        "write" => {
            let text = op_text(op)?;
            check_json(&st.path, &text)?;
            let n = text.len();
            validate_encodable(&text, st.enc, &st.path)?;
            st.cur = Some(text);
            Ok(format!("written {} ({} bytes)", st.path, n))
        }
        "toml-set" | "env-set" => {
            let key_v = op.get("key").cloned().unwrap_or(Value::Null);
            let key = value_to_key_string(&key_v)
                .map_err(|e| format!("{}: {e}", st.path))?;
            let value = op.get("value").cloned().unwrap_or(Value::Null);
            let cur_owned = st.cur.clone().unwrap_or_default();
            let result = if kind == "toml-set" {
                let type_name =
                    op_str_field(op, &["type"]).unwrap_or_else(|| "auto".to_string());
                apply_toml_set(&cur_owned, &key, &value, &type_name)
            } else {
                apply_env_set(&cur_owned, &key, &value)
            }
            .map_err(|e| format!("{}: {e}", st.path))?;
            validate_encodable(&result, st.enc, &st.path)?;
            st.cur = Some(result);
            Ok(format!("set {key} in {}", st.path))
        }
        "append" | "replace" | "regex" | "json-set" | "set" => {
            if st.cur.is_none() {
                return Err(format!("{}: file not found", st.path));
            }
            let nl = dominant_nl(st.cur.as_deref().unwrap_or(""));
            let cur: &str = st.cur.as_deref().unwrap_or("");
            match kind.as_str() {
                "append" => {
                    let frag = op_text(op)?;
                    let frag_n = to_file_nl(&frag, nl);
                    let new = format!("{cur}{frag_n}");
                    check_json(&st.path, &new)?;
                    let r = format!("appended {}", st.path);
                    validate_encodable(&new, st.enc, &st.path)?;
                    st.cur = Some(new);
                    Ok(r)
                }
                "replace" => {
                    let old = op_str_field(op, &["old"])
                        .ok_or_else(|| "missing old".to_string())?;
                    let new = op_str_field(op, &["new"])
                        .ok_or_else(|| "missing new".to_string())?;
                    let spec_str = op_count_spec_str(op);
                    let spec = parse_count(&spec_str)
                        .map_err(|e| format!("{}: count guard failed ({e})", st.path))?;
                    let (result, found) = apply_replace(cur, &old, &new, &spec, &spec_str, nl)
                        .map_err(|e| format!("{}: count guard failed ({e})", st.path))?;
                    check_json(&st.path, &result)?;
                    validate_encodable(&result, st.enc, &st.path)?;
                    st.cur = Some(result);
                    Ok(format!("{found} replacement(s) in {}", st.path))
                }
                "regex" => {
                    let pattern = op_str_field(op, &["pattern", "old"])
                        .ok_or_else(|| "missing pattern".to_string())?;
                    let new = op_str_field(op, &["new", "repl", "replacement"])
                        .ok_or_else(|| "missing new".to_string())?;
                    let spec_str = op_count_spec_str(op);
                    let spec = parse_count(&spec_str)
                        .map_err(|e| format!("{}: count guard failed ({e})", st.path))?;
                    let (result, found) = apply_regex(cur, &pattern, &new, &spec, &spec_str, nl)
                        .map_err(|e| format!("{}: {e}", st.path))?;
                    check_json(&st.path, &result)?;
                    validate_encodable(&result, st.enc, &st.path)?;
                    st.cur = Some(result);
                    Ok(format!("{found} replacement(s) in {}", st.path))
                }
                _ => {
                    let key_v = op.get("key").cloned().unwrap_or(Value::Null);
                    let key = value_to_key_string(&key_v)
                        .map_err(|e| format!("{}: {e}", st.path))?;
                    let value = op.get("value").cloned().unwrap_or(Value::Null);
                    let type_name = op_str_field(op, &["type"]).unwrap_or_else(|| "auto".to_string());
                    let result = apply_json_set(cur, &key, &value, &type_name)
                        .map_err(|e| format!("{}: {e}", st.path))?;
                    check_json_tolerant(&st.path, &result)?;
                    validate_encodable(&result, st.enc, &st.path)?;
                    st.cur = Some(result);
                    Ok(format!("set {key} in {}", st.path))
                }
            }
        }
        _ => Err(format!("unknown file op '{kind}'")),
    }
}

// ---------------- run op ----------------
fn truncate_chars(s: &str, n: usize) -> String {
    if s.chars().count() > n {
        let head: String = s.chars().take(n).collect();
        format!("{head}\n...[truncated]")
    } else {
        s.to_string()
    }
}

#[cfg(windows)]
fn terminate_pid(pid: u32) {
    extern "system" {
        fn OpenProcess(access: u32, inherit: i32, pid: u32) -> *mut std::ffi::c_void;
        fn TerminateProcess(handle: *mut std::ffi::c_void, code: u32) -> i32;
        fn CloseHandle(handle: *mut std::ffi::c_void) -> i32;
    }
    unsafe {
        let h = OpenProcess(0x0001, 0, pid);
        if !h.is_null() {
            TerminateProcess(h, 1);
            CloseHandle(h);
        }
    }
}

fn core_run(op: &Value) -> Res<String> {
    let timeout_secs: u64 = match op.get("timeout") {
        Some(Value::Number(n)) => n.as_f64().map(|f| f.max(0.0) as u64).unwrap_or(120),
        Some(Value::String(s)) => s.trim().parse::<u64>().unwrap_or(120),
        _ => 120,
    };
    let mut argv: Vec<String> = Vec::new();
    if let Some(arr) = op.get("argv").and_then(|v| v.as_array()) {
        for v in arr {
            match v {
                Value::String(s) => argv.push(s.clone()),
                Value::Number(n) => argv.push(n.to_string()),
                Value::Bool(b) => argv.push(b.to_string()),
                _ => return Err("argv entries must be strings".to_string()),
            }
        }
    }
    if argv.is_empty() {
        match op.get("cmd") {
            Some(Value::String(cmd)) => {
                #[cfg(windows)]
                {
                    argv = vec![
                        "powershell".to_string(),
                        "-NoProfile".to_string(),
                        "-Command".to_string(),
                        cmd.clone(),
                    ];
                }
                #[cfg(not(windows))]
                {
                    argv = vec!["sh".to_string(), "-c".to_string(), cmd.clone()];
                }
            }
            _ => return Err("run needs argv or cmd".to_string()),
        }
    }
    let input: Option<String> = if op.get("input").is_some() {
        Some(match op.get("input") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Null) | None => String::new(),
            Some(other) => other.to_string(),
        })
    } else {
        None
    };
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(if input.is_some() { Stdio::piped() } else { Stdio::null() });
    if let Some(cwd) = op_str_field(op, &["cwd"]) {
        cmd.current_dir(cwd);
    }
    let mut child = cmd.spawn().map_err(|e| format!("run {}: {e}", argv[0]))?;
    let mut stdin_handle = None;
    if let Some(text) = input.clone() {
        if let Some(mut si) = child.stdin.take() {
            stdin_handle = Some(std::thread::spawn(move || {
                let _ = si.write_all(text.as_bytes());
                let _ = si.flush();
            }));
        }
    }
    let (tx_out, rx_out) = mpsc::channel::<Vec<u8>>();
    if let Some(mut so) = child.stdout.take() {
        std::thread::spawn(move || {
            let mut buf: Vec<u8> = Vec::new();
            let _ = so.read_to_end(&mut buf);
            let _ = tx_out.send(buf);
        });
    }
    let (tx_err, rx_err) = mpsc::channel::<Vec<u8>>();
    if let Some(mut se) = child.stderr.take() {
        std::thread::spawn(move || {
            let mut buf: Vec<u8> = Vec::new();
            let _ = se.read_to_end(&mut buf);
            let _ = tx_err.send(buf);
        });
    }
    let status: Option<std::process::ExitStatus>;
    #[cfg(windows)]
    {
        let pid = child.id();
        let (tx_status, rx_status) = mpsc::channel::<std::io::Result<std::process::ExitStatus>>();
        std::thread::spawn(move || {
            let _ = tx_status.send(child.wait());
        });
        status = match rx_status.recv_timeout(Duration::from_secs(timeout_secs)) {
            Ok(Ok(s)) => Some(s),
            Ok(Err(e)) => return Err(format!("run: {e}")),
            Err(mpsc::RecvTimeoutError::Timeout) => {
                terminate_pid(pid);
                None
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => None,
        };
    }
    #[cfg(not(windows))]
    {
        let deadline = Instant::now() + Duration::from_secs(timeout_secs);
        status = loop {
            match child.try_wait() {
                Ok(Some(s)) => break Some(s),
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        break None;
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(e) => return Err(format!("run: {e}")),
            }
        };
    }
    if let Some(h) = stdin_handle {
        let _ = h.join();
    }
    let out_bytes = rx_out.recv().unwrap_or_default();
    let err_bytes = rx_err.recv().unwrap_or_default();
    let stdout_s = String::from_utf8_lossy(&out_bytes).into_owned();
    let stderr_s = String::from_utf8_lossy(&err_bytes).into_owned();
    let mut combined = stdout_s;
    if !stderr_s.is_empty() {
        if !combined.is_empty() {
            combined.push_str("[stderr]\n");
            combined.push_str(&stderr_s);
        } else {
            combined = stderr_s;
        }
    }
    let combined = truncate_chars(&combined, 8000);
    match status {
        None => Err(format!(
            "timeout after {timeout_secs}s: {}",
            combined.trim()
        )),
        Some(s) => {
            if !s.success() {
                let code = s.code().unwrap_or(-1);
                Err(format!("exit {code}: {}", combined.trim()))
            } else if combined.trim().is_empty() {
                Ok("exit 0 (no output)".to_string())
            } else {
                Ok(combined)
            }
        }
    }
}

// ---------------- unified diff (hand-rolled LCS) ----------------
fn format_range(start0: usize, count: usize) -> String {
    let beginning = start0 + 1;
    if count == 1 {
        format!("{beginning}")
    } else if count == 0 {
        format!("{},0", beginning - 1)
    } else {
        format!("{beginning},{count}")
    }
}

fn unified_diff(path: &str, old: &str, new: &str, full: bool) -> String {
    if old == new {
        return String::new();
    }
    let nl: &str = if old.is_empty() {
        "\n"
    } else {
        dominant_nl(old)
    };
    let a: Vec<&str> = old.lines().collect();
    let b: Vec<&str> = new.lines().collect();
    let old_no_nl = !old.is_empty() && !old.ends_with('\n');
    let new_no_nl = !new.is_empty() && !new.ends_with('\n');
    let a_len = a.len();
    let b_len = b.len();
    let lines_eq = |i: usize, j: usize| -> bool {
        if a.get(i) != b.get(j) {
            return false;
        }
        let ah = !(old_no_nl && i + 1 == a_len);
        let bh = !(new_no_nl && j + 1 == b_len);
        ah == bh
    };
    let ctx_marker = |ai: usize, bi: usize| -> bool {
        (old_no_nl && ai + 1 == a_len) || (new_no_nl && bi + 1 == b_len)
    };
    // Trim common prefix/suffix lines first: identical ' ' ops, LCS only on the middle.
    let mut pre = 0usize;
    while pre < a.len().min(b.len()) && lines_eq(pre, pre) {
        pre += 1;
    }
    let mut suf = 0usize;
    while suf < (a.len() - pre).min(b.len() - pre)
        && lines_eq(a.len() - 1 - suf, b.len() - 1 - suf)
    {
        suf += 1;
    }
    let a_mid = &a[pre..a.len() - suf];
    let b_mid = &b[pre..b.len() - suf];
    // ops: (tag, line, no-nl-marker-after) tag in ' ', '-', '+'
    let mut ops: Vec<(char, &str, bool)> = Vec::new();
    for k in 0..pre {
        ops.push((' ', a[k], ctx_marker(k, k)));
    }
    let too_big = (a_mid.len() + 1).saturating_mul(b_mid.len() + 1) > 4_000_000;
    if too_big {
        for (k, l) in a_mid.iter().enumerate() {
            let ai = pre + k;
            ops.push(('-', l, old_no_nl && ai + 1 == a_len));
        }
        for (k, l) in b_mid.iter().enumerate() {
            let bi = pre + k;
            ops.push(('+', l, new_no_nl && bi + 1 == b_len));
        }
    } else {
        let n = a_mid.len();
        let m = b_mid.len();
        let mut dp = vec![vec![0u32; m + 1]; n + 1];
        for i in 1..=n {
            for j in 1..=m {
                dp[i][j] = if lines_eq(pre + i - 1, pre + j - 1) {
                    dp[i - 1][j - 1] + 1
                } else {
                    dp[i - 1][j].max(dp[i][j - 1])
                };
            }
        }
        let mut rev: Vec<(char, &str, bool)> = Vec::new();
        let (mut i, mut j) = (n, m);
        while i > 0 || j > 0 {
            if i > 0 && j > 0 && lines_eq(pre + i - 1, pre + j - 1) {
                let ai = pre + i - 1;
                let bi = pre + j - 1;
                rev.push((' ', a_mid[i - 1], ctx_marker(ai, bi)));
                i -= 1;
                j -= 1;
            } else if j > 0 && (i == 0 || dp[i][j - 1] >= dp[i - 1][j]) {
                let bi = pre + j - 1;
                rev.push(('+', b_mid[j - 1], new_no_nl && bi + 1 == b_len));
                j -= 1;
            } else {
                let ai = pre + i - 1;
                rev.push(('-', a_mid[i - 1], old_no_nl && ai + 1 == a_len));
                i -= 1;
            }
        }
        rev.reverse();
        ops.extend(rev);
    }
    for s_off in 0..suf {
        let ai = a.len() - suf + s_off;
        let bi = b.len() - suf + s_off;
        ops.push((' ', a[ai], ctx_marker(ai, bi)));
    }
    let ctx: usize = 3;
    let change_idx: Vec<usize> = ops
        .iter()
        .enumerate()
        .filter(|(_, (t, _, _))| *t != ' ')
        .map(|(i, _)| i)
        .collect();
    if change_idx.is_empty() {
        return String::new();
    }
    // group changes into hunks (merge when gap of equal ops <= 2*ctx)
    let mut hunks: Vec<(usize, usize)> = Vec::new(); // (start_op, end_op_exclusive)
    let mut h_start = change_idx[0].saturating_sub(ctx);
    let mut h_last_change = change_idx[0];
    for &ci in &change_idx[1..] {
        if ci - h_last_change - 1 <= 2 * ctx {
            h_last_change = ci;
        } else {
            hunks.push((h_start, (h_last_change + ctx + 1).min(ops.len())));
            h_start = ci.saturating_sub(ctx);
            h_last_change = ci;
        }
    }
    hunks.push((h_start, (h_last_change + ctx + 1).min(ops.len())));
    // prefix counts of old/new lines consumed before each op index
    let mut old_before = vec![0usize; ops.len() + 1];
    let mut new_before = vec![0usize; ops.len() + 1];
    for (i, (t, _, _)) in ops.iter().enumerate() {
        old_before[i + 1] = old_before[i] + if *t == '+' { 0 } else { 1 };
        new_before[i + 1] = new_before[i] + if *t == '-' { 0 } else { 1 };
    }
    let mut out = String::with_capacity(old.len() + new.len() + 64);
    out.push_str(&format!("--- {path}{nl}+++ {path}{nl}"));
    for (s, e) in hunks {
        let oc = old_before[e] - old_before[s];
        let nc = new_before[e] - new_before[s];
        out.push_str(&format!(
            "@@ -{} +{} @@{nl}",
            format_range(old_before[s], oc),
            format_range(new_before[s], nc)
        ));
        for (t, line, marker) in &ops[s..e] {
            out.push(*t);
            // Content lines only (the ---/+++/@@ headers above are never
            // elided): cap at 200 unicode scalars unless opted out.
            push_diff_line(&mut out, line, full);
            // A final line without a newline terminates with LF (and so
            // does its marker) even in CRLF patches, matching git diff.
            let term = if *marker { "\n" } else { nl };
            out.push_str(term);
            if *marker {
                out.push_str("\\ No newline at end of file");
                out.push_str("\n");
            }
        }
    }
    out
}

fn delete_diff(path: &str, old: &str, full: bool) -> String {
    let nl: &str = if old.is_empty() {
        "\n"
    } else {
        dominant_nl(old)
    };
    let lines: Vec<&str> = old.lines().collect();
    let mut out = String::with_capacity(old.len() + 96);
    out.push_str(&format!(
        "--- a/{path}{nl}+++ /dev/null{nl}@@ -{} +0,0 @@{nl}",
        format_range(0, lines.len())
    ));
    let no_nl = !old.is_empty() && !old.ends_with('\n') && !lines.is_empty();
    for (idx, line) in lines.iter().enumerate() {
        out.push('-');
        push_diff_line(&mut out, line, full);
        if no_nl && idx + 1 == lines.len() {
            out.push('\n');
        } else {
            out.push_str(nl);
        }
    }
    if no_nl {
        out.push_str("\\ No newline at end of file");
        out.push('\n');
    }
    out
}

fn creation_diff(path: &str, new: &str, full: bool, nl: &str) -> String {
    let lines: Vec<&str> = new.lines().collect();
    let mut out = String::with_capacity(new.len() + 96);
    out.push_str(&format!(
        "--- /dev/null{nl}+++ b/{path}{nl}@@ -0,0 +{} @@{nl}",
        format_range(0, lines.len())
    ));
    let no_nl = !new.is_empty() && !new.ends_with('\n') && !lines.is_empty();
    for (idx, line) in lines.iter().enumerate() {
        out.push('+');
        push_diff_line(&mut out, line, full);
        if no_nl && idx + 1 == lines.len() {
            out.push('\n');
        } else {
            out.push_str(nl);
        }
    }
    if no_nl {
        out.push_str("\\ No newline at end of file");
        out.push('\n');
    }
    out
}

// ---------------- batch (all-or-nothing in-memory, then atomic writes) ----------------
#[derive(Clone, Debug)]
enum PhysAction {
    Delete { path: String, backup: bool },
    Rename { from: String, to: String },
}

fn do_delete_physical(path: &str, backup: bool) -> Res<()> {
    if backup {
        let bak = format!("{path}.pre-edit.bak");
        if std::fs::symlink_metadata(&bak).is_ok() {
            let _ = std::fs::remove_file(&bak);
        }
        std::fs::rename(path, &bak).map_err(|e| format!("{path}: {e}"))?;
    } else {
        std::fs::remove_file(path).map_err(|e| format!("{path}: {e}"))?;
    }
    Ok(())
}

fn do_rename_physical(from: &str, to: &str) -> Res<()> {
    let to_path = Path::new(to);
    if let Some(parent) = to_path.parent() {
        if !parent.as_os_str().is_empty() && !parent.exists() {
            std::fs::create_dir_all(parent).map_err(|e| format!("{to}: {e}"))?;
        }
    }
    std::fs::rename(from, to).map_err(|e| format!("rename {from} -> {to}: {e}"))?;
    Ok(())
}

fn batch_state_index(
    states: &mut Vec<FileState>,
    index_of: &mut HashMap<String, usize>,
    path: &str,
) -> Res<usize> {
    if let Some(&x) = index_of.get(path) {
        return Ok(x);
    }
    let st = load_state(path)?;
    states.push(st);
    let x = states.len() - 1;
    index_of.insert(path.to_string(), x);
    Ok(x)
}

fn guard_hash_state(st: &FileState, exp: &str) -> Res<()> {
    if let Some(raw) = &st.orig_raw {
        guard_hash(&st.path, raw, st.cur.as_deref(), st.enc, exp)
    } else if let Some(cur) = &st.cur {
        let bytes = encode_text(cur, st.enc).map_err(|e| format!("{}: {e}", st.path))?;
        guard_hash(&st.path, &bytes, Some(cur), st.enc, exp)
    } else {
        Ok(())
    }
}

fn batch_delete_op(
    states: &mut Vec<FileState>,
    index_of: &mut HashMap<String, usize>,
    actions: &mut Vec<PhysAction>,
    op: &Value,
) -> Res<()> {
    let path =
        op_str_field(op, &["path", "file"]).ok_or_else(|| "missing path".to_string())?;
    let idx = batch_state_index(states, index_of, &path)?;
    let backup = op_bool(op, "backup", true);
    {
        let st = &states[idx];
        if st.deleted {
            return Err(format!("{path}: file already deleted"));
        }
        if let Some(exp) = op_expect_hash(op) {
            guard_hash_state(st, &exp)?;
        }
        let exists = st.orig_raw.is_some()
            || st.cur.is_some()
            || std::fs::symlink_metadata(&path).is_ok();
        if !exists {
            return Err(format!("{path}: file not found"));
        }
    }
    let st = &mut states[idx];
    st.deleted = true;
    st.cur = None;
    actions.push(PhysAction::Delete {
        path: path.clone(),
        backup,
    });
    Ok(())
}

fn batch_rename_op(
    states: &mut Vec<FileState>,
    index_of: &mut HashMap<String, usize>,
    actions: &mut Vec<PhysAction>,
    op: &Value,
) -> Res<()> {
    let from =
        op_str_field(op, &["path", "file"]).ok_or_else(|| "missing path".to_string())?;
    let to = op_str_field(op, &["to", "dest", "destination"])
        .ok_or_else(|| "missing to".to_string())?;
    if to.is_empty() {
        return Err("missing to".to_string());
    }
    let from_idx = batch_state_index(states, index_of, &from)?;
    if index_of.contains_key(&to) {
        return Err(format!("rename destination {to} already exists"));
    }
    if std::fs::symlink_metadata(&to).is_ok() {
        return Err(format!("rename destination {to} already exists"));
    }
    let src = states[from_idx].clone();
    if src.deleted {
        return Err(format!("{from}: file already deleted"));
    }
    let link_exists = std::fs::symlink_metadata(&from).is_ok();
    let exists = src.orig_raw.is_some() || src.cur.is_some() || link_exists;
    if !exists {
        return Err(format!("{from}: file not found"));
    }
    if let Some(exp) = op_expect_hash(op) {
        guard_hash_state(&src, &exp)?;
    }
    let baseline_text: Option<String> = if src.created_via_rename {
        src.baseline_text.clone()
    } else {
        src.orig_text.clone()
    };
    let rename_nl: &'static str = if let Some(orig) = &src.orig_text {
        if orig.is_empty() {
            "\n"
        } else {
            dominant_nl(orig)
        }
    } else if src.created_via_rename {
        src.rename_nl.unwrap_or("\n")
    } else {
        "\n"
    };
    let disk_source = src.disk_source || (src.cur.is_none() && link_exists);
    let dest = FileState {
        path: to.clone(),
        orig_raw: None,
        orig_text: None,
        cur: src.cur.clone(),
        enc: src.enc,
        backup: src.backup,
        sync: src.sync,
        deleted: false,
        created_via_rename: true,
        baseline_text,
        disk_source,
        rename_nl: Some(rename_nl),
        moved_to: None,
    };
    {
        let st = &mut states[from_idx];
        st.deleted = true;
        st.moved_to = Some(to.clone());
        st.cur = None;
    }
    states.push(dest);
    let dest_idx = states.len() - 1;
    index_of.insert(to.clone(), dest_idx);
    if disk_source {
        actions.push(PhysAction::Rename {
            from: from.clone(),
            to: to.clone(),
        });
    }
    Ok(())
}

fn run_batch(payload: &Value, cli_mode: Option<&str>, cli_dry: bool, cli_no_diff: bool, cli_full: bool, cli_no_backup: bool, cli_no_fsync: bool) -> Res<String> {
    let (ops_arr, mode, dry_run): (Vec<Value>, String, bool) = match payload {
        Value::Array(a) => (
            a.clone(),
            cli_mode.unwrap_or("sequential").to_string(),
            cli_dry,
        ),
        Value::Object(_) => {
            let ops = payload
                .get("ops")
                .and_then(|v| v.as_array())
                .cloned()
                .ok_or("batch payload missing ops array".to_string())?;
            let mode = cli_mode
                .map(|s| s.to_string())
                .or_else(|| op_str_field(payload, &["mode"]))
                .unwrap_or_else(|| "sequential".to_string());
            let dry = cli_dry
                || op_bool(payload, "dry_run", false)
                || op_bool(payload, "dryRun", false);
            (ops, mode, dry)
        }
        _ => {
            return Err(
                "batch payload must be an object {mode,dry_run,ops} or a bare ops array"
                    .to_string(),
            )
        }
    };
    if mode != "sequential" && mode != "parallel" {
        return Err(format!("batch: unknown mode {mode:?}"));
    }
    // Lock every path the batch can touch (rename sources and destinations
    // included) in sorted lock-key order before any read or validation.
    let mut touched: Vec<String> = Vec::new();
    for op in ops_arr.iter() {
        let kind = op_str_field(op, &["op"]).unwrap_or_default();
        if let Some(p) = op_str_field(op, &["path", "file"]) {
            touched.push(p);
        }
        if kind == "rename" {
            if let Some(t) = op_str_field(op, &["to", "dest", "destination"]) {
                touched.push(t);
            }
        }
    }
    let _locks = acquire_locks(touched.iter().map(|s| s.as_str()))?;
    let mut states: Vec<FileState> = Vec::new();
    let mut index_of: HashMap<String, usize> = HashMap::new();
    let mut actions: Vec<PhysAction> = Vec::new();
    for (i, op) in ops_arr.iter().enumerate() {
        let kind = op_str_field(op, &["op"]).unwrap_or_default();
        if kind == "delete" {
            batch_delete_op(&mut states, &mut index_of, &mut actions, op)
                .map_err(|e| format!("op{i} ({kind}) failed: {e}; nothing written"))?;
            continue;
        }
        if kind == "rename" {
            batch_rename_op(&mut states, &mut index_of, &mut actions, op)
                .map_err(|e| format!("op{i} ({kind}) failed: {e}; nothing written"))?;
            continue;
        }
        let path = op_str_field(op, &["path", "file"]);
        let path = match path {
            Some(p) => p,
            None => {
                return Err(format!(
                    "op{i} ({kind}) failed: missing path; nothing written"
                ))
            }
        };
        let idx = match index_of.get(&path) {
            Some(&x) => x,
            None => {
                let st = load_state(&path).map_err(|e| {
                    format!("op{i} ({kind}) failed: {e}; nothing written")
                })?;
                states.push(st);
                let x = states.len() - 1;
                index_of.insert(path.clone(), x);
                x
            }
        };
        apply_in_memory(&mut states[idx], op)
            .map_err(|e| format!("op{i} ({kind}) failed: {e}; nothing written"))?;
    }
    let want_diff = !cli_no_diff
        && match payload {
            Value::Object(_) => op_bool(payload, "diff", true),
            _ => true,
        };
    let full_diff = cli_full
        || match payload {
            Value::Object(_) => op_bool(payload, "full", false),
            _ => false,
        };
    // diffs per changed file, in first-touch order
    let mut diffs = String::new();
    if want_diff {
        for st in states.iter() {
            if st.deleted {
                if st.orig_raw.is_some() {
                    diffs.push_str(&delete_diff(
                        &st.path,
                        st.orig_text.as_deref().unwrap_or(""),
                        full_diff,
                    ));
                }
            } else if st.created_via_rename {
                diffs.push_str(&creation_diff(
                    &st.path,
                    st.cur.as_deref().unwrap_or(""),
                    full_diff,
                    st.rename_nl.unwrap_or("\n"),
                ));
            } else {
                diffs.push_str(&unified_diff(
                    &st.path,
                    st.orig_text.as_deref().unwrap_or(""),
                    st.cur.as_deref().unwrap_or(""),
                    full_diff,
                ));
            }
        }
    }
    if dry_run {
        return Ok(diffs);
    }
    for act in &actions {
        match act {
            PhysAction::Delete { path, backup } => {
                if std::fs::symlink_metadata(path).is_ok() {
                    do_delete_physical(path, *backup && !cli_no_backup)?;
                }
            }
            PhysAction::Rename { from, to } => {
                do_rename_physical(from, to)?;
            }
        }
    }
    let to_write: Vec<&FileState> = states
        .iter()
        .filter(|st| {
            if st.deleted || st.cur.is_none() {
                return false;
            }
            let baseline: Option<&str> = if st.created_via_rename {
                st.baseline_text.as_deref()
            } else {
                st.orig_text.as_deref()
            };
            baseline != st.cur.as_deref()
        })
        .collect();
    let use_parallel = mode == "parallel" && actions.is_empty() && to_write.len() > 1;
    if use_parallel {
        let results: Vec<Res<()>> = std::thread::scope(|scope| {
            let handles: Vec<_> = to_write
                .iter()
                .map(|st| {
                    scope.spawn(move || {
                        let bk = if st.created_via_rename { false } else { st.backup && !cli_no_backup };
                        write_atomic(&st.path, st.cur.as_deref().unwrap_or(""), bk, st.sync && !cli_no_fsync, st.orig_raw.as_deref(), st.enc)
                    })
                })
                .collect();
            handles
                .into_iter()
                .map(|h| h.join().unwrap_or_else(|_| Err("write thread panicked".to_string())))
                .collect()
        });
        for r in results {
            r?;
        }
    } else {
        for st in &to_write {
            let bk = if st.created_via_rename { false } else { st.backup && !cli_no_backup };
            write_atomic(&st.path, st.cur.as_deref().unwrap_or(""), bk, st.sync && !cli_no_fsync, st.orig_raw.as_deref(), st.enc)?;
        }
    }
    Ok(diffs)
}

// ---------------- serve ----------------
#[derive(Clone, PartialEq, Eq, Hash)]
struct ReadCacheKey {
    path: String,
    head: Option<i64>,
    tail: Option<i64>,
    lines: Option<String>,
    full: bool,
}

#[allow(dead_code)]
struct ReadCacheEntry {
    sha256: String,
    out: String,
    lines: usize,
    mtime_ns: u128,
    size: u64,
}

fn mtime_ns(md: &std::fs::Metadata) -> u128 {
    md.modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}

struct ReadCache {
    map: HashMap<ReadCacheKey, ReadCacheEntry>,
    order: Vec<ReadCacheKey>,
}

impl ReadCache {
    fn new() -> Self {
        ReadCache { map: HashMap::new(), order: Vec::new() }
    }
    fn get(&self, key: &ReadCacheKey) -> Option<&ReadCacheEntry> {
        self.map.get(key)
    }
    fn put(&mut self, key: ReadCacheKey, entry: ReadCacheEntry) {
        self.order.retain(|k| k != &key);
        self.order.push(key.clone());
        self.map.insert(key, entry);
        while self.map.len() > 64 {
            if self.order.is_empty() {
                break;
            }
            let oldest = self.order.remove(0);
            self.map.remove(&oldest);
        }
    }
    fn invalidate_path(&mut self, path: &str) {
        self.order.retain(|k| k.path != path);
        self.map.retain(|k, _| k.path != path);
    }
}

fn execute_op(req: &Value, cache: Option<&Arc<Mutex<ReadCache>>>) -> Res<String> {
    let kind = op_str_field(req, &["op"]).unwrap_or_default();
    match kind.as_str() {
        "ping" => Ok("pong".to_string()),
        "echo" => Ok(match req.get("text") {
            None | Some(Value::Null) => {
                if req.get("text").is_some() {
                    "None".to_string()
                } else {
                    String::new()
                }
            }
            Some(Value::String(s)) => s.clone(),
            Some(Value::Bool(b)) => {
                if *b { "True".to_string() } else { "False".to_string() }
            }
            Some(Value::Number(n)) => n.to_string(),
            Some(other) => other.to_string(),
        }),
        "glob" => {
            let mut pats: Vec<String> = Vec::new();
            match req.get("patterns") {
                Some(Value::Array(arr)) => {
                    for v in arr {
                        match v {
                            Value::String(s) => pats.push(s.clone()),
                            Value::Number(n) => pats.push(n.to_string()),
                            _ => return Err("patterns must be strings".to_string()),
                        }
                    }
                }
                Some(Value::String(s)) => pats.push(s.clone()),
                Some(Value::Null) | None => {
                    if let Some(p) = op_str_field(req, &["pattern"]) {
                        pats.push(p);
                    }
                }
                Some(_) => return Err("patterns must be strings".to_string()),
            }
            let root = op_str_field(req, &["root"])
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| ".".to_string());
            Ok(core_glob(&pats, &root).join("\n"))
        }
        "regex"
            if op_bool(req, "dry_run", false)
                || op_bool(req, "dry-run", false)
                || op_bool(req, "dryRun", false) =>
        {
            let path = op_str_field(req, &["file", "path"])
                .ok_or_else(|| "missing file".to_string())?;
            let mut st = load_state(&path)?;
            apply_in_memory(&mut st, req)?;
            Ok(unified_diff(
                &path,
                st.orig_text.as_deref().unwrap_or(""),
                st.cur.as_deref().unwrap_or(""),
                op_bool(req, "full", false),
            ))
        }
        "replace" | "json-set" | "set" | "write" | "append" | "toml-set" | "env-set" | "regex" => {
            let path = op_str_field(req, &["file", "path"])
                .ok_or_else(|| "missing file".to_string())?;
            let _lock = TargetLock::acquire(&path)?;
            let mut st = load_state(&path)?;
            st.backup = op_bool(req, "backup", true);
            st.sync = op_bool(req, "sync", true);
            let msg = apply_in_memory(&mut st, req)?;
            write_atomic(&path, st.cur.as_deref().unwrap_or(""), st.backup, st.sync, st.orig_raw.as_deref(), st.enc)?;
            if let Some(c) = cache {
                c.lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .invalidate_path(&path);
            }
            Ok(msg)
        }
        "delete" => {
            let path = op_str_field(req, &["file", "path"])
                .ok_or_else(|| "missing file".to_string())?;
            let _lock = TargetLock::acquire(&path)?;
            if std::fs::symlink_metadata(&path).is_err() {
                return Err(format!("{path}: file not found"));
            }
            if let Some(exp) = op_expect_hash(req) {
                let raw = read_raw(&path)?;
                guard_hash(&path, &raw, None, Enc::Utf8, &exp)?;
            }
            let backup = op_bool(req, "backup", true);
            do_delete_physical(&path, backup)?;
            if let Some(c) = cache {
                c.lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .invalidate_path(&path);
            }
            Ok(format!("deleted {path}"))
        }
        "rename" => {
            let from = op_str_field(req, &["file", "path", "from"])
                .ok_or_else(|| "missing file".to_string())?;
            let to = op_str_field(req, &["to", "dest"])
                .ok_or_else(|| "missing to".to_string())?;
            let _locks = acquire_locks([from.as_str(), to.as_str()])?;
            if std::fs::symlink_metadata(&from).is_err() {
                return Err(format!("{from}: file not found"));
            }
            if std::fs::symlink_metadata(&to).is_ok() {
                return Err(format!("rename destination {to} already exists"));
            }
            if let Some(exp) = op_expect_hash(req) {
                let raw = read_raw(&from)?;
                guard_hash(&from, &raw, None, Enc::Utf8, &exp)?;
            }
            do_rename_physical(&from, &to)?;
            if let Some(c) = cache {
                let mut g = c.lock().unwrap_or_else(|p| p.into_inner());
                g.invalidate_path(&from);
                g.invalidate_path(&to);
            }
            Ok(format!("renamed {from} -> {to}"))
        }
        "read" => {
            let path = op_str_field(req, &["file", "path"])
                .ok_or_else(|| "missing file".to_string())?;
            let lines_s = op_lines_param(req);
            let head = op_i64_field(req, "head");
            let tail = op_i64_field(req, "tail");
            let full = op_bool(req, "full", false);
            if let Some(cache) = cache {
                let key = ReadCacheKey {
                    path: path.clone(),
                    head,
                    tail,
                    lines: lines_s.clone(),
                    full,
                };
                // Stat-keyed stub hit: identical re-read returns UNCHANGED
                // without re-reading or re-hashing the file. Own mutating
                // ops invalidate explicitly (see mutating branches).
                let statkey: Option<(u128, u64)> = std::fs::metadata(&path)
                    .ok()
                    .map(|md| (mtime_ns(&md), md.len()));
                if !full {
                    if let Some((m_ns, size)) = statkey {
                        let hit = {
                            let guard = cache.lock().unwrap_or_else(|p| p.into_inner());
                            guard
                                .get(&key)
                                .filter(|e| e.mtime_ns == m_ns && e.size == size)
                                .map(|e| (e.sha256.clone(), e.lines))
                        };
                        if let Some((sha, lines_count)) = hit {
                            return Ok(format!(
                                "UNCHANGED sha256:{} bytes:{} lines:{}",
                                &sha[..12],
                                size,
                                lines_count
                            ));
                        }
                    }
                }
                let raw = read_raw(&path)?;
                let sha = sha256_hex(&raw);
                let out = read_from_raw_windowed(&raw, &path, head, tail, lines_s.as_deref(), full)?;
                let entry = ReadCacheEntry {
                    sha256: sha,
                    out: out.clone(),
                    lines: if sniff_enc(&raw) == Enc::Utf8 {
                        count_lines_bytes(&raw)
                    } else {
                        match decode_strict(&raw, &path) {
                            Ok((t, _)) => t.lines().count(),
                            Err(_) => out.lines().count(),
                        }
                    },
                    mtime_ns: statkey.map(|(m, _)| m).unwrap_or(0),
                    size: raw.len() as u64,
                };
                {
                    let mut guard = cache.lock().unwrap_or_else(|p| p.into_inner());
                    guard.put(key, entry);
                }
                Ok(out)
            } else {
                core_read(&path, head, tail, lines_s.as_deref(), full)
            }
        }
        "grep" => {
            let pattern = op_str_field(req, &["pattern"])
                .ok_or_else(|| "missing pattern".to_string())?;
            let files = op_files(req)?;
            let icase = req.get("ignore_case").map(python_truthy).unwrap_or(false)
                || req.get("ignoreCase").map(python_truthy).unwrap_or(false)
                || req.get("i").map(python_truthy).unwrap_or(false);
            let max = op_i64_field(req, "max").unwrap_or(200).max(0) as usize;
            let full = op_bool(req, "full", false);
            let glob_pat = op_str_field(req, &["glob"]);
            let (out, count, _, truncated) = core_grep(&pattern, &files, icase, max, full, glob_pat.as_deref())?;
            if truncated {
                Ok(format!("{out}\n# capped at {max} matches (max=0 for all)"))
            } else if count > 0 {
                Ok(out)
            } else {
                Ok("0 matches".to_string())
            }
        }
        "hash" => {
            let files = op_files(req)?;
            core_hash(&files)
        }
        "check" => {
            let files = op_files(req)?;
            let (text, bad) = core_check(&files);
            if bad > 0 {
                Err(text)
            } else {
                Ok(text)
            }
        }
        "run" => core_run(req),
        _ => Err(format!("unknown op '{kind}'")),
    }
}

fn serve_handle(req: &Value, cache: Option<&Arc<Mutex<ReadCache>>>) -> Value {
    let t0 = Instant::now();
    let id = req.get("id").cloned().unwrap_or(Value::Null);
    let ms = ((t0.elapsed().as_secs_f64() * 1000.0) * 10.0).round() / 10.0;
    match execute_op(req, cache) {
        Ok(out) => serde_json::json!({"id": id, "ok": true, "out": out, "ms": ms}),
        Err(e) => {
            serde_json::json!({"id": id, "ok": false, "error": format!("OpError: {e}"), "ms": ms})
        }
    }
}

fn cmd_serve() -> i32 {
    let read_cache = Arc::new(Mutex::new(ReadCache::new()));
    let stdout = Arc::new(Mutex::new(std::io::stdout()));
    let emit = {
        let stdout = Arc::clone(&stdout);
        move |line: String| {
            if let Ok(mut g) = stdout.lock() {
                let _ = writeln!(g, "{line}");
                let _ = g.flush();
            }
        }
    };
    let (job_tx, job_rx) = mpsc::channel::<Value>();
    let shared_rx = Arc::new(Mutex::new(job_rx));
    let mut workers: Vec<std::thread::JoinHandle<()>> = Vec::new();
    for _ in 0..8 {
        let rx = Arc::clone(&shared_rx);
        let out = Arc::clone(&stdout);
        let cache = Arc::clone(&read_cache);
        workers.push(std::thread::spawn(move || loop {
            let job = {
                let guard = rx.lock().unwrap();
                guard.recv()
            };
            let req = match job {
                Ok(r) => r,
                Err(_) => break,
            };
            let resp = serve_handle(&req, Some(&cache)).to_string();
            if let Ok(mut g) = out.lock() {
                let _ = writeln!(g, "{resp}");
                let _ = g.flush();
            }
        }));
    }
    let stdin = std::io::stdin();
    let reader = BufReader::new(stdin.lock());
    for line_res in reader.lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(_) => break,
        };
        let trimmed = line.strip_prefix('\u{feff}').unwrap_or(&line).trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(_) => {
                emit(serde_json::json!({"id": null, "ok": false, "error": "bad json request"}).to_string());
                continue;
            }
        };
        let is_async = req
            .get("async")
            .map(python_truthy)
            .unwrap_or(false);
        if is_async {
            if job_tx.send(req).is_err() {
                break;
            }
        } else {
            emit(serve_handle(&req, Some(&read_cache)).to_string());
        }
    }
    drop(job_tx);
    for w in workers {
        let _ = w.join();
    }
    0
}

// ---------------- CLI argument parsing ----------------
struct Parsed {
    pos: Vec<String>,
    flags: HashMap<String, Option<String>>,
}

impl Parsed {
    fn get(&self, name: &str) -> Option<&str> {
        self.flags.get(name).and_then(|v| v.as_deref())
    }
    fn get_any(&self, names: &[&str]) -> Option<&str> {
        for n in names {
            if let Some(v) = self.get(n) {
                return Some(v);
            }
        }
        None
    }
    fn has(&self, name: &str) -> bool {
        self.flags.contains_key(name)
    }
}

fn parse_cli(
    args: &[String],
    value_flags: &[&str],
    bool_flags: &[&str],
    literal_slots: usize,
    max_pos: usize,
) -> Res<Parsed> {
    let mut pos: Vec<String> = Vec::new();
    let mut flags: HashMap<String, Option<String>> = HashMap::new();
    let mut i = 0usize;
    let mut after_ddash = false;
    while i < args.len() {
        let tok = &args[i];
        if after_ddash {
            pos.push(tok.clone());
            i += 1;
            continue;
        }
        if tok == "--" {
            after_ddash = true;
            i += 1;
            continue;
        }
        if let Some(rest) = tok.strip_prefix("--") {
            let (name, inline_val): (&str, Option<String>) = match rest.split_once('=') {
                Some((n, v)) => (n, Some(v.to_string())),
                None => (rest, None),
            };
            if value_flags.contains(&name) {
                let val = match inline_val {
                    Some(v) => v,
                    None => {
                        i += 1;
                        if i >= args.len() {
                            return Err(format!("flag --{name} needs a value"));
                        }
                        args[i].clone()
                    }
                };
                flags.insert(name.to_string(), Some(val));
            } else if bool_flags.contains(&name) {
                flags.insert(name.to_string(), Some(String::new()));
            } else if name != "help" && pos.len() < literal_slots {
                // v6.1 arity-literal: unknown dash token fills an open
                // required positional slot verbatim.
                pos.push(tok.clone());
            } else {
                return Err(format!("unknown flag --{name}"));
            }
            i += 1;
            continue;
        }
        if tok.starts_with('-') && tok.len() > 1 && tok != "-" {
            // short flags: only -i carries meaning in this tool
            let chars: Vec<char> = tok[1..].chars().collect();
            let known = bool_flags.contains(&"ignore-case") && chars.iter().all(|c| *c == 'i');
            if known {
                flags.insert("ignore-case".to_string(), Some(String::new()));
            } else if tok.as_str() != "-h" && pos.len() < literal_slots {
                pos.push(tok.clone());
            } else {
                return Err(format!("unknown flag {tok}"));
            }
            i += 1;
            continue;
        }
        pos.push(tok.clone());
        i += 1;
    }
    if pos.len() > max_pos {
        return Err(format!("unexpected extra positional {}", pos[max_pos]));
    }
    Ok(Parsed { pos, flags })
}

fn cli_fail(msg: &str) -> i32 {
    eprintln!("editrs: error: {msg}");
    2
}

const USAGE: &str = "editrs - BOM-proof atomic editor + read/write/exec wrapper\n\
commands:\n\
  replace FILE OLD NEW [--count=SPEC] [--hash=PREFIX] [--dry-run] [--no-backup] [--no-fsync]\n\
  set FILE KEY VALUE [--type=auto|str|int|bool|float] [--hash=PREFIX] [--no-backup] [--dry-run]\n\
  toml-set FILE KEY VALUE [--type=auto|str|int|bool|float] [--hash=PREFIX] [--no-backup]\n\
  env-set FILE KEY VALUE [--hash=PREFIX] [--no-backup]\n\
  delete FILE [--no-backup] [--hash=PREFIX]\n\
  rename FROM TO [--hash=PREFIX]\n\
  batch --ops FILE-or-dash [--no-diff] [--full] [--no-backup] [--no-fsync]\n\
  read FILE [--head=N | --tail=N | --lines=A-B] [--full]\n\
  grep PATTERN FILE... [-i] [--max=N] [--glob=PATTERN] [--full]\n\
  glob PATTERN... [--root=DIR]\n\
  regex FILE PATTERN REPL [--count=SPEC] [--hash=PREFIX] [--dry-run] [--no-backup] [--no-fsync]\n\
  hash FILE...\n\
  check FILE...\n\
  serve\n\
  write FILE (--from F | --text T) [--hash=PREFIX] [--no-backup] [--no-fsync]\n\
  append FILE (--from F | --text T) [--hash=PREFIX] [--no-backup] [--no-fsync]\n\
  strip-bom FILE...";

fn hash_guard_cli(path: &str, raw: &[u8], cur_text: Option<&str>, enc: Enc, parsed: &Parsed) -> Result<(), i32> {
    if let Some(exp) = parsed.get_any(&["hash", "expect-hash"]) {
        if let Err(e) = guard_hash(path, raw, cur_text, enc, exp) {
            eprintln!("editrs: error: {path}: {e}; file untouched");
            return Err(2);
        }
    }
    Ok(())
}

fn cmd_replace(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["count", "hash", "expect-hash", "old", "new", "old-file", "new-file"],
        &["dry-run", "no-backup", "no-fsync"],
        3,
        3,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("replace needs FILE OLD NEW");
    }
    let file = parsed.pos[0].clone();
    let old: String = if let Some(v) = parsed.get("old") {
        v.to_string()
    } else if let Some(f) = parsed.get("old-file") {
        match read_source_text(f) {
            Ok(t) => t,
            Err(e) => return cli_fail(&e),
        }
    } else if parsed.pos.len() > 1 {
        parsed.pos[1].clone()
    } else {
        return cli_fail("replace needs OLD");
    };
    let new: String = if let Some(v) = parsed.get("new") {
        v.to_string()
    } else if let Some(f) = parsed.get("new-file") {
        match read_source_text(f) {
            Ok(t) => t,
            Err(e) => return cli_fail(&e),
        }
    } else if parsed.pos.len() > 2 {
        parsed.pos[2].clone()
    } else {
        return cli_fail("replace needs NEW");
    };
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let (text, raw, enc) = match read_text(&file) {
        Ok(v) => v,
        Err(e) => return cli_fail(&e),
    };
    if let Err(code) = hash_guard_cli(&file, &raw, Some(&text), enc, &parsed) {
        return code;
    }
    let nl = dominant_nl(&text);
    let spec_str = parsed.get("count").unwrap_or("1").to_string();
    let spec = match parse_count(&spec_str) {
        Ok(s) => s,
        Err(e) => return cli_fail(&format!("{file}: count guard failed ({e}); file untouched")),
    };
    let (result, found) = match apply_replace(&text, &old, &new, &spec, &spec_str, nl) {
        Ok(v) => v,
        Err(e) => return cli_fail(&format!("{file}: count guard failed ({e}); file untouched")),
    };
    if let Err(e) = check_json(&file, &result) {
        return cli_fail(&format!("JSON parse error, file untouched: {e}"));
    }
    if enc == Enc::Latin1 && result.chars().any(|c| (c as u32) > 0xFF) {
        return cli_fail(&format!("{file}: cannot encode as latin-1 text; file untouched"));
    }
    if parsed.has("dry-run") {
        println!("{file}: dry-run OK, {found} replacement(s) would apply");
        return 0;
    }
    match write_atomic(&file, &result, !parsed.has("no-backup"), !parsed.has("no-fsync"), Some(&raw), enc) {
        Ok(()) => {
            println!("{file}: {found} replacement(s) applied");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_glob(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &["root"], &[], 0, usize::MAX) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    let root = parsed.get("root").unwrap_or(".");
    let results = core_glob(&parsed.pos, root);
    if results.is_empty() {
        return 1;
    }
    println!("{}", results.join("\n"));
    0
}

fn cmd_regex(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["count", "hash", "expect-hash"],
        &["dry-run", "no-backup", "no-fsync"],
        3,
        3,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.len() < 3 {
        return cli_fail("regex needs FILE PATTERN REPL");
    }
    let file = parsed.pos[0].clone();
    let pattern = parsed.pos[1].clone();
    let repl = parsed.pos[2].clone();
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let (text, raw, enc) = match read_text(&file) {
        Ok(v) => v,
        Err(e) => return cli_fail(&e),
    };
    if let Err(code) = hash_guard_cli(&file, &raw, Some(&text), enc, &parsed) {
        return code;
    }
    let nl = dominant_nl(&text);
    let spec_str = parsed.get("count").unwrap_or("1").to_string();
    let spec = match parse_count(&spec_str) {
        Ok(s) => s,
        Err(e) => return cli_fail(&format!("{file}: count guard failed ({e}); file untouched")),
    };
    let (result, found) = match apply_regex(&text, &pattern, &repl, &spec, &spec_str, nl) {
        Ok(v) => v,
        Err(e) => return cli_fail(&format!("{file}: {e}; file untouched")),
    };
    if let Err(e) = check_json(&file, &result) {
        return cli_fail(&format!("JSON parse error, file untouched: {e}"));
    }
    if enc == Enc::Latin1 && result.chars().any(|c| (c as u32) > 0xFF) {
        return cli_fail(&format!("{file}: cannot encode as latin-1 text; file untouched"));
    }
    if parsed.has("dry-run") {
        print!("{}", unified_diff(&file, &text, &result, false));
        let _ = std::io::stdout().flush();
        return 0;
    }
    match write_atomic(&file, &result, !parsed.has("no-backup"), !parsed.has("no-fsync"), Some(&raw), enc) {
        Ok(()) => {
            println!("{file}: {found} replacement(s) applied");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_set(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["type", "hash", "expect-hash"],
        &["dry-run", "no-backup", "no-fsync"],
        3,
        3,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.len() < 3 {
        return cli_fail("set needs FILE KEY VALUE");
    }
    let file = parsed.pos[0].clone();
    let key = parsed.pos[1].clone();
    let value = parsed.pos[2].clone();
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let (text, raw, enc) = match read_text(&file) {
        Ok(v) => v,
        Err(e) => return cli_fail(&e),
    };
    if let Err(code) = hash_guard_cli(&file, &raw, Some(&text), enc, &parsed) {
        return code;
    }
    let type_name = parsed.get("type").unwrap_or("auto");
    let out = match apply_json_set(&text, &key, &Value::String(value), type_name) {
        Ok(o) => o,
        Err(e) => return cli_fail(&format!("{file}: {e}; file untouched")),
    };
    if let Err(e) = check_json_tolerant(&file, &out) {
        return cli_fail(&format!("JSON parse error, file untouched: {e}"));
    }
    if let Err(e) = encode_text(&out, enc) {
        return cli_fail(&format!("{file}: {e}; file untouched"));
    }
    if parsed.has("dry-run") {
        println!("{file}: dry-run OK, would set {key}");
        return 0;
    }
    match write_atomic(&file, &out, !parsed.has("no-backup"), !parsed.has("no-fsync"), Some(&raw), enc) {
        Ok(()) => {
            println!("{file}: set {key}");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn parse_i64_flag(parsed: &Parsed, name: &str) -> Result<Option<i64>, i32> {
    match parsed.get(name) {
        None => Ok(None),
        Some(v) => match v.trim().parse::<i64>() {
            Ok(n) => Ok(Some(n)),
            Err(_) => Err(cli_fail(&format!("invalid --{name} value {v:?}"))),
        },
    }
}

fn cmd_read(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &["head", "tail", "lines"], &["full"], 1, 1) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("read needs FILE");
    }
    let head = match parse_i64_flag(&parsed, "head") {
        Ok(v) => v,
        Err(c) => return c,
    };
    let tail = match parse_i64_flag(&parsed, "tail") {
        Ok(v) => v,
        Err(c) => return c,
    };
    match core_read(&parsed.pos[0], head, tail, parsed.get("lines"), parsed.has("full")) {
        Ok(out) => {
            print!("{out}");
            let _ = std::io::stdout().flush();
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_grep(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &["max", "glob"], &["ignore-case", "full"], 1, usize::MAX) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.len() < 2 {
        return cli_fail("grep needs PATTERN FILE...");
    }
    let pattern = parsed.pos[0].clone();
    let files: Vec<String> = parsed.pos[1..].to_vec();
    let max = match parse_i64_flag(&parsed, "max") {
        Ok(v) => v.unwrap_or(200).max(0) as usize,
        Err(c) => return c,
    };
    match core_grep(&pattern, &files, parsed.has("ignore-case"), max, parsed.has("full"), parsed.get("glob")) {
        Ok((out, count, skipped, truncated)) => {
            if !out.is_empty() {
                println!("{out}");
            }
            for p in &skipped {
                eprintln!("editrs: skipped binary {p}");
            }
            if truncated {
                eprintln!("# grep capped at {max} matches (use --max=0 for all matches)");
            }
            if count > 0 { 0 } else { 1 }
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_hash(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &[], &[], 0, usize::MAX) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("hash needs FILE...");
    }
    match core_hash(&parsed.pos) {
        Ok(out) => {
            println!("{out}");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_check(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &[], &[], 0, usize::MAX) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("check needs FILE...");
    }
    let (text, bad) = core_check(&parsed.pos);
    println!("{text}");
    if bad > 0 { 1 } else { 0 }
}

fn write_stdout_all(data: &str) {
    #[cfg(windows)]
    {
        use std::os::windows::io::FromRawHandle;
        extern "system" {
            fn GetStdHandle(n_std_handle: u32) -> *mut std::ffi::c_void;
        }
        let h = unsafe { GetStdHandle((-11i32) as u32) };
        if !h.is_null() && h != (-1isize) as *mut std::ffi::c_void {
            let mut f = std::mem::ManuallyDrop::new(unsafe { std::fs::File::from_raw_handle(h) });
            if f.write_all(data.as_bytes()).is_ok() {
                return;
            }
        }
    }
    print!("{data}");
    let _ = std::io::stdout().flush();
}

fn cmd_batch(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &["ops", "mode"], &["dry-run", "no-diff", "full", "no-backup", "no-fsync"], 1, 1) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    let source: String = match parsed.get("ops") {
        Some(v) => v.to_string(),
        None if !parsed.pos.is_empty() => parsed.pos[0].clone(),
        None => return cli_fail("batch needs --ops FILE-or-dash"),
    };
    let payload_text: String = if source == "-" {
        let mut buf: Vec<u8> = Vec::new();
        if let Err(e) = std::io::stdin().lock().read_to_end(&mut buf) {
            return cli_fail(&format!("batch: cannot read stdin: {e}"));
        }
        match decode_strict(&buf, "stdin") {
            Ok((t, _)) => t,
            Err(e) => return cli_fail(&e),
        }
    } else {
        match read_source_text(&source) {
            Ok(t) => t,
            Err(e) => return cli_fail(&e),
        }
    };
    let payload: Value = match serde_json::from_str(&payload_text) {
        Ok(v) => v,
        Err(e) => return cli_fail(&format!("batch: invalid JSON payload: {e}")),
    };
    match run_batch(&payload, parsed.get("mode"), parsed.has("dry-run"), parsed.has("no-diff"), parsed.has("full"), parsed.has("no-backup"), parsed.has("no-fsync")) {
        Ok(diffs) => {
            write_stdout_all(&diffs);
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn source_text_cli(parsed: &Parsed) -> Result<String, i32> {
    if let Some(t) = parsed.get("text") {
        return Ok(t.to_string());
    }
    if let Some(f) = parsed.get("from") {
        return match read_source_text(f) {
            Ok(t) => Ok(t),
            Err(e) => Err(cli_fail(&e)),
        };
    }
    Err(cli_fail("needs --from FILE or --text TEXT"))
}

fn cmd_write(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["from", "text", "hash", "expect-hash"],
        &["no-backup", "no-fsync"],
        1,
        1,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("write needs FILE");
    }
    let file = parsed.pos[0].clone();
    let text = match source_text_cli(&parsed) {
        Ok(t) => t,
        Err(c) => return c,
    };
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let mut enc = Enc::Utf8;
    let mut orig_raw: Option<Vec<u8>> = None;
    if Path::new(&file).exists() {
        let (existing, raw, e) = match read_text(&file) {
            Ok(v) => v,
            Err(err) => return cli_fail(&err),
        };
        enc = e;
        orig_raw = Some(raw.clone());
        if let Err(code) = hash_guard_cli(&file, &raw, Some(&existing), enc, &parsed) {
            return code;
        }
    }
    if let Err(e) = check_json(&file, &text) {
        return cli_fail(&format!("JSON parse error, file untouched: {e}"));
    }
    match write_atomic(&file, &text, !parsed.has("no-backup"), !parsed.has("no-fsync"), orig_raw.as_deref(), enc) {
        Ok(()) => {
            println!("{file}: written ({} bytes, no BOM)", text.len());
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_append(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["from", "text", "hash", "expect-hash"],
        &["no-backup", "no-fsync"],
        1,
        1,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("append needs FILE");
    }
    let file = parsed.pos[0].clone();
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let (text, raw, enc) = match read_text(&file) {
        Ok(v) => v,
        Err(e) => return cli_fail(&e),
    };
    if let Err(code) = hash_guard_cli(&file, &raw, Some(&text), enc, &parsed) {
        return code;
    }
    let frag = match source_text_cli(&parsed) {
        Ok(t) => t,
        Err(c) => return c,
    };
    let frag_n = to_file_nl(&frag, dominant_nl(&text));
    let new = format!("{text}{frag_n}");
    if let Err(e) = check_json(&file, &new) {
        return cli_fail(&format!("JSON parse error, file untouched: {e}"));
    }
    let n = frag_n.len();
    match write_atomic(&file, &new, !parsed.has("no-backup"), !parsed.has("no-fsync"), Some(&raw), enc) {
        Ok(()) => {
            println!("{file}: appended {n} bytes");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn read_text_or_empty(file: &str) -> Res<(String, Option<Vec<u8>>, Enc)> {
    if std::fs::symlink_metadata(file).is_ok() {
        let (t, r, e) = read_text(file)?;
        Ok((t, Some(r), e))
    } else {
        Ok((String::new(), None, Enc::Utf8))
    }
}

fn cmd_toml_set(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["type", "hash", "expect-hash"],
        &["dry-run", "no-backup", "no-fsync"],
        3,
        3,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.len() < 3 {
        return cli_fail("toml-set needs FILE KEY VALUE");
    }
    let file = parsed.pos[0].clone();
    let key = parsed.pos[1].clone();
    let value = parsed.pos[2].clone();
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let (text, raw, enc) = match read_text_or_empty(&file) {
        Ok(v) => v,
        Err(e) => return cli_fail(&e),
    };
    if let Some(r) = &raw {
        if let Err(code) = hash_guard_cli(&file, r, Some(&text), enc, &parsed) {
            return code;
        }
    }
    let type_name = parsed.get("type").unwrap_or("auto");
    let out = match apply_toml_set(&text, &key, &Value::String(value), type_name) {
        Ok(o) => o,
        Err(e) => return cli_fail(&format!("{file}: {e}; file untouched")),
    };
    if let Err(e) = encode_text(&out, enc) {
        return cli_fail(&format!("{file}: {e}; file untouched"));
    }
    if parsed.has("dry-run") {
        println!("{file}: dry-run OK, would set {key}");
        return 0;
    }
    match write_atomic(
        &file,
        &out,
        !parsed.has("no-backup"),
        !parsed.has("no-fsync"),
        raw.as_deref(),
        enc,
    ) {
        Ok(()) => {
            println!("{file}: set {key}");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_env_set(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["type", "hash", "expect-hash"],
        &["dry-run", "no-backup", "no-fsync"],
        3,
        3,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.len() < 3 {
        return cli_fail("env-set needs FILE KEY VALUE");
    }
    let file = parsed.pos[0].clone();
    let key = parsed.pos[1].clone();
    let value = parsed.pos[2].clone();
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    let (text, raw, enc) = match read_text_or_empty(&file) {
        Ok(v) => v,
        Err(e) => return cli_fail(&e),
    };
    if let Some(r) = &raw {
        if let Err(code) = hash_guard_cli(&file, r, Some(&text), enc, &parsed) {
            return code;
        }
    }
    let out = match apply_env_set(&text, &key, &Value::String(value)) {
        Ok(o) => o,
        Err(e) => return cli_fail(&format!("{file}: {e}; file untouched")),
    };
    if let Err(e) = encode_text(&out, enc) {
        return cli_fail(&format!("{file}: {e}; file untouched"));
    }
    if parsed.has("dry-run") {
        println!("{file}: dry-run OK, would set {key}");
        return 0;
    }
    match write_atomic(
        &file,
        &out,
        !parsed.has("no-backup"),
        !parsed.has("no-fsync"),
        raw.as_deref(),
        enc,
    ) {
        Ok(()) => {
            println!("{file}: set {key}");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_delete(args: &[String]) -> i32 {
    let parsed = match parse_cli(
        args,
        &["hash", "expect-hash"],
        &["no-backup", "no-fsync"],
        1,
        1,
    ) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("delete needs FILE");
    }
    let file = parsed.pos[0].clone();
    let _lock = match TargetLock::acquire(&file) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    if std::fs::symlink_metadata(&file).is_err() {
        return cli_fail(&format!("{file}: file not found"));
    }
    if parsed.get_any(&["hash", "expect-hash"]).is_some() {
        let raw = match read_raw(&file) {
            Ok(r) => r,
            Err(e) => return cli_fail(&e),
        };
        if let Err(code) = hash_guard_cli(&file, &raw, None, Enc::Utf8, &parsed) {
            return code;
        }
    }
    match do_delete_physical(&file, !parsed.has("no-backup")) {
        Ok(()) => {
            println!("{file}: deleted");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_rename(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &["hash", "expect-hash"], &["no-fsync"], 2, 2) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.len() < 2 {
        return cli_fail("rename needs FROM TO");
    }
    let from = parsed.pos[0].clone();
    let to = parsed.pos[1].clone();
    let _locks = match acquire_locks([from.as_str(), to.as_str()]) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    if std::fs::symlink_metadata(&from).is_err() {
        return cli_fail(&format!("{from}: file not found"));
    }
    if std::fs::symlink_metadata(&to).is_ok() {
        return cli_fail(&format!("rename destination {to} already exists; {from} untouched"));
    }
    if parsed.get_any(&["hash", "expect-hash"]).is_some() {
        let raw = match read_raw(&from) {
            Ok(r) => r,
            Err(e) => return cli_fail(&e),
        };
        if let Err(code) = hash_guard_cli(&from, &raw, None, Enc::Utf8, &parsed) {
            return code;
        }
    }
    match do_rename_physical(&from, &to) {
        Ok(()) => {
            println!("{from}: renamed to {to}");
            0
        }
        Err(e) => cli_fail(&e),
    }
}

fn cmd_strip_bom(args: &[String]) -> i32 {
    let parsed = match parse_cli(args, &[], &[], usize::MAX, usize::MAX) {
        Ok(p) => p,
        Err(e) => return cli_fail(&e),
    };
    if parsed.pos.is_empty() {
        return cli_fail("strip-bom needs FILE...");
    }
    let _locks = match acquire_locks(parsed.pos.iter().map(|s| s.as_str())) {
        Ok(l) => l,
        Err(e) => return cli_fail(&e),
    };
    for path in &parsed.pos {
        let (text, raw, _) = match read_text(path) {
            Ok(v) => v,
            Err(e) => return cli_fail(&e),
        };
        if has_any_bom(&raw) {
            if let Err(e) = write_atomic(path, &text, false, true, None, Enc::Utf8) {
                return cli_fail(&e);
            }
            println!("{path}: BOM stripped");
        } else {
            println!("{path}: no BOM");
        }
    }
    0
}

fn main() {
    let argv: Vec<String> = std::env::args_os()
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    if argv.len() < 2 {
        eprintln!("{USAGE}");
        std::process::exit(2);
    }
    let sub = argv[1].as_str();
    let rest: Vec<String> = argv[2..].to_vec();
    let code: i32 = match sub {
        "replace" => cmd_replace(&rest),
        "set" | "json-set" => cmd_set(&rest),
        "batch" => cmd_batch(&rest),
        "read" => cmd_read(&rest),
        "grep" => cmd_grep(&rest),
        "glob" => cmd_glob(&rest),
        "regex" => cmd_regex(&rest),
        "hash" => cmd_hash(&rest),
        "check" => cmd_check(&rest),
        "serve" => cmd_serve(),
        "write" => cmd_write(&rest),
        "append" => cmd_append(&rest),
        "toml-set" => cmd_toml_set(&rest),
        "env-set" => cmd_env_set(&rest),
        "delete" => cmd_delete(&rest),
        "rename" => cmd_rename(&rest),
        "strip-bom" => cmd_strip_bom(&rest),
        "--help" | "-h" | "help" => {
            println!("{USAGE}");
            0
        }
        _ => {
            eprintln!("editrs: error: unknown command '{sub}'");
            eprintln!("{USAGE}");
            2
        }
    };
    std::process::exit(code);
}
