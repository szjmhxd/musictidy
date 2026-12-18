"""musictidy CLI 单元测试（不联网；OpenList 用本地内存 mock 服务）。

运行：python -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from musictidy import cli, core, pipeline, remotemeta  # noqa: E402
from musictidy.openlist import OpenListClient, OpenListError  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
FLAC_BYTES = (FIX / "tiny.flac").read_bytes()
MP3_BYTES = (FIX / "tiny.mp3").read_bytes()


# ------------------------------------------------------------------ 工具
def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _fake_lyric(rec: dict) -> str:
    return f"[ti:{rec.get('m_title') or ''}]\n[00:00.00]测试歌词\n"


FAKE_COVER = b"\xff\xd8\xff\xe0FAKEJPEG\xff\xd9"


# ------------------------------------------------------------------ remotemeta
class RemoteMetaTest(unittest.TestCase):
    @staticmethod
    def _flac(tags: dict, duration: float = 216.8, rate: int = 44100) -> bytes:
        total = int(duration * rate)
        packed = (rate << 44) | (1 << 41) | (15 << 36) | total
        streaminfo = b"\x00" * 10 + packed.to_bytes(8, "big")
        streaminfo = streaminfo.ljust(34, b"\x00")
        comments = ["%s=%s" % (k, v) for k, v in tags.items()]
        vc = struct.pack("<I", 4) + b"test"
        vc += struct.pack("<I", len(comments))
        for c in comments:
            b = c.encode("utf-8")
            vc += struct.pack("<I", len(b)) + b
        out = b"fLaC"
        out += bytes([0x00]) + len(streaminfo).to_bytes(3, "big") + streaminfo
        out += bytes([0x84]) + len(vc).to_bytes(3, "big") + vc
        return out + b"\x00" * 100

    @staticmethod
    def _syncsafe(n: int) -> bytes:
        return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])

    def _id3(self) -> bytes:
        def frame(fid: str, text: str) -> bytes:
            body = b"\x03" + text.encode("utf-8")
            return fid.encode("latin-1") + len(body).to_bytes(4, "big") + b"\x00\x00" + body

        frames = b"".join([
            frame("TIT2", "不痛"), frame("TPE1", "张韶涵"), frame("TALB", "梦里花"),
            frame("TYER", "2007"), frame("TRCK", "2"), frame("TLEN", "245400"),
        ])
        return b"ID3\x03\x00\x00" + self._syncsafe(len(frames)) + frames

    def test_flac_partial(self):
        data = self._flac({"TITLE": "梦里花", "ARTIST": "张韶涵", "ALBUM": "梦里花",
                           "DATE": "2007-04-01", "TRACKNUMBER": "1"})
        tag, dur = remotemeta.parse_partial(data)
        self.assertEqual(tag, {"artist": "张韶涵", "title": "梦里花", "album": "梦里花",
                               "year": "2007", "track": "1"})
        self.assertAlmostEqual(dur, 216.8, places=1)

    def test_flac_truncated_needs_more(self):
        data = self._flac({"TITLE": "x"})
        self.assertIsNone(remotemeta.parse_partial(data[:20]))

    def test_id3_partial(self):
        tag, dur = remotemeta.parse_partial(self._id3())
        self.assertEqual(tag["title"], "不痛")
        self.assertEqual(tag["artist"], "张韶涵")
        self.assertEqual(tag["album"], "梦里花")
        self.assertEqual(tag["year"], "2007")
        self.assertEqual(tag["track"], "2")
        self.assertAlmostEqual(dur, 245.4, places=1)

    def test_id3_truncated_needs_more(self):
        self.assertIsNone(remotemeta.parse_partial(self._id3()[:30]))

    def test_unknown_format(self):
        self.assertEqual(remotemeta.parse_partial(b"OggS" + b"\x00" * 100), ({}, 0.0))


# ------------------------------------------------------------------ 计划构建
class PlannerTest(unittest.TestCase):
    def test_build_info_from_rel(self):
        info = core.build_info("/张韶涵/2007-梦里花/2007-梦里花/张韶涵 - 01.梦里花.flac", {}, "")
        self.assertEqual(info["artist"], "张韶涵")
        self.assertEqual(info["album_guess"], "梦里花")
        info2 = core.build_info("/张韶涵/01.flac",
                                {"artist": "张韶涵", "title": "梦里花", "album": "梦里花", "year": "2007"}, "")
        # 曲名优先信文件名（"01"），标签补空缺的专辑/年份
        self.assertEqual(info2["artist"], "张韶涵")
        self.assertEqual(info2["album_guess"], "梦里花")
        self.assertEqual(info2["year_hint"], "2007")
        info3 = core.build_info("/张韶涵/01.flac", {}, "")
        self.assertEqual(info3["album_guess"], "")

    def _rec(self, src: str, **kw) -> dict:
        base = {
            "path": src, "ext": ".flac", "name": os.path.basename(src),
            "duration": 216.0, "checked": True, "status": "已匹配",
            "artist_guess": "张韶涵", "title_guess": "01.梦里花", "album_guess": "梦里花",
            "m_title": "梦里花", "m_artist": "张韶涵", "album": "梦里花", "year": "2007",
            "track": "1", "cover": "https://example.invalid/c.jpg", "song_id": 1, "source": "netease-album",
        }
        base.update(kw)
        return base

    def test_build_ops_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "lib")
            src1 = os.path.join(root, "张韶涵", "2007-梦里花", "张韶涵 - 01.梦里花.flac")
            rec1 = self._rec(src1)
            # 同录音冗余
            rec_dup = self._rec(os.path.join(root, "备用", "副本.flac"), duration=217.5)
            # 同名不同录音 → 加 (2)
            rec2 = self._rec(os.path.join(root, "张韶涵", "2007-梦里花", "另一版.flac"),
                             duration=230.0, title_guess="live", m_title="梦里花", track="1")
            # 未识别：只有 title_guess
            rec_bad = {"path": os.path.join(root, "下载", "junk.mp3"), "ext": ".mp3",
                       "duration": 20, "title_guess": "不存在", "m_title": "",
                       "status": "无匹配", "artist_guess": "未知"}
            # 目标已被占用
            occupied = os.path.join(root, "张韶涵", "2007 - 梦里花", "03 交换.flac")
            os.makedirs(os.path.dirname(occupied), exist_ok=True)
            Path(occupied).write_bytes(b"x")
            rec_occ = self._rec(os.path.join(root, "旧", "张韶涵 - 03.交换.flac"),
                                m_title="交换", track="3", duration=239.0)
            # 已在目标位置：仍应生成标签/歌词
            inplace = os.path.join(root, "张韶涵", "2007 - 梦里花", "04 样子.flac")
            rec_inplace = self._rec(inplace, m_title="样子", track="4", duration=254.0)

            opts = {"tags": True, "move": True, "lyric": True, "cover": True, "write_tags_remote": False}
            ops = cli.build_ops([rec1, rec_dup, rec2, rec_bad, rec_occ, rec_inplace], "local", root, opts)
            kinds = [(o["kind"], o["note"]) for o in ops]

            move_ops = [o for o in ops if o["kind"] == "move"]
            self.assertTrue(any(o["note"] == "跳过：同录音冗余" for o in move_ops))
            suffixed = [o for o in move_ops if o["dst"].endswith("01 梦里花 (2).flac")]
            self.assertEqual(len(suffixed), 1, move_ops)
            self.assertIn("同名不同录音", suffixed[0]["note"])
            self.assertTrue(any(o["note"] == "跳过：未识别" for o in ops))
            self.assertTrue(any(o["kind"] == "move" and o["note"] == "跳过：目标已存在" for o in move_ops))
            # 目标被占用的记录不再有标签/歌词操作
            self.assertFalse(any(o["kind"] in ("tags", "lyric") and o["src"] == rec_occ["path"] for o in ops))
            # 已在目标位置：move 为跳过，但标签与歌词照常
            self.assertTrue(any(o["kind"] == "move" and o["note"] == "跳过：已在目标位置"
                                and o["src"] == inplace for o in ops))
            self.assertTrue(any(o["kind"] == "tags" and o["src"] == inplace for o in ops))
            self.assertTrue(any(o["kind"] == "lyric" and o["src"] == inplace for o in ops))
            # 写标签必须排在移动之前
            idx_tags = next(i for i, o in enumerate(ops) if o["kind"] == "tags" and o["src"] == src1)
            idx_move = next(i for i, o in enumerate(ops) if o["kind"] == "move" and o["src"] == src1)
            self.assertLess(idx_tags, idx_move)
            # 封面按目标专辑目录去重成一个操作；目标被占用的记录跳过后不再收封面
            covers = [o for o in ops if o["kind"] == "cover"]
            self.assertEqual(len(covers), 1, covers)
            self.assertTrue(covers[0]["dst"].endswith("/cover.jpg"))
            self.assertIn("梦里花", covers[0]["note"])
            self.assertTrue(kinds)  # 非空
            # --no-tags / --no-lyric / --no-cover
            ops2 = cli.build_ops([rec1], "local", root,
                                 {"tags": False, "move": True, "lyric": False, "cover": False, "write_tags_remote": False})
            self.assertEqual([o["kind"] for o in ops2], ["move"])

    def test_build_ops_openlist(self):
        root = "/夸克网盘/音乐"
        rec = self._rec("/夸克网盘/音乐/旧/张韶涵 - 01.梦里花.flac")
        opts = {"tags": True, "move": True, "lyric": True, "cover": True, "write_tags_remote": False}
        ops = cli.build_ops([rec], "openlist", root, opts)
        kinds = [o["kind"] for o in ops]
        self.assertNotIn("tags", kinds)  # 默认不写云端标签
        o = {x["kind"]: x for x in ops}
        self.assertEqual(o["move"]["dst"], "/夸克网盘/音乐/张韶涵/2007 - 梦里花/01 梦里花.flac")
        self.assertNotIn("\\", o["move"]["dst"])
        self.assertEqual(o["lyric"]["dst"], "/夸克网盘/音乐/张韶涵/2007 - 梦里花/01 梦里花.lrc")
        self.assertEqual(o["cover"]["dst"], "/夸克网盘/音乐/张韶涵/2007 - 梦里花/cover.jpg")
        self.assertEqual(o["cover"]["payload"]["cover"], rec["cover"])
        opts["write_tags_remote"] = True
        ops2 = cli.build_ops([self._rec("/夸克网盘/音乐/旧/张韶涵 - 01.梦里花.flac")], "openlist", root, opts)
        self.assertIn("tags", [x["kind"] for x in ops2])

    def test_openlist_path_from_windows_drive(self):
        self.assertEqual(cli.openlist_path(r"Q:\夸克网盘\音乐"), "/夸克网盘/音乐")
        self.assertEqual(cli.openlist_path("q:/夸克网盘/音乐/"), "/夸克网盘/音乐")
        self.assertEqual(cli.openlist_path("/夸克网盘/音乐"), "/夸克网盘/音乐")
        self.assertEqual(cli.openlist_path("Q:\\"), "/")

    def test_select_under(self):
        recs = [{"path": "/a/b/c.flac", "rel": "b/c.flac", "status": "已匹配"},
                {"path": "/a/d/e.flac", "rel": "d/e.flac", "status": "已匹配"},
                {"path": "/a/d/f.flac", "rel": "d/f.flac", "status": "无匹配"}]

        class A:
            under = ["d"]
            matched_only = False
        self.assertEqual([r["rel"] for r in cli._select_records(recs, A(), "openlist", "/a")],
                         ["d/e.flac", "d/f.flac"])
        A.matched_only = True
        self.assertEqual([r["rel"] for r in cli._select_records(recs, A(), "openlist", "/a")], ["d/e.flac"])


# ------------------------------------------------------------------ 本地端到端
class LocalCliE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mt-test-")
        self.root = os.path.join(self.tmp, "lib")
        self.src = os.path.join(self.root, "张韶涵", "2007-梦里花", "2007-梦里花", "张韶涵 - 01.梦里花.flac")
        os.makedirs(os.path.dirname(self.src), exist_ok=True)
        Path(self.src).write_bytes(FLAC_BYTES)
        self.state_path = os.path.join(self.tmp, "state.json")
        rec = {
            "path": self.src, "rel": "张韶涵/2007-梦里花/2007-梦里花/张韶涵 - 01.梦里花.flac",
            "name": os.path.basename(self.src), "ext": ".flac", "size": len(FLAC_BYTES),
            "duration": 0.3, "checked": True, "status": "已匹配", "target": "", "note": "",
            "artist_guess": "张韶涵", "title_guess": "01.梦里花", "album_guess": "梦里花",
            "track_hint": "", "lyric_ar": "", "hit": True, "score": 0.9,
            "album": "梦里花", "year": "2007", "track": "1", "track_num": 1, "disc": "",
            "m_title": "梦里花", "m_artist": "张韶涵", "source": "netease-album",
            "cover": "https://example.invalid/cover.jpg", "lyric": "", "song_id": 12345,
        }
        st = {"version": 1, "backend": "local", "root": self.root, "records": [rec]}
        Path(self.state_path).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        self.dst_audio = os.path.join(self.root, "张韶涵", "2007 - 梦里花", "01 梦里花.flac")
        self.dst_lrc = os.path.join(self.root, "张韶涵", "2007 - 梦里花", "01 梦里花.lrc")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apply_idempotent_undo(self):
        patches = [mock.patch.object(cli.writer, "fetch_lyric_for", side_effect=_fake_lyric),
                   mock.patch.object(cli, "_cover_bytes", return_value=FAKE_COVER)]
        with patches[0], patches[1]:
            rc, out, err = _run(["--state", self.state_path, "--log-interval", "0", "apply", "--yes"])
            self.assertEqual(rc, 0, err + out)
            self.assertIn("失败 0 条", out)
            self.assertTrue(os.path.exists(self.dst_audio))
            self.assertFalse(os.path.exists(self.src))
            # 空目录被清理
            self.assertFalse(os.path.exists(os.path.dirname(self.src)))
            self.assertTrue(os.path.exists(self.dst_lrc))
            self.assertIn("测试歌词", Path(self.dst_lrc).read_text(encoding="utf-8"))
            cover_dir = os.path.dirname(self.dst_audio)
            self.assertEqual(Path(os.path.join(cover_dir, "cover.jpg")).read_bytes(), FAKE_COVER)
            self.assertEqual(Path(os.path.join(cover_dir, "folder.jpg")).read_bytes(), FAKE_COVER)

            from mutagen.flac import FLAC
            f = FLAC(self.dst_audio)
            self.assertEqual(list(f.get("title") or []), ["梦里花"])
            self.assertEqual(list(f.get("artist") or []), ["张韶涵"])
            self.assertEqual(list(f.get("album") or []), ["梦里花"])
            self.assertEqual(list(f.get("date") or []), ["2007"])
            self.assertEqual(list(f.get("tracknumber") or []), ["1"])
            self.assertEqual(len(f.pictures), 1)
            self.assertTrue(f.get("lyrics"))

            st = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
            self.assertEqual(st["records"][0]["path"], self.dst_audio)

            # 幂等重跑：全部跳过
            rc2, out2, _ = _run(["--state", self.state_path, "--log-interval", "0", "apply", "--yes"])
            self.assertEqual(rc2, 0)
            self.assertIn("成功 0 条", out2)
            self.assertIn("跳过", out2)

            # 撤销：文件回原位、歌词封面删除、标签还原（原文件无标签）
            rc3, out3, err3 = _run(["--state", self.state_path, "--log-interval", "0", "undo", "--yes"])
            self.assertEqual(rc3, 0, err3 + out3)
            self.assertTrue(os.path.exists(self.src))
            self.assertFalse(os.path.exists(self.dst_audio))
            self.assertFalse(os.path.exists(self.dst_lrc))
            self.assertFalse(os.path.exists(os.path.join(cover_dir, "cover.jpg")))
            f2 = FLAC(self.src)
            self.assertFalse(f2.get("title"))
            self.assertFalse(f2.get("artist"))
            st2 = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
            self.assertEqual(st2["records"][0]["path"], self.src)

    def test_apply_requires_yes_when_not_tty(self):
        with mock.patch.object(sys, "stdin", io.StringIO("")):
            rc, out, err = _run(["--state", self.state_path, "apply"])
        self.assertEqual(rc, 2)
        self.assertTrue(os.path.exists(self.src))


# ------------------------------------------------------------------ OpenList mock
class _MockOpenList:
    """内存里的 OpenList：只实现 CLI 用到的 /api/fs/* 与 /p/ 下载端点。"""

    def __init__(self, token: str = "tok"):
        self.token = token
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/"}
        self.lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None
        self.base = ""

    # -- 树操作
    def _parent(self, p: str) -> str:
        return p.rsplit("/", 1)[0] or "/"

    def _add_dir(self, p: str) -> None:
        parts = [x for x in p.split("/") if x]
        cur = ""
        for part in parts:
            cur += "/" + part
            self.dirs.add(cur)

    def _children(self, d: str) -> list[dict]:
        d = "/" + d.strip("/")
        pre = "/" if d == "/" else d + "/"
        out = []
        names: set[str] = set()
        for p in list(self.dirs) + list(self.files):
            if p == "/" or not p.startswith(pre):
                continue
            rest = p[len(pre):]
            if "/" in rest or rest in names:
                continue
            names.add(rest)
            is_dir = p in self.dirs
            out.append({"name": rest, "is_dir": is_dir,
                        "size": 0 if is_dir else len(self.files.get(p, b""))})
        return sorted(out, key=lambda x: x["name"])

    def _move_one(self, src: str, dst: str) -> None:
        if src in self.dirs:
            for p in sorted(list(self.dirs), key=len, reverse=True):
                if p == src or p.startswith(src + "/"):
                    self.dirs.discard(p)
                    self.dirs.add(dst + p[len(src):])
            for p in list(self.files):
                if p.startswith(src + "/"):
                    self.files[dst + p[len(src):]] = self.files.pop(p)
        elif src in self.files:
            self.files[dst] = self.files.pop(src)

    def _remove_one(self, p: str) -> None:
        if p in self.files:
            del self.files[p]
        for d in sorted(list(self.dirs), key=len, reverse=True):
            if d == p or d.startswith(p + "/"):
                self.dirs.discard(d)
        for f in list(self.files):
            if f.startswith(p + "/"):
                del self.files[f]

    def start(self) -> str:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 静音
                pass

            def _send(self, code: int, obj: dict):
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth(self) -> bool:
                if self.headers.get("Authorization") != mock.token:
                    self._send(401, {"code": 401, "message": "unauthorized"})
                    return False
                return True

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n > 0 else b""

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if not parsed.path.startswith("/p/"):
                    self._send(404, {"code": 404})
                    return
                path = "/" + urllib.parse.unquote(parsed.path[3:]).lstrip("/")
                with mock.lock:
                    data = mock.files.get(path)
                if data is None:
                    self._send(404, {"code": 404})
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    a, _, b = rng[6:].partition("-")
                    start = int(a or 0)
                    end = int(b) if b else len(data) - 1
                    chunk = data[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                else:
                    chunk = data
                    self.send_response(200)
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

            def do_PUT(self):
                if not self._auth():
                    return
                body = self._body()
                if self.path != "/api/fs/put":
                    self._send(404, {"code": 404})
                    return
                path = urllib.parse.unquote(self.headers.get("File-Path") or "")
                with mock.lock:
                    parent = mock._parent(path)
                    if parent not in mock.dirs:
                        self._send(200, {"code": 500, "message": "parent not found"})
                        return
                    mock.files[path] = body
                self._send(200, {"code": 200, "message": "success"})

            def do_POST(self):
                if not self._auth():
                    return
                body = json.loads(self._body().decode("utf-8") or "{}")
                with mock.lock:
                    out = mock.handle(self.path, body)
                self._send(200, out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self.base

    def handle(self, route: str, body: dict) -> dict:
        if route == "/api/fs/get":
            p = body.get("path") or ""
            if p in self.files:
                return {"code": 200, "data": {"size": len(self.files[p]), "is_dir": False,
                                              "raw_url": f"{self.base}/p{urllib.parse.quote(p)}"}}
            if p in self.dirs:
                return {"code": 200, "data": {"size": 0, "is_dir": True}}
            return {"code": 500, "message": "not found"}
        if route == "/api/fs/list":
            p = "/" + (body.get("path") or "").strip("/")
            if p not in self.dirs:
                return {"code": 500, "message": "dir not found"}
            ch = self._children(p)
            return {"code": 200, "data": {"content": ch, "total": len(ch)}}
        if route == "/api/fs/mkdir":
            p = "/" + (body.get("path") or "").strip("/")
            self._add_dir(p)
            return {"code": 200, "data": None}
        if route == "/api/fs/rename":
            p = body["path"]
            new = self._parent(p) + "/" + body["name"]
            if new in self.files or new in self.dirs:
                return {"code": 500, "message": "exists"}
            self._move_one(p, new)
            return {"code": 200, "data": None}
        if route == "/api/fs/move":
            sd, dd, names = body["src_dir"], body["dst_dir"], body["names"]
            if dd not in self.dirs:
                return {"code": 500, "message": "failed to get dst dir"}
            for n in names:
                self._move_one(sd.rstrip("/") + "/" + n, dd.rstrip("/") + "/" + n)
            return {"code": 200, "data": None}
        if route == "/api/fs/remove":
            d = body["dir"] or "/"
            for n in body["names"]:
                self._remove_one((d.rstrip("/") if d != "/" else "") + "/" + n)
            return {"code": 200, "data": None}
        return {"code": 404, "message": "unknown route"}

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class OpenListMockTest(unittest.TestCase):
    def setUp(self):
        self.mock = _MockOpenList()
        self.base = self.mock.start()
        self.client = OpenListClient(self.base, token="tok")

    def tearDown(self):
        self.mock.stop()

    def test_client_operations_and_range(self):
        api = self.client
        api.ensure_dir("/云盘/音乐/旧")
        api.put("/云盘/音乐/旧/a.flac", FLAC_BYTES, verify_size=len(FLAC_BYTES), timeout=5)
        self.assertEqual(api.stat("/云盘/音乐/旧/a.flac")["size"], len(FLAC_BYTES))
        self.assertEqual(len(api.list_dir("/云盘/音乐/旧")), 1)
        # Range 只读头部即可解析 FLAC 时长与标签
        tag, dur = remotemeta.probe_remote(api, "/云盘/音乐/旧/a.flac")
        self.assertEqual(tag, {"artist": "", "title": "", "album": "", "year": "", "track": ""})
        self.assertGreater(dur, 0.2)
        self.assertLess(dur, 0.6)
        # rename / move
        api.rename("/云盘/音乐/旧/a.flac", "b.flac")
        self.assertTrue(api.exists("/云盘/音乐/旧/b.flac"))
        api.ensure_dir("/云盘/音乐/新")
        api.move("/云盘/音乐/旧", "/云盘/音乐/新", ["b.flac"])
        self.assertTrue(api.exists("/云盘/音乐/新/b.flac"))
        self.assertFalse(api.exists("/云盘/音乐/旧/b.flac"))
        # 下载整文件
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "d.flac")
            n = api.download("/云盘/音乐/新/b.flac", dest)
            self.assertEqual(n, len(FLAC_BYTES))
            self.assertEqual(Path(dest).read_bytes(), FLAC_BYTES)
        # 删除
        api.remove("/云盘/音乐/新", ["b.flac"])
        self.assertFalse(api.exists("/云盘/音乐/新/b.flac"))

    def test_bad_token_and_login(self):
        self.mock.token = "secret"
        with self.assertRaises(OpenListError):
            OpenListClient(self.base, token="wrong").list_dir("/")


class OpenListCliE2ETest(unittest.TestCase):
    def setUp(self):
        self.mock = _MockOpenList()
        self.base = self.mock.start()
        self.tmp = tempfile.mkdtemp(prefix="mt-ol-test-")
        self.state_path = os.path.join(self.tmp, "state.json")
        for name in ("张韶涵 - 01.梦里花.flac", "张韶涵 - 02.不痛.flac"):
            self.mock._add_dir("/云盘/音乐/张韶涵/2007-梦里花/2007-梦里花")
            self.mock.files["/云盘/音乐/张韶涵/2007-梦里花/2007-梦里花/" + name] = FLAC_BYTES
        # 手动写 state（识别阶段要联网，这里直接给已匹配结果）
        recs = []
        for name, title, track, dur in (("张韶涵 - 01.梦里花.flac", "梦里花", "1", 216.8),
                                        ("张韶涵 - 02.不痛.flac", "不痛", "2", 245.4)):
            p = "/云盘/音乐/张韶涵/2007-梦里花/2007-梦里花/" + name
            recs.append({
                "path": p, "rel": p[len("/云盘/音乐/"):], "name": name, "ext": ".flac",
                "size": len(FLAC_BYTES), "duration": dur, "checked": True, "status": "已匹配",
                "target": "", "note": "", "artist_guess": "张韶涵", "title_guess": name,
                "album_guess": "梦里花", "m_title": title, "m_artist": "张韶涵",
                "album": "梦里花", "year": "2007", "track": track, "track_num": int(track),
                "cover": "https://example.invalid/c.jpg", "song_id": 100 + int(track), "source": "netease-album",
            })
        st = {"version": 1, "backend": "openlist", "root": "/云盘/音乐", "records": recs}
        Path(self.state_path).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.mock.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_remote(self):
        with mock.patch.dict(os.environ, {"MUSICTIDY_OPENLIST_TOKEN": "tok"}):
            rc, out, err = _run(["--state", self.state_path, "--log-interval", "0",
                                 "scan", "/云盘/音乐", "--openlist", self.base])
        self.assertEqual(rc, 0, err)
        st = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
        self.assertEqual(st["backend"], "openlist")
        self.assertEqual(st["root"], "/云盘/音乐")
        self.assertEqual(len(st["records"]), 2)
        rels = sorted(r["rel"] for r in st["records"])
        self.assertEqual(rels, ["张韶涵/2007-梦里花/2007-梦里花/张韶涵 - 01.梦里花.flac",
                                "张韶涵/2007-梦里花/2007-梦里花/张韶涵 - 02.不痛.flac"])

    def test_apply_and_undo_remote(self):
        argv = ["--state", self.state_path, "--log-interval", "0"]
        with mock.patch.object(cli.writer, "fetch_lyric_for", side_effect=_fake_lyric), \
                mock.patch.object(cli, "_cover_bytes", return_value=FAKE_COVER), \
                mock.patch.dict(os.environ, {"MUSICTIDY_OPENLIST_TOKEN": "tok"}):
            rc, out, err = _run(argv + ["apply", "--yes", "--openlist", self.base])
            self.assertEqual(rc, 0, err + out)
            self.assertIn("失败 0 条", out)
            newdir = "/云盘/音乐/张韶涵/2007 - 梦里花"
            files = self.mock.files
            self.assertIn(newdir + "/01 梦里花.flac", files)
            self.assertIn(newdir + "/02 不痛.flac", files)
            self.assertIn("测试歌词", files[newdir + "/01 梦里花.lrc"].decode("utf-8"))
            self.assertEqual(files[newdir + "/cover.jpg"], FAKE_COVER)
            self.assertEqual(files[newdir + "/folder.jpg"], FAKE_COVER)
            # 默认不写云端标签：文件内容未变
            self.assertEqual(files[newdir + "/01 梦里花.flac"], FLAC_BYTES)
            # 旧空目录被清理
            self.assertNotIn("/云盘/音乐/张韶涵/2007-梦里花", self.mock.dirs)
            st = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
            self.assertTrue(all(r["path"].startswith(newdir) for r in st["records"]))

            # 幂等重跑：全部跳过
            rc2, out2, _ = _run(argv + ["apply", "--yes", "--openlist", self.base])
            self.assertEqual(rc2, 0)
            self.assertIn("成功 0 条", out2)

            # 撤销（默认取最近一份有成功操作的日志，跳过空跑日志）
            rc3, out3, err3 = _run(argv + ["undo", "--yes", "--openlist", self.base])
            self.assertEqual(rc3, 0, err3 + out3)
            olddir = "/云盘/音乐/张韶涵/2007-梦里花/2007-梦里花"
            self.assertIn(olddir + "/张韶涵 - 01.梦里花.flac", self.mock.files)
            self.assertIn(olddir + "/张韶涵 - 02.不痛.flac", self.mock.files)
            self.assertFalse(os.path.exists(olddir + "/01 梦里花.lrc"))
            self.assertNotIn(newdir + "/01 梦里花.lrc", self.mock.files)
            self.assertNotIn(newdir + "/cover.jpg", self.mock.files)
            self.assertNotIn(newdir + "/folder.jpg", self.mock.files)
            self.assertFalse(any(p.endswith(".flac") and p.startswith(newdir) for p in self.mock.files))
            st2 = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
            self.assertTrue(all("2007-梦里花/2007-梦里花" in r["path"] for r in st2["records"]))


if __name__ == "__main__":
    unittest.main()