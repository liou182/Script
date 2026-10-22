package main

import (
    "bufio"
    "flag"
    "fmt"
    "os"
    "os/signal"
    "path/filepath"
    "runtime"
    "strconv"
    "strings"
    "sync"
    "syscall"
    "time"
)

// pageSize 内存触碰页大小（字节），用于确保物理映射与写入压力。
const pageSize = 4096

type config struct {
    cpuWorkers  int    // CPU并发goroutine数量
    cpuLoad     int    // CPU负载百分比(0-100)
    gomaxprocs  int    // 自定义GOMAXPROCS，<=0则使用cpuWorkers
    memMB       int    // 目标内存消耗(MB)
    memChunkMB  int    // 分配块大小(MB)
    memRateMB   float64 // 内存分配速率(MB/s)，<=0表示一次性分配
    churn       bool   // 是否持续写入内存(抖动)
    duration    time.Duration // 运行时长，0表示一直运行到收到信号
    memLock     bool   // 在Linux上锁定内存(mlock)，确保物理占用
    showExamples bool  // 显示示例并退出（-V）
    configPath  string // 配置文件路径（-F 或 -config）
}

func parseFlags() config {
    // 预扫描配置文件路径（支持 -F path / -F=path / -config path / -config=path）
    cfgPath := preScanConfigPath(os.Args[1:])

    // 默认值
    cfg := config{
        cpuWorkers: runtime.NumCPU(),
        cpuLoad:    100,
        gomaxprocs: 0,
        memMB:      0,
        memChunkMB: 16,
        memRateMB:  0,
        churn:      false,
        memLock:    false,
        duration:   0,
        configPath: cfgPath,
    }

    // 若有配置文件，先加载覆盖默认
    if cfgPath != "" {
        if err := loadConfigFromFile(cfgPath, &cfg); err != nil {
            fmt.Fprintf(os.Stderr, "加载配置文件失败(%s): %v\n", cfgPath, err)
            os.Exit(2)
        }
    }

    // 使用当前cfg值作为flag默认，实现“CLI覆盖配置文件”的优先级
    var durationStr string
    if cfg.duration > 0 {
        durationStr = cfg.duration.String()
    }

    // 也注册 -F / -config 以供用户查看帮助，但实际解析已在预扫描完成
    flag.StringVar(&cfg.configPath, "F", cfg.configPath, "从配置文件加载参数。例如: -F ./burner.conf")
    flag.StringVar(&cfg.configPath, "config", cfg.configPath, "从配置文件加载参数。例如: -config ./burner.conf")

    flag.IntVar(&cfg.cpuWorkers, "cpu-workers", cfg.cpuWorkers, "CPU并发goroutine数量，默认为CPU核心数")
    flag.IntVar(&cfg.cpuLoad, "cpu-load", cfg.cpuLoad, "CPU负载百分比(0-100)，100表示满载")
    flag.IntVar(&cfg.gomaxprocs, "gomaxprocs", cfg.gomaxprocs, "设置GOMAXPROCS，<=0则使用cpu-workers值")
    flag.IntVar(&cfg.memMB, "mem", cfg.memMB, "目标内存消耗，单位MB，0表示不分配")
    flag.IntVar(&cfg.memChunkMB, "mem-chunk", cfg.memChunkMB, "内存分块分配的块大小，单位MB")
    flag.Float64Var(&cfg.memRateMB, "mem-rate", cfg.memRateMB, "内存分配速率，单位MB/s，<=0表示一次性分配")
    flag.BoolVar(&cfg.churn, "mem-churn", cfg.churn, "是否持续写入已分配内存以增加压力")
    flag.BoolVar(&cfg.memLock, "mem-lock", cfg.memLock, "在Linux上使用mlock锁定内存，确保显示为已用(RSS)并避免被回收/交换")
    flag.BoolVar(&cfg.showExamples, "V", false, "显示常用示例命令并退出")
    flag.BoolVar(&cfg.showExamples, "examples", false, "显示常用示例命令并退出（同 -V）")
    flag.StringVar(&durationStr, "duration", durationStr, "运行时长，例如30s、5m、1h；为空表示直到被终止")

    flag.Parse()

    // 解析duration
    if durationStr != "" {
        d, err := time.ParseDuration(durationStr)
        if err != nil {
            fmt.Fprintf(os.Stderr, "无效的duration: %v\n", err)
            os.Exit(2)
        }
        cfg.duration = d
    }

    // 修正边界
    if cfg.cpuLoad < 0 {
        cfg.cpuLoad = 0
    }
    if cfg.cpuLoad > 100 {
        cfg.cpuLoad = 100
    }
    if cfg.memChunkMB <= 0 {
        cfg.memChunkMB = 16
    }
    if cfg.cpuWorkers < 0 {
        cfg.cpuWorkers = 0
    }

    return cfg
}

// 预扫描命令行，获取配置文件路径。
// 与 flag 包行为一致：重复出现时取最后一个；支持单/双横线（-F/--F/-config/--config）。
func preScanConfigPath(args []string) string {
    path := ""
    for i := 0; i < len(args); i++ {
        a := args[i]
        switch {
        case a == "-F" || a == "--F" || a == "-config" || a == "--config":
            if i+1 < len(args) {
                path = args[i+1]
            }
        case strings.HasPrefix(a, "-F=") || strings.HasPrefix(a, "--F="):
            path = strings.TrimPrefix(a, "--F=")
            path = strings.TrimPrefix(path, "-F=")
        case strings.HasPrefix(a, "-config=") || strings.HasPrefix(a, "--config="):
            path = strings.TrimPrefix(a, "--config=")
            path = strings.TrimPrefix(path, "-config=")
        }
    }
    return path
}

// 加载 key=value 配置文件，支持注释(#或;)与空行。
// 允许的键：cpu-workers, cpu-load, gomaxprocs, mem, mem-chunk, mem-rate, mem-churn, mem-lock, duration
func loadConfigFromFile(path string, cfg *config) error {
    f, err := os.Open(path)
    if err != nil {
        return err
    }
    defer f.Close()

    scanner := bufio.NewScanner(f)
    lineNo := 0
    for scanner.Scan() {
        lineNo++
        line := strings.TrimSpace(scanner.Text())
        if line == "" || strings.HasPrefix(line, "#") || strings.HasPrefix(line, ";") {
            continue
        }
        // 支持 key = value 与 key=value
        if idx := strings.Index(line, "="); idx != -1 {
            key := strings.TrimSpace(line[:idx])
            val := strings.TrimSpace(line[idx+1:])
            val = stripInlineComments(val)
            if err := applyConfigKV(cfg, key, val); err != nil {
                return fmt.Errorf("%s:%d: %v", filepath.Base(path), lineNo, err)
            }
        }
    }
    if err := scanner.Err(); err != nil {
        return err
    }
    return nil
}

// 去除行内注释 (# 或 ;)，仅保留注释前的内容
func stripInlineComments(s string) string {
    for _, sep := range []string{"#", ";"} {
        if i := strings.Index(s, sep); i != -1 {
            s = strings.TrimSpace(s[:i])
        }
    }
    return s
}

func applyConfigKV(cfg *config, key, val string) error {
    key = strings.ToLower(key)
    val = strings.TrimSpace(val)
    if val == "" {
        // 空值：duration 表示"不设时长直到信号退出"，其余键忽略（保持当前值）
        if key == "duration" {
            cfg.duration = 0
        }
        return nil
    }
    switch key {
    case "cpu-workers":
        v, err := strconv.Atoi(val)
        if err != nil {
            return fmt.Errorf("cpu-workers需为整数: %v", err)
        }
        cfg.cpuWorkers = v
    case "cpu-load":
        v, err := strconv.Atoi(val)
        if err != nil {
            return fmt.Errorf("cpu-load需为整数: %v", err)
        }
        cfg.cpuLoad = v
    case "gomaxprocs":
        v, err := strconv.Atoi(val)
        if err != nil {
            return fmt.Errorf("gomaxprocs需为整数: %v", err)
        }
        cfg.gomaxprocs = v
    case "mem":
        v, err := strconv.Atoi(val)
        if err != nil {
            return fmt.Errorf("mem需为整数(MB): %v", err)
        }
        cfg.memMB = v
    case "mem-chunk":
        v, err := strconv.Atoi(val)
        if err != nil {
            return fmt.Errorf("mem-chunk需为整数(MB): %v", err)
        }
        cfg.memChunkMB = v
    case "mem-rate":
        v, err := strconv.ParseFloat(val, 64)
        if err != nil {
            return fmt.Errorf("mem-rate需为小数(MB/s): %v", err)
        }
        cfg.memRateMB = v
    case "mem-churn":
        b, err := parseBool(val)
        if err != nil {
            return fmt.Errorf("mem-churn需为布尔: %v", err)
        }
        cfg.churn = b
    case "mem-lock":
        b, err := parseBool(val)
        if err != nil {
            return fmt.Errorf("mem-lock需为布尔: %v", err)
        }
        cfg.memLock = b
    case "duration":
        d, err := time.ParseDuration(val)
        if err != nil {
            return fmt.Errorf("duration格式错误: %v", err)
        }
        cfg.duration = d
    default:
        return fmt.Errorf("未知配置键: %s", key)
    }
    return nil
}

func parseBool(s string) (bool, error) {
    switch strings.ToLower(strings.TrimSpace(s)) {
    case "true", "1", "yes", "on":
        return true, nil
    case "false", "0", "no", "off":
        return false, nil
    default:
        return false, fmt.Errorf("无法解析布尔值: %q", s)
    }
}

func main() {
    cfg := parseFlags()

    // 若请求示例，则打印后退出
    if cfg.showExamples {
        printExamples()
        return
    }

    // 设置GOMAXPROCS
    gomax := cfg.gomaxprocs
    if gomax <= 0 {
        gomax = cfg.cpuWorkers
        if gomax <= 0 {
            gomax = runtime.NumCPU()
        }
    }
    runtime.GOMAXPROCS(gomax)

    // 在Linux上尝试设置最低优先级（nice=19）
    if runtime.GOOS == "linux" {
        if err := setLowestPriority(); err != nil {
            fmt.Printf("设置Linux最低优先级失败: %v\n", err)
        } else {
            fmt.Println("已尝试设置最低优先级：nice=19")
        }
    }

    fmt.Printf("启动参数: cpu-workers=%d cpu-load=%d gomaxprocs=%d mem=%dMB mem-chunk=%dMB mem-rate=%.2fMB/s churn=%v mem-lock=%v duration=%v\n",
        cfg.cpuWorkers, cfg.cpuLoad, gomax, cfg.memMB, cfg.memChunkMB, cfg.memRateMB, cfg.churn, cfg.memLock, cfg.duration)

    // 处理信号与上下文
    done := make(chan struct{})
    stop := make(chan struct{})
    // 增加对 SIGHUP 的处理：在 Linux 下忽略，以便终端关闭后继续运行
    sigCh := make(chan os.Signal, 2)
    if runtime.GOOS == "linux" {
        signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
    } else {
        signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
    }

    // stop 只关闭一次：duration 定时器与信号 goroutine 都可能触发退出，
    // 直接 close(stop) 会在两者先后到达时触发 panic: close of closed channel。
    var closeStopOnce sync.Once
    closeStop := func() {
        closeStopOnce.Do(func() { close(stop) })
    }

    // 定时器取消
    if cfg.duration > 0 {
        time.AfterFunc(cfg.duration, func() {
            fmt.Println("到达duration，退出...")
            closeStop()
        })
    }

    // 信号取消：忽略 Linux 的 SIGHUP，其余信号触发退出
    go func() {
        for {
            select {
            case s := <-sigCh:
                if runtime.GOOS == "linux" && s == syscall.SIGHUP {
                    fmt.Println("收到SIGHUP（终端关闭），忽略，继续运行...")
                    continue
                }
                fmt.Printf("收到信号: %v，准备退出...\n", s)
                closeStop()
                return
            case <-done:
                return
            }
        }
    }()

    // 分配前预检：Linux 下若目标内存远超可用内存，先警告（避免 make OOM 直接崩溃）
    warnIfLikelyOOM(cfg.memMB)

    // 启动CPU负载
    startCPU(stop, cfg.cpuWorkers, cfg.cpuLoad)

    // 分配内存
    blocks := allocateMemory(stop, cfg.memMB, cfg.memChunkMB, cfg.memRateMB, cfg.memLock)
    if cfg.churn && len(blocks) > 0 {
        startChurn(stop, blocks)
    }

    // 阻塞直到停止
    <-stop
    close(done)
    fmt.Println("程序已退出。")
}

// startCPU 以指定并发与负载百分比消耗CPU。
// 负载通过忙闲周期控制：默认以100ms为一个周期，忙占load%，闲占(100-load)%。
func startCPU(stop <-chan struct{}, workers int, load int) {
    if workers <= 0 || load <= 0 {
        return
    }

    cycle := 100 * time.Millisecond
    busyFrac := float64(load) / 100.0
    busy := time.Duration(float64(cycle) * busyFrac)
    idle := cycle - busy

    for i := 0; i < workers; i++ {
        go func(id int) {
            if load >= 100 { // 满载
                for {
                    select {
                    case <-stop:
                        return
                    default:
                        // 忙循环，偶尔让出检查stop
                        // 使用短暂的忙段以便响应停止
                        spinUntil(stop, 5*time.Millisecond)
                    }
                }
            } else { // 部分负载
                idleTimer := time.NewTimer(idle)
                defer idleTimer.Stop()
                for {
                    start := time.Now()
                    for time.Since(start) < busy {
                        select {
                        case <-stop:
                            return
                        default:
                            // 忙循环
                        }
                    }
                    // 空闲（复用 timer，避免每周期新建）
                    if !idleTimer.Stop() {
                        select {
                        case <-idleTimer.C:
                        default:
                        }
                    }
                    idleTimer.Reset(idle)
                    select {
                    case <-stop:
                        return
                    case <-idleTimer.C:
                    }
                }
            }
        }(i)
    }
}

// spinUntil 忙循环直到指定时长或收到停止信号。
func spinUntil(stop <-chan struct{}, d time.Duration) {
    deadline := time.Now().Add(d)
    for time.Now().Before(deadline) {
        select {
        case <-stop:
            return
        default:
        }
    }
}

// warnIfLikelyOOM 在 Linux 下粗略预估可用内存（含swap），
// 目标分配明显超过时给出警告。仅提示，不阻止分配。
func warnIfLikelyOOM(totalMB int) {
    if runtime.GOOS != "linux" || totalMB <= 0 {
        return
    }
    data, err := os.ReadFile("/proc/meminfo")
    if err != nil {
        return
    }
    var memAvailableKB, swapFreeKB int64
    for _, line := range strings.Split(string(data), "\n") {
        fields := strings.Fields(line)
        if len(fields) < 2 {
            continue
        }
        switch fields[0] {
        case "MemAvailable:":
            memAvailableKB, _ = strconv.ParseInt(fields[1], 10, 64)
        case "SwapFree:":
            swapFreeKB, _ = strconv.ParseInt(fields[1], 10, 64)
        }
    }
    usableKB := memAvailableKB + swapFreeKB
    needKB := int64(totalMB) * 1024
    if usableKB > 0 && needKB > usableKB {
        fmt.Printf("警告: 目标内存 %dMB 可能超过系统可用内存(约 %.1fGB 含swap)，继续分配可能触发 OOM 崩溃\n",
            totalMB, float64(usableKB)/1024/1024)
    }
}

// allocateMemory 分配指定大小的内存，总量为totalMB，分块大小为chunkMB。
// 若rateMB<=0，则一次性分配；否则按速率(每秒)逐步分配。
func allocateMemory(stop <-chan struct{}, totalMB, chunkMB int, rateMB float64, memLock bool) [][]byte {
    if totalMB <= 0 {
        return nil
    }
    totalBytes := int64(totalMB) * 1024 * 1024
    chunkBytes := int64(chunkMB) * 1024 * 1024
    // chunkMB 已在 parseFlags 修正为正数，此处不再重复兜底

    var blocks [][]byte
    var allocated int64

    touchChunk := func(b []byte) {
        // 每页触碰一次，确保物理映射，减少仅虚拟保留的情况
        for i := 0; i < len(b); i += pageSize {
            b[i]++
        }
    }

    if rateMB <= 0 { // 一次性分配
        for allocated < totalBytes {
            // 分配期间也响应停止信号，避免大内存分配无法中断
            select {
            case <-stop:
                fmt.Printf("内存分配中断: %d/%d MB\n", allocated/1024/1024, totalBytes/1024/1024)
                return blocks
            default:
            }
            // 处理最后一块不足chunk大小的情况
            size := chunkBytes
            remain := totalBytes - allocated
            if remain < size {
                size = remain
            }
            if size <= 0 {
                break
            }
            blk := make([]byte, size)
            touchChunk(blk)
            if memLock {
                if err := lockBlock(blk); err != nil {
                    fmt.Printf("mlock失败: %v\n", err)
                }
            }
            blocks = append(blocks, blk)
            allocated += size
            fmt.Printf("内存分配进度: %d/%d MB\n", allocated/1024/1024, totalBytes/1024/1024)
        }
        return blocks
    }

    // 逐步按速率分配
    allocPerSec := int64(rateMB * 1024 * 1024)
    if allocPerSec <= 0 {
        allocPerSec = chunkBytes
    }

    ticker := time.NewTicker(time.Second)
    defer ticker.Stop()

    for allocated < totalBytes {
        select {
        case <-stop:
            return blocks
        case <-ticker.C:
            toAlloc := allocPerSec
            if remain := totalBytes - allocated; remain < toAlloc {
                toAlloc = remain
            }
            var allocatedThis int64
            for allocatedThis < toAlloc {
                size := chunkBytes
                if left := toAlloc - allocatedThis; left < size {
                    size = left
                }
                if size <= 0 {
                    break
                }
                blk := make([]byte, size)
                touchChunk(blk)
                if memLock {
                    if err := lockBlock(blk); err != nil {
                        fmt.Printf("mlock失败: %v\n", err)
                    }
                }
                blocks = append(blocks, blk)
                allocatedThis += size
                allocated += size
            }
            fmt.Printf("内存分配进度: %d/%d MB\n", allocated/1024/1024, totalBytes/1024/1024)
        }
    }

    return blocks
}

// startChurn 持续写入已分配内存，制造内存带宽与缓存压力。
func startChurn(stop <-chan struct{}, blocks [][]byte) {
    go func() {
        for {
            for _, blk := range blocks {
                for i := 0; i < len(blk); i += pageSize {
                    blk[i]++
                }
                // 每块后检查停止信号，避免大内存时退出延迟
                select {
                case <-stop:
                    return
                default:
                }
            }
        }
    }()
}

// printExamples 打印参数说明与常用示例。
func printExamples() {
    fmt.Println("参数说明：")
    fmt.Println("- -cpu-workers    CPU并发goroutine数量，默认=CPU核心数")
    fmt.Println("- -cpu-load       CPU负载百分比(0-100)，100=满载，<100按周期忙闲")
    fmt.Println("- -gomaxprocs     Go并行度，<=0使用cpu-workers")
    fmt.Println("- -mem            目标内存总量(MB)；0=不分配")
    fmt.Println("- -mem-chunk      分块大小(MB)，默认16")
    fmt.Println("- -mem-rate       分配速率(MB/s)，<=0一次性分配")
    fmt.Println("- -mem-churn      持续写内存以增加带宽/缓存压力")
    fmt.Println("- -mem-lock       Linux上mlock提升RSS，防交换/回收（需权限/ulimit）")
    fmt.Println("- -duration       运行时长，例如30s/5m/1h；为空直到信号退出")
    fmt.Println("- -F/-config      从配置文件加载参数（key=value），CLI会覆盖配置")
    fmt.Println()

    fmt.Println("常用示例：")
    fmt.Println("1) 满载CPU + 2GB内存，运行1分钟：")
    fmt.Println("   burner -cpu-workers 4 -cpu-load 100 -mem 2048 -duration 1m")
    fmt.Println("2) 75% CPU负载，逐秒分配内存共1GB，并持续写入：")
    fmt.Println("   burner -cpu-workers 2 -cpu-load 75 -mem 1024 -mem-rate 256 -mem-churn")
    fmt.Println("3) 仅内存压测，一次性分配4GB：")
    fmt.Println("   burner -mem 4096")
    fmt.Println("4) 保证内存显示为已用（RSS提升），Linux启用mlock：")
    fmt.Println("   burner -mem 2048 -mem-lock")
    fmt.Println("   注意：可能需提升 'ulimit -l' 或具备 CAP_IPC_LOCK")
    fmt.Println("5) 降低进程优先级（Linux）：")
    fmt.Println("   nice -n 19 burner -cpu-load 50 -mem 1024")
    fmt.Println("6) 轻量自测（20秒）：")
    fmt.Println("   burner -cpu-load 50 -cpu-workers 2 -mem 256 -mem-rate 64 -mem-churn -duration 20s")
}