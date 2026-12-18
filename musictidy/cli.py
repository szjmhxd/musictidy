"""musictidy 命令行版：状态文件驱动的 音乐库整理流水线（本地 / OpenList）。

用法（参考 media-shelf 的 CLI 设计）：

    python -m musictidy.cli --state 状态.json scan  <音乐库目录 | 云盘路径> [--openlist URL]
    python -m musictidy.cli --state 状态.json identify [--retry] [--limit N]
    python -m musictidy.cli --state 状态.json plan   [--out plan.json] [--matched-only]
    python -m musictidy.cli --state 状态.json apply  --yes [--openlist URL]
    python -m musictidy.cli --state 状态.json undo   [--log 执行日志.csv]
    python -m musictidy.cli --state 状态.json status

流程：扫描 → 联网识别 → 预览计划 → 执行（写标签 / 归档改名 / 外置歌词封面）→ 撤销。
状态文件保存扫描结果与识别元数据，可随时中断、续跑。
后端在 scan 时确定：本地目录（本地文件系统）或云盘路径（OpenList HTTP API）。

OpenList 模式下：
  * scan    通过 /api/fs/list 递归枚举云端目录
  * identify 用 Range 请求只取音频头部（标签 + 时长，FLAC/MP3/WAV），不下载整首
  * apply   移动/改名走 /api/fs/move、/api/fs/rename（服务端操作，不走流量）；
            歌词/封面上传走 /api/fs/put；加 --write-tags 才会下载音频、写标签后回传
  * undo    按执行日志反向移动 / 删除新上传的歌词与封面
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import posixpath
import re
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass

from . import core, pipeline, remotemeta, writer
from .openlist import OpenListClient, OpenListError

STATE_VERSION = 1
DEFAULT_STATE = "musictidy_state.json"
DEFAULT_LOG_INTERVAL = 5.0
OP_LABEL = {
    "move": "移动/改名",
    "tags": "写入标签",
    "lyric": "外置歌词",
    "cover": "下载封面",
    "skip": "跳过",
}
STATUS_ORDER = ["已匹配", "需人工确认", "无匹配", "识别出错", "待识别"]
RETRY_STATUSES = {"待识别", "无匹配", "需人工确认", "识别出错"}
LOG_FIELDS = ["操作", "源", "目标", "结果", "信息", "时间", "原值"]
TRANSIENT_HINTS = ("inner error", "failed to get dst dir", "object not found",
                   "illegal text", "timeout", "too many requests", "temporarily",
                   "未确认", "上传", "task")


# ------------------------------------------------------------------ 基础工具
def _log_interval(args) -> float:
    value = getattr(args, "log_interval", None)
    if value is None:
        value = os.environ.get("MUSICTIDY_LOG_INTERVAL", "")
    try:
        return max(0.0, float(value)) if value not in ("", None) else DEFAULT_LOG_INTERVAL
    except (TypeError, ValueError):
        return DEFAULT_LOG_INTERVAL


class Heartbeat:
    """每隔 interval 秒把 describe() 打到 stderr，告诉用户长任务还在跑。"""

    def __init__(self, interval: float, describe) -> None:
        self.interval = float(interval or 0)
        self.describe = describe
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        if self.interval > 0:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
        return False

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                line = self.describe()
            except Exception:  # noqa: BLE001 - 心跳线程不能把主流程搞挂
                line = None
            if line:
                print(line, file=sys.stderr, flush=True)


def _err(msg: str = "") -> None:
    print(msg, file=sys.stderr, flush=True)


def _status_counts(records: list[dict]) -> Counter:
    return Counter((r.get("status") or "待识别") for r in records)


def _print_status_counts(records: list[dict]) -> None:
    counts = _status_counts(records)
    parts = [f"{k} {counts[k]}" for k in STATUS_ORDER if counts.get(k)]
    for k, v in counts.items():
        if k not in STATUS_ORDER and v:
            parts.append(f"{k} {v}")
    print("状态：" + ("，".join(parts) if parts else "无记录"))


# ------------------------------------------------------------------ 状态文件
def save_state(path: Path, state: dict) -> None:
    state["version"] = STATE_VERSION
    state["updated"] = datetime.now().isoformat(timespec="seconds")
    path = Path(path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_state(path) -> dict:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"找不到状态文件 {p}，先运行 scan。")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SystemExit(f"状态文件损坏：{p}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise SystemExit(f"状态文件格式不对：{p}")
    data.setdefault("backend", "local")
    data.setdefault("root", "")
    return data


def _state_path(args) -> Path:
    return Path(getattr(args, "state", DEFAULT_STATE) or DEFAULT_STATE).resolve()


def _logs_dir(state_path: Path) -> Path:
    return state_path.parent / "logs"


def _new_log_path(state_path: Path) -> Path:
    d = _logs_dir(state_path)
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = d / f"执行日志_{stamp}.csv"
    n = 1
    while base.exists():
        base = d / f"执行日志_{stamp}_{n}.csv"
        n += 1
    return base


def _latest_log(state_path: Path) -> Path | None:
    """取最近一份「有成功操作」的执行日志（幂等空跑产生的全跳过日志不算）。"""
    d = _logs_dir(state_path)
    if not d.is_dir():
        return None
    files = sorted(d.glob("执行日志_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return None
    for p in files:
        try:
            if any((r.get("结果") or "") == "成功" for r in _read_log(p)):
                return p
        except Exception:  # noqa: BLE001
            continue
    return files[0]


def _write_log(log_path: Path, rows: list[dict]) -> None:
    with log_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in LOG_FIELDS})


def _read_log(log_path: Path) -> list[dict]:
    with log_path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# ------------------------------------------------------------------ OpenList 参数
def _openlist_env() -> dict:
    return {
        "openlist": os.environ.get("MUSICTIDY_OPENLIST_URL", ""),
        "openlist_token": os.environ.get("MUSICTIDY_OPENLIST_TOKEN", ""),
        "openlist_token_file": os.environ.get("MUSICTIDY_OPENLIST_TOKEN_FILE", ""),
        "openlist_user": os.environ.get("MUSICTIDY_OPENLIST_USER", ""),
        "openlist_password": os.environ.get("MUSICTIDY_OPENLIST_PASSWORD", ""),
    }


def openlist_from_args(args) -> OpenListClient:
    env = _openlist_env()
    url = getattr(args, "openlist", "") or env["openlist"]
    token = getattr(args, "openlist_token", "") or env["openlist_token"]
    token_file = getattr(args, "openlist_token_file", "") or env["openlist_token_file"]
    user = getattr(args, "openlist_user", "") or env["openlist_user"]
    password = getattr(args, "openlist_password", "") or env["openlist_password"]
    try:
        return OpenListClient(url, token=token, token_file=token_file,
                              username=user, password=password)
    except OpenListError as exc:
        raise SystemExit(f"OpenList：{exc}") from exc


# ------------------------------------------------------------------ 路径小工具
def _posix(path: str) -> str:
    return str(path or "").replace("\\", "/")


def openlist_path(raw: str) -> str:
    """把用户输入规范成 OpenList 云端绝对路径。

    支持两种写法：
    - 云端路径：``/夸克网盘/音乐``
    - Windows 盘符映射路径（如 OpenList WebDAV 挂到 Q:）：``Q:\\夸克网盘\\音乐`` → ``/夸克网盘/音乐``
    磁盘挂载根本身对应 OpenList 根目录 ``/``。
    """
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0].isalpha() and s[1] == ":" and (len(s) == 2 or s[2] in "\\/"):
        s = s[2:]
    s = _posix(s)
    s = s.strip("/")
    return "/" + s if s else "/"


def _join_root(backend: str, root: str, rel: str) -> str:
    rel = rel.strip("/")
    if backend == "openlist":
        base = "/" + str(root).strip("/")
        return (base.rstrip("/") + "/" + rel) if base != "/" else "/" + rel
    return os.path.join(root, *rel.split("/"))


def _same_path(backend: str, a: str, b: str) -> bool:
    if backend == "openlist":
        return a == b
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _rel_to_root(backend: str, root: str, path: str) -> str:
    if not path:
        return ""
    if backend == "openlist":
        base = "/" + str(root).strip("/")
        p = _posix(path)
        if base != "/" and p.lower().startswith(base.lower() + "/"):
            return p[len(base) + 1:]
        return p
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return _posix(path)


# ------------------------------------------------------------------ scan
def _scan_local(root: str, state_path: Path, interval: float) -> dict:
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise SystemExit(f"目录不存在：{root}")
    t0 = time.time()
    _err(f"开始扫描 {root} …")
    stats = {"dirs": 0, "files": 0, "cur": ""}
    records: list[dict] = []

    def describe():
        return (f"  枚举目录中：已扫 {stats['dirs']} 个目录，找到 {stats['files']} 个音频，"
                f"当前：{stats['cur']}（已用 {time.time() - t0:.0f}s）")

    with Heartbeat(interval, describe):
        for dp, _dn, fn in os.walk(root):
            stats["dirs"] += 1
            stats["cur"] = os.path.basename(dp) or dp
            for name in fn:
                ext = os.path.splitext(name)[1].lower()
                if ext not in core.AUDIO_EXT or name.startswith("._"):
                    continue
                full = os.path.join(dp, name)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                records.append({
                    "path": full, "rel": rel, "name": name, "ext": ext, "size": size,
                    "duration": 0.0, "status": "待识别", "checked": False,
                    "target": "", "note": "",
                })
                stats["files"] += 1
            if stats["dirs"] % 50 == 0:
                _err(describe())
    records.sort(key=lambda r: r["rel"].lower())
    return {"backend": "local", "root": root, "records": records}


def _scan_openlist(api: OpenListClient, root_raw: str, interval: float) -> dict:
    root = "/" + root_raw.strip("/") if root_raw.strip("/") else "/"
    t0 = time.time()
    _err(f"开始扫描 OpenList 远端目录 {root} …")
    stats = {"dirs": 0, "files": 0, "cur": ""}
    errors: list[tuple[str, str]] = []
    records: list[dict] = []
    stack = [root]

    def describe():
        return (f"  枚举目录中：已扫 {stats['dirs']} 个目录，找到 {stats['files']} 个音频，"
                f"当前：{stats['cur']}（已用 {time.time() - t0:.0f}s）")

    with Heartbeat(interval, describe):
        while stack:
            cur = stack.pop()
            stats["cur"] = posixpath.basename(cur) or cur
            try:
                items = api.list_dir(cur)
            except OpenListError as exc:
                errors.append((cur, str(exc)))
                continue
            stats["dirs"] += 1
            for it in items:
                name = str(it.get("name") or "")
                if not name:
                    continue
                p = (cur.rstrip("/") + "/" + name) if cur != "/" else "/" + name
                if it.get("is_dir"):
                    if name.startswith("."):
                        continue
                    stack.append(p)
                    continue
                ext = os.path.splitext(name)[1].lower()
                if ext not in core.AUDIO_EXT or name.startswith("._"):
                    continue
                if root == "/":
                    rel = p.lstrip("/")
                else:
                    rel = p[len(root) + 1:] if p.startswith(root + "/") else p.lstrip("/")
                records.append({
                    "path": p, "rel": rel, "name": name, "ext": ext,
                    "size": int(it.get("size") or 0), "duration": 0.0,
                    "status": "待识别", "checked": False, "target": "", "note": "",
                })
                stats["files"] += 1
            if stats["dirs"] % 20 == 0:
                _err(describe())
    records.sort(key=lambda r: r["rel"].lower())
    if errors:
        _err(f"  有 {len(errors)} 个目录读取失败（已跳过），例如：{errors[0][0]}：{errors[0][1][:80]}")
    return {"backend": "openlist", "root": root, "records": records}


def cmd_scan(args) -> int:
    root_raw = (getattr(args, "root", "") or "").strip()
    if not root_raw:
        _err("请提供要扫描的目录")
        return 2
    state_path = _state_path(args)
    interval = _log_interval(args)
    if args.openlist or (not os.path.isdir(root_raw) and root_raw.startswith("/") and _openlist_env()["openlist"]):
        if not root_raw.startswith("/") and not (
            len(root_raw) >= 2 and root_raw[0].isalpha() and root_raw[1] == ":" and
            (len(root_raw) == 2 or root_raw[2] in "\\/")
        ):
            _err("OpenList 远端路径必须以 / 开头（或写 WebDAV 盘符路径，如 Q:\\夸克网盘\\音乐）")
            return 2
        api = openlist_from_args(args)
        state = _scan_openlist(api, openlist_path(root_raw), interval)
    else:
        state = _scan_local(root_raw, state_path, interval)
    save_state(state_path, state)
    records = state["records"]
    exts = Counter(r["ext"] for r in records)
    ext_txt = "，".join(f"{k} {v}" for k, v in exts.most_common())
    print(f"扫描完成：{len(records)} 个音频文件 → {state_path}")
    if ext_txt:
        print(f"格式分布：{ext_txt}")
    print(f"根目录（{state['backend']}）：{state['root']}")
    return 0


# ------------------------------------------------------------------ identify
def _classify_status(res: dict) -> str:
    if res.get("track"):
        return "需人工确认" if res.get("conflict") else "已匹配"
    if res.get("m_title"):
        return "需人工确认"
    err = str(res.get("err") or "")
    if err.startswith("低置信") and res.get("suggest"):
        return "需人工确认"
    if err and not any(k in err for k in ("无搜索", "低置信", "曲名为空")):
        return "识别出错"
    return "无匹配"


def _prepare_records(chunk: list[dict], backend: str, api: OpenListClient | None,
                     no_probe: bool, workers: int) -> list[dict]:
    """把状态记录转成 pipeline.match_files 的输入行（带 info / dur）。"""
    def one(rec: dict) -> dict:
        rel = "/" + str(rec.get("rel") or rec.get("name") or "").lstrip("/")
        if backend == "openlist":
            tag, dur = {}, 0.0
            if not no_probe and api is not None:
                try:
                    tag, dur = remotemeta.probe_remote(api, rec["path"], int(rec.get("size") or 0))
                except Exception:  # noqa: BLE001 - 远端读不到标签不影响按路径识别
                    tag, dur = {}, 0.0
            info = core.build_info(rel, tag, "")
            return {"path": rec["path"], "ext": rec["ext"], "info": info, "dur": dur}
        # 本地
        path = rec["path"]
        try:
            info = core.info_with_tags(path, rel_path=rel)
        except Exception:  # noqa: BLE001
            info = core.build_info(rel, {}, "")
        dur = 0.0
        if not no_probe:
            try:
                dur = core.probe_duration(path)
            except Exception:  # noqa: BLE001
                dur = 0.0
            if not dur:
                # ffprobe 不在默认路径（FFMPEG 配置）时退回 mutagen 读时长
                try:
                    from mutagen import File as MFile
                    mf = MFile(path)
                    if mf is not None and getattr(mf, "info", None) is not None:
                        dur = float(getattr(mf.info, "length", 0) or 0)
                except Exception:  # noqa: BLE001
                    dur = 0.0
        return {"path": path, "ext": rec["ext"], "info": info, "dur": dur}

    if len(chunk) == 1:
        return [one(chunk[0])]
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 16))) as ex:
        return list(ex.map(one, chunk))


def cmd_identify(args) -> int:
    state_path = _state_path(args)
    state = load_state(state_path)
    backend = state.get("backend", "local")
    records = state["records"]
    interval = _log_interval(args)

    if args.retry:
        pending = [r for r in records if not r.get("checked") or (r.get("status") or "待识别") in RETRY_STATUSES]
    else:
        pending = [r for r in records if not r.get("checked") and (r.get("status") or "待识别") == "待识别"]
    if args.limit and args.limit > 0:
        pending = pending[: args.limit]
    total_all = len(records)
    planned = len(pending)
    if planned == 0:
        print("没有需要识别的记录（加 --retry 可重试 无匹配 / 需人工确认 / 识别出错 项）")
        _print_status_counts(records)
        return 0

    api = openlist_from_args(args) if backend == "openlist" and not args.no_probe else None
    chunk_size = max(1, int(args.chunk or 200))
    t0 = time.time()
    _err(f"开始识别（{total_all} 条中待识别 {planned} 条，并发 {args.workers}，分块 {chunk_size}）…")
    stats = {"done": 0, "status": "", "name": ""}
    done = 0

    try:
        with Heartbeat(
            interval,
            lambda: (f"  识别中 {stats['done']}/{planned}，最近：{stats['status'] or '请求中'} "
                     f"{stats['name']}（已用 {time.time() - t0:.0f}s）"),
        ):
            for start in range(0, planned, chunk_size):
                chunk = pending[start:start + chunk_size]
                rows = _prepare_records(chunk, backend, api, args.no_probe, args.workers)
                results = pipeline.match_files(rows, workers=args.workers, log=_err)
                for rec, res in zip(chunk, results):
                    for k, v in res.items():
                        if k in ("path", "ext"):
                            continue
                        rec[k] = v
                    rec["checked"] = True
                    rec["status"] = _classify_status(res)
                    rec["note"] = ""
                    if not rec.get("duration"):
                        rec["duration"] = round(float(res.get("duration") or 0), 1)
                    done += 1
                    stats["done"] = done
                    stats["status"] = rec["status"]
                    stats["name"] = rec.get("name") or ""
                    if interval <= 0 and (done % 20 == 0 or done == planned):
                        _err(f"  识别中 {done}/{planned}，最近：{rec['status']} {rec['name']}")
                save_state(state_path, state)
                if done % 20 != 0 and done != planned:
                    _err(f"  识别中 {done}/{planned}，最近：{stats['status']} {stats['name']}")
    finally:
        save_state(state_path, state)
    counts = _status_counts(records)
    print("识别完成：" + "，".join(f"{k} {counts[k]}" for k in STATUS_ORDER if counts.get(k))
          + f"（共 {len(records)} 条，本轮 {planned} 条，用时 {time.time() - t0:.1f}s）")
    return 0


# ------------------------------------------------------------------ 计划
def _select_records(records: list[dict], args, backend: str, root: str) -> list[dict]:
    picked = records
    unders = getattr(args, "under", None) or []
    if unders:
        prefixes: list[str] = []
        for u in unders:
            raw = _posix(u).strip()
            if not raw:
                continue
            if backend == "openlist":
                if raw.startswith("/"):
                    prefixes.append(raw.rstrip("/"))
                else:
                    prefixes.append((root.rstrip("/") + "/" + raw.strip("/")))
            else:
                p = raw if os.path.isabs(raw) else os.path.join(root, raw.replace("/", os.sep))
                prefixes.append(_posix(os.path.abspath(p)).rstrip("/"))
        fold = (lambda s: s.lower()) if backend == "local" else (lambda s: s)
        pre = [fold(p) for p in prefixes]

        def under(rec: dict) -> bool:
            rp = fold(_posix(rec.get("path") or ""))
            for p in pre:
                if rp == p or rp.startswith(p + "/"):
                    return True
            return False
        picked = [r for r in picked if under(r)]
    if getattr(args, "matched_only", False):
        picked = [r for r in picked if r.get("status") == "已匹配"]
    return picked


def _plan_options(args) -> dict:
    return {
        "tags": not getattr(args, "no_tags", False),
        "move": not getattr(args, "no_move", False),
        "lyric": not getattr(args, "no_lyric", False),
        "cover": not getattr(args, "no_cover", False),
        "write_tags_remote": bool(getattr(args, "write_tags", False)),
    }


def _tags_note(rec: dict, opts: dict) -> str:
    artist = rec.get("m_artist") or rec.get("artist_guess") or ""
    title = rec.get("m_title") or rec.get("title_guess") or ""
    parts = [f"{artist} - {title}".strip(" -"), rec.get("album") or "",
             str(rec.get("year") or ""), f"#{rec['track']}" if rec.get("track") else ""]
    note = "写入标签：" + " / ".join(p for p in parts if p)
    extras = []
    if opts.get("cover") and rec.get("cover"):
        extras.append("封面")
    if opts.get("lyric") and (rec.get("songmid") or rec.get("song_id")):
        extras.append("歌词")
    if extras:
        note += "（含" + "、".join(extras) + "）"
    if rec.get("conflict"):
        note += f" [曲序冲突：{rec['conflict']}]"
    return note


def build_ops(records: list[dict], backend: str, root: str, opts: dict) -> list[dict]:
    """从识别结果生成操作清单（纯计算，不改文件、不联网；本地仅做 os.path.exists 检查）。

    op: {kind, src, dst, note, owner, payload}
      kind: move / tags / lyric / cover / skip
      跳过类 move 的 note 以「跳过：」开头（与 media-shelf 计划分类习惯一致）
    """
    ops: list[dict] = []
    by_target: dict[str, dict] = {}
    albums: dict[str, dict] = {}

    for rec in records:
        src = rec["path"]
        rec["target"] = ""
        # 只有真正认出来的（专辑定位到曲目 / 单曲搜到）才参与整理；
        # 只有 title_guess 的（低置信建议、未识别）一律跳过，避免把垃圾文件归档。
        if not (rec.get("m_title") or rec.get("track")):
            ops.append({"kind": "skip", "src": src, "dst": "", "note": "跳过：未识别",
                        "owner": src, "payload": {}})
            continue
        artist = pipeline.lead_artist(rec)
        album = pipeline.sanitize(rec.get("album") or rec.get("album_guess") or "未收录")
        year = str(rec.get("year") or "").strip()
        album_dir = f"{year} - {album}" if year and year != "0" else album
        title = pipeline.sanitize(rec.get("m_title") or rec.get("title_guess"))
        track = str(rec.get("track") or "").strip()
        stem = f"{int(track):02d} {title}" if track.isdigit() and int(track) > 0 else title
        ext = rec.get("ext") or os.path.splitext(src)[1]
        rel = f"{artist}/{album_dir}/{stem}{ext}"
        dst = _join_root(backend, root, rel)
        key = dst.lower()
        note = ""
        skip_note = ""
        if key in by_target:
            prev = by_target[key]
            same = abs((prev.get("duration") or 0) - (rec.get("duration") or 0)) <= 3.0
            if same:
                ops.append({"kind": "move", "src": src, "dst": dst,
                            "note": "跳过：同录音冗余", "owner": src, "payload": {}})
                continue
            stem2 = stem + " (2)"
            rel = f"{artist}/{album_dir}/{stem2}{ext}"
            dst = _join_root(backend, root, rel)
            note = "同名不同录音，加 (2)"
        by_target[dst.lower()] = rec
        rec["target"] = dst

        # 先确定移动/改名（跳过的情况要在这里早退，不再为它写标签等）
        move_op = None
        if opts["move"]:
            if _same_path(backend, src, dst):
                move_op = {"kind": "move", "src": src, "dst": dst,
                           "note": "跳过：已在目标位置", "owner": src, "payload": {}}
            elif backend == "local" and os.path.exists(dst):
                ops.append({"kind": "move", "src": src, "dst": dst,
                            "note": "跳过：目标已存在", "owner": src, "payload": {}})
                rec["target"] = ""
                continue  # 目标被别的文件占了，不再为它写标签/歌词/封面
            else:
                move_op = {"kind": "move", "src": src, "dst": dst, "note": note,
                           "owner": src, "payload": {}}

        # 写标签必须先于移动：标签/封面/歌词要写进当前路径的音频文件，
        # 移动完成后再按原路径找就找不到了。
        # 本地默认写；OpenList 默认不传音频，需显式 --write-tags。
        if opts["tags"] and rec.get("track") and (backend == "local" or opts["write_tags_remote"]):
            ops.append({"kind": "tags", "src": src, "dst": src,
                        "note": _tags_note(rec, opts), "owner": src, "payload": {}})
        if move_op:
            ops.append(move_op)
        # 外置歌词：目标音频同名 .lrc（移动之后的位置）
        if opts["lyric"] and rec.get("track") and (rec.get("songmid") or rec.get("song_id")):
            if backend == "openlist":
                lrc = posixpath.splitext(dst)[0] + ".lrc"
            else:
                lrc = os.path.splitext(dst)[0] + ".lrc"
            ops.append({"kind": "lyric", "src": src, "dst": lrc, "note": "外置歌词",
                        "owner": src, "payload": {}})
        # 专辑封面：同一目标专辑目录只下一次
        if opts["cover"] and rec.get("cover") and rec.get("track"):
            album_key = posixpath.dirname(_posix(dst)) if backend == "openlist" else os.path.dirname(dst)
            if album_key and album_key not in albums:
                albums[album_key] = {"cover": rec["cover"], "src": src, "album": album}

    for album_key, info in albums.items():
        cover_dst = (album_key.rstrip("/") if backend == "openlist" else album_key.rstrip("\\/")) + "/cover.jpg"
        ops.append({"kind": "cover", "src": info["src"], "dst": cover_dst,
                    "note": f"封面 cover.jpg + folder.jpg（{info['album']}）",
                    "owner": album_key, "payload": {"cover": info["cover"]}})
    return ops


def _is_skipped_op(op: dict) -> bool:
    return op.get("kind") == "skip" or str(op.get("note") or "").startswith("跳过：")


def _summarize_ops(ops: list[dict]) -> dict:
    counts = Counter()
    for op in ops:
        if _is_skipped_op(op):
            counts["skip"] += 1
        else:
            counts[op.get("kind") or "other"] += 1
    return counts


def _op_counts_line(ops: list[dict]) -> str:
    counts = _summarize_ops(ops)
    return "，".join(f"{OP_LABEL.get(k, k)} {counts[k]}" for k in ("move", "tags", "lyric", "cover", "skip") if counts.get(k))


def cmd_plan(args) -> int:
    state_path = _state_path(args)
    state = load_state(state_path)
    backend = state.get("backend", "local")
    root = state.get("root", "")
    selected = _select_records(state["records"], args, backend, root)
    if len(selected) != len(state["records"]):
        _err(f"过滤：{len(selected)}/{len(state['records'])} 条记录参与本次计划")
    _err("正在生成计划…")
    opts = _plan_options(args)
    ops = build_ops(selected, backend, root, opts)
    save_state(state_path, state)

    counts = _summarize_ops(ops)
    print(f"生成计划 {len(ops)} 条：{_op_counts_line(ops)}")
    if backend == "openlist" and opts["tags"] and not opts["write_tags_remote"]:
        print("提示：OpenList 后端默认不写云端标签（避免下载整首再回传）；需要时加 --write-tags。")
    moves = [op for op in ops if op["kind"] == "move" and not _is_skipped_op(op)]
    skipped = [op for op in ops if _is_skipped_op(op)]
    preview = moves if args.all else moves[: args.head]
    if preview:
        print(f"\n移动/改名预览（{len(preview)}/{len(moves)}）：")
        for op in preview:
            print(f"  {_rel_to_root(backend, root, op['src'])}")
            print(f"    → {_rel_to_root(backend, root, op['dst'])}"
                  + (f"   [{op['note']}]" if op.get("note") else ""))
    tags_ops = [op for op in ops if op["kind"] == "tags"]
    if tags_ops and (args.all or len(tags_ops) <= 10):
        print(f"\n写入标签预览（{len(tags_ops)}）：")
        for op in tags_ops[: args.head]:
            print(f"  {_rel_to_root(backend, root, op['src'])}：{op['note']}")
    for op in skipped[:10]:
        prefix = "跳过" if op["kind"] != "move" else "跳过"
        print(f"  {prefix}：{_rel_to_root(backend, root, op['src'])}：{op['note'].replace('跳过：', '')}")
    print("\n源记录状态：")
    _print_status_counts(selected)

    if args.out:
        out = Path(args.out)
        out.write_text(json.dumps({"backend": backend, "root": root,
                                   "ops": ops}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n计划已写入 {out}")
    return 0


# ------------------------------------------------------------------ 标签辅助
SNAP_FIELDS = ("title", "artist", "album", "date", "tracknumber", "discnumber")


def _snapshot_tags(path: str) -> dict | None:
    """写标签前记录原始六项（用于撤销时尽力还原）。

    读不了文件返回 None（无法保证还原，日志里留空）；能读但原本没有标签返回 {}。
    """
    try:
        from mutagen import File as MFile
        f = MFile(path, easy=True)
        if f is None:
            return None
        t = f.tags or {}
        out = {}
        for k in SNAP_FIELDS:
            try:
                v = t.get(k)
                if v:
                    out[k] = str(v[0] if isinstance(v, (list, tuple)) else v)
            except Exception:  # noqa: BLE001
                continue
        return out
    except Exception:  # noqa: BLE001
        return None


def _restore_tags(path: str, orig: dict) -> bool:
    try:
        from mutagen import File as MFile
        f = MFile(path, easy=True)
        if f is None:
            return False
        if f.tags is None:
            f.add_tags()
        for k in SNAP_FIELDS:
            try:
                if orig.get(k):
                    f[k] = orig[k]
                elif k in f:
                    del f[k]
            except Exception:  # noqa: BLE001
                continue
        f.save()
        return True
    except Exception:  # noqa: BLE001
        return False


def _cover_bytes(cover_url: str) -> bytes:
    if not cover_url:
        return b""
    cp = writer.cover_path_for(cover_url)
    if not writer.download(cover_url, cp):
        return b""
    for _ in range(3):
        try:
            with open(cp, "rb") as f:
                return f.read()
        except OSError:
            time.sleep(0.3)
    return b""


def _makedirs_for(path: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)


# ------------------------------------------------------------------ 本地执行
def _execute_local(ops: list[dict], rec_by_path: dict, opts: dict,
                   progress, log_path: Path) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    failures: list[tuple[dict, str]] = []

    def log(op, result, message, orig=""):
        row = {"操作": OP_LABEL.get(op["kind"], op["kind"]), "源": op["src"],
               "目标": op["dst"], "结果": result, "信息": message,
               "时间": datetime.now().isoformat(timespec="seconds"),
               "原值": json.dumps(orig, ensure_ascii=False) if isinstance(orig, dict) else (orig or "")}
        rows.append(row)
        if result == "失败":
            failures.append((op, message))

    for idx, op in enumerate(ops, start=1):
        progress(idx, len(ops), op)
        kind = op["kind"]
        src, dst = op["src"], op["dst"]
        rec = rec_by_path.get(op.get("owner") or src)
        try:
            if kind == "move":
                if _same_path("local", src, dst):
                    log(op, "跳过", "已在目标位置")
                elif os.path.exists(dst):
                    log(op, "跳过", "目标已存在")
                elif not os.path.exists(src):
                    log(op, "失败", "源文件不存在")
                else:
                    _makedirs_for(dst)
                    os.replace(src, dst)
                    log(op, "成功", "已移动/改名")
            elif kind == "tags":
                if not rec:
                    log(op, "失败", "缺少识别记录")
                elif not os.path.exists(src):
                    log(op, "失败", "源文件不存在")
                else:
                    want_cover = bool(opts.get("cover") and rec.get("cover"))
                    want_lyric = bool(opts.get("lyric") and (rec.get("songmid") or rec.get("song_id")))
                    try:
                        already = writer.tags_already_ok(src, rec, want_cover, want_lyric)
                    except Exception:  # noqa: BLE001
                        already = False
                    if already:
                        log(op, "跳过", "标签已达标")
                    else:
                        orig = _snapshot_tags(src)
                        cov = _cover_bytes(rec.get("cover") or "") if want_cover else b""
                        lyr = writer.fetch_lyric_for(rec) if want_lyric else ""
                        msg = writer.write_tags(src, rec, cov, lyr)
                        if msg:
                            log(op, "失败", msg)
                        else:
                            log(op, "成功", f"已写入（封面={'有' if cov else '无'}，歌词={'有' if lyr else '无'}）", orig)
            elif kind == "lyric":
                if os.path.exists(dst):
                    log(op, "跳过", "歌词已存在")
                elif not rec:
                    log(op, "失败", "缺少识别记录")
                else:
                    txt = writer.fetch_lyric_for(rec)
                    if not txt:
                        log(op, "跳过", "无歌词")
                    else:
                        _makedirs_for(dst)
                        with open(dst, "w", encoding="utf-8") as f:
                            f.write(txt.rstrip("\n") + "\n")
                        log(op, "成功", f"已写入 {len(txt)} 字")
            elif kind == "cover":
                cover_url = (op.get("payload") or {}).get("cover") or ""
                d = os.path.dirname(dst)
                c1, c2 = os.path.join(d, "cover.jpg"), os.path.join(d, "folder.jpg")
                if os.path.exists(c1) or os.path.exists(c2):
                    log(op, "跳过", "封面已存在")
                else:
                    data = _cover_bytes(cover_url)
                    if not data:
                        log(op, "失败", "封面下载失败")
                    else:
                        os.makedirs(d, exist_ok=True)
                        with open(c1, "wb") as f:
                            f.write(data)
                        with open(c2, "wb") as f:
                            f.write(data)
                        log(op, "成功", f"已写入 cover.jpg + folder.jpg（{len(data)} 字节）")
            else:
                log(op, "跳过", "未知操作")
        except Exception as exc:  # noqa: BLE001 - 单条失败不打断整批
            log(op, "失败", f"{type(exc).__name__}: {exc}"[:200])
    _write_log(log_path, rows)
    return rows, failures


# ------------------------------------------------------------------ OpenList 执行
def _is_transient(msg: str) -> bool:
    low = str(msg).lower()
    return any(k in low for k in TRANSIENT_HINTS)


def _with_retry(fn, op, api: OpenListClient, attempts: int = 3):
    last = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < attempts and _is_transient(str(exc)):
                if op.get("kind") == "move" and op.get("dst"):
                    try:
                        api.forget_dir(posixpath.dirname(op["dst"]))
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(1.2 * attempt)
                continue
            break
    raise last  # type: ignore[misc]


def _execute_openlist(ops: list[dict], api: OpenListClient, rec_by_path: dict,
                      opts: dict, progress, log_path: Path) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    failures: list[tuple[dict, str]] = []
    tmpdir = tempfile.mkdtemp(prefix="musictidy-cli-")

    def log(op, result, message, orig=""):
        row = {"操作": OP_LABEL.get(op["kind"], op["kind"]), "源": op["src"],
               "目标": op["dst"], "结果": result, "信息": message,
               "时间": datetime.now().isoformat(timespec="seconds"),
               "原值": json.dumps(orig, ensure_ascii=False) if isinstance(orig, dict) else (orig or "")}
        rows.append(row)
        if result == "失败":
            failures.append((op, message))

    try:
        for idx, op in enumerate(ops, start=1):
            progress(idx, len(ops), op)
            kind = op["kind"]
            src, dst = op["src"], op["dst"]
            rec = rec_by_path.get(op.get("owner") or src)
            try:
                if kind == "move":
                    def do_move():
                        if _same_path("openlist", src, dst):
                            return "跳过", "已在目标位置"
                        if api.exists(dst):
                            return "跳过", "目标已存在"
                        src_dir, src_name = posixpath.split(src)
                        dst_dir, dst_name = posixpath.split(dst)
                        api.ensure_dir(dst_dir or "/")
                        if src_dir == dst_dir:
                            api.rename(src, dst_name)
                        elif src_name == dst_name:
                            api.move(src_dir, dst_dir, [src_name])
                        else:
                            api.rename(src, dst_name)
                            try:
                                api.move(src_dir, dst_dir, [dst_name])
                            except Exception:
                                try:  # 移动失败把名字改回去，保持与日志一致
                                    api.rename(posixpath.join(src_dir, dst_name), src_name)
                                except Exception:  # noqa: BLE001
                                    pass
                                raise
                        return "成功", "已移动/改名" + (f"（{op['note']}）" if op.get("note") else "")
                    result, msg = _with_retry(do_move, op, api)
                    log(op, result, msg)
                elif kind == "tags":
                    if not rec:
                        log(op, "失败", "缺少识别记录")
                    else:
                        def do_tags():
                            ext = rec.get("ext") or os.path.splitext(src)[1] or ".bin"
                            local = os.path.join(tmpdir, f"tag_{idx}{ext}")
                            api.download(src, local)
                            orig = _snapshot_tags(local)
                            want_cover = bool(opts.get("cover") and rec.get("cover"))
                            want_lyric = bool(opts.get("lyric") and (rec.get("songmid") or rec.get("song_id")))
                            cov = _cover_bytes(rec.get("cover") or "") if want_cover else b""
                            lyr = writer.fetch_lyric_for(rec) if want_lyric else ""
                            err = writer.write_tags(local, rec, cov, lyr)
                            if err:
                                raise RuntimeError(f"写标签失败：{err}")
                            with open(local, "rb") as f:
                                data = f.read()
                            api.put(src, data, verify_size=len(data), timeout=180)
                            try:
                                os.remove(local)
                            except OSError:
                                pass
                            return orig
                        orig = _with_retry(do_tags, op, api, attempts=2)
                        log(op, "成功", "已下载→写标签→回传（原字段已记录，云端文件不可自动还原）", orig)
                elif kind == "lyric":
                    if api.exists(dst):
                        log(op, "跳过", "歌词已存在")
                    elif not rec:
                        log(op, "失败", "缺少识别记录")
                    else:
                        def do_lyric():
                            txt = writer.fetch_lyric_for(rec)
                            if not txt:
                                return "跳过", "无歌词"
                            api.ensure_dir(posixpath.dirname(dst) or "/")
                            api.put(dst, (txt.rstrip("\n") + "\n").encode("utf-8"))
                            return "成功", f"已写入 {len(txt)} 字"
                        result, msg = _with_retry(do_lyric, op, api)
                        log(op, result, msg)
                elif kind == "cover":
                    cover_url = (op.get("payload") or {}).get("cover") or ""
                    d = posixpath.dirname(dst)
                    c1, c2 = posixpath.join(d, "cover.jpg"), posixpath.join(d, "folder.jpg")
                    if api.exists(c1) or api.exists(c2):
                        log(op, "跳过", "封面已存在")
                    else:
                        data = _cover_bytes(cover_url)
                        if not data:
                            log(op, "失败", "封面下载失败")
                        else:
                            def do_cover():
                                api.ensure_dir(d or "/")
                                api.put(c1, data)
                                api.put(c2, data)
                                return "成功", f"已上传 cover.jpg + folder.jpg（{len(data)} 字节）"
                            result, msg = _with_retry(do_cover, op, api)
                            log(op, result, msg)
                else:
                    log(op, "跳过", "未知操作")
            except Exception as exc:  # noqa: BLE001 - 单条失败不打断整批
                log(op, "失败", f"{type(exc).__name__}: {exc}"[:200])
    finally:
        try:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
        except OSError:
            pass
    _write_log(log_path, rows)
    return rows, failures


# ------------------------------------------------------------------ 清空目录
def _clean_empty_local(root: str) -> tuple[int, int]:
    removed = bad = 0
    root_abs = os.path.abspath(root)
    for dp, _dn, _fn in os.walk(root_abs, topdown=False):
        if os.path.abspath(dp) == root_abs:
            continue
        try:
            if not os.listdir(dp):
                os.rmdir(dp)
                removed += 1
        except OSError:
            bad += 1
    return removed, bad


def _clean_empty_openlist(api: OpenListClient, root: str) -> tuple[list[str], list[tuple[str, str]]]:
    removed: list[str] = []
    failed: list[tuple[str, str]] = []
    root = "/" + root.strip("/")

    def walk(path: str) -> bool:
        try:
            items = api.list_dir(path, refresh=True)
        except Exception as exc:  # noqa: BLE001
            failed.append((path, str(exc)))
            return True
        kept = 0
        for it in items:
            name = str(it.get("name") or "")
            if not name:
                continue
            child = path.rstrip("/") + "/" + name
            if it.get("is_dir"):
                has_content = walk(child)
                if not has_content and child != root:
                    try:
                        api.remove(path, [name])
                        removed.append(child)
                        continue
                    except Exception as exc:  # noqa: BLE001
                        failed.append((child, str(exc)))
                kept += 1
            else:
                kept += 1
        return kept > 0

    walk(root)
    return removed, failed


# ------------------------------------------------------------------ apply
def cmd_apply(args) -> int:
    state_path = _state_path(args)
    state = load_state(state_path)
    backend = state.get("backend", "local")
    root = state.get("root", "")
    selected = _select_records(state["records"], args, backend, root)
    if len(selected) != len(state["records"]):
        _err(f"过滤：{len(selected)}/{len(state['records'])} 条记录参与本次执行")
    opts = _plan_options(args)
    ops = build_ops(selected, backend, root, opts)
    save_state(state_path, state)
    exec_ops = [op for op in ops if not _is_skipped_op(op)]
    if not exec_ops:
        print("没有可执行的操作（全部已达标或被跳过）。")
        return 0
    print("将执行：" + _op_counts_line(ops))
    if not args.yes:
        if not sys.stdin.isatty():
            _err("非交互环境需要加 --yes 才会执行。")
            return 2
        answer = input("确认执行？输入 y 继续：").strip().lower()
        if answer != "y":
            print("已取消。")
            return 1

    api = openlist_from_args(args) if backend == "openlist" else None
    rec_by_path = {r["path"]: r for r in selected}
    log_path = _new_log_path(state_path)
    interval = _log_interval(args)
    total = len(exec_ops)
    stats = {"done": 0, "name": "", "kind": ""}
    t0 = time.time()
    _err(f"开始执行 {total} 条（{'OpenList API' if backend == 'openlist' else '本地文件系统'}）…")

    def progress(done: int, count: int, op: dict) -> None:
        stats["done"] = done
        stats["name"] = posixpath.basename(_posix(op.get("dst") or op.get("src") or ""))
        stats["kind"] = OP_LABEL.get(op.get("kind"), op.get("kind") or "")
        if interval <= 0:
            _err(f"  执行中 {done}/{count} {stats['kind']} {stats['name']}")

    with Heartbeat(
        interval,
        lambda: (f"  执行中 {stats['done']}/{total}，最近：{stats['kind']} {stats['name']}"
                 f"（已用 {time.time() - t0:.0f}s）"),
    ):
        if backend == "openlist":
            rows, failures = _execute_openlist(exec_ops, api, rec_by_path, opts, progress, log_path)
        else:
            rows, failures = _execute_local(exec_ops, rec_by_path, opts, progress, log_path)

    ok_n = sum(1 for r in rows if r["结果"] == "成功")
    skip_n = sum(1 for r in rows if r["结果"] == "跳过")
    print(f"执行完成：成功 {ok_n} 条，跳过 {skip_n} 条，失败 {len(failures)} 条"
          f"（共 {total}，用时 {time.time() - t0:.1f}s）")
    print(f"日志：{log_path}")
    for op, msg in failures[:20]:
        print(f"  失败：{_rel_to_root(backend, root, op['src'])}：{msg}")
    if len(failures) > 20:
        print(f"  ……另有 {len(failures) - 20} 条失败，见日志")
    _update_state_moves(state, backend, root, rows)
    save_state(state_path, state)

    if args.clean_empty and ok_n > 0:
        _err("清理空目录…")
        if backend == "openlist":
            removed, failed = _clean_empty_openlist(api, root)
            print(f"清理空目录：删除 {len(removed)} 个" + (f"，失败 {len(failed)} 个" if failed else ""))
            for p in removed[:10]:
                print(f"  删除 {p}")
            if len(removed) > 10:
                print(f"  ……另有 {len(removed) - 10} 个")
        else:
            removed, bad = _clean_empty_local(root)
            print(f"清理空目录：删除 {removed} 个" + (f"，失败 {bad} 个" if bad else ""))
    return 0 if not failures else 1


def _update_state_moves(state: dict, backend: str, root: str, rows: list[dict]) -> int:
    """把执行成功的移动同步回状态文件：记录 path/rel/target 指向新位置。"""
    moved = {r["源"]: r["目标"] for r in rows
             if r.get("操作") == "移动/改名" and r.get("结果") == "成功"}
    if not moved:
        return 0
    n = 0
    for rec in state.get("records") or []:
        dst = moved.get(rec.get("path") or "")
        if not dst:
            continue
        rec["path"] = dst
        rec["rel"] = _rel_to_root(backend, root, dst)
        rec["target"] = dst
        n += 1
    return n


def _reverse_state_move(state: dict | None, backend: str, root: str, src: str, dst: str) -> int:
    if not state:
        return 0
    changed = 0
    for rec in state.get("records") or []:
        if rec.get("path") == dst:
            rec["path"] = src
            rec["rel"] = _rel_to_root(backend, root, src)
            rec["target"] = ""
            changed += 1
    return changed


# ------------------------------------------------------------------ undo
def cmd_undo(args) -> int:
    state_path = _state_path(args)
    state = load_state(state_path) if state_path.exists() else {"backend": "local"}
    backend = state.get("backend", "local")
    log_path = Path(args.log) if args.log else _latest_log(state_path)
    if not log_path or not log_path.exists():
        _err("找不到执行日志。")
        return 2
    if not args.yes:
        if not sys.stdin.isatty():
            _err("非交互环境需要加 --yes 才会执行。")
            return 2
        answer = input(f"按 {log_path.name} 撤销？输入 y 继续：").strip().lower()
        if answer != "y":
            print("已取消。")
            return 1
    rows = _read_log(log_path)
    api = openlist_from_args(args) if backend == "openlist" else None
    restored = removed = restored_tags = skipped_tags = state_changed = 0
    failed = 0
    state_exists = state_path.exists()
    root = state.get("root", "")
    _err("开始撤销…")

    for row in reversed(rows):
        if row.get("结果") != "成功":
            continue
        action = row.get("操作") or ""
        src, dst = row.get("源") or "", row.get("目标") or ""
        try:
            if action == "移动/改名":
                if backend == "openlist":
                    if not api.exists(dst) or api.exists(src):
                        continue
                    src_dir, src_name = posixpath.split(src)
                    dst_dir, dst_name = posixpath.split(dst)
                    api.ensure_dir(src_dir or "/")
                    if src_dir == dst_dir:
                        api.rename(dst, src_name)
                    elif src_name == dst_name:
                        api.move(dst_dir, src_dir, [dst_name])
                    else:
                        api.rename(dst, src_name)
                        api.move(dst_dir, src_dir, [src_name])
                else:
                    if not os.path.exists(dst) or os.path.exists(src):
                        continue
                    _makedirs_for(src)
                    os.replace(dst, src)
                restored += 1
                state_changed += _reverse_state_move(state if state_exists else None, backend, root, src, dst)
            elif action in ("外置歌词", "下载封面"):
                names = ["cover.jpg", "folder.jpg"] if action == "下载封面" else [posixpath.basename(_posix(dst))]
                if backend == "openlist":
                    d = posixpath.dirname(dst)
                    present = [n for n in names if api.exists(posixpath.join(d, n))]
                    if present:
                        api.remove(d, present)
                        removed += len(present)
                else:
                    d = os.path.dirname(dst)
                    for n in names:
                        fp = os.path.join(d, n)
                        if os.path.exists(fp):
                            os.remove(fp)
                            removed += 1
            elif action == "写入标签":
                raw_orig = row.get("原值") or ""
                if backend == "openlist":
                    skipped_tags += 1
                    continue
                if not raw_orig or not os.path.exists(src):
                    continue
                try:
                    orig = json.loads(raw_orig)
                except ValueError:
                    continue
                if isinstance(orig, dict) and _restore_tags(src, orig):
                    restored_tags += 1
        except Exception:  # noqa: BLE001 - 撤销尽力而为，单条失败继续
            failed += 1
            continue

    if state_exists and state_changed:
        save_state(state_path, state)
    print(f"已还原移动/改名 {restored} 条，删除新写入文件 {removed} 个"
          + (f"，还原标签 {restored_tags} 条" if restored_tags else "")
          + (f"，云端标签未还原 {skipped_tags} 条" if skipped_tags else "")
          + (f"，失败 {failed} 条" if failed else "")
          + f"（日志：{log_path}）")
    return 0


# ------------------------------------------------------------------ status
def cmd_status(args) -> int:
    state_path = _state_path(args)
    state = load_state(state_path)
    records = state["records"]
    counts = _status_counts(records)
    print(f"状态文件：{state_path}")
    print(f"后端：{state.get('backend', 'local')}，根目录：{state.get('root', '')}")
    print(f"更新时间：{state.get('updated', '')}")
    print(f"音频总数：{len(records)}")
    print("识别状态：" + ("，".join(f"{k} {counts[k]}" for k in STATUS_ORDER if counts.get(k)) or "无"))
    targeted = sum(1 for r in records if r.get("target"))
    print(f"已规划目标：{targeted} 条")
    return 0


# ------------------------------------------------------------------ 参数解析
def _add_openlist_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--openlist", default="", help="OpenList 地址，如 http://127.0.0.1:15244（或环境变量 MUSICTIDY_OPENLIST_URL）")
    p.add_argument("--openlist-token", default="", help="OpenList 令牌（或环境变量 MUSICTIDY_OPENLIST_TOKEN）")
    p.add_argument("--openlist-token-file", default="", help="OpenList 令牌文件（或环境变量 MUSICTIDY_OPENLIST_TOKEN_FILE）")
    p.add_argument("--openlist-user", default="", help="OpenList 用户名（自动登录）")
    p.add_argument("--openlist-password", default="", help="OpenList 密码（自动登录）")


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--state", default=argparse.SUPPRESS, help="状态文件（默认 musictidy_state.json）")
    p.add_argument("--log-interval", type=float, default=argparse.SUPPRESS, help="心跳日志间隔秒，0 关闭（默认 5）")


def _add_plan_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--matched-only", action="store_true", help="只处理状态为「已匹配」的记录")
    p.add_argument("--under", action="append", default=[], help="只处理该子目录下的记录（相对根目录或完整路径，可多次）")
    p.add_argument("--no-tags", action="store_true", help="不写标签")
    p.add_argument("--no-move", action="store_true", help="不移动/改名")
    p.add_argument("--no-lyric", action="store_true", help="不写外置歌词（也不嵌入歌词）")
    p.add_argument("--no-cover", action="store_true", help="不下载/嵌入封面")
    p.add_argument("--write-tags", action="store_true", help="OpenList 后端允许下载音频→写标签→回传（耗流量）")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="musictidy.cli", description="音乐库整理 CLI（状态文件 + 本地 / OpenList 后端）")
    ap.add_argument("--state", default=DEFAULT_STATE, help="状态文件（默认 musictidy_state.json）")
    ap.add_argument("--log-interval", type=float, default=None, help="心跳日志间隔秒，0 关闭（默认 5）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)

    s = sub.add_parser("scan", parents=[common], help="扫描音频文件（本地目录或 OpenList 远端路径）")
    s.add_argument("root", help="本地音乐库目录，或 OpenList 云端路径（如 /夸克网盘/音乐，或 WebDAV 盘符路径 Q:\\夸克网盘\\音乐）— 配合 --openlist")
    _add_openlist_args(s)
    s.set_defaults(func=cmd_scan)

    i = sub.add_parser("identify", parents=[common], help="联网识别（按专辑分组 + 单曲搜索）")
    _add_openlist_args(i)
    i.add_argument("--workers", type=int, default=8)
    i.add_argument("--chunk", type=int, default=200, help="每块处理后落盘状态（默认 200）")
    i.add_argument("--limit", type=int, default=0)
    i.add_argument("--retry", action="store_true", help="重试 无匹配/需人工确认/识别出错 的记录")
    i.add_argument("--no-probe", action="store_true", help="不探测时长/不读远端标签（只按路径识别，最快）")
    i.set_defaults(func=cmd_identify)

    p = sub.add_parser("plan", parents=[common], help="生成整理计划并预览（只读）")
    _add_plan_options(p)
    p.add_argument("--out", default="", help="把计划写入 JSON 文件")
    p.add_argument("--head", type=int, default=30, help="预览前 N 条移动（默认 30）")
    p.add_argument("--all", action="store_true", help="预览全部")
    p.set_defaults(func=cmd_plan)

    a = sub.add_parser("apply", parents=[common], help="执行整理计划（写标签 / 移动 / 歌词 / 封面）")
    _add_openlist_args(a)
    _add_plan_options(a)
    a.add_argument("--yes", action="store_true", help="跳过确认")
    a.add_argument("--no-clean-empty", dest="clean_empty", action="store_false", help="不自动清理空目录")
    a.set_defaults(func=cmd_apply, clean_empty=True)

    u = sub.add_parser("undo", parents=[common], help="按执行日志撤销上一次执行")
    _add_openlist_args(u)
    u.add_argument("--log", default="", help="指定执行日志 CSV（默认取最近一份）")
    u.add_argument("--yes", action="store_true", help="跳过确认")
    u.set_defaults(func=cmd_undo)

    st = sub.add_parser("status", parents=[common], help="查看状态文件摘要")
    st.set_defaults(func=cmd_status)
    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        _err("已中断（已完成的进度已写入状态文件，可续跑）")
        return 130


if __name__ == "__main__":
    sys.exit(main())