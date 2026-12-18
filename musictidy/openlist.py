"""OpenList HTTP API 客户端（纯标准库，无需 requests）。

给 musictidy CLI 的 OpenList 后端用：远端扫描、改名/移动、上传歌词与封面、
读远端音频头部（Range 请求，只取标签/时长）以及下载→写标签→回传。

实测要点（OpenList v4.x + 夸克驱动）：
  * 鉴权头是裸令牌：Authorization: <token>，不能加 Bearer 前缀
  * /api/fs/rename、/api/fs/move 走网盘服务端接口，不产生流量
  * /api/fs/put 上传大文件不是立即完成，提交后要轮询确认大小
  * /api/fs/get 返回的 raw_url（/p/...）支持 Range 请求，可只取文件头部
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class OpenListError(RuntimeError):
    pass


class OpenListClient:
    def __init__(self, base_url: str, token: str = "", token_file: str = "",
                 username: str = "", password: str = "") -> None:
        self.base = (base_url or "").strip().rstrip("/")
        if not self.base:
            raise OpenListError("缺少 OpenList 地址（--openlist 或环境变量 MUSICTIDY_OPENLIST_URL）")
        self.token = (token or "").strip()
        if not self.token and token_file:
            p = token_file
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    self.token = f.read().strip()
        if not self.token and username:
            self.login(username, password)
        if not self.token:
            raise OpenListError(
                "没有可用的 OpenList 令牌：请传 --openlist-token-file / --openlist-token，"
                "或 --openlist-user + --openlist-password")
        self._dirs: set[str] = {"/"}
        self._dirs_lock = threading.Lock()
        self._scheme, self._host = self._split_host(self.base)

    @staticmethod
    def _split_host(url: str):
        u = urllib.parse.urlsplit(url)
        return u.scheme, u.netloc

    # ------------------------------------------------------------ 基础请求
    def _request(self, method: str, path: str, body=None, raw=None, headers=None,
                 timeout: int = 120) -> dict:
        req = urllib.request.Request(self.base + path, method=method)
        req.add_header("Authorization", self.token)
        req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        data = raw if raw is not None else (
            None if body is None else json.dumps(body).encode("utf-8"))
        try:
            with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                return json.loads(text)
            except ValueError as inner:
                raise OpenListError(f"HTTP {exc.code}: {text[:160]}") from inner
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OpenListError(f"连接 OpenList 失败：{exc}") from exc
        try:
            return json.loads(text)
        except ValueError as exc:
            raise OpenListError(f"OpenList 返回非 JSON：{text[:160]}") from exc

    def _call(self, method: str, path: str, body=None, **kw):
        out = self._request(method, path, body, **kw)
        if out.get("code") != 200:
            raise OpenListError(str(out.get("message") or out))
        return out.get("data")

    def login(self, username: str, password: str) -> None:
        out = self._request("POST", "/api/auth/login",
                            {"username": username, "password": password})
        token = (out.get("data") or {}).get("token") or ""
        if out.get("code") != 200 or not token:
            raise OpenListError(f"OpenList 登录失败：{out.get('message')}")
        self.token = token

    # ------------------------------------------------------------ 元数据
    def stat(self, path: str) -> dict | None:
        """文件/目录信息；不存在或出错返回 None（不抛异常）。"""
        try:
            out = self._request("POST", "/api/fs/get", {"path": path})
        except OpenListError:
            return None
        if out.get("code") != 200:
            return None
        data = out.get("data")
        return data if isinstance(data, dict) else None

    def exists(self, path: str) -> bool:
        return self.stat(path) is not None

    def list_dir(self, path: str, refresh: bool = False) -> list[dict]:
        """列出目录下全部条目（自动翻页）。目录不存在时抛 OpenListError。

        refresh=True 强制穿透驱动刷新（夸克等网盘有列表缓存，变更后可能滞后）。
        """
        out: list[dict] = []
        page = 1
        while True:
            data = self._call(
                "POST", "/api/fs/list",
                {"path": path, "page": page, "per_page": 100, "refresh": bool(refresh), "password": ""},
            ) or {}
            content = data.get("content") or []
            out.extend(content)
            total = int(data.get("total") or 0)
            if not content or len(out) >= total or page >= 500:
                break
            page += 1
        return out

    # ------------------------------------------------------------ 写操作
    def ensure_dir(self, path: str) -> None:
        path = "/" + (path or "").strip("/")
        if path == "/":
            return
        with self._dirs_lock:
            if path in self._dirs:
                return
        cur = ""
        for part in [p for p in path.split("/") if p]:
            cur += "/" + part
            with self._dirs_lock:
                if cur in self._dirs:
                    continue
            self._call("POST", "/api/fs/mkdir", {"path": cur})
            with self._dirs_lock:
                self._dirs.add(cur)

    def forget_dir(self, path: str) -> None:
        with self._dirs_lock:
            self._dirs.discard("/" + (path or "").strip("/"))

    def rename(self, path: str, new_name: str) -> None:
        self._call("POST", "/api/fs/rename", {"path": path, "name": new_name})

    def move(self, src_dir: str, dst_dir: str, names: list[str]) -> None:
        self._call("POST", "/api/fs/move",
                   {"src_dir": src_dir, "dst_dir": dst_dir, "names": names})

    def remove(self, dir_path: str, names: list[str]) -> None:
        self._call("POST", "/api/fs/remove", {"dir": dir_path, "names": names})

    def put(self, path: str, data: bytes, verify_size: int | None = None,
            timeout: float = 25.0) -> None:
        """上传/覆盖文件，并轮询到远端大小与写入内容一致。"""
        header = urllib.parse.quote(path, safe="")
        self._call(
            "PUT", "/api/fs/put", raw=data,
            headers={"File-Path": header, "Content-Length": str(len(data)),
                     "Content-Type": "application/octet-stream"},
            timeout=600,
        )
        want = int(verify_size if verify_size is not None else len(data))
        deadline = time.time() + timeout
        last = None
        last_fresh = 0.0
        while time.time() < deadline:
            st = self.stat(path)
            size = None
            if st is not None:
                try:
                    size = int(st.get("size") or 0)
                except (TypeError, ValueError):
                    size = None
            if size is None and time.time() - last_fresh >= 2.0:
                # 网盘目录缓存滞后时 fs/get 可能暂时查不到新文件，
                # 隔几秒强制刷新一次父目录列表兜底。
                last_fresh = time.time()
                size = self._fresh_size(path)
            if size is not None:
                last = size
                if size == want:
                    return
            time.sleep(0.5)
        if self._fresh_size(path) == want:
            return
        raise OpenListError(f"上传后远端文件大小未确认（期望 {want}，实际 {last}）")

    def _fresh_size(self, path: str) -> int | None:
        """强制刷新父目录，返回指定文件的最新大小；找不到返回 None。"""
        parent = path.rsplit("/", 1)[0] or "/"
        name = path.rsplit("/", 1)[-1]
        try:
            items = self.list_dir(parent, refresh=True)
        except OpenListError:
            return None
        for it in items:
            if it.get("name") == name and not it.get("is_dir"):
                try:
                    return int(it.get("size") or 0)
                except (TypeError, ValueError):
                    return None
        return None

    # ------------------------------------------------------------ 下载
    def _raw_url(self, path: str, info: dict | None = None) -> str:
        info = info if info is not None else self.stat(path)
        if not info:
            raise OpenListError(f"远端文件不存在：{path}")
        raw = info.get("raw_url") or ""
        if not raw:
            sign = info.get("sign") or ""
            raw = f"{self.base}/d{urllib.parse.quote(path)}"
            if sign:
                raw += "?sign=" + urllib.parse.quote(sign)
        # raw_url 里的中文/空格可能是未编码的，统一做一次安全编码
        return urllib.parse.quote(raw, safe=":/?&=%-_.~+!$'()*,;@")

    def _open_raw(self, path: str, length: int | None = None, info: dict | None = None):
        url = self._raw_url(path, info)
        req = urllib.request.Request(url)
        same_host = urllib.parse.urlsplit(url).netloc == self._host
        if same_host:
            req.add_header("Authorization", self.token)
        if length is not None:
            req.add_header("Range", f"bytes=0-{int(length) - 1}")
        try:
            return urllib.request.urlopen(req, timeout=120 if length is None else 60)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OpenListError(f"下载失败 {path}：{exc}") from exc

    def fetch_prefix(self, path: str, length: int, info: dict | None = None) -> bytes:
        """读取文件开头至多 length 字节（Range 请求；服务端不支持 Range 也只会读这么多）。"""
        length = max(1, int(length))
        with self._open_raw(path, length=length, info=info) as resp:
            return resp.read(length)

    def download(self, path: str, dest: str, timeout: float = 600.0) -> int:
        """下载整个文件到本地 dest，返回字节数。"""
        info = self.stat(path)
        expect = None
        if info is not None:
            try:
                expect = int(info.get("size") or 0) or None
            except (TypeError, ValueError):
                expect = None
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        tmp = dest + ".part"
        got = 0
        with self._open_raw(path, length=None, info=info) as resp, open(tmp, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
        if expect is not None and got != expect:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise OpenListError(f"下载不完整（期望 {expect}，得到 {got}）：{path}")
        os.replace(tmp, dest)
        return got