"""musictidy.gui_engine — 图形界面共用的配置、状态读取与 CLI 任务封装。

GUI 不再自己维护一套旧流水线状态，而是直接复用状态文件驱动的 CLI
（scan / identify / plan / apply / undo），因此界面里的分桶、计划分类、
执行选项和撤销语义与 `python -m musictidy.cli`、飞牛小管家的音乐模块保持一致。

这个模块只放纯函数与后台任务封装，不依赖 tkinter，便于单元测试。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

APP_DIR_NAME = "musictidy"
DEFAULT_CONFIG = {
    "backend": "local",
    "root": "",
    "openlist": "",
    "openlist_token": "",
    "openlist_token_file": "",
    "proxy": "",
}

PAGE_SIZE = 60
JOB_LINE_LIMIT = 500

BUCKET_LABEL = {
    "pending": "待识别",
    "matched": "已匹配",
    "review": "需人工确认",
    "unmatched": "无匹配",
    "error": "识别出错",
}
PLAN_CAT = {
    "move": "移动改名",
    "tags": "写入标签",
    "lyric": "外置歌词",
    "cover": "专辑封面",
    "skip": "跳过",
    "other": "其他",
}
SOURCE_LABEL = {"qq": "QQ 音乐", "kugou": "酷狗音乐", "netease": "网易云音乐"}


# ------------------------------------------------------------------ 路径
def data_dir() -> Path:
    """图形界面配置/状态/计划/日志的默认目录（不写进音乐库目录）。"""
    override = os.environ.get("MUSICTIDY_GUI_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    home = Path.home()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(base) / APP_DIR_NAME


class GuiPaths:
    def __init__(self, root: Path | None = None):
        self.dir = Path(root) if root else data_dir()
        self.config = self.dir / "config.json"
        self.state = self.dir / "state.json"
        self.plan = self.dir / "plan.json"
        self.logs_dir = self.dir / "logs"

    def ensure(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------------ 配置
def load_config(paths: GuiPaths) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(paths.config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for key in cfg:
        value = raw.get(key)
        if isinstance(value, str):
            cfg[key] = value.strip()
    if cfg["backend"] != "openlist":
        cfg["backend"] = "local"
    return cfg


def save_config(paths: GuiPaths, config: dict) -> dict:
    """校验并保存配置；校验失败抛 ValueError（界面直接展示中文提示）。"""
    root = str(config.get("root") or "").strip()
    if not root:
        raise ValueError("请填写音乐目录")
    backend = "openlist" if config.get("backend") == "openlist" else "local"
    openlist = str(config.get("openlist") or "").strip()
    if backend == "openlist":
        if not openlist:
            raise ValueError("请填写 OpenList 地址，如 http://127.0.0.1:15244")
        if not re.match(r"^https?://[^\s/]+", openlist, re.I):
            raise ValueError("OpenList 地址应以 http:// 或 https:// 开头")
    proxy = str(config.get("proxy") or "").strip()
    if proxy and not re.match(r"^https?://[^\s/]+", proxy, re.I):
        raise ValueError("代理地址应以 http:// 或 https:// 开头")
    next_cfg = {
        "backend": backend,
        "root": root,
        "openlist": openlist if backend == "openlist" else "",
        "openlist_token": str(config.get("openlist_token") or "").strip(),
        "openlist_token_file": str(config.get("openlist_token_file") or "").strip(),
        "proxy": proxy,
    }
    paths.ensure()
    tmp = paths.config.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(next_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, paths.config)
    try:
        os.chmod(paths.config, 0o600)
    except OSError:
        pass
    return next_cfg


# ------------------------------------------------------------------ 状态 / 计划
def read_state(paths: GuiPaths) -> dict | None:
    try:
        data = json.loads(paths.state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        return None
    data.setdefault("backend", "local")
    data.setdefault("root", "")
    return data


def read_plan(paths: GuiPaths) -> list[dict] | None:
    try:
        data = json.loads(paths.plan.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("ops"), list):
        return data["ops"]
    if isinstance(data, list):
        return data
    return None


def latest_log(paths: GuiPaths) -> Path | None:
    """最近一份「有成功操作」的执行日志（与 CLI undo 的默认选择一致）。"""
    d = paths.logs_dir
    if not d.is_dir():
        return None
    files = sorted(d.glob("执行日志_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return None
    import csv

    for p in files:
        try:
            with p.open(encoding="utf-8-sig", newline="") as f:
                if any((row.get("结果") or "") == "成功" for row in csv.DictReader(f)):
                    return p
        except Exception:  # noqa: BLE001 - 读不了就看下一份
            continue
    return files[0]


def rel_to_root(backend: str, root: str, path: str) -> str:
    if not path:
        return ""
    if backend == "openlist":
        base = "/" + str(root or "").strip("/")
        p = str(path).replace("\\", "/")
        if base != "/" and p.lower().startswith(base.lower() + "/"):
            return p[len(base) + 1:]
        return p.lstrip("/")
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except Exception:  # noqa: BLE001 - 不同盘符/无权访问时退回原路径
        return str(path).replace("\\", "/")


def bucket_status(status) -> str:
    """与 CLI/飞牛小管家一致的五类识别状态分桶。"""
    s = str(status or "")
    if s == "已匹配":
        return "matched"
    if s == "需人工确认":
        return "review"
    if s == "无匹配" or s.startswith("无匹配"):
        return "unmatched"
    if not s or s == "待识别":
        return "pending"
    return "error"


def _suggest_text(raw) -> str:
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        if not raw:
            return ""
        first = raw[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            return str(first.get("title") or first.get("name") or "")
        return ""
    if isinstance(raw, dict):
        return str(raw.get("title") or raw.get("name") or "")
    return ""


def normalize_record(raw: dict, backend: str = "local", root: str = "") -> dict:
    r = raw if isinstance(raw, dict) else {}
    path = str(r.get("path") or "")
    name = str(r.get("name") or os.path.basename(path))
    status = str(r.get("status") or "待识别")
    target = str(r.get("target") or "")
    rel = str(r.get("rel") or rel_to_root(backend, root, path))
    return {
        "path": path,
        "rel": rel,
        "name": name,
        "ext": str(r.get("ext") or os.path.splitext(name or path)[1]),
        "size": int(r.get("size") or 0),
        "duration": float(r.get("duration") or 0),
        "status": status,
        "bucket": bucket_status(status),
        "target": target,
        "target_rel": rel_to_root(backend, root, target) if target else "",
        "note": str(r.get("note") or ""),
        "title": str(r.get("m_title") or ""),
        "artist": str(r.get("m_artist") or ""),
        "album": str(r.get("album") or ""),
        "year": str(r.get("year") or ""),
        "track_num": int(r.get("track_num") or 0) if str(r.get("track_num") or "").isdigit() else 0,
        "track": str(r.get("track") or ""),
        "source": str(r.get("source") or ""),
        "score": float(r.get("score") or 0) if str(r.get("score") or "").replace(".", "", 1).isdigit() else 0.0,
        "conflict": bool(r.get("conflict")),
        "has_cover": bool(r.get("cover")),
        "suggest": _suggest_text(r.get("suggest")),
        "err": str(r.get("err") or ""),
    }


def summarize_records(records: list[dict]) -> dict:
    counts = {"pending": 0, "matched": 0, "review": 0, "unmatched": 0, "error": 0}
    size_bytes = 0
    duration = 0.0
    for raw in records:
        rec = normalize_record(raw) if "bucket" not in raw else raw
        counts[rec["bucket"]] = counts.get(rec["bucket"], 0) + 1
        size_bytes += rec.get("size") or 0
        duration += rec.get("duration") or 0
    return {
        "total": len(records),
        "counts": counts,
        "size_bytes": size_bytes,
        "duration": round(duration, 1),
    }


def augment_state(state: dict | None) -> dict | None:
    """在原始状态文件字典上补充 total / counts / size_bytes 摘要字段。"""
    if not state:
        return None
    out = dict(state)
    out.update(summarize_records(state.get("records") or []))
    return out


def normalize_plan_op(op: dict, backend: str = "local", root: str = "") -> dict:
    o = op if isinstance(op, dict) else {}
    kind = str(o.get("kind") or "other")
    note = str(o.get("note") or "")
    skipped = kind == "skip" or note.startswith("跳过：")
    category = "skip" if skipped else (kind if kind in PLAN_CAT else "other")
    src = str(o.get("src") or "")
    dst = str(o.get("dst") or "")
    return {
        "kind": kind,
        "category": category,
        "label": PLAN_CAT.get(category, "其他"),
        "src": src,
        "dst": dst,
        "src_rel": rel_to_root(backend, root, src),
        "dst_rel": rel_to_root(backend, root, dst),
        "note": note,
        "owner": str(o.get("owner") or ""),
        "payload": o.get("payload") if isinstance(o.get("payload"), dict) else {},
    }


def summarize_plan(ops: list[dict]) -> dict:
    counts = {"move": 0, "tags": 0, "lyric": 0, "cover": 0, "skip": 0, "other": 0}
    for op in ops:
        cat = op.get("category")
        if not cat:
            op = normalize_plan_op(op)
            cat = op["category"]
        counts[cat] = counts.get(cat, 0) + 1
    executable = sum(v for k, v in counts.items() if k != "skip")
    return {"total": len(ops), "executable": executable, "counts": counts}


def filter_records(records: list[dict], status: str = "all", query: str = "") -> list[dict]:
    status = status or "all"
    q = (query or "").strip().lower()
    out = []
    for r in records:
        if status != "all" and r.get("bucket") != status:
            continue
        if q:
            hay = " ".join(str(r.get(k) or "") for k in (
                "title", "artist", "album", "year", "path", "rel", "name",
                "status", "note", "target", "target_rel", "suggest", "err",
            )).lower()
            if q not in hay:
                continue
        out.append(r)
    return out


def filter_plan(ops: list[dict], category: str = "all", query: str = "") -> list[dict]:
    category = category or "all"
    q = (query or "").strip().lower()
    out = []
    for op in ops:
        if category != "all" and op.get("category") != category:
            continue
        if q:
            hay = " ".join(str(op.get(k) or "") for k in (
                "src", "dst", "src_rel", "dst_rel", "note", "kind",
            )).lower()
            if q not in hay:
                continue
        out.append(op)
    return out


# ------------------------------------------------------------------ 格式化
def fmt_count(n) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "0"


def fmt_bytes(bytes_: int) -> str:
    n = int(bytes_ or 0)
    if n < 1000:
        return f"{n} B"
    units = ["KB", "MB", "GB", "TB"]
    v = float(n)
    i = -1
    while v >= 1000 and i < len(units) - 1:
        v /= 1000.0
        i += 1
    text = f"{v:.0f}" if v >= 100 else (f"{v:.1f}" if v >= 10 else f"{v:.2f}")
    return f"{text} {units[i]}"


def fmt_duration(sec) -> str:
    total = max(0, int(round(float(sec or 0))))
    if not total:
        return ""
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    mm = f"{m:02d}" if h else str(m)
    return (f"{h}:" if h else "") + f"{mm}:{s:02d}"


def fmt_clock(value) -> str:
    if not value:
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value).strftime("%H:%M:%S")
        except (OSError, ValueError):
            return ""
    try:
        return datetime.fromisoformat(str(value)).strftime("%H:%M:%S")
    except ValueError:
        return str(value)[-8:]


def source_label(src: str) -> str:
    return SOURCE_LABEL.get(str(src or "").lower(), str(src or ""))


def basename_any(path: str) -> str:
    parts = [p for p in re.split(r"[\\/]", str(path or "")) if p]
    return parts[-1] if parts else str(path or "")


# ------------------------------------------------------------------ CLI 命令组装
def build_cli_args(action: str, paths: GuiPaths, config: dict, options: dict | None = None) -> list[str]:
    """组装传给 `python -m musictidy.cli` 的参数（不含解释器前缀）。

    与飞牛小管家 server/lib/music.js 的 buildMusicJobCommand 同构；
    GUI 额外在 OpenList 后端勾选「写入标签」时补上 `--write-tags`。
    """
    opts = options or {}
    backend = "openlist" if config.get("backend") == "openlist" else "local"
    args = ["--state", str(paths.state), "--log-interval", "1"]

    def add_openlist():
        if backend != "openlist":
            return
        args.extend(["--openlist", str(config.get("openlist") or "")])
        if config.get("openlist_token_file"):
            args.extend(["--openlist-token-file", str(config["openlist_token_file"])])
        if config.get("openlist_token"):
            args.extend(["--openlist-token", str(config["openlist_token"])])

    if action == "scan":
        args.extend(["scan", str(config.get("root") or "")])
        add_openlist()
    elif action == "identify":
        args.append("identify")
        if opts.get("retry"):
            args.append("--retry")
        if int(opts.get("limit") or 0) > 0:
            args.extend(["--limit", str(int(opts["limit"]))])
        args.extend(["--chunk", "50"])
        add_openlist()
    elif action == "plan":
        args.extend(["plan", "--out", str(paths.plan), "--head", "0"])
        if opts.get("matchedOnly"):
            args.append("--matched-only")
    elif action == "apply":
        args.extend(["apply", "--yes"])
        if opts.get("matchedOnly"):
            args.append("--matched-only")
        if opts.get("tags") is False:
            args.append("--no-tags")
        if opts.get("move") is False:
            args.append("--no-move")
        if opts.get("lyric") is False:
            args.append("--no-lyric")
        if opts.get("cover") is False:
            args.append("--no-cover")
        if opts.get("cleanEmpty") is False:
            args.append("--no-clean-empty")
        if backend == "openlist" and opts.get("tags") is not False and opts.get("writeTags"):
            args.append("--write-tags")
        add_openlist()
    elif action == "undo":
        args.extend(["undo", "--yes"])
        add_openlist()
    else:
        raise ValueError(f"未知任务：{action}")
    return args


def build_cli_prefix() -> list[str]:
    """解释器前缀：源码运行走 `-m musictidy.cli`；打包后的 exe 走 `--cli`。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--cli"]
    return [sys.executable, "-m", "musictidy.cli"]


def build_cli_env(config: dict, base_env: dict | None = None) -> dict:
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["MUSICTIDY_LOG_INTERVAL"] = "1"
    pkg_root = Path(__file__).resolve().parent.parent
    if not getattr(sys, "frozen", False):
        old = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(pkg_root) + (os.pathsep + old if old else "")
    proxy = str(config.get("proxy") or "").strip()
    if proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "MUSICTIDY_PROXY"):
            env[key] = proxy
    return env


# ------------------------------------------------------------------ 进度解析
_RE_IDENTIFY = re.compile(r"识别中\s+(\d+)\s*/\s*(\d+)")
_RE_APPLY = re.compile(r"执行中\s+(\d+)\s*/\s*(\d+)")
_RE_SCAN = re.compile(r"已扫\s+(\d+)\s*个目录.*?找到\s+(\d+)\s*个音频")


def parse_progress(action: str, line: str) -> dict | None:
    """从 CLI 输出行解析进度（与飞牛小管家 parseMusicProgress 语义一致）。"""
    text = str(line or "").strip()
    if not text:
        return None
    if action == "identify":
        m = _RE_IDENTIFY.search(text)
        if m:
            return {"done": int(m.group(1)), "total": int(m.group(2))}
    elif action == "apply":
        m = _RE_APPLY.search(text)
        if m:
            return {"done": int(m.group(1)), "total": int(m.group(2))}
        if "清理空目录" in text:
            return {"stage": "cleaning"}
    elif action == "scan":
        m = _RE_SCAN.search(text)
        if m:
            return {"dirs": int(m.group(1)), "files": int(m.group(2)), "stage": "scanning"}
    elif action == "plan":
        if "正在生成计划" in text:
            return {"stage": "planning"}
    return None


# ------------------------------------------------------------------ 后台任务
class CliJob:
    """在后台子进程里运行 CLI 任务：可流式读日志、解析进度、随时取消。"""

    def __init__(self, action: str, label: str, cmd: list[str], env: dict, cwd: str | None = None):
        self.action = action
        self.label = label
        self.cmd = cmd
        self.env = env
        self.cwd = cwd
        self.status = "running"
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.exit_code: int | None = None
        self.lines: list[str] = []
        self.error = ""
        self.progress: dict = {}
        self.proc: subprocess.Popen | None = None
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        proc = self.proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _push(self, line: str, emit) -> None:
        text = line.rstrip("\r\n")
        if not text:
            return
        self.lines.append(text)
        if len(self.lines) > JOB_LINE_LIMIT:
            del self.lines[: len(self.lines) - JOB_LINE_LIMIT]
        prog = parse_progress(self.action, text)
        if prog:
            merged = dict(self.progress)
            merged.update(prog)
            self.progress = merged
        if "出错" in text or "失败" in text or text.startswith("Error") or text.startswith("Traceback"):
            if self.status == "running":
                self.error = text[:300]
        emit("line", text)

    def run(self, emit) -> None:
        popen_kwargs = {}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self.env,
                cwd=self.cwd,
                **popen_kwargs,
            )
        except OSError as exc:
            self.status = "failed"
            self.error = f"无法启动任务：{exc}"
            self.lines.append(self.error)
            self.ended_at = time.time()
            emit("done", None)
            return
        emit("started", None)
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._push(line, emit)
            code = self.proc.wait()
        except Exception as exc:  # noqa: BLE001 - 读取输出异常也要给界面明确结果
            try:
                code = self.proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                code = -1
            if not self.cancelled:
                self.error = str(exc)
        self.exit_code = code
        self.ended_at = time.time()
        if self.cancelled:
            self.status = "cancelled"
            self.error = ""
        elif code == 0:
            self.status = "success"
            self.error = ""
        else:
            self.status = "failed"
            if not self.error:
                err_lines = [ln for ln in reversed(self.lines) if ln.strip()]
                self.error = err_lines[-1][:300] if err_lines else f"退出码 {code}"
        emit("done", self.status)


def job_status_text(job: CliJob | None) -> str:
    if not job:
        return ""
    return {
        "running": "进行中…",
        "success": "已完成",
        "cancelled": "已取消",
        "failed": "失败",
    }.get(job.status, job.status)