//go:build !linux

package main

// 非Linux平台无实际锁定操作。
func lockBlock(b []byte) error { return nil }