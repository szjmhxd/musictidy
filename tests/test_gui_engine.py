"""musictidy GUI 引擎单元测试（不依赖 tkinter，不联网）。

运行：python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from musictidy import gui_engine as ge  # noqa: E402


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = ge.GuiPaths(Path(self.tmp.name) / "gui")

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_missing_returns_defaults(self):
        cfg = ge.load_config(self.paths)
        self.assertEqual(cfg["backend"], "local")
        self.assertEqual(cfg["root"], "")

    def test_save_and_load_local(self):
        saved = ge.save_config(self.paths, {
            "backend": "local", "root": " M:\\ ", "openlist": "http://x:1", "proxy": "",
        })
        self.assertEqual(saved["root"], "M:\\")
        self.assertEqual(saved["openlist"], "")
        loaded = ge.load_config(self.paths)
        self.assertEqual(loaded, saved)

    def test_save_openlist_requires_url(self):
        with self.assertRaises(ValueError):
            ge.save_config(self.paths, {"backend": "openlist", "root": "/夸克网盘/音乐", "openlist": ""})
        with self.assertRaises(ValueError):
            ge.save_config(self.paths, {"backend": "openlist", "root": "/夸克网盘/音乐", "openlist": "127.0.0.1:15244"})

    def test_save_rejects_empty_root_and_bad_proxy(self):
        with self.assertRaises(ValueError):
            ge.save_config(self.paths, {"backend": "local", "root": "  "})
        with self.assertRaises(ValueError):
            ge.save_config(self.paths, {"backend": "local", "root": "M:\\", "proxy": "127.0.0.1:7897"})

    def test_save_openlist_ok(self):
        saved = ge.save_config(self.paths, {
            "backend": "openlist",
            "root": "/夸克网盘/音乐",
            "openlist": "http://127.0.0.1:15244",
            "openlist_token": "tok",
            "proxy": "http://127.0.0.1:7897",
        })
        self.assertEqual(saved["backend"], "openlist")
        self.assertEqual(saved["openlist_token"], "tok")
        self.assertTrue(self.paths.config.is_file())

    def test_data_dir_env_override(self):
        with mock.patch.dict(os.environ, {"MUSICTIDY_GUI_DIR": self.tmp.name}):
            self.assertEqual(ge.data_dir(), Path(self.tmp.name))


class RecordTests(unittest.TestCase):
    def test_bucket_mapping(self):
        self.assertEqual(ge.bucket_status(""), "pending")
        self.assertEqual(ge.bucket_status("待识别"), "pending")
        self.assertEqual(ge.bucket_status("已匹配"), "matched")
        self.assertEqual(ge.bucket_status("需人工确认"), "review")
        self.assertEqual(ge.bucket_status("无匹配：低置信"), "unmatched")
        self.assertEqual(ge.bucket_status("出错：超时"), "error")

    def test_normalize_record_local_rel(self):
        rec = ge.normalize_record({
            "path": "M:\\Music\\a.flac",
            "name": "a.flac",
            "size": 1024,
            "duration": 61.5,
            "status": "已匹配",
            "m_title": "晴天",
            "m_artist": "周杰伦",
            "album": "叶惠美",
            "cover": "img-bytes",
            "suggest": [{"title": "可能歌曲"}],
        }, backend="local", root="M:\\")
        self.assertEqual(rec["bucket"], "matched")
        self.assertTrue(rec["has_cover"])  # 状态里 cover 为真值即视为有封面
        self.assertEqual(rec["title"], "晴天")
        self.assertEqual(rec["suggest"], "可能歌曲")

    def test_normalize_record_cover_true(self):
        rec = ge.normalize_record({"path": "/x/a.flac", "status": "已匹配", "cover": True}, backend="openlist", root="/x")
        self.assertTrue(rec["has_cover"])
        self.assertEqual(rec["rel"], "a.flac")

    def test_openlist_rel_to_root(self):
        self.assertEqual(ge.rel_to_root("openlist", "/夸克网盘/音乐", "/夸克网盘/音乐/周杰伦/a.flac"), "周杰伦/a.flac")
        self.assertEqual(ge.rel_to_root("openlist", "夸克网盘/音乐", "/夸克网盘/音乐/a.flac"), "a.flac")

    def test_summarize_and_augment_state(self):
        raw_records = [
            {"path": "M:\\a.flac", "size": 100, "duration": 10, "status": "已匹配"},
            {"path": "M:\\b.flac", "size": 200, "duration": 20, "status": "需人工确认"},
            {"path": "M:\\c.mp3", "size": 50, "duration": 5, "status": "无匹配"},
            {"path": "M:\\d.flac", "size": 0, "status": "待识别"},
            {"path": "M:\\e.flac", "size": 1, "status": "出错：网络"},
        ]
        state = {"backend": "local", "root": "M:\\", "records": raw_records}
        out = ge.augment_state(state)
        self.assertEqual(out["total"], 5)
        self.assertEqual(out["size_bytes"], 351)
        self.assertEqual(out["counts"], {"pending": 1, "matched": 1, "review": 1, "unmatched": 1, "error": 1})
        self.assertEqual(state.get("counts"), None)  # 不修改原字典
        self.assertIsNone(ge.augment_state(None))

    def test_filter_records(self):
        records = [
            ge.normalize_record({"path": "M:\\晴天.flac", "status": "已匹配", "m_title": "晴天", "m_artist": "周杰伦"}),
            ge.normalize_record({"path": "M:\\未知.mp3", "status": "无匹配"}),
        ]
        self.assertEqual(len(ge.filter_records(records, "matched")), 1)
        self.assertEqual(len(ge.filter_records(records, "all", "周杰伦")), 1)
        self.assertEqual(len(ge.filter_records(records, "all", "不存在")), 0)


class PlanTests(unittest.TestCase):
    def test_normalize_plan_op_and_skip(self):
        move = ge.normalize_plan_op({"kind": "move", "src": "/r/a.flac", "dst": "/r/b.flac"}, "openlist", "/r")
        self.assertEqual(move["category"], "move")
        self.assertEqual(move["label"], "移动改名")
        self.assertEqual(move["src_rel"], "a.flac")
        self.assertEqual(move["dst_rel"], "b.flac")
        skip = ge.normalize_plan_op({"kind": "move", "src": "/r/a.flac", "note": "跳过：目标已存在"})
        self.assertEqual(skip["category"], "skip")
        other = ge.normalize_plan_op({"kind": "weird"})
        self.assertEqual(other["category"], "other")

    def test_summarize_plan(self):
        ops = [
            ge.normalize_plan_op({"kind": "move"}),
            ge.normalize_plan_op({"kind": "tags"}),
            ge.normalize_plan_op({"kind": "lyric"}),
            ge.normalize_plan_op({"kind": "cover"}),
            ge.normalize_plan_op({"kind": "move", "note": "跳过：x"}),
        ]
        s = ge.summarize_plan(ops)
        self.assertEqual(s["total"], 5)
        self.assertEqual(s["executable"], 4)
        self.assertEqual(s["counts"]["skip"], 1)

    def test_filter_plan(self):
        ops = [ge.normalize_plan_op({"kind": "move", "src": "/r/a.flac", "dst": "/r/周杰伦/a.flac"})]
        self.assertEqual(len(ge.filter_plan(ops, "move", "周杰伦")), 1)
        self.assertEqual(len(ge.filter_plan(ops, "cover")), 0)


class CliArgsTests(unittest.TestCase):
    def setUp(self):
        self.paths = ge.GuiPaths(Path(tempfile.gettempdir()) / "mt_gui_engine_test")
        self.local = {"backend": "local", "root": "M:\\", "openlist": "", "openlist_token": "", "openlist_token_file": "", "proxy": ""}
        self.openlist = {
            "backend": "openlist", "root": "/夸克网盘/音乐",
            "openlist": "http://127.0.0.1:15244", "openlist_token": "tok",
            "openlist_token_file": "D:\\tok.txt", "proxy": "http://127.0.0.1:7897",
        }

    def test_local_scan_identify_plan(self):
        args = ge.build_cli_args("scan", self.paths, self.local)
        self.assertEqual(args[:4], ["--state", str(self.paths.state), "--log-interval", "1"])
        self.assertEqual(args[4:], ["scan", "M:\\"])

        identify = ge.build_cli_args("identify", self.paths, self.local, {"retry": True, "limit": 10})
        self.assertIn("--retry", identify)
        self.assertEqual(identify[identify.index("--limit") + 1], "10")
        self.assertEqual(identify[identify.index("--chunk") + 1], "50")

        plan = ge.build_cli_args("plan", self.paths, self.local, {"matchedOnly": True})
        self.assertEqual(plan[plan.index("--out") + 1], str(self.paths.plan))
        self.assertEqual(plan[plan.index("--head") + 1], "0")
        self.assertIn("--matched-only", plan)

    def test_openlist_connection_args(self):
        scan = ge.build_cli_args("scan", self.paths, self.openlist)
        self.assertEqual(scan[scan.index("--openlist") + 1], "http://127.0.0.1:15244")
        self.assertEqual(scan[scan.index("--openlist-token-file") + 1], "D:\\tok.txt")
        self.assertEqual(scan[scan.index("--openlist-token") + 1], "tok")
        identify = ge.build_cli_args("identify", self.paths, self.openlist)
        # identify 也会调用 OpenList，因此必须带连接参数
        self.assertIn("--openlist", identify)
        undo = ge.build_cli_args("undo", self.paths, self.openlist)
        self.assertIn("--openlist", undo)

    def test_apply_options(self):
        base = ge.build_cli_args("apply", self.paths, self.local, {})
        self.assertIn("apply", base)
        self.assertIn("--yes", base)
        for flag in ("--no-tags", "--no-move", "--no-lyric", "--no-cover", "--no-clean-empty"):
            self.assertNotIn(flag, base)
        partial = ge.build_cli_args("apply", self.paths, self.local, {
            "matchedOnly": True, "tags": False, "move": False, "lyric": False, "cover": False, "cleanEmpty": False,
        })
        for flag in ("--matched-only", "--no-tags", "--no-move", "--no-lyric", "--no-cover", "--no-clean-empty"):
            self.assertIn(flag, partial)

    def test_openlist_write_tags(self):
        no_write = ge.build_cli_args("apply", self.paths, self.openlist, {"writeTags": False})
        self.assertNotIn("--write-tags", no_write)
        write = ge.build_cli_args("apply", self.paths, self.openlist, {"writeTags": True})
        self.assertIn("--write-tags", write)
        # 不勾选「写入标签」时不会追加 --write-tags
        no_tags = ge.build_cli_args("apply", self.paths, self.openlist, {"tags": False, "writeTags": True})
        self.assertNotIn("--write-tags", no_tags)

    def test_unknown_action(self):
        with self.assertRaises(ValueError):
            ge.build_cli_args("bogus", self.paths, self.local)

    def test_env_proxy_and_pythonpath(self):
        env = ge.build_cli_env(self.openlist, {"PATH": "x"})
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7897")
        self.assertIn(str(ROOT), env["PYTHONPATH"].split(os.pathsep))
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")


class ProgressTests(unittest.TestCase):
    def test_parse_progress(self):
        self.assertEqual(ge.parse_progress("identify", "识别中 3/10 首"), {"done": 3, "total": 10})
        self.assertEqual(ge.parse_progress("apply", "执行中 2 / 5"), {"done": 2, "total": 5})
        self.assertEqual(ge.parse_progress("apply", "清理空目录…"), {"stage": "cleaning"})
        self.assertEqual(ge.parse_progress("scan", "已扫 4 个目录，找到 12 个音频"), {"dirs": 4, "files": 12, "stage": "scanning"})
        self.assertEqual(ge.parse_progress("plan", "正在生成计划…"), {"stage": "planning"})
        self.assertIsNone(ge.parse_progress("identify", "无关注释"))

    def test_latest_log_prefers_success_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ge.GuiPaths(Path(tmp))
            paths.logs_dir.mkdir(parents=True)
            (paths.logs_dir / "执行日志_旧.csv").write_text("结果\n成功\n", encoding="utf-8-sig")
            (paths.logs_dir / "执行日志_新.csv").write_text("结果\n失败\n", encoding="utf-8-sig")
            self.assertEqual(ge.latest_log(paths).name, "执行日志_旧.csv")


class CliJobTests(unittest.TestCase):
    def test_run_success_and_progress(self):
        code = "print('识别中 1/2'); print('识别中 2/2'); print('完成')"
        job = ge.CliJob("identify", "识别", [sys.executable, "-u", "-c", code], dict(os.environ))
        events = []
        job.run(lambda kind, payload: events.append((kind, payload)))
        self.assertEqual(job.status, "success")
        self.assertEqual(job.exit_code, 0)
        self.assertEqual(job.progress, {"done": 2, "total": 2})
        self.assertIn(("done", "success"), events)
        self.assertEqual(ge.job_status_text(job), "已完成")

    def test_run_failure(self):
        code = "import sys; print('出错了'); sys.exit(3)"
        job = ge.CliJob("scan", "扫描", [sys.executable, "-u", "-c", code], dict(os.environ))
        job.run(lambda *_a: None)
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.exit_code, 3)
        self.assertEqual(ge.job_status_text(job), "失败")


if __name__ == "__main__":
    unittest.main()