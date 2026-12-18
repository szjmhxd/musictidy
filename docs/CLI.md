# musictidy 命令行版（状态文件流水线 + OpenList）

`python -m musictidy.cli` 是参考 [media-shelf](https://github.com/szjmhxd/media-shelf) 的 CLI 设计重做的
命令行版本：**扫描 → 联网识别 → 预览计划 → 执行 → 撤销**，每一步落盘到状态文件，可中断、可续跑。
既支持本地目录，也支持直接通过 [OpenList](https://github.com/OpenListTeam/OpenList) HTTP API
整理云盘（如夸克网盘）里的音乐库。

> 旧命令 `python -m musictidy match/write/organize/export`（面向 `M:\_整理` 索引 CSV）保持原样，
> `python -m musictidy` 图形界面也不受影响。新流程请用 `python -m musictidy.cli`。

## 快速开始（本地目录）

```bash
# 0. 安装依赖（只有写标签需要 mutagen，读远端标签/时长不依赖它）
pip install -r requirements.txt

# 1. 扫描：只列文件，很快
python -m musictidy.cli --state 音乐库.state.json scan "D:\Music"

# 2. 识别：联网匹配（按专辑分组查询，剩余走单曲搜索）
python -m musictidy.cli --state 音乐库.state.json identify

# 3. 预览计划（只读，不碰文件）
python -m musictidy.cli --state 音乐库.state.json plan --out plan.json

# 4. 执行：写标签 → 移动/改名 → 外置歌词 → 专辑封面 → 清空旧空目录
python -m musictidy.cli --state 音乐库.state.json apply --yes

# 5. 撤销：按执行日志反向移动、删除新写入的歌词/封面、还原标签六项
python -m musictidy.cli --state 音乐库.state.json undo --yes

# 随时看摘要
python -m musictidy.cli --state 音乐库.state.json status
```

`--state` 可放在子命令前或后；默认 `musictidy_state.json`（当前目录）。
所有命令都支持 `--log-interval N`（长任务心跳间隔秒，`0` 关闭，默认 5；环境变量 `MUSICTIDY_LOG_INTERVAL`）。

## 快速开始（OpenList 云盘）

先准备 OpenList 地址与令牌（登录 OpenList 后台 → 设置 → 其他 → 令牌；或传用户名密码自动登录）。
令牌比较敏感，推荐写进文件或环境变量，不要直接写命令行历史：

```bash
export MUSICTIDY_OPENLIST_URL=http://127.0.0.1:15244
export MUSICTIDY_OPENLIST_TOKEN_FILE=/path/to/.openlist_token
# 或者：export MUSICTIDY_OPENLIST_TOKEN=<令牌>
# 或者：export MUSICTIDY_OPENLIST_USER=admin; export MUSICTIDY_OPENLIST_PASSWORD=...
```

```bash
# 1. 扫描云端目录（递归枚举 /api/fs/list）
python -m musictidy.cli --state 云盘.state.json scan "/夸克网盘/音乐" --openlist $MUSICTIDY_OPENLIST_URL

# 2. 识别：只发 Range 请求读音频头部（FLAC/MP3/WAV 标签 + 时长），不下载整首
python -m musictidy.cli --state 云盘.state.json identify

# 3. 预览计划（默认不动云端标签，避免把整库下载再回传）
python -m musictidy.cli --state 云盘.state.json plan --head 20

# 4. 执行：移动/改名走服务端接口（不走流量）；上传 .lrc、cover.jpg、folder.jpg；清理旧空目录
python -m musictidy.cli --state 云盘.state.json apply --yes

# 4b. 可选：云端写标签（下载音频 → mutagen 写六项/封面/歌词 → 回传覆盖，耗流量）
python -m musictidy.cli --state 云盘.state.json apply --yes --write-tags

# 5. 撤销（移动改回、删除本次上传的歌词/封面；云端标签回传不可自动还原）
python -m musictidy.cli --state 云盘.state.json undo --yes
```

OpenList 参数（可放在 `scan` / `identify` / `apply` / `undo` 后）：

| 参数 | 环境变量 | 说明 |
|---|---|---|
| `--openlist URL` | `MUSICTIDY_OPENLIST_URL` | OpenList 地址，如 `http://127.0.0.1:15244` |
| `--openlist-token TOKEN` | `MUSICTIDY_OPENLIST_TOKEN` | API 令牌（请求头 `Authorization: <token>`，无 `Bearer` 前缀） |
| `--openlist-token-file FILE` | `MUSICTIDY_OPENLIST_TOKEN_FILE` | 从文件读令牌（去掉首尾空白） |
| `--openlist-user` / `--openlist-password` | `MUSICTIDY_OPENLIST_USER` / `MUSICTIDY_OPENLIST_PASSWORD` | 用账号密码自动 `/api/auth/login` |

扫描时的根路径就是云盘在 OpenList 里的路径（如 `/夸克网盘/音乐`）；也可以直接写 Windows 上
OpenList WebDAV 挂载的盘符路径（如 `Q:\夸克网盘\音乐`），带 `--openlist` 时 CLI 会自动去掉盘符
转成云端路径 `/夸克网盘/音乐`（假设该盘挂载的就是 OpenList 根目录）。`scan` 时带 `--openlist`
即确定为 OpenList 后端并写入状态文件，之后命令按状态文件里的后端执行，只需再提供连接参数即可。

> 不要把 `Q:\...` 当本地目录跑（不加 `--openlist`）：那样会走 SMB/WebDAV 本地文件读取标签，既慢
> 又触发整首下载。OpenList 挂载路径一律配合 `--openlist` 使用。

## 命令说明

### scan `<目录 | 云盘路径>` `[--openlist URL]`

- 本地：`os.walk` 枚举 `AUDIO_EXT` 音频（`.flac .mp3 .wav .ape .m4a .wma .aac .ogg .dff .dsf`），忽略 `._*`。
- OpenList：从根路径递归 `/api/fs/list`（自动翻页），记录云端路径与大小；个别目录读失败跳过并汇总提示。
  根路径支持 `/夸克网盘/音乐` 或 WebDAV 盘符写法 `Q:\夸克网盘\音乐`（去掉盘符、`\` 转 `/`）。
- 结果写入状态文件 `records[{path, rel, name, ext, size, duration, status:"待识别", checked:false, target, note}]`。

### identify `[--retry] [--limit N] [--workers 8] [--chunk 200] [--no-probe]`

- 需要识别的记录：未 `checked` 的；加 `--retry` 时连同 `无匹配 / 需人工确认 / 识别出错` 一起重试。
- 本地：`core.info_with_tags(real_path, rel_path=...)` 读内嵌标签 + 歌词头 `[ar:]`，ffprobe 取时长
  （默认路径取不到时退回 mutagen 时长）。
- OpenList：**不下载整首**，用 `/api/fs/get` 返回的 `raw_url` 发 `Range: bytes=0-...` 请求（从 64KB
  起步，不够再拉大，上限 4MB）解析文件头：
  - FLAC：`STREAMINFO` 时长 + `VORBIS_COMMENT` 标签
  - MP3：`ID3v2`（TIT2/TPE1/TALB/TDRC/TYER/TRCK/TLEN）
  - WAV：RIFF `fmt ` 字节率 + `data` 大小 → 时长
  读不到就退回按路径/文件名识别。`--no-probe` 完全跳过时长与远端标签读取（最快，只按文件名）。
- 匹配算法复用 `musictidy/pipeline.py` 的 `match_files`（专辑分组查询 + 单曲兜底）。
- 每 `--chunk` 条落盘一次状态（分块内按状态顺序切分，专辑基本连续），定时打心跳：
  `识别中 done/total，最近：状态 文件名（已用 Ns）`。
- 识别状态：
  - `已匹配`：定位到专辑曲目且无曲序冲突
  - `需人工确认`：有曲序冲突 / 单曲搜到曲名但没定位到曲目 / 低置信但有候选建议
  - `无匹配`：没有可靠结果
  - `识别出错`：调用或解析异常
- 识别结果字段（与 `core.cmd_match` 同结构）直接合并进记录：`m_title / m_artist / album / year /
  track / track_num / disc / track_src / conflict / score / source / cover / songid / song_id / suggest / err` 等。
  专辑路线定位到的曲目现在也会填 `m_title`（云端规范曲名，写标签与归档命名都用它）。

### plan `[--out plan.json] [--head 30] [--all]`

只读生成计划（本地后端只做 `os.path.exists(dst)` 判断，不联网、不改文件），并把每条记录的
`target` 写回状态文件。选项：

| 选项 | 说明 |
|---|---|
| `--matched-only` | 只处理状态为 `已匹配` 的记录 |
| `--under <路径>` | 只处理该子目录（相对根目录或完整路径，可多次） |
| `--no-tags` / `--no-move` / `--no-lyric` / `--no-cover` | 关掉对应类别的操作 |
| `--write-tags` | OpenList 后端把「写入标签（下载→写→回传）」也列入计划 |

归档目标：`<根>/<歌手>/<年份> - <专辑>/NN 曲名.ext`（无曲序用 `曲名.ext`），规则复用
`pipeline.sanitize / lead_artist`：同目标撞车时同录音留一份（其余「跳过：同录音冗余」），
不同录音加 ` (2)`。只有真正认出来的记录（有 `track` 或 `m_title`）才参与整理，只有文件名猜测的
一律「跳过：未识别」。

计划是 op 列表：`{kind, src, dst, note, owner, payload}`，`kind ∈ move / tags / lyric / cover / skip`：
- `move`：移动/改名（note 以 `跳过：` 开头表示不执行，如 `跳过：目标已存在`、`跳过：已在目标位置`、`跳过：同录音冗余`）
- `tags`：写标签（排在 move 之前；本地默认写，OpenList 默认不列、需 `--write-tags`）
- `lyric`：移动后写同名 `.lrc`（目标路径 = 最终音频路径改扩展名）
- `cover`：每个目标专辑目录一个 op，`dst = <专辑目录>/cover.jpg`，`payload.cover` 是封面 URL，
  执行时同时写 `cover.jpg` + `folder.jpg`
- `skip`：未识别等（不执行）

`--out plan.json` 写入 `{backend, root, ops}`，供脚本或上层模块读取。

### apply `[--yes] [--openlist ...] [计划选项] [--no-clean-empty]`

重新按当前状态生成计划并执行其中的非跳过操作；执行前打印 `将执行：移动/改名 X，…`。
非交互环境必须加 `--yes`。执行日志写到状态文件同级的 `logs/执行日志_YYYYmmdd_HHMMSS.csv`
（列：`操作, 源, 目标, 结果, 信息, 时间, 原值`；`原值` 是写标签前记录的六项 JSON，撤销时用）。

执行顺序（每条记录）：`tags` → `move` → `lyric`，最后是各专辑 `cover`。

- **本地**
  - `tags`：下载封面/歌词（缓存目录复用 `MTCLI_CACHE`），`writer.write_tags` 写六项+嵌入封面+嵌入歌词；
    已达标（`writer.tags_already_ok`）跳过，幂等。
  - `move`：`os.replace` 同卷改名，自动建目录；目标已存在跳过，不覆盖、不跨盘复制。
  - `lyric` / `cover`：已存在跳过。
- **OpenList**
  - `move`：先 `/api/fs/rename` 改文件名（同一目录一次 rename；跨目录同名直接 `/api/fs/move`；
    都不同则 rename 再 move，move 失败时把名字改回去）；源目录/目标目录同一目录时一步搞定。
    遇到 `inner error / object not found / failed to get dst dir / timeout / too many requests` 等
    抖动自动重试 3 次；每次失败会清掉目标目录的 mkdir 缓存。
  - `lyric` / `cover`：`/api/fs/put` 上传（`File-Path` 头是整条路径的 URL 编码）；上传后轮询
    `fs/get` 确认大小；网盘列表缓存滞后时每 2 秒强制刷新一次父目录（`list refresh=true`）兜底。
  - `--write-tags` 的 `tags`：下载原文件到临时目录 → mutagen 写标签（封面/歌词按 `--no-cover/--no-lyric` 决定是否嵌入）
    → `put` 回传覆盖 → 校验远端大小；原六项记入日志。
- 全部成功后（且非 `--no-clean-empty`）清理空目录：本地自底向上 `rmdir` 空目录；OpenList 递归
  删掉目录里一个条目都不剩的子目录（保护根目录本身）。
- 结束后把成功移动的 `path / rel / target` 同步进状态文件，再跑 `apply` 全部变“已在目标位置/标签已达标/已存在”跳过。
- 退出码：无失败 0，有失败 1，参数/交互错误 2。

### undo `[--log 日志.csv] [--yes] [--openlist ...]`

默认取 `logs/` 里最近一份**有成功操作**的日志（幂等空跑产生的全跳过日志不算），倒序逐条撤销
`结果 == 成功` 的行：

| 操作 | 本地 | OpenList |
|---|---|---|
| 移动/改名 | `dst → src` 移动回去（建父目录） | `rename/move` 反向操作 |
| 外置歌词 | 删除该 `.lrc` | `/api/fs/remove` |
| 下载封面 | 删除所在目录的 `cover.jpg`、`folder.jpg` | `/api/fs/remove` |
| 写入标签 | 按日志 `原值` 还原 title/artist/album/date/tracknumber/discnumber（原来没有的字段删除） | 不回传，提示数量（云端标签不可自动还原；嵌入的封面/歌词也不在还原范围） |

同步把状态文件里的 `path/rel` 改回原位置。单条失败继续执行其余撤销。

### status

打印状态文件路径、后端、根目录、更新时间、音频总数、各识别状态数量、已规划目标数。

## 状态文件

```jsonc
{
  "version": 1,
  "backend": "local",            // 或 "openlist"
  "root": "D:\\Music",           // 本地绝对目录，或 OpenList 云端根路径（如 /夸克网盘/音乐）
  "updated": "2026-12-18T17:39:08",
  "records": [
    {
      "path": "…/张韶涵 - 01.梦里花.flac",  // 本地绝对路径 或 云端完整路径
      "rel": "张韶涵/2007-梦里花/2007-梦里花/张韶涵 - 01.梦里花.flac",  // 相对 root，"/" 分隔
      "name": "张韶涵 - 01.梦里花.flac", "ext": ".flac", "size": 39400,
      "duration": 216.8,                    // ffprobe/mutagen 或远端头部解析得到的秒数
      "status": "已匹配", "checked": true,
      "target": "",                         // 最近一次 plan 的目标路径
      "note": "",
      // …识别结果字段：m_title/m_artist/album/year/track/track_num/disc/conflict/cover/song_id/source/err/suggest …
    }
  ]
}
```

状态文件只存路径与元数据，不存 OpenList 令牌等密钥。

## OpenList 实测注意点

- **列表缓存**：夸克等驱动的目录列表在 OpenList 里有缓存，刚移动/上传/删除后默认 `refresh=false`
  的列表可能滞后；CLI 在“上传确认”和“清理空目录”时显式 `refresh=true`，扫描阶段为速度用缓存。
  验证云端结果时可留意这一点（同一个文件短时间内可能在缓存列表里“两边都有”）。
- **上传覆盖**：向已存在路径 `put` 是覆盖写；但极端情况下（前一次上传尚未在网盘落盘时再次上传同名文件）
  夸克可能自动改名成 `xxx(1).ext`，所以 CLI 上传后一定会校验远端大小。
- **上传不是瞬时完成**：`put` 返回 200 后文件出现可能滞后 1~3 秒（偶发更久），CLI 轮询确认大小；
  校验超时属于可重试错误。
- **范围请求**：`/api/fs/get` 的 `raw_url`（`/p/...`）支持 `Range`；不支持时最多读完所需前缀就断开，
  不会拖整首。
- **安全阀**：默认不写云端标签；云端写标签需要显式 `--write-tags`，且只改标签不动音频流。
  云盘标签回传不可自动撤销，首次使用建议先在测试目录跑一遍完整 `scan → apply → undo`。

## 接入飞牛小管家（fnos-port-manager）作为模块

CLI 按 `vendor/mediashelf` 的同款方式被 `port-manager` 调用，不需要改 CLI 代码：

1. **打包**：把 `musictidy/`（`cli.py / openlist.py / remotemeta.py / core.py / pipeline.py /
   writer.py / exporter.py / quality.py` 等）整体拷到 `port-manager/vendor/musictidy`，运行环境需要
   Python 3.10+ 与 `pip install mutagen`（没有 mutagen 时仍可扫描/识别/移动/歌词/封面，只有写标签会逐条报错）。
2. **配置**：一个本地状态文件 + `logs/`；OpenList 连接信息放 port-manager 的配置/环境变量
   （`MUSICTIDY_OPENLIST_URL`、`MUSICTIDY_OPENLIST_TOKEN_FILE`），不要把令牌写进状态文件。
3. **调用方式**（与 `server/lib/media.js` 类似，子进程 + 解析 stdout/stderr）：
   - 扫描：`python -m musictidy.cli --state <state> scan <root> [--openlist URL]`
   - 识别：`python -m musictidy.cli --state <state> identify [--retry] [--limit N]`
   - 计划：`python -m musictidy.cli --state <state> plan --out <plan.json> --head 0`
   - 执行：`python -m musictidy.cli --state <state> apply --yes [--write-tags]`
   - 撤销：`python -m musictidy.cli --state <state> undo --yes`
4. **进度解析**（stderr 心跳行）：
   - 扫描：`枚举目录中：已扫 (\d+) 个目录，找到 (\d+) 个音频`
   - 识别：`识别中 (\d+)/(\d+)，最近：(\S+) (.*)`
   - 执行：`执行中 (\d+)/(\d+)，最近：(\S+) (.*)`
   - 完成行（stdout）：`扫描完成：N 个音频文件`、`识别完成：已匹配 X，…`、`执行完成：成功 X 条，跳过 Y 条，失败 Z 条`
5. **结果读取**：状态文件的 `records[].status` 可直接映射到 UI 分桶
   （已匹配→matched，需人工确认→review，无匹配→unmatched，识别出错→error）；`plan.json` 的
   `ops[].kind` 对应操作类型，`note` 以 `跳过：` 开头即跳过项；执行日志 CSV 可复用现有日志查看器。
6. **退出码**：`apply` 有失败返回 1；非交互缺 `--yes` 返回 2。上层记得给 `apply/undo` 传 `--yes`。

## 测试

```bash
python -m unittest discover -s tests -v    # 16 项：远端头部解析、计划构建、路径转换、本地端到端、OpenList mock 端到端
python smoke_test.py                       # 原有冒烟（GUI 项需要带 Tk 的 Python）
```

`tests/fixtures/` 里两个极小的 flac/mp3 用于离线端到端测试（写标签、移动、撤销、mock OpenList）。