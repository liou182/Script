# 文件对比工具

一个带图形界面的多模式目录对比 + 批量下载工具,支持 **本地↔本地**、**远程↔远程**、**本地↔远程**、**跨服务器远程↔远程** 四种对比场景,并提供 **SSH 目录下载** 与 **数据库路径下载** 两个独立功能页;对比结果可分类导出、按类别/目标侧执行删除或剪切归档,操作全程审计日志。

## 功能

### 对比模式

| 模式 | 说明 | 典型场景 |
|---|---|---|
| **本地对比** | Windows 本地两个(及多个)目录对比 | D:\prod ↔ D:\backup,D:\data ↔ E:\data_copy |
| **远程对比** | 同一 SSH 主机上两个(及多个)Linux 目录对比 | /data/releases ↔ /data/backup/20261117 |
| **本地↔远程** | 本地 Windows 目录 vs 远程 SSH 主机上 Linux 目录 | D:\prod ↔ /data/releases |
| **跨服务器远程对比** | side A / side B 分别连接两台不同的 SSH 主机 | 10.0.0.5:/data/releases ↔ 10.0.0.6:/data/releases |

三阶段判定:

```
路径名两侧都存在? → 否: ONLY_A / ONLY_B
                 → 是: MD5 一致? → 是: MATCHED
                                  → 否: 相似度 >= 阈值? → 是: SIMILAR
                                                     → 否: DIFFERS
```

相似度二次比对支持:
- 图片 (JPG/PNG/GIF/WEBP/BMP/...):差值哈希 (dHash)
- 文本 (TXT/LOG/PY/JSON/XML/CSV/...):文本块最长公共子序列 (LCS),`autojunk=False`
- 其他二进制:跳过,直接标记不同

结果分类:

- 内容一致 / 相似 / 同名内容不同 / 仅 A 侧 / 仅 B 侧 / A 侧跨目录重复 / B 侧跨目录重复

文件操作:

- 选择类别(一致/相似/不同) + 目标侧(side A 或 side B),对目标侧执行 **删除** 或 **剪切到归档**(保持相对路径)
- 操作前可预览,危险动作双重确认
- 每次操作自动生成审计日志和 CSV 明细,并实时输出到右侧「操作日志」页
- 操作按 5000 条一批执行,状态写入 SQLite;中途关闭后可续做
- 失败项在修正路径(如归档根)后再次点击执行,会自动重置为待执行并重试,已成功的不会重复操作

### 独立下载功能

| 功能 | 说明 |
|---|---|
| **SSH 目录下载** | 连接 SSH 主机,把指定远程目录(含递归子目录)按相同相对路径结构下载到本地;默认开启**高速模式(tar 流式)**:远程 `tar` 单流打包、本地边接收边解包,消除海量小文件的逐文件 SFTP 往返;关闭后使用 `find` 流式列举 + SFTP 并发下载。本地已存在且大小一致的文件自动跳过,支持进度显示与中途停止 |
| **数据库路径下载** | 连接 MySQL / SQLite / PostgreSQL 执行查询,从结果中提取 file 相对路径,拼接 **HTTP(S) 前缀** 或 **SSH 远程根目录** 后下载到本地,同样按相对路径存放;支持断点续传 |

数据库路径下载细节:

- 查询仅允许 `SELECT` / `SHOW` / `WITH` 开头,其他语句直接拒绝
- 结果可取 1~3 列(或多列)路径;「路径列」可填列名(如 `IMG1,IMG2`)、列序号(如 `1,2,3`)或留空表示全部列
- 空单元格自动跳过,跨列自动去重
- 相对路径统一 `/` 分隔,含 `..` 或为空视为非法并跳过(防目录穿越)
- 下载方式二选一:HTTP(S) 前缀(支持 Range 断点续传) / SSH 远程根目录
- 点击「清零重来」会清空该任务的断点记录并从头下载

远程连接:

- 仅支持 **用户名 + 密码** 认证(不提供私钥方式)
- 连接失败 / 远程目录不存在 / 本地目录不存在,均会在右侧「运行日志」中给出明确提示(认证失败、连接超时、主机名无法解析会分别提示排查方向)

## 运行

### 方式一:Python 直接跑

```powershell
# 安装依赖
pip install -r requirements.txt

# 启动
python file_compare_tool.py
```

### 方式二:双击 exe

```powershell
# 打包依赖
pip install pyinstaller

# 从脚本目录执行(先清理旧产物,避免 PYZ 缓存导致解压报错)
Remove-Item -Recurse -Force build,dist,*.spec -ErrorAction SilentlyContinue

python -m PyInstaller --clean --onefile --noconsole --name file_compare_tool `
  --hidden-import=paramiko `
  --hidden-import=cryptography `
  --hidden-import=cryptography.hazmat.primitives.ciphers.algorithms `
  --hidden-import=cryptography.hazmat.backends `
  --hidden-import=nacl `
  --hidden-import=nacl.public `
  --hidden-import=bcrypt `
  --hidden-import=pycparser `
  --hidden-import=cffi `
  --hidden-import=PIL `
  --hidden-import=PIL.Image `
  --hidden-import=_cffi_backend `
  --hidden-import=pymysql `
  --hidden-import=download_tabs `
  --collect-submodules=paramiko `
  --collect-submodules=cryptography `
  --collect-submodules=pymysql `
  --noconfirm `
  file_compare_tool.py

# 产物
dist\file_compare_tool.exe   ← 单文件,无控制台
```

> 仓库内已提供 `file_compare_tool.spec`,包含上述 hidden-import,可直接执行 `python -m PyInstaller --clean file_compare_tool.spec`。

## 目录结构

```
项目根
├── file_compare_tool.py      # GUI 入口(对比 Tab + 下载 Tab)
├── compare_dirs.py           # 核心对比引擎(扫描/MD5/相似度/删除/剪切/CSV, 含 CLI)
├── session_store.py          # 断点会话库(对比进度 + 操作任务 + 结果明细, SQLite)
├── download_tabs.py          # SSH 目录下载 / 数据库路径下载(与对比逻辑解耦)
├── requirements.txt
├── README.md
│
├── logs/                     # 运行日志 (自动创建)
│   ├── local-local/          # 本地对比 Tab 的日志
│   │   ├── ops/              #   操作审计日志 + 任务库(tasks_*.db)
│   │   └── sessions/         #   对比断点库(*.db) + 结果明细库(*_results.db)
│   ├── remote-remote/        # 远程对比 Tab 的日志
│   ├── local-remote/         # 本地↔远程 Tab 的日志
│   ├── remote-remote-cross/  # 跨服务器远程对比 Tab 的日志
│   ├── ssh-download/         # SSH 下载日志(旧版断点库 resume.db, 可删除)
│   └── db-download/          # 数据库路径下载断点库(resume.db)
│
└── dist/
    └── file_compare_tool.exe
```

## 界面

六个顶层 Tab:① 本地对比 / ② 远程对比 / ③ 本地↔远程对比 / ④ SSH 目录下载 / ⑤ 数据库路径下载 / ⑥ 跨服务器远程对比。对比类 Tab 切换互不影响,每个 Tab 内部固定 **左右各占一半**(可拖动分割条微调):

```
┌─ ① 本地对比 ─┬─ ② 远程对比 ─┬─ ③ 本地↔远程 ─┬─ ④ SSH下载 ─┬─ ⑤ 数据库下载 ─┬─ ⑥ 跨服务器 ─┐
│                                                                                            │
│ ┌──── 左侧 50% ────┬──── 右侧 50% ────┐                                                   │
│ │ SSH 连接(*远程)  │ 运行日志          │                                                   │
│ │ 主机/端口/用户/密码│   (连接/扫描/对比 │                                                   │
│ │ 目录对比配置      │    全过程输出)    │                                                   │
│ │  side A [目录]   │                   │                                                   │
│ │  side B [目录]   │ ────────────────  │                                                   │
│ │  ＋添加/删除/清空 │ 操作日志          │                                                   │
│ │  目录对列表       │   (删除/剪切明细, │                                                   │
│ │  导出CSV/阈值/并发│    执行时自动切页) │                                                   │
│ │ ▶开始 ■中止 进度  │                   │                                                   │
│ │ 结果 Tab ×7       │                   │                                                   │
│ │ 文件操作区        │                   │                                                   │
│ └──────────────────┴───────────────────┘                                                   │
└────────────────────────────────────────────────────────────────────────────────────────────┘
```

- ④⑤ 为独立功能页:自上而下依次是连接配置、查询/目录配置、执行按钮、日志区,与对比逻辑互不干扰
- ⑥ 跨服务器 Tab 在左侧提供 **两套** SSH 连接配置(side A / side B 各一台主机)
- 窗口按屏幕可用区域自适应并居中,小屏(1366×768)也不会裁掉底部控件
- 结果表格占左侧剩余高度;每页最多渲染 3000 行,完整数据看 CSV
- 对比类 Tab 右侧「运行日志 / 操作日志」两个页签,点「执行操作」会自动切到操作日志页

## 断点续跑 / 断点续操作 / 断点续传

全部进度保存在 SQLite,不依赖内存,支持百万级以上文件:

| 类型 | 位置 | 说明 |
|---|---|---|
| 对比断点 | `logs/<mode>/sessions/*.db` | 每比完一个文件即写入;`done` 表按路径 CRC32 哈希分 16 张分片表 |
| 操作任务 | `logs/<mode>/ops/tasks_*.db` | 执行前整批写入(status=pending),每 5000 条提交一次 |
| 结果明细 | `logs/<mode>/sessions/*_results.db` | 逐条保存全部结果,不设条数上限 |
| 下载续传 | `logs/db-download/resume.db` | 数据库下载记录每个相对路径的完成/失败状态,重开可继续 |

库文件名包含对比目录信息,例如 `local-local_照片~照片备份_1a2b3c4d5e6f7788.db`、`tasks_local-local_delete_照片~照片备份_1a2b3c4d5e6f_0123456789abcdef.db`,方便直接在目录中辨认属于哪次对比;末尾哈希仍用于保证唯一性。

**结果明细库**:每轮对比同时写入 `sessions/<同名>_results.db`,逐条保存全部结果(不设条数上限)。
「执行操作」与「导出本页 CSV」都从明细库流式读取,因此**对比出多少条就能操作/导出多少条**,不再受内存中每类 20 万条保留限制;界面表格仍只渲染前 3000 行,完整数据看明细库或全局 CSV。跨目录重复路径(ST_A/ST_B)同样全量落盘,导出不受 20 万条限制。

**对比断点**

- 每比对完一个文件就写入断点库;`done` 表按路径的 CRC32 哈希分成 16 张分片表,单表不会随总量无限膨胀
- 再次对比相同目录对时会提示「继续上次进度 / 重新开始」
  - 继续:跳过已完成的 MD5 与比对,只处理剩余部分
  - 重新开始:清空进度,并分配新的对比轮次号
- 限制:目录扫描仍会重做(确保文件变化能被发现),跳过的只是最耗时的 MD5 计算与比对

**操作断点**

- 执行前把整批文件写入任务表(status=pending),每 5000 条事务提交一次
- 关闭软件后重新打开,继续执行同一批任务会从剩余项接着做
- 任务库与「对比轮次」绑定:
  - 同一轮对比(含续跑)复用同一任务库,避免重复操作
  - 重新对比并选择「重新开始」会生成新任务库,可重新执行
- 失败/跳过的任务在下次执行时自动重置为待执行,已成功的保持不变

**下载续传**

- ④ SSH 下载:高速模式(tar 流式)下先流式扫描远程清单,只把本地缺失/大小不一致的文件打包传输,中断后重跑只传剩余文件,不会重传已完成内容;关闭高速模式后走 `find` 流式列举 + SFTP 并发,`.part` 从已有偏移续传
- ⑤ 数据库下载:任务键由数据库、SQL、前缀、本地目录等参数共同生成,参数不变即可续传
- 数据库下载页的「清零重来」会清空对应任务的断点记录后从头下载

**清理**:不再需要的记录可直接删除 `logs/<mode>/sessions/`(含 `*_results.db`)、`logs/<mode>/ops/tasks_*.db`,以及 `logs/db-download/resume.db`;`logs/ssh-download/resume.db` 为旧版遗留文件,可直接删除。

## 亿级模式(千万~上亿文件)

界面参数行勾选 **「亿级模式(分桶,低内存)」**,或 CLI 加 `--external`。原理:

```
扫描(流式) ──按 crc32(相对路径)%256 分桶落盘──> 256 个桶文件 (size\t路径)
                                     │
            逐桶加载 A/B 两桶 -> 归并求 仅A/仅B/交集
                                     │
                    交集先比 size: 不同 -> 直接 DIFFERS(不算哈希)
                    相同 -> 只对这批算 MD5 -> 一致/相似/不同
```

| 项 | 普通模式 | 亿级模式 |
|---|---|---|
| 内存 | 路径字典全量常驻(1000 万≈10GB+) | 只保留单个桶(≈总数/256),1 亿文件约 400MB |
| MD5 计算 | 所有同名文件 | 只算「同名且同尺寸」的,常省 60–90% |
| 跨目录重复路径分析 | 支持 | 跳过(需全量路径常驻),运行日志会提示 |
| 相似度二次比对 | 全量 | 全量(仅同尺寸/图片候选,不设次数上限) |
| 磁盘临时占用 | 无 | 每侧约 路径总长+20 字节/文件,结束后自动清理 |

建议:1000 万文件以下不必开;上千万、上亿务必开,并配合增大 `远程并发`。

## 性能

| 场景 | 策略 |
|---|---|
| 本地双侧 MD5 | ThreadPoolExecutor 两侧并发算 |
| 远程双侧 MD5 | `xargs -P` 两侧独立批量 md5sum |
| 混合模式 | 远程侧 `xargs -P`,本地侧线程池,两侧 MD5 并发对比 |
| 百万级 | CSV 边比边写 + 结果明细库全量落盘 + 界面渲染上限 3000 行(内存仅保留前 20 万条供展示) |
| 相似度二次比对 | 单侧流式读取(图片逐张解码、文本增量分块),全局 512MB 内存预算;全量内容,不限制文件大小/文本长度 |
| 批量文件操作 | 本地按批删除/剪切,远程按批下发脚本,避免逐条 SSH 往返 |
| SSH / HTTP 下载 | 高速模式远程 `tar` 单流,吞吐由带宽决定,不受文件数影响;普通模式 `find` 流式列举 + 有界队列流水线;均已存在文件自动跳过 |

## CLI(可选)

`compare_dirs.py` 可脱离 GUI 直接运行,支持 `local-local` 与 `remote-remote`:

```powershell
# 本地 vs 本地
python compare_dirs.py local-local --pair "D:\prod|D:\backup" --output report.csv

# 远程 vs 远程(同一主机)
python compare_dirs.py remote-remote --host 10.0.0.5 --user root --password xxx `
  --pair "/data/releases|/data/backup/20261117" --compare-level sim --external
```

常用参数:`--threshold`(相似度阈值)、`--compare-level path|md5|sim`、`--hash-workers`、`--remote-jobs`、`--external`(亿级模式)、`--output`(CSV)。

## 依赖说明

| 包 | 版本 | 用途 |
|---|---|---|
| paramiko | ≥3.4.0 | SSH 连接、SFTP 读取/下载、远程命令执行(纯本地对比模式不需要) |
| cryptography | ≥42.0.0 | paramiko 的底层加密依赖 |
| Pillow | ≥10.0.0 | 图片相似度 dHash 计算(可选,未装时图片只能判定"不同") |
| pymysql | ≥1.1.0 | 「数据库路径下载」连接 MySQL(按需导入) |
| psycopg2-binary | ≥2.9.0 | 「数据库路径下载」连接 PostgreSQL(可选,未装则该类型不可用) |
| pyinstaller | ≥6.0 | 仅打包 exe 时需要,不写进 requirements.txt |

Python 版本:3.10+(推荐 3.12)。

断点会话库与下载续传库使用 **sqlite3**,属于 Python 标准库,无需额外安装。

## 注意

- 窗口尺寸按屏幕自动计算并居中;最小 980×620,1366×768 笔记本可完整显示
- `--noconsole` 打包模式下运行时 Python traceback 不会弹黑窗口,遇到闪退用 `--console` 重打包定位
- 单文件模式首次启动要解压到 `%TEMP%\_MEIxxxxxx`,首次慢 2-5 秒
- 打包务必先删 `build/`、`dist/`、`*.spec` 并加 `--clean`,否则可能残留旧 PYZ 导致启动报
  `Error -3 while decompressing data: incorrect header check`
- 若使用 PostgreSQL 下载,需先安装 `psycopg2-binary` 并重新打包(把 `psycopg2` 加入 hidden-import)
- 在只读位置(如 `C:\Program Files`)运行时请通过 GUI 的 CSV 浏览按钮改报告路径
- 远程模式所有远程路径用 `/` 分隔(POSIX 风格);本地↔远程模式固定 **side A=本地、side B=远程**;跨服务器模式两侧均为远程
- 跨 Windows 卷剪切(如 D: → E:)内部会退化为复制+删除,耗时较长
- 六个 Tab 的日志互不干扰,各自存放在 `logs/` 下对应子目录

## 安全说明

- SSH 密码**不写入配置文件、不写入日志、不硬编码在源码中**,仅在内存中用于本次连接
- 会话库 / 任务库 / 下载续传库只保存文件路径、MD5 与执行状态,不保存文件内容
- 远程临时清单文件位于 `/tmp/.cmp_*`,文件名含 PID 与随机串,创建后尝试 `chmod 600`,用完即删
- 远程命令中的路径统一经 `shlex.quote` 转义,避免 shell 注入
- 连接时优先加载本机 `known_hosts` 校验主机指纹;未知主机按原行为放行(便于首次连接)
- 数据库路径下载仅允许 `SELECT` / `SHOW` / `WITH` 查询,不执行写操作
- 下载的相对路径统一经 `norm_rel` 规范化,拒绝包含 `..` 的路径,避免目录穿越
