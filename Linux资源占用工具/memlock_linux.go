//go:build linux

package main

import (
    "golang.org/x/sys/unix"
)

// lockBlock 在Linux上锁定内存页，避免被交换或回收。
// 需要有合适的RLIMIT_MEMLOCK限制或CAP_IPC_LOCK权限。
func lockBlock(b []byte) error {
    return unix.Mlock(b)
}