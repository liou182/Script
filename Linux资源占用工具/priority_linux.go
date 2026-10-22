//go:build linux

package main

import (
    "fmt"
    "golang.org/x/sys/unix"
)

// setLowestPriority 在Linux上设置最低优先级。
// 为兼容不同libc与内核版本，这里仅设置nice=19（最低）。
// 若需要SCHED_IDLE，可在外部使用 `chrt -i` 运行。
func setLowestPriority() error {
    if err := unix.Setpriority(unix.PRIO_PROCESS, 0, 19); err != nil {
        return fmt.Errorf("设置nice(19)失败: %v", err)
    }
    return nil
}