package main

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

var errUnsafePath = errors.New("非法的文件路径")

const (
	maxRelPathLen   = 1024
	maxRelSegments  = 16
	maxSegmentBytes = 128
)

// Windows 设备名，任何平台都一并拒绝，保证目录可跨平台迁移。
var reservedNames = map[string]bool{
	"CON": true, "PRN": true, "AUX": true, "NUL": true,
	"COM1": true, "COM2": true, "COM3": true, "COM4": true, "COM5": true,
	"COM6": true, "COM7": true, "COM8": true, "COM9": true,
	"LPT1": true, "LPT2": true, "LPT3": true, "LPT4": true, "LPT5": true,
	"LPT6": true, "LPT7": true, "LPT8": true, "LPT9": true,
}

func validateSegment(seg string) error {
	if seg == "" || seg == "." || seg == ".." {
		return errUnsafePath
	}
	if len(seg) > maxSegmentBytes {
		return errUnsafePath
	}
	for _, r := range seg {
		if r < 0x20 || r == 0x7f {
			return errUnsafePath
		}
		switch r {
		case ':', '*', '?', '"', '<', '>', '|', '/', '\\':
			return errUnsafePath
		}
	}
	if strings.HasSuffix(seg, ".") || strings.HasSuffix(seg, " ") {
		return errUnsafePath
	}
	base := seg
	if i := strings.IndexByte(base, '.'); i >= 0 {
		base = base[:i]
	}
	if reservedNames[strings.ToUpper(base)] {
		return errUnsafePath
	}
	return nil
}

// cleanRel 将浏览器提交的相对路径规范化为以 "/" 分隔的安全相对路径。
func cleanRel(p string) (string, error) {
	if len(p) > maxRelPathLen {
		return "", errUnsafePath
	}
	p = strings.ReplaceAll(p, "\\", "/")
	segs := strings.Split(p, "/")
	out := make([]string, 0, len(segs))
	for _, seg := range segs {
		if seg == "" || seg == "." {
			continue
		}
		if err := validateSegment(seg); err != nil {
			return "", err
		}
		out = append(out, seg)
	}
	if len(out) == 0 || len(out) > maxRelSegments {
		return "", errUnsafePath
	}
	return strings.Join(out, "/"), nil
}

// within 判断 target 是否位于 root 目录内部。
func within(root, target string) bool {
	rel, err := filepath.Rel(root, target)
	if err != nil {
		return false
	}
	if rel == "." {
		return true
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) && !filepath.IsAbs(rel)
}

// safeTarget 把已验证的相对路径拼到 root 下，并再次校验未逃逸出 root。
func safeTarget(root, rel string) (string, error) {
	clean, err := cleanRel(rel)
	if err != nil {
		return "", err
	}
	target := filepath.Join(root, filepath.FromSlash(clean))
	if !within(root, target) {
		return "", errUnsafePath
	}
	return target, nil
}

// resolveBaseDir 将管理端配置的上传根目录转换为绝对路径并创建。
func resolveBaseDir(dir string) (string, error) {
	abs, err := filepath.Abs(dir)
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(abs, 0o750); err != nil {
		return "", err
	}
	fi, err := os.Stat(abs)
	if err != nil {
		return "", err
	}
	if !fi.IsDir() {
		return "", errors.New("目标路径不是目录")
	}
	// 解析符号链接后的真实路径，后续包含性判断都基于它。
	real, err := filepath.EvalSymlinks(abs)
	if err != nil {
		return "", err
	}
	return real, nil
}

// ensureDir 从 base 开始逐级创建子目录，并拒绝任何已存在的符号链接或非目录项。
func ensureDir(base, relDir string) error {
	dir := base
	if relDir == "" {
		return nil
	}
	for _, seg := range strings.Split(relDir, "/") {
		if err := validateSegment(seg); err != nil {
			return err
		}
		dir = filepath.Join(dir, seg)
		fi, err := os.Lstat(dir)
		if err == nil {
			if fi.Mode()&os.ModeSymlink != 0 || !fi.IsDir() {
				return errUnsafePath
			}
			continue
		}
		if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		if err := os.Mkdir(dir, 0o750); err != nil && !errors.Is(err, fs.ErrExist) {
			return err
		}
	}
	return nil
}

// createFileNoSymlink 创建或覆盖目标文件，但绝不跟随已存在的符号链接。
func createFileNoSymlink(target string) (*os.File, error) {
	fi, err := os.Lstat(target)
	if err == nil {
		if fi.Mode()&os.ModeSymlink != 0 || !fi.Mode().IsRegular() {
			return nil, errUnsafePath
		}
		return os.OpenFile(target, os.O_WRONLY|os.O_TRUNC, 0o640)
	}
	if !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	return os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o640)
}
