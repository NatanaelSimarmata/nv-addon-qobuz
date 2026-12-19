#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Qobuz (akun sendiri) — server addon NovarioN.
# Protokol addon: GET /manifest.json · GET /search?q=..&quality=.. · GET /stream/{id}
# Hanya langganan berbayar milik pengguna. Kelas audio dari header berkas CDN Qobuz.
# Hanya pustaka standar Python 3. Tidak ada dependensi eksternal, tidak ada kode di HP.

import argparse
import base64
import hmac
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hashlib
import concurrent.futures as _cf

NAME = "Qobuz (akun sendiri)"
UA = "nv-addon/1.0 (NovarioN)"

# Host header tidak dipercaya mentah: hanya bentuk host/IP + port opsional dipakai.
HOST_RE = re.compile(r"^[A-Za-z0-9._\-\[\]]{1,100}(?::\d{1,5})?$")

CLS = ["low", "high", "lossless", "hires", "master"]
CLS_LABEL = {
    "low": "Lossy rendah (96-128 kbps)",
    "high": "Lossy tinggi (192-320 kbps)",
    "lossless": "Lossless CD (16-bit/44.1 kHz)",
    "hires": "Hi-Res (24-bit/48 kHz+)",
    "master": "Master (DSD/32-bit/352 kHz+)",
}

CFG = {}
LAST_ERR = []
STATE = {}
LOCK = threading.Lock()


def note_err(msg, *extra):
    s = " ".join(str(x) for x in (msg,) + extra)
    LAST_ERR.append(s)
    del LAST_ERR[:-40]


def log(*a):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), " ".join(str(x) for x in a)), flush=True)


def _base_dir():
    env = os.environ.get("NVADDON_DIR")
    if env:
        return env
    return os.path.dirname(os.path.abspath(__file__))


def load_cfg(path=None):
    global CFG
    cfg = dict(DEFAULTS)
    p = path or os.path.join(_base_dir(), cfg.get("config", "config.json"))
    try:
        with open(p, encoding="utf-8") as f:
            js = json.load(f)
        if isinstance(js, dict):
            cfg.update(js)
    except FileNotFoundError:
        note_err("config.json tidak ditemukan (%s); memakai nilai default" % p)
    except Exception as ex:
        note_err("config.json tidak terbaca: %r" % ex)
    cfg["config_path"] = p
    CFG = cfg
    return cfg


def _cfg_get(k, d=None):
    v = CFG.get(k)
    return d if v is None else v


# --------------------------------------------------- tiket akses berkas
def _ticket_make(secret, tid, minutes=None):
    """Tiket singkat untuk satu id: token tetap TIDAK pernah masuk URL.

    URL berkas yang dikirim ke NovarioN bisa tercatat di log/perantara, jadi
    yang ditempel di URL hanya tiket sementara (HMAC), bukan token tetap.
    """
    if not secret:
        return ""
    exp = int(time.time()) + int(minutes or CFG.get("ticket_minutes", 15)) * 60
    mac = hmac.new(secret.encode("utf-8"),
                   ("%s|%d" % (tid, exp)).encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return "%d.%s" % (exp, mac)


def _ticket_ok(secret, tid, k):
    if not (secret and k and "." in k):
        return False
    exp, _sep, mac = k.partition(".")
    if not exp.isdigit() or int(exp) < int(time.time()):
        return False
    want = hmac.new(secret.encode("utf-8"),
                    ("%s|%s" % (tid, exp)).encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(mac, want)


def _access_qs(eid):
    """Query akses untuk URL berkas: tiket singkat, bukan token tetap."""
    tok = (CFG.get("token") or "").strip()
    if not tok:
        return ""
    return "?k=" + urllib.parse.quote(_ticket_make(tok, eid))


def _cd_value(name, kind="inline"):
    """Content-Disposition aman: tanpa CR/LF/kutip liar, + filename* RFC 5987."""
    base = os.path.basename(str(name or "")) or "audio"
    safe = re.sub(r"[^A-Za-z0-9._\- ]", "_", base)[:120] or "audio"
    return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (kind, safe, urllib.parse.quote(base, safe=""))


def _cache_put(cache, lock, key, val, ttl=None, maxn=None):
    """Simpan ke cache dengan TTL + batas jumlah entri (yang terlama dibuang)."""
    ttl = float(ttl if ttl is not None else CFG.get("cache_ttl_minutes", 30) * 60)
    maxn = int(maxn if maxn is not None else CFG.get("cache_max", 300))
    now = time.time()
    with lock:
        cache[key] = (now, val)
        for k in [k for k, v in list(cache.items()) if now - v[0] > ttl]:
            cache.pop(k, None)
        if len(cache) > maxn:
            for k in sorted(cache, key=lambda k: cache[k][0])[:len(cache) - maxn]:
                cache.pop(k, None)
    return val


# ------------------------------------------------------------------ probe header
# Semua kelas audio dihitung dari header berkas nyata (magic + struktur), bukan klaim.

MAGIC_LOSSLESS = (b"fLaC", b"RIFF", b"FORM", b"DSD ", b"FRM8", b"ftyp")


def _x80(b):
    """80-bit extended float (sample rate AIFF)."""
    if len(b) < 10:
        return 0.0
    sign = b[0] >> 7
    exp = ((b[0] & 0x7F) << 8) | b[1]
    mant = int.from_bytes(b[2:10], "big")
    if exp == 0 and mant == 0:
        return 0.0
    v = float(mant) * (2.0 ** (exp - 16383 - 63))
    return -v if sign else v


def _syncsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _mp3_frame(b, off):
    """Cari frame sync pertama -> (kbps, rate, channels)."""
    i = off
    n = len(b)
    rate_tbl = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
    br_l3 = {3: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
             2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
    while i + 4 <= n:
        h = b[i:i + 4]
        if h[0] == 0xFF and (h[1] & 0xE0) == 0xE0:
            ver = (h[1] >> 5) & 0x03
            layer = (h[1] >> 1) & 0x03
            brx = (h[2] >> 4) & 0x0F
            srx = (h[2] >> 2) & 0x03
            if ver != 1 and layer == 1 and 0 < brx < 15 and srx != 3:
                kbps = br_l3.get(3 if ver == 3 else 2, br_l3[2])[brx]
                rate = rate_tbl.get(ver, rate_tbl[3])[srx]
                ch = 1 if ((h[3] >> 6) & 0x03) == 3 else 2
                return kbps, rate, ch
        i += 1
    return None


def probe_bytes(data, total=None):
    """Baca header -> {"container","codec","bits","rate","kbps","channels","dsd","duration"}."""
    if not data:
        return None
    b = data
    info = {"container": None, "codec": None, "bits": None, "rate": None, "kbps": None,
            "channels": None, "dsd": False, "duration": None, "bytes": total, "verified": True}

    if b[:4] == b"fLaC":
        info["container"] = info["codec"] = "FLAC"
        off = 4
        while off + 4 <= len(b):
            head = b[off]
            btype = head & 0x7F
            blen = int.from_bytes(b[off + 1:off + 4], "big")
            if btype == 0 and off + 4 + 34 <= len(b):
                s = b[off + 4:off + 4 + 34]
                rate = (s[10] << 12) | (s[11] << 4) | (s[12] >> 4)
                ch = ((s[12] >> 1) & 0x07) + 1
                bits = (((s[12] & 0x01) << 4) | (s[13] >> 4)) + 1
                tot = ((s[13] & 0x0F) << 32) | (s[14] << 24) | (s[15] << 16) | (s[16] << 8) | s[17]
                if rate:
                    info["rate"] = rate
                info["channels"] = ch
                info["bits"] = bits
                if rate and tot:
                    info["duration"] = round(tot / float(rate), 2)
                break
            if head >> 7:
                break
            off += 4 + blen

    elif b[:4] == b"RIFF" and b[8:12] == b"WAVE":
        info["container"] = "WAV"
        info["codec"] = "PCM"
        off = 12
        dsize = None
        byte_rate = None
        while off + 8 <= len(b):
            cid = b[off:off + 4]
            csz = int.from_bytes(b[off + 4:off + 8], "little")
            if cid == b"fmt " and off + 8 + 16 <= len(b):
                s = b[off + 8:off + 8 + 16]
                fmt = int.from_bytes(s[0:2], "little")
                ch = int.from_bytes(s[2:4], "little")
                rate = int.from_bytes(s[4:8], "little")
                byte_rate = int.from_bytes(s[8:12], "little")
                bits = int.from_bytes(s[14:16], "little")
                info.update({"channels": ch or None, "rate": rate or None, "bits": bits or None})
                if fmt == 3:
                    info["codec"] = "PCM-F32"
                elif fmt == 0xFFFE:
                    info["codec"] = "PCM"
                if byte_rate:
                    info["kbps"] = int(byte_rate / 1000.0)
            elif cid == b"data":
                dsize = csz
            if csz <= 0:
                break
            off += 8 + csz + (csz & 1)
        if byte_rate and dsize:
            info["duration"] = round(dsize / float(byte_rate), 2)

    elif b[:4] == b"FORM" and b[8:12] in (b"AIFF", b"AIFC"):
        info["container"] = "AIFF"
        info["codec"] = "PCM"
        off = 12
        while off + 8 <= len(b):
            cid = b[off:off + 4]
            csz = int.from_bytes(b[off + 4:off + 8], "big")
            if cid == b"COMM" and off + 8 + 18 <= len(b):
                s = b[off + 8:off + 8 + 18]
                ch = int.from_bytes(s[0:2], "big")
                frames = int.from_bytes(s[2:6], "big")
                bits = int.from_bytes(s[6:8], "big")
                rate = _x80(s[8:18])
                info.update({"channels": ch or None, "bits": bits or None})
                if rate:
                    info["rate"] = int(round(rate))
                    if frames:
                        info["duration"] = round(frames / rate, 2)
            off += 8 + csz + (csz & 1)

    elif b[:4] == b"DSD ":
        info.update({"container": "DSF", "codec": "DSD", "dsd": True, "bits": 1})
        try:
            # DSF: chunk "DSD " (28 B) lalu "fmt " — berkas nyata menaruh "fmt " di
            # offset 28; sebagian penulis di offset 32. Keduanya diterima, medan
            # dihitung relatif terhadap posisi "fmt ".
            fmt_at = None
            if b[28:32] == b"fmt ":
                fmt_at = 28
            elif b[32:36] == b"fmt ":
                fmt_at = 32
            if fmt_at is not None and len(b) >= fmt_at + 52:
                f = fmt_at + 12
                ch = int.from_bytes(b[f + 12:f + 16], "little")
                rate = int.from_bytes(b[f + 16:f + 20], "little")
                cnt = int.from_bytes(b[f + 24:f + 32], "little")
                info["channels"] = ch or None
                info["rate"] = rate or None
                if rate and cnt:
                    info["duration"] = round(cnt / float(rate), 2)
        except Exception:
            pass

    elif b[:4] == b"FRM8":
        if b[12:16] == b"DSD ":
            info.update({"container": "DFF", "codec": "DSD", "dsd": True, "bits": 1})
            rate = None
            ch = None
            dsz = None
            off = 16
            while off + 12 <= len(b):
                cid = b[off:off + 4]
                csz = int.from_bytes(b[off + 4:off + 12], "big")
                if cid == b"PROP":
                    inner = off + 12
                    stop = min(len(b), off + 12 + csz)
                    j = inner + 4
                    while j + 12 <= stop:
                        iid = b[j:j + 4]
                        isz = int.from_bytes(b[j + 4:j + 12], "big")
                        if iid == b"FS  " and j + 16 <= stop:
                            rate = int.from_bytes(b[j + 12:j + 16], "big")
                        elif iid == b"CHNL" and j + 14 <= stop:
                            ch = int.from_bytes(b[j + 12:j + 14], "big")
                        if isz <= 0:
                            break
                        j += 12 + isz
                elif cid == b"DSD ":
                    dsz = csz
                if csz <= 0:
                    break
                off += 12 + csz
            if not rate:
                pos = 0
                while True:
                    k = b.find(b"FS  ", pos)
                    if k < 0:
                        break
                    if k + 16 <= len(b):
                        r = int.from_bytes(b[k + 12:k + 16], "big")
                        if r in (2822400, 5644800, 11289600, 22579200) or 8000 <= r <= 384000:
                            rate = r
                            break
                    pos = k + 1
            if rate:
                info["rate"] = rate
            if ch:
                info["channels"] = ch
            if dsz and rate and ch:
                info["duration"] = round(dsz * 8.0 / (rate * ch), 2)

    elif b[4:8] == b"ftyp":
        info["container"] = "M4A"
        head = b[:16384]
        if b"alac" in head:
            info["codec"] = "ALAC"
        elif b"mp4a" in head or b"esds" in head:
            info["codec"] = "AAC"
        else:
            info["codec"] = "M4A"
        k = head.find(b"mvhd")
        if k >= 0 and k + 24 <= len(head):
            ver = head[k + 4]
            try:
                if ver == 0:
                    ts = int.from_bytes(head[k + 16:k + 20], "big")
                    du = int.from_bytes(head[k + 20:k + 24], "big")
                else:
                    ts = int.from_bytes(head[k + 20:k + 24], "big")
                    du = int.from_bytes(head[k + 24:k + 32], "big")
                if ts and du:
                    info["duration"] = round(du / float(ts), 2)
            except Exception:
                pass

    elif b[:3] == b"ID3" or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0):
        info["container"] = info["codec"] = "MP3"
        start = 0
        if b[:3] == b"ID3":
            try:
                start = 10 + _syncsafe(b[6:10])
            except Exception:
                start = 10
            if len(b) > 5 and (b[5] & 0x10):
                start += 10
        fr = _mp3_frame(b, start)
        if fr:
            kbps, rate, ch = fr
            info.update({"kbps": kbps or None, "rate": rate or None, "channels": ch})
            if total and kbps:
                info["duration"] = round(float(total) * 8 / (kbps * 1000.0), 1)

    elif b[:4] == b"OggS":
        info["container"] = "OGG"
        head = b[:512]
        if b"OpusHead" in head:
            info["codec"] = "Opus"
            k = b.find(b"OpusHead")
            if k >= 0 and k + 16 <= len(b):
                info["channels"] = b[k + 9] or None
                info["rate"] = int.from_bytes(b[k + 12:k + 16], "big") or None
        elif b"vorbis" in head:
            info["codec"] = "Vorbis"
            k = b.find(b"\x01vorbis")
            if k >= 0 and k + 16 <= len(b):
                info["channels"] = b[k + 11] or None
                info["rate"] = int.from_bytes(b[k + 12:k + 16], "little") or None
        elif b"FLAC" in head:
            info["container"] = info["codec"] = "FLAC"
        else:
            info["codec"] = "OGG"

    else:
        return None

    if info["duration"] is not None and info["duration"] <= 0:
        info["duration"] = None
    return info


def probe_file(path, total=None):
    try:
        with open(path, "rb") as f:
            data = f.read(262144)
    except OSError:
        return None
    if total is None:
        try:
            total = os.path.getsize(path)
        except OSError:
            total = None
    return probe_bytes(data, total)


# --------------------------------------------------------------- tag dasar (opsional)

def _vorbis_pairs(blk, k):
    pairs = []
    try:
        if k + 4 > len(blk):
            return pairs
        cnt = int.from_bytes(blk[k:k + 4], "little")
        k += 4
        for _ in range(min(cnt, 128)):
            if k + 4 > len(blk):
                break
            ln = int.from_bytes(blk[k:k + 4], "little")
            k += 4
            s = blk[k:k + ln].decode("utf-8", "replace")
            k += ln
            key, _, val = s.partition("=")
            pairs.append(((key or "").strip().upper(), (val or "").strip()))
    except Exception:
        pass
    return pairs


def tags_of(data):
    """TITLE/ARTIST/ALBUM dari Vorbis Comment (FLAC) atau ID3v2. Tidak wajib berhasil."""
    out = {}
    try:
        if data[:4] == b"fLaC":
            off = 4
            while off + 4 <= len(data):
                head = data[off]
                btype = head & 0x7F
                blen = int.from_bytes(data[off + 1:off + 4], "big")
                if btype == 4:
                    blk = data[off + 4:off + 4 + blen]
                    k = 0
                    if len(blk) >= 4:
                        k = 4 + int.from_bytes(blk[0:4], "little")
                    for key, val in _vorbis_pairs(blk, k):
                        if key in ("TITLE", "ARTIST", "ALBUM") and val:
                            out.setdefault(key.lower(), val)
                    return out
                if head >> 7:
                    break
                off += 4 + blen
        elif data[:3] == b"ID3":
            ver = data[3]
            body = data[10:10 + _syncsafe(data[6:10])]
            k = 0
            while k + 10 <= len(body):
                fid = body[k:k + 4]
                if fid == b"\x00\x00\x00\x00":
                    break
                fsz = _syncsafe(body[k + 4:k + 8]) if ver >= 4 else int.from_bytes(body[k + 4:k + 8], "big")
                raw = body[k + 10:k + 10 + fsz]
                name = {b"TIT2": "title", b"TPE1": "artist", b"TALB": "album"}.get(fid)
                if name and raw:
                    enc = raw[0]
                    txt = raw[1:]
                    if enc == 1:
                        txt = txt.decode("utf-16", "replace")
                    elif enc == 2:
                        txt = txt.decode("utf-16-be", "replace")
                    else:
                        txt = txt.decode("latin-1", "replace")
                    v = txt.strip().strip("\x00").strip()
                    if v:
                        out.setdefault(name, v)
                k += 10 + fsz
    except Exception:
        pass
    return out


# --------------------------------------------------------------- kelas & label

def rank(cls):
    return CLS.index(cls) if cls in CLS else 0


def classify(info, kbps=None):
    if info and info.get("dsd"):
        return "master"
    if info and info.get("bits") and info.get("rate"):
        if info["bits"] >= 32 or info["rate"] >= 352800:
            return "master"
        if info["bits"] >= 24:
            return "hires"
        if info.get("container") in ("FLAC", "WAV", "AIFF") or info.get("codec") == "ALAC":
            return "lossless"
    if info and info.get("codec") == "ALAC":
        return "lossless"
    if info and info.get("container") in ("FLAC", "WAV", "AIFF"):
        return "lossless"
    k = kbps if kbps is not None else (info or {}).get("kbps") or 0
    if (k or 0) >= 192:
        return "high"
    if info and info.get("codec") in ("AAC", "Opus"):
        return "high"
    return "low" if k else "high"


def fmt_of(info, fallback="Audio", kbps=None):
    """Label ringkas untuk medan `format`; NovarioN menyusun detail dari header asli."""
    if not info:
        return fallback
    if info.get("dsd"):
        return info.get("container", "DSF")
    if info.get("container") == "MP3":
        k = kbps or info.get("kbps")
        return "MP3" + (" %d kbps" % int(k) if k else "")
    if info.get("container") == "OGG":
        return info.get("codec", "OGG")
    if info.get("container") == "M4A":
        return info.get("codec", "M4A")
    return info.get("container") or fallback


def mime_of(info):
    c = (info or {}).get("container")
    return {"FLAC": "audio/flac", "WAV": "audio/wav", "AIFF": "audio/aiff",
            "DSF": "audio/x-dsd", "DFF": "audio/x-dsd", "MP3": "audio/mpeg",
            "M4A": "audio/mp4", "OGG": "audio/ogg"}.get(c, "application/octet-stream")


def kbps_of(info):
    if not info:
        return None
    k = info.get("kbps")
    if k:
        return int(k)
    try:
        if info.get("bytes") and info.get("duration"):
            return int(float(info["bytes"]) * 8 / float(info["duration"]) / 1000.0)
    except Exception:
        pass
    return None


def _tls_ctx(url):
    if str(url).lower().startswith("https") and CFG.get("insecure_tls"):
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        return c
    return None


def verify_remote(url, headers=None, timeout=4.0, ctx=None):
    """Ambil header lewat Range, baca strukturnya. Ini verifikasi objektif."""
    try:
        h = {"Range": "bytes=0-16383", "User-Agent": UA}
        h.update(headers or {})
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx or _tls_ctx(url)) as r:
            data = r.read(16384)
            ct = (r.headers.get("Content-Type") or "").lower()
            if ct.startswith("text/") or "html" in ct or "json" in ct or "xml" in ct:
                return None
            total = None
            cr = r.headers.get("Content-Range")
            if cr and "/" in cr:
                try:
                    total = int(cr.split("/")[-1].strip())
                except ValueError:
                    total = None
            info = probe_bytes(data, total)
            if info is None:
                return None
            info["verified"] = True
            info["magic"] = data[:4].decode("latin-1")
            return info
    except Exception as e:
        log("verify gagal", str(url)[:120], repr(e))
        return None


def http_json(url, headers=None, timeout=8.0, method="GET", data=None):
    # UA eksplisit wajib: beberapa API di balik Cloudflare menolak UA bawaan Python
    # dengan HTTP 403 (error code 1010).
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, method=method, data=data)
    with urllib.request.urlopen(req, timeout=timeout, context=_tls_ctx(url)) as r:
        body = r.read()
    return json.loads(body.decode("utf-8", "replace"))


def pick_rend(rends, want):
    """Rendisi terbaik pada atau di bawah kelas yang diminta."""
    if not rends:
        return None
    under = [r for r in rends if rank(r.get("class")) <= want]
    if under:
        return max(under, key=lambda r: rank(r.get("class")))
    return min(rends, key=lambda r: rank(r.get("class")))


def norm_txt(s):
    s = (s or "").lower()
    s = re.sub(r"[^0-9a-z\u00c0-\u024f ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def score_match(q, item):
    toks = norm_txt(q).split()
    hay = norm_txt(" ".join([item.get("title", ""), item.get("artist", ""), item.get("album", "")]))
    if not toks:
        return 0.0
    hit = sum(1 for t in toks if t in hay)
    return hit / float(len(toks))


def _b64(s):
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _ub64(s):
    s = s + "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode("ascii")).decode("utf-8")


# --------------------------------------------------------------------------- HTTP

DEFAULTS = {
    "port": 8080,
    # Bind default 127.0.0.1 (hanya komputer ini). Untuk dipakai HP di jaringan
    # rumah, ubah jadi "0.0.0.0" di config.json - itu keputusan sadar pengguna.
    "host": "127.0.0.1",
    "public_base": "",
    "token": "",
    "allow_query_token": True,
    "trust_forwarded_host": False,
    "ticket_minutes": 15,
    "cache_max": 300,
    "cache_ttl_minutes": 30,
    "max_tracks": 25,
    "config": "config.json",
    "http_timeout": 12,
    "insecure_tls": False,
    "lossless_first": True,
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nv-addon"
    sys_version = ""

    def log_message(self, fmt, *args):
        log("http", self.address_string(), fmt % args)

    def base(self):
        """Base URL untuk URL yang dikirim ke NovarioN.

        Host dari header TIDAK dipercaya mentah: hanya bentuk host/IP + port
        yang sah dipakai. X-Forwarded-Host hanya bila trust_forwarded_host=true
        (atau public_base diisi).
        """
        pb = (CFG.get("public_base") or "").strip()
        if pb:
            return pb.rstrip("/")
        cand = ""
        if CFG.get("trust_forwarded_host"):
            cand = (self.headers.get("X-Forwarded-Host") or "").split(",")[0]
        if not cand:
            cand = self.headers.get("Host") or ""
        cand = cand.strip()
        if not HOST_RE.match(cand):
            cand = "127.0.0.1:%d" % int(CFG.get("port", 8080))
        scheme = "https" if (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https" else "http"
        return "%s://%s" % (scheme, cand.rstrip("/"))

    # --------------------------------------------------------- token & tiket
    SENS_PREFIX = ("/stream/", "/file/", "/dav/", "/raw/", "/debug/")
    SENS_EXACT = ("/search", "/health", "/stats", "/rescan", "/reindex", "/selftest",
                  "/cache", "/qz-selftest", "/qz-verify", "/qz-signcheck",
                  "/ov-selftest", "/au-selftest")

    def _hdr_token(self):
        """Token dari header (cara utama): X-Addon-Token atau Authorization: Bearer."""
        t = (self.headers.get("X-Addon-Token") or "").strip()
        if t:
            return t
        a = (self.headers.get("Authorization") or "").strip()
        if a.lower().startswith("bearer "):
            return a[7:].strip()
        return ""

    def need_token(self, path):
        """Rute yang menuntut token bila CFG['token'] diisi."""
        if path.startswith(self.SENS_PREFIX):
            return True
        return (path.rstrip("/") or "/") in self.SENS_EXACT

    def tok_ok(self, query=None, allow_ticket=False, tid=None):
        """True bila token belum diisi, atau cocok (perbandingan waktu tetap).

        Header diutamakan; parameter query hanya untuk kompatibilitas NovarioN
        (protokol addon hanya bisa menambah parameter query) dan bisa dimatikan
        lewat allow_query_token=false. Tiket singkat dipakai untuk URL berkas.
        """
        want = (CFG.get("token") or "").strip()
        if not want:
            return True
        got = self._hdr_token()
        if not got and CFG.get("allow_query_token", True):
            got = ((query or {}).get("token") or "").strip()
        if got and hmac.compare_digest(got, want):
            return True
        if allow_ticket and tid and _ticket_ok(want, tid, (query or {}).get("k")):
            return True
        return False

    def _file_id_from_path(self, path):
        """Id pada URL berkas (/file/, /dav/, /raw/) untuk validasi tiket."""
        for pre in ("/file/", "/dav/", "/raw/"):
            if path.startswith(pre):
                return urllib.parse.unquote(path[len(pre):])
        return None


    def send_json(self, obj, code=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def err(self, code, msg):
        self.send_json({"error": msg, "addon": NAME}, code)

    def do_HEAD(self):
        self.route(head=True)

    def do_GET(self):
        self.route(head=False)

    def route(self, head=False):
        u = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(u.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        t0 = time.time()
        # Rute sensitif menuntut token bila CFG["token"] diisi (header diutamakan).
        # URL berkas boleh memakai tiket singkat (token tetap tidak pernah ke URL).
        if self.need_token(path):
            fid = self._file_id_from_path(path)
            if not self.tok_ok(query, allow_ticket=bool(fid), tid=fid):
                return self.err(401, "token/tiket salah atau belum diisi")
        try:
            if path in ("/", "/index.html"):
                self.send_json({"addon": NAME, "manifest": "/manifest.json",
                                "routes": ["/manifest.json", "/search", "/stream/{id}", "/health", "/stats"]})
            elif path == "/manifest.json":
                self.send_json(manifest())
            elif path == "/health":
                self.send_json({"ok": True, "addon": NAME, "config": CFG.get("config_path"),
                                "state": STATE, "errors": LAST_ERR[-6:],
                                "uptime_s": int(time.time() - T0)})
            elif path == "/stats":
                st = {"addon": NAME, "config": CFG.get("config_path")}
                st.update(prov_stats() or {})
                self.send_json(st)
            elif path == "/search":
                q = (query.get("q") or query.get("title") or "").strip()
                quality = query.get("quality") or "master"
                if quality not in CLS:
                    quality = "master"
                if not q:
                    return self.send_json({"tracks": [], "note": "q kosong"})
                want = rank(quality)
                tracks = prov_search(q, quality, want, query, self.base()) or []
                tracks = sorted(tracks, key=lambda t: -t.get("_score", 0))[:int(CFG.get("max_tracks", 25))]
                for t in tracks:
                    t.pop("_score", None)
                log("search", q, quality, len(tracks), "%.0fms" % ((time.time() - t0) * 1000))
                self.send_json({"tracks": tracks, "addon": NAME, "quality": quality,
                                "ms": int((time.time() - t0) * 1000)})
            elif path.startswith("/stream/"):
                tid = path[len("/stream/"):]
                quality = query.get("quality") or "master"
                if quality not in CLS:
                    quality = "master"
                want = rank(quality)
                out = prov_stream(tid, quality, want, query, self.base())
                if not out or not out.get("url"):
                    log("stream miss", tid, quality)
                    return self.err(404, "stream tidak tersedia untuk id ini")
                out.setdefault("addon", NAME)
                log("stream", tid, quality, out.get("codec"), "%.0fms" % ((time.time() - t0) * 1000))
                self.send_json(out)
            elif prov_routes(self, path, query, head):
                return
            else:
                self.err(404, "rute tidak dikenal")
        except BrokenPipeError:
            pass
        except Exception as e:
            note_err("route %s: %r" % (path, e))
            try:
                self.err(500, "kesalahan internal addon; detail ada di log server")
            except Exception:
                pass

    def serve_range(self, path, info=None, download_name=None):
        """Sajikan berkas lokal dengan Range. NovarioN memakai Range 0-4095."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return self.err(404, "berkas hilang")
        start, end = 0, size - 1
        rng = self.headers.get("Range") or ""
        partial = False
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            a, _, b2 = spec.partition("-")
            try:
                if a == "":
                    start = max(0, size - int(b2))
                else:
                    start = int(a)
                    end = int(b2) if b2 else size - 1
                end = min(end, size - 1)
                partial = True
            except ValueError:
                start, end, partial = 0, size - 1, False
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", mime_of(info))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if download_name:
            self.send_header("Content-Disposition", _cd_value(download_name))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def relay_remote(self, url, headers=None, info=None, timeout=30, ctx=None):
        """Teruskan permintaan Range ke sumber jauh."""
        try:
            h = {"User-Agent": UA}
            h.update(headers or {})
            if self.headers.get("Range"):
                h["Range"] = self.headers["Range"]
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx or _tls_ctx(url)) as r:
                code = r.status
                if code not in (200, 206):
                    return self.err(502, "sumber jauh menolak (%d)" % code)
                self.send_response(code)
                self.send_header("Content-Type", r.headers.get("Content-Type") or mime_of(info))
                self.send_header("Accept-Ranges", "bytes")
                for k in ("Content-Length", "Content-Range", "Content-Disposition"):
                    v = r.headers.get(k)
                    if v:
                        self.send_header(k, v)
                self.end_headers()
                if self.command == "HEAD":
                    return
                while True:
                    chunk = r.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as e:
            log("relay gagal", str(url)[:120], repr(e))
            try:
                self.err(502, "relay gagal; detail ada di log server")
            except Exception:
                pass


# --------------------------------------------------------------------------- manifest

MANIFEST = {}


def manifest():
    m = dict(MANIFEST)
    st = prov_stats() or {}
    if st.get("configured") is False:
        m["name"] = "%s (belum dikonfigurasi)" % m.get("name", NAME)
        m["note"] = st.get("hint", "")
    return m


def load_manifest():
    global MANIFEST
    p = os.path.join(_base_dir(), "manifest.json")
    try:
        MANIFEST = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        note_err("manifest.json tidak terbaca: %r" % e)
        MANIFEST = {"id": "nv.novarion.addon", "name": NAME, "version": "1.0.0",
                    "resources": ["search", "stream"]}


DEFAULTS.update({
    "port": 8791,
    "app_id": "",
    "app_secret": "",
    "email": "",
    "password": "",
    "password_md5": "",
    "qobuz_api": "https://www.qobuz.com/api.json/0.2",
    "qz_limit": 25,
    "qz_resolve": 12,
    "qz_verify": 2,
    "qz_timeout": 12.0,
})

_QZ = {"token": None, "uid": None, "tried": 0.0, "secret": ""}
_QZ_LOCK = threading.Lock()
_QZ_CACHE = {}


def _qz_md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _qz_sig(path, params, ts, secret):
    """Signature Qobuz API 0.2 (diperbaiki di v1.1.0).

    Aturan (dokumentasi API Qobuz + dua implementasi independen yang sejalan,
    lucida dan go-qobuz):

        md5( path_tanpa_garis_miring
             + concat(kunci+nilai, urut alfabetis,
                      TANPA app_id, user_auth_token, request_ts, request_sig)
             + timestamp + app_secret )

    request_ts/request_sig tidak boleh ikut di-hash, dan harus ditambahkan ke
    parameter SETELAH hash dihitung (lihat _qz_url/_qz_login). Versi lama
    menghash path apa adanya, ikut menghash app_id/user_auth_token, dan
    memasukkan request_ts ke parameter sebelum pemanggilan sehingga timestamp
    ter-hash dua kali.
    """
    if not secret:
        return ""
    to_hash = path.replace("/", "")
    for k in sorted(params):
        if k in ("app_id", "user_auth_token", "request_ts", "request_sig"):
            continue
        to_hash += k + str(params[k])
    return _qz_md5("%s%s%s" % (to_hash, ts, secret))


def _qz_url(path, params):
    p = dict(params or {})
    if CFG.get("app_id"):
        p["app_id"] = CFG["app_id"]
    with _QZ_LOCK:
        tok = _QZ["token"]
    if tok:
        p["user_auth_token"] = tok
    secret = CFG.get("app_secret") or ""
    if secret and path != "/user/login":
        ts = int(time.time())
        # token hash dihitung dari parameter yang benar-benar dikirim, dan
        # request_ts/request_sig baru ditambahkan setelah hash jadi.
        sig = _qz_sig(path, p, ts, secret)
        p["request_ts"] = ts
        p["request_sig"] = sig
    return CFG.get("qobuz_api", "https://www.qobuz.com/api.json/0.2").rstrip("/") + path + "?" + urllib.parse.urlencode(p)


def _qz_login():
    """Login pakai akun pengguna sendiri.

    Kredensial dikirim lewat badan POST (bukan parameter GET), token sesi hanya
    disimpan di memori server ini. Bila login bertanda tangan ditolak, addon
    mencoba sekali lagi tanpa tanda tangan (sebagian setup Qobuz menerima itu)
    dan mencatat cara mana yang berhasil di /qz-signcheck.
    """
    if not (CFG.get("app_id") and CFG.get("email") and (CFG.get("password") or CFG.get("password_md5"))):
        return None
    with _QZ_LOCK:
        if _QZ["token"] and (time.time() - _QZ["tried"]) < 1800:
            return _QZ["token"]
    pw = CFG.get("password_md5") or _qz_md5(CFG.get("password") or "")
    base = CFG.get("qobuz_api", "https://www.qobuz.com/api.json/0.2").rstrip("/")
    secret = CFG.get("app_secret") or ""
    url = base + "/user/login?" + urllib.parse.urlencode({"app_id": CFG["app_id"]})
    hdr = {"User-Agent": UA, "X-App-Id": CFG["app_id"],
           "Content-Type": "application/x-www-form-urlencoded"}
    modes = []
    if secret:
        modes.append(("signed", True))
    modes.append(("unsigned", False))
    js = None
    used = None
    last = None
    for name, sign in modes:
        body = {"username": CFG["email"], "password": pw}
        if sign:
            ts = int(time.time())
            body["request_sig"] = _qz_sig("/user/login", body, ts, secret)
            body["request_ts"] = ts
        try:
            req = urllib.request.Request(url, data=urllib.parse.urlencode(body).encode("utf-8"),
                                         headers=hdr, method="POST")
            with urllib.request.urlopen(req, timeout=float(CFG.get("qz_timeout", 12.0))) as r:
                js = json.loads(r.read().decode("utf-8", "replace"))
            used = name
            break
        except urllib.error.HTTPError as e:
            last = "HTTP %d (%s)" % (e.code, name)
            if e.code not in (401, 403):
                note_err("qobuz: login %s gagal (HTTP %d)" % (name, e.code))
                break
            note_err("qobuz: login %s ditolak (HTTP %d)" % (name, e.code))
        except Exception as e:
            last = "%s (%s)" % (repr(e), name)
            note_err("qobuz: login %s gagal: %r" % (name, e))
            break
    with _QZ_LOCK:
        _QZ["tried"] = time.time()
        _QZ["sign_mode"] = used
        _QZ["last_error"] = last
    tok = (js or {}).get("user_auth_token")
    with _QZ_LOCK:
        _QZ["token"] = tok
        _QZ["uid"] = (js or {}).get("user_id")
    if tok:
        log("qobuz: login OK (%s), user_id %s" % (used, (js or {}).get("user_id")))
    else:
        note_err("qobuz: login gagal/ tanpa user_auth_token (%s)" % last)
    return tok


def _qz_format_ids(want):
    """format_id Qobuz: 27 Hi-Res >96k · 7 Hi-Res ≤96k · 6 FLAC CD · 5 MP3 320."""
    if want >= rank("hires"):
        return [27, 7, 6]
    if want >= rank("lossless"):
        return [6, 5]
    return [5]


def _qz_verify(url):
    key = ("qz", url)
    with _QZ_LOCK:
        hit = _QZ_CACHE.get(key)
    if hit and (time.time() - hit[0]) < 600:
        return hit[1]
    info = verify_remote(url, timeout=float(CFG.get("qz_timeout", 12.0)))
    _cache_put(_QZ_CACHE, _QZ_LOCK, key, info, ttl=float(CFG.get("qz_cache_seconds", 600)))
    return info


def _qz_track(it, base, info=None, score=0.0, file_url=None):
    perf = it.get("performer") or {}
    artist = perf.get("name") or ""
    if isinstance(it.get("artist"), dict) and not artist:
        artist = it["artist"].get("name") or ""
    artist = artist or ""
    alb = it.get("album")
    alb_title = alb.get("title") if isinstance(alb, dict) else (alb or "")
    bd = it.get("maximum_bit_depth") or 0
    srate = it.get("maximum_sampling_rate") or 0
    if info:
        label = fmt_of(info, "FLAC", kbps_of(info))
        cls = classify(info, kbps_of(info))
    else:
        try:
            bd = int(bd)
            srate = int(float(srate))
        except (TypeError, ValueError):
            bd, srate = 0, 0
        label = "FLAC %s-bit%s" % (bd or 16, ("/%.1f kHz" % (srate / 1000.0)) if srate else "")
        cls = "hires" if (bd >= 24 or srate > 48000) else "lossless"
    t = {
        "id": str(it.get("id")),
        "title": it.get("title") or "Tanpa judul",
        "artist": artist,
        "album": alb_title,
        "format": label,
        "duration": it.get("duration") if isinstance(it.get("duration"), (int, float)) else -1,
        "atmos": False,
        "streamURL": file_url or "",
        "class": cls,
        "verified": bool(info),
        "source": "Qobuz (akun sendiri)",
        "hi_res": bool(it.get("hires") or it.get("hi_res")),
        "_score": score,
    }
    if info:
        for k in ("bits", "rate", "magic", "container", "codec"):
            if info.get(k) is not None:
                t[k] = info[k]
    return t


def _qz_file_url(tid, want):
    """Minta URL berkas CDN untuk satu track; coba beberapa format_id sesuai tier."""
    last = None
    for fid in _qz_format_ids(want):
        try:
            js = http_json(_qz_url("/track/getFileUrl",
                                   {"track_id": tid, "format_id": fid, "intent": "stream"}),
                           timeout=float(CFG.get("qz_timeout", 12.0)))
        except Exception as e:
            last = e
            note_err("qobuz getFileUrl format %s gagal: %r" % (fid, e))
            continue
        if not isinstance(js, dict):
            continue
        if js.get("encrypted") or (js.get("sample") and not js.get("url")):
            note_err("qobuz: track %s terenkripsi/sample (ditolak)" % tid)
            continue
        u = js.get("url")
        if not u:
            continue
        return {"url": u, "format_id": fid, "mime": js.get("mime_type"),
                "bit_depth": js.get("bit_depth"), "sampling_rate": js.get("sampling_rate")}
    if last:
        note_err("qobuz: semua format_id gagal untuk track %s" % tid)
    return None


def prov_init():
    tok = _qz_login()
    if not tok:
        log("qobuz: belum dikonfigurasi (isi app_id + email + password di config.json)")


def prov_stats():
    configured = bool(CFG.get("app_id") and CFG.get("email") and (CFG.get("password") or CFG.get("password_md5")))
    with _QZ_LOCK:
        logged = bool(_QZ["token"])
        uid = _QZ["uid"]
        c = len(_QZ_CACHE)
    return {"configured": configured, "logged_in": logged, "user_id": uid, "cache_entries": c,
            "hint": "Isi \"app_id\" + \"email\" + \"password\" (akun Qobuz berbayar milikmu) di config.json lalu restart.",
            "note": "Kredensial tidak pernah dikirim ke pihak ketiga; hanya dipakai server lokal untuk login."}


def prov_search(q, quality, want, query, base):
    if not CFG.get("app_id"):
        note_err("qobuz: app_id kosong")
        return []
    if not _qz_login():
        return []
    try:
        js = http_json(_qz_url("/catalog/search",
                               {"query": q, "type": "tracks", "limit": int(CFG.get("qz_limit", 25))}),
                       timeout=float(CFG.get("qz_timeout", 12.0)))
    except Exception as e:
        note_err("qobuz search gagal: %r" % e)
        return []
    items = (((js or {}).get("tracks") or {}).get("items")) or []
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        alb = it.get("album")
        sc = score_match(q, {"title": it.get("title") or "",
                             "artist": (it.get("performer") or {}).get("name") or "",
                             "album": alb.get("title") if isinstance(alb, dict) else ""})
        rows.append((sc, it))
    rows.sort(key=lambda t: -t[0])
    budget = int(CFG.get("qz_resolve", 12))
    jobs = [str(it.get("id")) for sc, it in rows[:budget]]

    def _one(tid):
        fu = _qz_file_url(tid, want)
        if not fu:
            return tid, None, None
        return tid, fu, None
    resolved = {}
    if jobs:
        with _cf.ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
            for tid, fu, _i in ex.map(_one, jobs):
                if fu:
                    resolved[tid] = fu
    # verifikasi header nyata untuk kandidat teratas
    vjobs = [tid for tid in jobs if tid in resolved][:int(CFG.get("qz_verify", 2))]
    if vjobs:
        with _cf.ThreadPoolExecutor(max_workers=min(3, len(vjobs))) as ex:
            for tid, info in zip(vjobs, ex.map(lambda t: _qz_verify(resolved[t]["url"]), vjobs)):
                if info:
                    resolved[tid]["info"] = info
    out = []
    for sc, it in rows:
        tid = str(it.get("id"))
        fu = resolved.get(tid)
        if not fu:
            continue
        out.append(_qz_track(it, base, fu.get("info"), sc, fu.get("url")))
    out.sort(key=lambda t: (-t["_score"], -rank(t["class"])))
    log("qobuz: %d hasil dari %d item" % (len(out), len(items)))
    return out[:int(CFG.get("max_tracks", 25))]


def prov_stream(tid, quality, want, query, base):
    if not _qz_login():
        return None
    fu = _qz_file_url(tid, want)
    if not fu:
        return None
    info = _qz_verify(fu["url"])
    if info:
        cls = classify(info, kbps_of(info))
        label = fmt_of(info, "FLAC", kbps_of(info))
    else:
        try:
            bd = int(fu.get("bit_depth") or 16)
            sr = int(float(fu.get("sampling_rate") or 44100))
        except (TypeError, ValueError):
            bd, sr = 16, 44100
        cls = "hires" if (bd >= 24 or sr > 48000) else "lossless"
        label = "FLAC %d-bit/%.1f kHz (klaim Qobuz, header belum diverifikasi)" % (bd, sr / 1000.0)
    return {"url": fu["url"], "streamURL": fu["url"], "format": label,
            "codec": (info or {}).get("codec") or "FLAC",
            "container": (info or {}).get("container") or "FLAC",
            "duration": -1, "class": cls, "verified": bool(info),
            "source": "Qobuz (akun sendiri)", "bits": (info or {}).get("bits") or fu.get("bit_depth"),
            "rate": (info or {}).get("rate"), "kbps": kbps_of(info),
            "magic": (info or {}).get("magic"), "format_id": fu.get("format_id")}


def qz_sign_vectors():
    """Vektor uji tanda tangan (dihasilkan Node.js, implementasi terpisah).

    Kalau _qz_sig menyimpang dari aturan API Qobuz, vektor ini gagal.
    """
    sec = "TESTSECRET-abc"
    v = [("/track/getFileUrl", {"track_id": "12345678", "format_id": "27", "intent": "stream"},
         1700000000, sec, "f802eebcd3ae467291581869cf0406a8"),
         ("/track/getFileUrl", {"track_id": "12345678", "format_id": "27", "intent": "stream",
          "app_id": "APPID", "user_auth_token": "TOK"}, 1700000000, sec,
          "f802eebcd3ae467291581869cf0406a8"),
         ("/user/login", {"username": "a@b.c", "password": "deadbeef", "extra": "partner"},
          1700000000, sec, "7fe3b45a3876c6fa8586f74fadedb07f"),
         ("/track/getFileUrl", {"track_id": "12345678", "format_id": "6", "intent": "stream"},
          1700000123, "X9", "1fae88313ae109e1e2321289c3c1b631")]
    rows = []
    for path, params, ts, secret, want in v:
        got = _qz_sig(path, params, ts, secret)
        rows.append({"path": path, "ts": ts, "want": want, "got": got, "ok": got == want})
    return rows


def prov_routes(h, path, query, head):
    if path == "/qz-signcheck":
        vec = qz_sign_vectors()
        sign_ok = all(r["ok"] for r in vec)
        with _QZ_LOCK:
            mode = _QZ.get("sign_mode")
            last = _QZ.get("last_error")
            has_tok = bool(_QZ.get("token"))
        live = None
        if CFG.get("app_secret") and CFG.get("app_id") and has_tok:
            # uji nyata: tanda tangan dikirim ke Qobuz; balasan membedakan
            # tanda tangan diterima vs ditolak.
            try:
                js = http_json(_qz_url("/track/getFileUrl",
                                       {"track_id": query.get("id") or "1", "format_id": 5,
                                        "intent": "stream"}),
                               headers={"User-Agent": UA, "X-App-Id": CFG.get("app_id") or ""},
                               timeout=float(CFG.get("qz_timeout", 12.0)))
                live = {"answered": True, "code": (js or {}).get("code"),
                        "message": (js or {}).get("message")}
            except urllib.error.HTTPError as e:
                live = {"answered": False, "http": e.code}
            except Exception as e:
                live = {"answered": False, "error": repr(e)}
        h.send_json({"addon": NAME, "vector_ok": sign_ok, "vectors": vec,
                     "live_sign_test": live,
                     "live_note": None if live else
                     "Belum diverifikasi dengan app_secret nyata: tanpa app_secret, "
                     "tanda tangan tidak bisa diuji ke server Qobuz.",
                     "login": {"mode": mode, "token": has_tok,
                               "config_has_secret": bool(CFG.get("app_secret")),
                               "last_error": last}})
        return True
    if path in ("/selftest", "/qz-selftest"):
        st = {"addon": NAME, "app_id_set": bool(CFG.get("app_id")), "login": bool(_qz_login())}
        if st["login"]:
            try:
                js = http_json(_qz_url("/catalog/search",
                                       {"query": query.get("q") or "piano", "type": "tracks", "limit": 3}),
                               timeout=float(CFG.get("qz_timeout", 12.0)))
                items = (((js or {}).get("tracks") or {}).get("items")) or []
                st["results"] = len(items)
                st["sample"] = [{"id": i.get("id"), "title": i.get("title"),
                                 "maximum_bit_depth": i.get("maximum_bit_depth"),
                                 "maximum_sampling_rate": i.get("maximum_sampling_rate")}
                                for i in items[:3]]
            except Exception as e:
                note_err("qobuz selftest: %r" % e)
                st["error"] = "gagal menghubungi Qobuz; detail ada di log server"
        h.send_json(st)
        return True
    if path == "/qz-verify":
        tid = query.get("id")
        if not tid or len(tid) > 40:
            h.err(400, "butuh ?id=<track_id>")
            return True
        want = query.get("quality") if query.get("quality") in CLS else "hires"
        fu = _qz_file_url(tid, rank(want))
        info = _qz_verify(fu["url"]) if fu else None
        h.send_json({"addon": NAME,
                     "file": None if not fu else {"format_id": fu.get("format_id"),
                                                  "bit_depth": fu.get("bit_depth"),
                                                  "sampling_rate": fu.get("sampling_rate"),
                                                  "url_head": (fu.get("url") or "")[:90]},
                     "probe": None if not info else
                     {"container": info.get("container"), "bits": info.get("bits"),
                      "rate": info.get("rate"), "magic": info.get("magic"),
                      "class": classify(info, kbps_of(info))}})
        return True
    return False

T0 = time.time()


def _lan_ips():
    import socket as _s
    out = []
    try:
        for info in _s.getaddrinfo(_s.gethostname(), None, _s.AF_INET):
            ip = info[4][0]
            if ip not in out and not ip.startswith("127."):
                out.append(ip)
    except Exception:
        pass
    if not out:
        out = ["127.0.0.1"]
    return out[:3]


def _parse_args():
    ap = argparse.ArgumentParser(description="Server addon NovarioN: " + NAME)
    ap.add_argument("--port", type=int, help="port HTTP (default dari config.json)")
    ap.add_argument("--host", help="alamat bind (default 127.0.0.1; pakai 0.0.0.0 untuk jaringan rumah)")
    ap.add_argument("--config", help="lokasi config.json")
    ap.add_argument("--dir", help="folder kerja addon")
    a, _ = ap.parse_known_args()
    return a


def main():
    a = _parse_args()
    if getattr(a, "dir", None):
        os.environ["NVADDON_DIR"] = a.dir
    load_cfg(getattr(a, "config", None))
    if getattr(a, "port", None):
        CFG["port"] = int(a.port)
    if getattr(a, "host", None):
        CFG["host"] = a.host
    load_manifest()
    prov_init()
    host = CFG.get("host", "127.0.0.1")
    port = int(CFG.get("port", 8080))
    log("mulai", "%s:%d" % (host, port), "| config:", CFG.get("config_path"))
    if str(host) in ("127.0.0.1", "localhost"):
        log('catatan: bind lokal. Untuk dipakai dari HP, set "host": "0.0.0.0" di config.json')
    if not (CFG.get("token") or "").strip():
        log("catatan: token kosong - siapa pun di jaringan yang sama bisa memakai addon ini")
    log("tempel di NovarioN (Pengaturan > Sumber):")
    for ip in _lan_ips():
        log("   http://%s:%d/manifest.json" % (ip, port))
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("berhenti")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
