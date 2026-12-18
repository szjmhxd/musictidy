"""OpenList 远端音频头部探测（只取文件前若干 KB，不下载整首）。

用途：OpenList 后端的音乐库没法用 mutagen / ffprobe 直接读本地文件，
但 /api/fs/get 返回的 raw_url 支持 Range 请求。只抓文件头部即可解析：
  * FLAC：STREAMINFO（采样率/总采样数 → 时长）+ VORBIS_COMMENT（标签）
  * MP3 ：ID3v2（TIT2/TPE1/TALB/TDRC/TYER/TRCK/TLEN）
  * WAV ：RIFF fmt（字节率）+ data 块大小 → 时长（标签 ID3 chunk 在尾部，不取）
解析结果与 core.read_tag_info 同结构（artist/title/album/year/track），
供 core.build_info 与路径解析结果合并；拿不到的字段留空，退回按文件名识别。
"""
from __future__ import annotations

import re

FETCH_STEPS = (65536, 262144, 1048576, 4194304)


def _normalize(raw: dict) -> dict:
    """把大写原始标签映射成 core.read_tag_info 的 easy 字段。"""
    up = {str(k).upper(): str(v) for k, v in (raw or {}).items() if v is not None}

    def pick(*keys):
        for k in keys:
            v = up.get(k, "").strip()
            if v:
                return v
        return ""

    artist = pick("ALBUMARTIST", "ALBUM ARTIST", "ALBUM_ARTIST", "ARTIST")
    year = re.sub(r"[^\d]", "", pick("DATE", "YEAR", "ORIGINALDATE"))[:4]
    track_m = re.match(r"\d+", pick("TRACKNUMBER", "TRACK"))
    return {
        "artist": artist,
        "title": pick("TITLE"),
        "album": pick("ALBUM"),
        "year": year,
        "track": track_m.group(0) if track_m else "",
    }


def _parse_vorbis_comment(block: bytes) -> dict:
    out: dict = {}
    try:
        pos = 0
        vlen = int.from_bytes(block[pos:pos + 4], "little")
        pos += 4 + vlen
        cnt = int.from_bytes(block[pos:pos + 4], "little")
        pos += 4
        for _ in range(min(cnt, 500)):
            if pos + 4 > len(block):
                break
            ln = int.from_bytes(block[pos:pos + 4], "little")
            pos += 4
            if pos + ln > len(block):
                break
            s = block[pos:pos + ln].decode("utf-8", "replace")
            pos += ln
            if "=" in s:
                k, _, v = s.partition("=")
                k = k.upper()
                # 同名键（多位歌手各占一条）保留第一个非空值即可
                out.setdefault(k, v)
    except Exception:
        pass
    return out


def _parse_flac(data: bytes):
    if len(data) < 8 or data[:4] != b"fLaC":
        return ({}, 0.0)
    pos = 4
    dur = 0.0
    raw: dict = {}
    while True:
        if pos + 4 > len(data):
            return None  # 头部还没取全，需要更多数据
        hdr = data[pos]
        last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        blen = int.from_bytes(data[pos + 1:pos + 4], "big")
        pos += 4
        if pos + blen > len(data):
            return None
        block = data[pos:pos + blen]
        pos += blen
        if btype == 0 and len(block) >= 18:
            # STREAMINFO：16 字节后 8 字节打包 sample_rate(20) / channels(3) /
            # bits(5) / total_samples(36)
            x = int.from_bytes(block[10:18], "big")
            rate = (x >> 44) & 0xFFFFF
            total = x & ((1 << 36) - 1)
            if rate and total:
                dur = round(total / rate, 2)
        elif btype == 4:
            raw = _parse_vorbis_comment(block)
        if last:
            return (_normalize(raw), dur)


def _syncsafe(b: bytes) -> int:
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def _decode_id3_text(body: bytes) -> str:
    if not body:
        return ""
    enc = body[0]
    payload = body[1:]
    try:
        if enc == 0:
            s = payload.decode("latin-1")
        elif enc == 1:
            s = payload.decode("utf-16", "replace")
        elif enc == 2:
            s = payload.decode("utf-16-be", "replace")
        else:
            s = payload.decode("utf-8", "replace")
    except Exception:
        s = payload.decode("utf-8", "replace")
    return s.replace("\x00", " / ").strip(" /").strip()


def _parse_id3(data: bytes):
    """返 (tag, dur)；ID3 区还没取全返 None。非 ID3 返回 ({}, 0.0)。"""
    if len(data) < 10 or data[:3] != b"ID3":
        return ({}, 0.0)
    ver = data[3]
    flags = data[5]
    size = _syncsafe(data[6:10])
    end = 10 + size
    if end > len(data):
        return None
    pos = 10
    if flags & 0x40 and pos + 4 <= end:  # 扩展头
        if ver == 4:
            pos += _syncsafe(data[pos:pos + 4])
        else:
            pos += int.from_bytes(data[pos:pos + 4], "big") + 4
    raw: dict = {}
    mapping = {
        "TIT2": "TITLE", "TPE1": "ARTIST", "TPE2": "ALBUMARTIST",
        "TALB": "ALBUM", "TDRC": "DATE", "TYER": "YEAR", "TRCK": "TRACKNUMBER",
    }
    dur = 0.0
    while pos + 10 <= end:
        fid = data[pos:pos + 4]
        if fid == b"\x00\x00\x00\x00":
            break
        if ver == 4:
            fsize = _syncsafe(data[pos + 4:pos + 8])
        else:
            fsize = int.from_bytes(data[pos + 4:pos + 8], "big")
        pos += 10
        if fsize <= 0 or pos + fsize > end:
            break
        body = data[pos:pos + fsize]
        pos += fsize
        try:
            key = fid.decode("latin-1")
        except Exception:
            continue
        if key in mapping:
            raw[mapping[key]] = _decode_id3_text(body)
        elif key == "TLEN":
            txt = _decode_id3_text(body)
            if txt.isdigit():
                dur = round(int(txt) / 1000.0, 2)
        elif key == "TXXX":
            parts = re.split(r"[=:]", _decode_id3_text(body), maxsplit=1)
            if len(parts) == 2 and parts[0].strip().upper() in ("DATE", "YEAR"):
                raw[parts[0].strip().upper()] = parts[1]
    return (_normalize(raw), dur)


def _parse_wav(data: bytes):
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return ({}, 0.0)
    pos = 12
    byte_rate = 0
    data_size = 0
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        csize = int.from_bytes(data[pos + 4:pos + 8], "little")
        body = pos + 8
        if cid == b"fmt " and body + 12 <= len(data):
            byte_rate = int.from_bytes(data[body + 8:body + 12], "little")
        elif cid == b"data":
            data_size = csize
            break
        pos = body + csize + (csize & 1)
    dur = round(data_size / byte_rate, 2) if byte_rate and data_size else 0.0
    return ({}, dur)


def parse_partial(data: bytes):
    """返回 (tags, duration)；数据不够解析时返回 None（调用方换更长的前缀重试）。"""
    if data[:4] == b"fLaC":
        return _parse_flac(data)
    if data[:3] == b"ID3":
        return _parse_id3(data)
    if data[:4] == b"RIFF":
        return _parse_wav(data)
    return ({}, 0.0)


def probe_remote(api, path: str, size: int = 0, max_bytes: int = FETCH_STEPS[-1]):
    """通过 Range 请求读远端文件头部，返回 (tag_dict, duration)。"""
    info = None
    for n in FETCH_STEPS:
        if n > max_bytes:
            break
        try:
            if info is None:
                info = api.stat(path)
                if info is None:
                    return ({}, 0.0)
            data = api.fetch_prefix(path, n, info)
        except Exception:
            return ({}, 0.0)
        res = parse_partial(data)
        if res is not None:
            return res  # 头部已解析完整（未知格式返回空标签 + 0 时长）
    return ({}, 0.0)