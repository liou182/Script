# CPU & Memory Burner (Windows)

一个使用 Go 编写的命令行工具，用于在 Windows（也适用于其他平台）上动态消耗 CPU 与内存资源，便于压测与验证监控告警。

## 构建

若已下载发行包，可直接运行 `burner.exe`，无需构建。若从源码构建：

```
go build -o burner.exe
```

从其他平台交叉编译为 Windows amd64：

```
set GOOS=windows
set GOARCH=amd64
go build -o burner.exe
```

## 使用示例

快速查看示例：

```
./burner.exe -V
```

满载 CPU，分配 2GB 内存，运行 1 分钟：

```
./burner.exe -cpu-workers 4 -cpu-load 100 -mem 2048 -duration 1m
```

75% CPU 负载（按周期忙闲），逐步以每秒 256MB 速度分配，总计 1GB，持续写入内存：

```
./burner.exe -cpu-workers 2 -cpu-load 75 -mem 1024 -mem-rate 256 -mem-churn
```

仅内存压测，一次性分配 4GB：

```
./burner.exe -mem 4096
```

提示：在 PowerShell 中可使用同样语法；相对路径下以 `./` 前缀运行。

### 使用配置文件启动

支持从配置文件加载参数：

```
./burner.exe -F ./burner.conf
```

配置文件采用 `key=value` 格式（支持 `#` 或 `;` 注释），示例：

```
# CPU 并发与负载
cpu-workers=4
cpu-load=75

# 内存总量与分配策略
mem=2048          # MB
mem-chunk=16      # MB
mem-rate=256      # MB/s，<=0 表示一次性分配
mem-churn=true    # 持续写内存以增加压力
mem-lock=true     # Linux上锁定内存，提升RSS（在Windows将被忽略）

# 运行时长
duration=1m
```

说明：
- 配置文件的参数会作为默认值，命令行传入的参数会覆盖配置文件（CLI 优先）。
- 支持 `-F ./path/to/conf` 与 `-config ./path/to/conf` 两种方式。

## 参数说明

- `-cpu-workers`：CPU 并发 goroutine 数量，默认等于 CPU 核心数。
- `-cpu-load`：CPU 负载百分比(0-100)，100=满载；低于 100 通过忙闲周期控制。
- `-gomaxprocs`：设置 Go 运行时的并行度，默认使用 `cpu-workers`。
- `-mem`：目标内存消耗总量，单位 MB，默认不分配。
- `-mem-chunk`：分块分配大小，单位 MB，默认 16MB。
- `-mem-rate`：内存分配速率，单位 MB/s；<=0 表示一次性分配完成。
- `-mem-churn`：是否持续写入已分配内存，以增加内存带宽/缓存压力。
- `-mem-lock`：在 Linux 上使用 mlock 锁定内存（Windows 将忽略）。
- `-duration`：运行时长，支持 `30s`/`5m`/`1h` 等；为空表示直到被终止。
- `-V` / `-examples`：显示常用示例命令并退出。

## 注意事项

- 请谨慎使用在生产环境。该程序会显著消耗系统资源。
- 内存分配会触碰每页以确保实际物理映射，不仅仅是虚拟保留。
- 在 Windows 上 `-mem-lock` 与“降低优先级”选项不会生效（仅 Linux 有效）。
- CPU 负载通过固定周期（默认 100ms）的忙闲占比实现，可能随系统调度略有波动。
- 退出方式：到达 `-duration` 或使用 Ctrl+C 终止。