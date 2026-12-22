# 仓库约定（Agent 指南）

musictidy 是音乐库整理工具：按「文件名/标签识别 → 联网匹配歌曲元数据 → 写标签 → 移动归档 → 外置歌词/封面」整理音乐库。现以状态文件驱动的 CLI 为主线，并支持直接通过 OpenList HTTP API 整理云盘音乐库，目标是后续作为模块接入飞牛小管家（`fnos-port-manager`）。

## 目录结构

```
musictidy/
├── musictidy/
│   ├── cli.py          # 新 CLI：scan / identify / plan / apply / undo / status（本地 + OpenList 后端）
│   ├── openlist.py     # OpenList API 客户端（login / stat / list_dir / ensure_dir / rename / move / remove / put / download）
│   ├── remotemeta.py   # 用 Range 读远端文件头解析 FLAC / MP3 / WAV 的标签与时长（不下载整首）
│   ├── core.py         # 解析、音源查询（QQ/酷狗/网易云）、匹配、build_info / match_one / info_with_tags
│   ├── pipeline.py     # 批量识别 match_files、目标路径规则 sanitize / lead_artist / 归档路径
│   ├── writer.py       # mutagen 写标签/封面/歌词，tags_already_ok 幂等判断
│   ├── exporter.py     # 旧命令用：外置歌词/封面导出
│   ├── quality.py      # 音频规格/质量评估
│   ├── gui.py          # Apple HIG 风格 Tk 图形界面（复用 CLI 状态文件流水线）
│   ├── gui_engine.py   # GUI 引擎：配置、状态/计划归一化与筛选、CLI 子进程任务封装（不依赖 tkinter）
│   ├── assets/         # 窗口图标资源（logo.svg / logo.png / logo.ico，红色音符）
│   └── __main__.py     # 旧命令行 match / write / organize / export
├── tests/              # unittest：test_cli.py、test_gui_engine.py + 极小 flac/mp3 夹具
├── docs/CLI.md         # 命令行版完整说明、OpenList 实测注意点、port-manager 接入约定
├── README.md
├── smoke_test.py       # 原有冒烟（GUI 项需要带 Tk 的 Python）
└── requirements.txt    # mutagen、zhconv
```

## 常用命令

```powershell
# 测试（提交前必须全绿）
python -m unittest discover -s tests -v

# 本地目录（状态文件放本地，别放 NAS 音乐库目录）
python -m musictidy.cli --state .state\lib.state.json scan "M:\"
python -m musictidy.cli --state .state\lib.state.json identify
python -m musictidy.cli --state .state\lib.state.json plan --out .state\plan.json --head 30
python -m musictidy.cli --state .state\lib.state.json apply --yes
python -m musictidy.cli --state .state\lib.state.json undo --yes
python -m musictidy.cli --state .state\lib.state.json status

# OpenList 云盘（WebDAV 盘符路径 Q:\夸克网盘\音乐 会自动转成云端路径 /夸克网盘/音乐）
python -m musictidy.cli --state .state\quark.state.json scan "Q:\夸克网盘\音乐" --openlist http://127.0.0.1:15244 --openlist-token-file <令牌文件>
python -m musictidy.cli --state .state\quark.state.json identify
python -m musictidy.cli --state .state\quark.state.json plan --head 30
python -m musictidy.cli --state .state\quark.state.json apply --yes            # 默认不写云端标签；写标签加 --write-tags
python -m musictidy.cli --state .state\quark.state.json undo --yes
```

- `--state` / `--log-interval` 可放子命令前或后；所有长命令会向 stderr 打心跳。
- OpenList 连接参数：`--openlist URL`、`--openlist-token`、`--openlist-token-file`、`--openlist-user/--openlist-password`，或环境变量 `MUSICTIDY_OPENLIST_URL / TOKEN / TOKEN_FILE / USER / PASSWORD`。令牌头是 `Authorization: <token>`，**没有** `Bearer` 前缀。
- 其他环境变量：`MTCLI_CACHE`（封面/歌词缓存，默认 `~/.mtcli_cache`）、`MTCLI_SOURCE`（强制 `netease/qq/kugou`）、`MTCLI_QPS`（默认 2.5）、`MUSICTIDY_LOG_INTERVAL`（默认 5，0 关闭）。
- ffmpeg/ffprobe 不在 PATH 时时长会退回 mutagen；`--no-probe` 可完全跳过远端探测只按文件名识别。

## 行为规则（改动前先看 docs/CLI.md）

- 目标结构：`<根>/<歌手>/<年份> - <专辑>/NN 曲名.ext`（无曲序则 `曲名.ext`）；只有识别出 `track` 或 `m_title` 的记录才整理，纯文件名猜测一律跳过。
- 计划 ops：`move / tags / lyric / cover / skip`；`tags` 必须排在 `move` 之前；`note` 以「跳过：」开头表示不执行。
- 本地默认写标签；OpenList **默认不写云端标签**（避免下载整首再回传），需 `--write-tags`，且云端标签回传不可自动撤销。
- 非交互执行 `apply/undo` 必须带 `--yes`，否则退出码 2；有失败退出码 1。
- 执行后自动清空旧空目录（`--no-clean-empty` 关闭）。`undo` 默认取最近一份有成功操作的日志，同步改回状态文件 `path/rel`。
- 状态文件字段与状态值（`待识别 / 已匹配 / 需人工确认 / 无匹配 / 识别出错`）见 `docs/CLI.md`；`--retry` 重试后三类。
- 扫描 OpenList 根路径：`/夸克网盘/音乐` 或 WebDAV 盘符 `Q:\夸克网盘\音乐`（`cli.openlist_path` 去掉盘符并统一 `/`）。**WebDAV 挂载路径必须配合 `--openlist`**，不要当本地目录走 SMB/DAV 读标签。

## 实测坑（OpenList / 夸克）

- 目录列表有缓存：刚移动/上传/删除后 `list refresh=false` 可能滞后（“两边都在”的幽灵）；上传确认与清空目录用 `refresh=true`。
- 上传（`fs/put`，`File-Path` 头为整条路径 URL 编码）返回 200 后落盘有延迟，CLI 会轮询 `fs/get` 并用强制刷新列表校验远端大小；校验超时按可重试错误处理。重复上传同名文件偶尔会被夸克自动改名成 `xxx(1).ext`。
- 移动优先同目录 `rename`，跨目录 `move`；`inner error / object not found / failed to get dst dir / timeout / too many requests` 等抖动自动重试。
- 网易云 `/api/album/{id}` 不带 PC Cookie 会返回 `-462`，`core.netease_album` 已加 `Cookie: os=pc; appver=2.9.7`。QQ/酷狗可用。
- 云端真实目录测试只做只读 `scan / identify / plan` 最安全；完整 `apply → undo` 先在云盘临时目录（如 `/夸克网盘/_mt_cli_tmp`）或测试夹具上跑通，并记得清理。

## 数据安全

- **NAS（`M:\`）没有回收站，删除/移动不可恢复**；网络盘删除还可能触发宿主回收站守卫。不要对真实音乐库随意 `apply`，默认只读测试；状态文件与日志放到本地目录而不是音乐库根目录。
- 不要在仓库里提交状态文件、`logs/`、计划导出、缓存、`.state/` 等运行产物。

## 图形界面（gui.py / gui_engine.py）

- 入口：`python run_gui.py`、`python -m musictidy` 或 `python -m musictidy.gui`；打包后的 `run_gui.py` 支持 `--smoke` 自检与 `--cli ...` 转交 `musictidy.cli.main`。
- 窗口图标：`musictidy/assets/logo.{svg,png,ico}`（iconfont 音符路径，填充 `#FF3B30`），`App._apply_window_icon()` 在 Windows 用 `iconbitmap(default=logo.ico)`、其余平台用 `iconphoto(True, logo.png)`；打包需 `--add-data "musictidy/assets;musictidy/assets"`。
- 设计规范：遵循 Apple HIG（卡片、分段控件 ≤6 段、搜索框带图标 / 占位 / 清除、文本对比度 ≥4.5:1、桌面控件 ≥28pt、状态用「文字徽章 + 颜色」双信号、模态 sheet 单任务、进度可取消），浅 / 深色跟随系统并在主题切换时重建。
- 架构：GUI 不再实现旧五步流水线，而是通过 `gui_engine.build_cli_args` 组装 `python -m musictidy.cli --state <state> --log-interval 1 scan|identify|plan|apply|undo` 子进程，流式读取日志、解析进度并支持停止；状态 / 计划分桶与飞牛小管家 `server/lib/music.js` 同构。GUI 在 OpenList 后端勾选「写入音乐标签」时额外追加 `--write-tags`。
- 数据目录：`gui_engine.data_dir()` 默认 Windows `%APPDATA%\musictidy`、macOS `~/Library/Application Support/musictidy`、Linux `~/.local/share/musictidy`，可用 `MUSICTIDY_GUI_DIR` 覆盖；内含 `config.json`（权限 600）、`state.json`、`plan.json`、`logs/`。
- 主操作层级：无状态时「开始扫描」prominent；有状态后「开始识别」prominent（待识别 >0），识别完成后「生成整理计划」prominent，有计划后「执行整理」prominent，其余为 tinted / plain。
- Windows 注意：GUI 输入框在窗口首次映射后需要重设 `bg`（`_repaint_setup_entries`）避免原生控件首帧按白底绘制；`tk.Scrollbar` 在深色模式会保留系统亮色，列表使用自绘细滚动条。
- 测试：`tests/test_gui_engine.py` 覆盖配置校验、状态 / 计划归一化与筛选、CLI 参数组装、进度解析与子进程任务；`smoke_test.py` 覆盖 GUI 构建 / 销毁（需带 Tk 的 Python）。

## 接入 fnos-port-manager（已接入）

已按 `vendor/mediashelf` 同款方式把 CLI 所需的 `musictidy/` 文件拷到 `port-manager/vendor/musictidy`（不含 Tk 界面），运行环境需 Python 3.10+ 与 `mutagen` / `zhconv`；通过子进程调用 `python -m musictidy.cli --state <state> scan|identify|plan|apply|undo`，前端「音乐」页与 GUI 采用同一套状态分桶、计划类别与主按钮层级。进度正则、stdout 完成行、状态分桶映射、退出码、日志 CSV 复用约定详见 `docs/CLI.md` 末尾「接入飞牛小管家（fnos-port-manager）作为模块」一节；OpenList 地址/令牌走环境变量或 port-manager 配置，不写进状态文件。

## 提交约定

- 每个独立改动单独 commit，不积攒；提交信息用 Conventional Commits（`feat/fix/docs/style/refactor/chore/test`）+ 中文简述，正文说明改了什么、为什么。
- 提交前运行 `python -m unittest discover -s tests -v`；涉及 CLI 行为变更同步更新 `docs/CLI.md` 与 `README.md`，涉及接口/目录/约定变更同步更新本文件。
- 本机 git 直连 GitHub 常失败：设置 `$env:HTTPS_PROXY="http://127.0.0.1:7897"` 后再 `git push origin main`；仍失败可改用 `gh` 工具（`gh api` / `gh repo sync`）。`reports LF→CRLF` 警告无害。
- 不提交 `dist/`、`build/`、`__pycache__/`、本地测试状态/日志。