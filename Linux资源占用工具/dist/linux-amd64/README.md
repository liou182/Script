# CPU & Memory Burner (Go)

一个使用Go编写的命令行工具，用于在Linux（也适用于其他平台）上动态消耗CPU与内存资源，便于压测与验证监控告警。

## 构建

在当前目录构建：

```
go build -o burner
```

交叉编译为Linux amd64（在Windows或其他平台上）：

```
set GOOS=linux
set GOARCH=amd64
go build -o burner
```

或在类Unix Shell：

```
GOOS=linux GOARCH=amd64 go build -o burner
```

## 使用示例

快速查看示例：

```
./burner -V
```

满载CPU，分配2GB内存，运行1分钟：

```
./burner -cpu-workers 4 -cpu-load 100 -mem 2048 -duration 1m
```

75% CPU负载（按周期忙闲），逐步以每秒256MB速度分配，总计1GB，持续写入内存：

```
./burner -cpu-workers 2 -cpu-load 75 -mem 1024 -mem-rate 256 -mem-churn
```

仅内存压测，一次性分配4GB：

```
./burner -mem 4096
```

### 使用配置文件启动

支持从配置文件加载参数：

```
./burner -F ./burner.conf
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
mem-lock=true     # Linux上锁定内存，提升RSS

# 运行时长
duration=1m
```

说明：
- 配置文件的参数会作为默认值，命令行传入的参数会覆盖配置文件（CLI优先）。
- 支持 `-F ./path/to/conf` 与 `-config ./path/to/conf` 两种方式。

## 参数说明

- `-cpu-workers`：CPU并发goroutine数量，默认等于CPU核心数。
- `-cpu-load`：CPU负载百分比(0-100)，100=满载；低于100通过忙闲周期控制。
- `-gomaxprocs`：设置Go运行时的并行度，默认使用`cpu-workers`。
- `-mem`：目标内存消耗总量，单位MB，默认不分配。
- `-mem-chunk`：分块分配大小，单位MB，默认16MB。
- `-mem-rate`：内存分配速率，单位MB/s；<=0表示一次性分配完成。
- `-mem-churn`：是否持续写入已分配内存，以增加内存带宽/缓存压力。
- `-mem-lock`：在Linux上使用mlock锁定内存，确保显示为已用（提升RSS），并避免被交换/回收；需要足够的`RLIMIT_MEMLOCK`或权限。
- `-duration`：运行时长，支持`30s`/`5m`/`1h`等；为空表示直到收到SIGINT/SIGTERM终止。
- `-V` / `-examples`：显示常用示例命令并退出。

## 注意事项

- 请谨慎使用在生产环境。该程序会显著消耗系统资源。
- 内存分配会触碰每页以确保实际物理映射，不仅仅是虚拟保留。
- 如果需要在Linux上保证内存被视为“已用”，可加`-mem-lock`，但可能需要提升`ulimit -l`或使用具备CAP_IPC_LOCK的用户。
- CPU负载通过固定周期（默认100ms）的忙闲占比实现，可能随系统调度略有波动。
- 退出方式：到达`-duration`或发送`SIGINT`/`SIGTERM`（Ctrl+C）。