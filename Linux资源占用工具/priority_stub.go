//go:build !linux

package main

// 非Linux平台的占位实现：不做任何操作。
func setLowestPriority() error { return nil }