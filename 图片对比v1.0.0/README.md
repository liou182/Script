# 文件对比工具

一个带图形界面的多模式目录对比工具,支持 **本地↔本地**、**远程↔远程**、**本地↔远程** 三种场景,结果可分类导出、按类别/目标侧执行删除或剪切归档,操作全程审计日志。

## 功能

| 模式 | 说明 | 典型场景 |
|---|---|---|
| **本地对比** | Windows 本地两个(及多个)目录对比 | D:\prod ↔ D:\backup,D:\data ↔ E:\data_copy |
| **远程对比** | 同一 SSH 主机上两个(及多个)Linux 目录对比 | /data/releases ↔ /data/backup/20261117 |
| **本地↔远程** | 本地 Windows 目录 vs 远程 SSH 主机上 Linux 目录 | D:\prod ↔ /data/releases |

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
- 每次操作自动生成审计日志和 CSV 明细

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
# 打包(首次)
python -m PyInstaller --onefile --noconsole --name file_compare_tool ^
  --hidden-import=paramiko ^
  --hidden-import=cryptography ^
  --hidden-import=nacl --hidden-import=bcrypt ^
  --hidden-import=pycparser --hidden-import=cffi ^
  --hidden-import=PIL --hidden-import=PIL.Image ^
  --collect-submodules=paramiko --collect-submodules=cryptography ^
  file_compare_tool.py

# 产物
dist\file_compare_tool.exe   ← 单文件,无控制台
```

## 目录结构

```
项目根
├── file_compare_tool.py      # GUI 入口
├── compare_dirs.py           # 核心对比引擎
├── requirements.txt
├── README.md
│
├── logs/                     # 运行日志 (自动创建)
│   ├── local-local/          # 本地对比 Tab 的日志
│   │   └── ops/              #   该 Tab 下的操作审计日志
│   ├── remote-remote/        # 远程对比 Tab 的日志
│   └── local-remote/         # 本地↔远程 Tab 的日志
│
└── dist/
    └── file_compare_tool.exe
```

## 界面

```
┌─ ① 本地对比 ─────┬─ ② 远程对比 ─────┬─ ③ 本地↔远程对比 ─┐
│                  │                    │                   │
│  (各自完整独立)  │  SSH 配置          │  SSH 配置          │
│  目录对管理      │  目录对管理        │  目录对管理        │
│  CSV/阈值/并行   │  CSV/阈值/并行     │  CSV/阈值/并行     │
│  开始/中止       │  开始/中止         │  开始/中止         │
│  结果 Tab ×7     │  结果 Tab ×7      │  结果 Tab ×7       │
│  文件操作区      │  文件操作区        │  文件操作区        │
│  运行日志(右)    │  运行日志(右)      │  运行日志(右)      │
└──────────────────┴────────────────────┴───────────────────┘
```

## 性能

| 场景 | 策略 |
|---|---|
| 本地双侧 MD5 | ThreadPoolExecutor 两侧并发算 |
| 远程双侧 MD5 | `xargs -P` 两侧独立批量 md5sum |
| 混合模式 | 远程侧 `xargs -P`,本地侧线程池,两侧 MD5 并发对比 |
| 百万级 | CSV 边比边写 + 每类结果上限 20 万条 + 界面渲染上限 3000 行 |
| 相似度二次比对 | 惰性 provider + 单文件 16MB 读取上限,大文件直接跳过 |

## 依赖说明

| 包 | 版本 | 用途 |
|---|---|---|
| paramiko | ≥3.4.0 | SSH 连接、SFTP 文件读取、远程命令执行 |
| cryptography | ≥42.0.0 | paramiko 的底层加密依赖 |
| Pillow | ≥10.0.0 | 图片相似度 dHash 计算 (可选,未装自动跳过图片比对) |

Python 版本:3.10+ (推荐 3.12)。

## 注意

- `--noconsole` 打包模式下运行时 Python traceback 不会弹黑窗口,遇到闪退用 `--console` 重打包定位
- 单文件模式首次启动要解压到 `%TEMP%\_MEIxxxxxx`,首次慢 2-5 秒
- 在只读位置(如 `C:\Program Files`)运行时请通过 GUI 的 CSV 浏览按钮改报告路径
- 远程模式所有远程路径用 `/` 分隔 (POSIX 风格)
- 跨 Windows 卷剪切 (如 D: → E:) 内部会退化为复制+删除,耗时较长
