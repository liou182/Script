package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

const (
	maxListEntries = 2000
	maxTreeDirs    = 500
	maxTreeDepth   = 6
)

type entryJSON struct {
	Name     string `json:"name"`
	IsDir    bool   `json:"is_dir"`
	Size     int64  `json:"size"`
	SizeText string `json:"size_text"`
	ModTime  string `json:"mod_time"`
}

type listResp struct {
	Path    string      `json:"path"`
	Entries []entryJSON `json:"entries"`
}

type treeNode struct {
	Name     string     `json:"name"`
	Path     string     `json:"path"`
	Children []treeNode `json:"children,omitempty"`
}

func writeAPIError(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]string{"error": msg})
}

// requireUserJSON 与 requireAuth 类似，但面向接口：统一返回 JSON 且不允许管理员调用。
func (a *App) requireUserJSON(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		sess, ok := a.currentSession(r)
		if !ok {
			writeAPIError(w, http.StatusUnauthorized, "登录已过期，请重新登录")
			return
		}
		u, ok := a.store.Get(sess.Username)
		if !ok || u.Disabled {
			a.sessions.Destroy(sess.Token)
			a.clearSessionCookie(w)
			writeAPIError(w, http.StatusUnauthorized, "登录已过期，请重新登录")
			return
		}
		if u.IsAdmin() {
			a.log.Printf("拒绝管理员调用文件接口 ip=%s 账号=%s path=%q", clientIP(r), u.Username, r.URL.Path)
			writeAPIError(w, http.StatusForbidden, "管理员账号不开放文件操作")
			return
		}
		ctx := context.WithValue(r.Context(), ctxUser, u)
		ctx = context.WithValue(ctx, ctxSession, sess)
		next(w, r.WithContext(ctx))
	}
}

// joinUnder 把用户提交的相对路径拼到用户根目录下，空路径代表根目录本身。
func joinUnder(root, rel string) (clean string, target string, err error) {
	rel = strings.TrimSpace(rel)
	if rel == "" {
		return "", root, nil
	}
	clean, err = cleanRel(rel)
	if err != nil {
		return "", "", err
	}
	target = filepath.Join(root, filepath.FromSlash(clean))
	if !within(root, target) {
		return "", "", errUnsafePath
	}
	return clean, target, nil
}

func (a *App) userRoot(w http.ResponseWriter, r *http.Request) (string, bool) {
	root, err := a.ensureUserRoot(userFrom(r.Context()))
	if err != nil {
		writeAPIError(w, http.StatusInternalServerError, "主目录不可用："+err.Error())
		return "", false
	}
	return root, true
}

// requireRealDir 校验目标存在、不是符号链接/junction 且确实是目录。
func requireRealDir(target string) error {
	fi, err := os.Lstat(target)
	if err != nil {
		return errors.New("目录不存在")
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		return errUnsafePath
	}
	if !fi.IsDir() {
		return errors.New("不是有效的目录")
	}
	return nil
}

func (a *App) apiList(w http.ResponseWriter, r *http.Request) {
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	clean, target, err := joinUnder(root, r.URL.Query().Get("path"))
	if err != nil {
		writeAPIError(w, http.StatusBadRequest, "非法的目录路径")
		return
	}
	if err := requireRealDir(target); err != nil {
		writeAPIError(w, http.StatusNotFound, err.Error())
		return
	}
	entries, err := os.ReadDir(target)
	if err != nil {
		writeAPIError(w, http.StatusInternalServerError, "读取目录失败："+err.Error())
		return
	}
	sort.Slice(entries, func(i, j int) bool {
		if entries[i].IsDir() != entries[j].IsDir() {
			return entries[i].IsDir()
		}
		return strings.ToLower(entries[i].Name()) < strings.ToLower(entries[j].Name())
	})
	resp := listResp{Path: clean, Entries: make([]entryJSON, 0, len(entries))}
	for _, e := range entries {
		if e.Type()&os.ModeSymlink != 0 {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		resp.Entries = append(resp.Entries, entryJSON{
			Name:     e.Name(),
			IsDir:    e.IsDir(),
			Size:     info.Size(),
			SizeText: formatBytes(info.Size()),
			ModTime:  info.ModTime().Local().Format("2006-01-02 15:04"),
		})
		if len(resp.Entries) >= maxListEntries {
			break
		}
	}
	writeJSON(w, http.StatusOK, resp)
}

func (a *App) apiTree(w http.ResponseWriter, r *http.Request) {
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	budget := maxTreeDirs
	nodes := buildTree(root, "", 0, &budget)
	writeJSON(w, http.StatusOK, map[string]any{"tree": nodes})
}

func buildTree(dir, rel string, depth int, budget *int) []treeNode {
	if depth >= maxTreeDepth || *budget <= 0 {
		return nil
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil
	}
	sort.Slice(entries, func(i, j int) bool {
		return strings.ToLower(entries[i].Name()) < strings.ToLower(entries[j].Name())
	})
	var out []treeNode
	for _, e := range entries {
		if *budget <= 0 {
			break
		}
		if !e.IsDir() || e.Type()&os.ModeSymlink != 0 {
			continue
		}
		*budget--
		childRel := rel
		if childRel == "" {
			childRel = e.Name()
		} else {
			childRel = childRel + "/" + e.Name()
		}
		node := treeNode{Name: e.Name(), Path: childRel}
		node.Children = buildTree(filepath.Join(dir, e.Name()), childRel, depth+1, budget)
		out = append(out, node)
	}
	return out
}

func decodeJSONBody(w http.ResponseWriter, r *http.Request, dst any) bool {
	r.Body = http.MaxBytesReader(w, r.Body, 8192)
	dec := json.NewDecoder(r.Body)
	if err := dec.Decode(dst); err != nil {
		writeAPIError(w, http.StatusBadRequest, "请求格式错误")
		return false
	}
	return true
}

func (a *App) apiMkdir(w http.ResponseWriter, r *http.Request) {
	if !a.checkCSRF(r) {
		writeAPIError(w, http.StatusForbidden, "请求校验失败，请刷新页面后重试")
		return
	}
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	var req struct {
		Path string `json:"path"`
		Name string `json:"name"`
	}
	if !decodeJSONBody(w, r, &req) {
		return
	}
	name := strings.TrimSpace(req.Name)
	if err := validateSegment(name); err != nil {
		writeAPIError(w, http.StatusBadRequest, "文件夹名称不合法")
		return
	}
	_, parent, err := joinUnder(root, req.Path)
	if err != nil {
		writeAPIError(w, http.StatusBadRequest, "非法的目录路径")
		return
	}
	if err := requireRealDir(parent); err != nil {
		writeAPIError(w, http.StatusBadRequest, err.Error())
		return
	}
	target := filepath.Join(parent, name)
	if !within(root, target) {
		writeAPIError(w, http.StatusBadRequest, "非法的目录路径")
		return
	}
	if err := os.Mkdir(target, 0o750); err != nil {
		if errors.Is(err, fs.ErrExist) {
			writeAPIError(w, http.StatusConflict, "同名文件或文件夹已存在")
			return
		}
		writeAPIError(w, http.StatusInternalServerError, "创建文件夹失败："+err.Error())
		return
	}
	a.log.Printf("新建文件夹 ip=%s user=%s path=%s", clientIP(r), userFrom(r.Context()).Username, filepath.Join(req.Path, name))
	writeJSON(w, http.StatusOK, map[string]string{"ok": "1"})
}

func (a *App) apiRename(w http.ResponseWriter, r *http.Request) {
	if !a.checkCSRF(r) {
		writeAPIError(w, http.StatusForbidden, "请求校验失败，请刷新页面后重试")
		return
	}
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	var req struct {
		Path    string `json:"path"`
		NewName string `json:"new_name"`
	}
	if !decodeJSONBody(w, r, &req) {
		return
	}
	clean, oldAbs, err := joinUnder(root, req.Path)
	if err != nil || clean == "" {
		writeAPIError(w, http.StatusBadRequest, "非法的路径")
		return
	}
	newName := strings.TrimSpace(req.NewName)
	if err := validateSegment(newName); err != nil {
		writeAPIError(w, http.StatusBadRequest, "名称不合法")
		return
	}
	fi, err := os.Lstat(oldAbs)
	if err != nil {
		writeAPIError(w, http.StatusNotFound, "文件或文件夹不存在")
		return
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		writeAPIError(w, http.StatusBadRequest, "不允许操作符号链接")
		return
	}
	newAbs := filepath.Join(filepath.Dir(oldAbs), newName)
	if !within(root, newAbs) {
		writeAPIError(w, http.StatusBadRequest, "非法的路径")
		return
	}
	if _, err := os.Lstat(newAbs); err == nil {
		writeAPIError(w, http.StatusConflict, "同名文件或文件夹已存在")
		return
	}
	if err := os.Rename(oldAbs, newAbs); err != nil {
		writeAPIError(w, http.StatusInternalServerError, "重命名失败："+err.Error())
		return
	}
	a.log.Printf("重命名 ip=%s user=%s from=%s to=%s", clientIP(r), userFrom(r.Context()).Username, clean, newName)
	writeJSON(w, http.StatusOK, map[string]string{"ok": "1"})
}

func (a *App) apiDelete(w http.ResponseWriter, r *http.Request) {
	if !a.checkCSRF(r) {
		writeAPIError(w, http.StatusForbidden, "请求校验失败，请刷新页面后重试")
		return
	}
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	var req struct {
		Path  string   `json:"path"`
		Paths []string `json:"paths"`
	}
	if !decodeJSONBody(w, r, &req) {
		return
	}
	targets := req.Paths
	if len(targets) == 0 && req.Path != "" {
		targets = []string{req.Path}
	}
	if len(targets) == 0 || len(targets) > 500 {
		writeAPIError(w, http.StatusBadRequest, "没有可删除的项目")
		return
	}
	deleted := 0
	for _, p := range targets {
		clean, target, err := joinUnder(root, p)
		if err != nil || clean == "" {
			writeAPIError(w, http.StatusBadRequest, "非法的路径")
			return
		}
		fi, err := os.Lstat(target)
		if err != nil {
			writeAPIError(w, http.StatusNotFound, "文件或文件夹不存在："+clean)
			return
		}
		if fi.IsDir() {
			err = os.RemoveAll(target)
		} else {
			err = os.Remove(target)
		}
		if err != nil {
			writeAPIError(w, http.StatusInternalServerError, "删除失败："+err.Error())
			return
		}
		a.log.Printf("删除 ip=%s user=%s path=%s", clientIP(r), userFrom(r.Context()).Username, clean)
		deleted++
	}
	writeJSON(w, http.StatusOK, map[string]int{"deleted": deleted})
}

// apiCopy 把若干文件/文件夹复制到指定目录，重名时自动追加「 - 副本」后缀。
func (a *App) apiCopy(w http.ResponseWriter, r *http.Request) {
	if !a.checkCSRF(r) {
		writeAPIError(w, http.StatusForbidden, "请求校验失败，请刷新页面后重试")
		return
	}
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	var req struct {
		Paths []string `json:"paths"`
		Dest  string   `json:"dest"`
	}
	if !decodeJSONBody(w, r, &req) {
		return
	}
	if len(req.Paths) == 0 || len(req.Paths) > 200 {
		writeAPIError(w, http.StatusBadRequest, "没有可复制的项目")
		return
	}
	_, destAbs, err := joinUnder(root, req.Dest)
	if err != nil {
		writeAPIError(w, http.StatusBadRequest, "非法的目标目录")
		return
	}
	if err := requireRealDir(destAbs); err != nil {
		writeAPIError(w, http.StatusBadRequest, err.Error())
		return
	}

	copied := 0
	for _, p := range req.Paths {
		clean, srcAbs, err := joinUnder(root, p)
		if err != nil || clean == "" {
			writeAPIError(w, http.StatusBadRequest, "非法的源路径")
			return
		}
		fi, err := os.Lstat(srcAbs)
		if err != nil {
			writeAPIError(w, http.StatusNotFound, "文件或文件夹不存在："+clean)
			return
		}
		if fi.Mode()&os.ModeSymlink != 0 {
			writeAPIError(w, http.StatusBadRequest, "不允许复制符号链接")
			return
		}
		if fi.IsDir() {
			// 不允许把目录复制到它自身或其子目录内。
			if rel, relErr := filepath.Rel(srcAbs, destAbs); relErr == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
				writeAPIError(w, http.StatusBadRequest, "不能把文件夹复制到自身内部")
				return
			}
		}
		target := uniqueCopyPath(destAbs, filepath.Base(srcAbs))
		if target == "" {
			writeAPIError(w, http.StatusConflict, "目标目录中同名项过多，复制失败")
			return
		}
		if !within(root, target) {
			writeAPIError(w, http.StatusBadRequest, "非法的目标路径")
			return
		}
		if err := copyPath(srcAbs, target); err != nil {
			writeAPIError(w, http.StatusInternalServerError, "复制失败："+err.Error())
			return
		}
		copied++
	}
	a.log.Printf("复制 ip=%s user=%s dest=%s count=%d", clientIP(r), userFrom(r.Context()).Username, req.Dest, copied)
	writeJSON(w, http.StatusOK, map[string]any{"copied": copied})
}

// uniqueCopyPath 在 dir 下为 name 生成不冲突的路径：name、name - 副本、name - 副本(2)…
func uniqueCopyPath(dir, name string) string {
	if _, err := os.Lstat(filepath.Join(dir, name)); errors.Is(err, fs.ErrNotExist) {
		return filepath.Join(dir, name)
	}
	ext := filepath.Ext(name)
	base := strings.TrimSuffix(name, ext)
	for i := 1; i <= 100; i++ {
		suffix := " - 副本"
		if i > 1 {
			suffix = fmt.Sprintf(" - 副本(%d)", i)
		}
		candidate := filepath.Join(dir, base+suffix+ext)
		if _, err := os.Lstat(candidate); errors.Is(err, fs.ErrNotExist) {
			return candidate
		}
	}
	return ""
}

// copyPath 递归复制文件或目录，遇到符号链接一律拒绝。
func copyPath(src, dst string) error {
	fi, err := os.Lstat(src)
	if err != nil {
		return err
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		return errUnsafePath
	}
	if fi.IsDir() {
		if err := os.Mkdir(dst, 0o750); err != nil {
			return err
		}
		entries, err := os.ReadDir(src)
		if err != nil {
			return err
		}
		for _, entry := range entries {
			if entry.Type()&os.ModeSymlink != 0 {
				continue
			}
			if err := copyPath(filepath.Join(src, entry.Name()), filepath.Join(dst, entry.Name())); err != nil {
				return err
			}
		}
		return nil
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o640)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		os.Remove(dst)
		return err
	}
	return out.Close()
}

func (a *App) handleDownload(w http.ResponseWriter, r *http.Request) {
	root, ok := a.userRoot(w, r)
	if !ok {
		return
	}
	clean, target, err := joinUnder(root, r.URL.Query().Get("path"))
	if err != nil || clean == "" {
		http.Error(w, "非法的路径", http.StatusBadRequest)
		return
	}
	fi, err := os.Lstat(target)
	if err != nil {
		http.Error(w, "文件不存在", http.StatusNotFound)
		return
	}
	if fi.Mode()&os.ModeSymlink != 0 || !fi.Mode().IsRegular() {
		http.Error(w, "只能下载普通文件", http.StatusBadRequest)
		return
	}
	f, err := os.Open(target)
	if err != nil {
		http.Error(w, "读取文件失败", http.StatusInternalServerError)
		return
	}
	defer f.Close()
	name := filepath.Base(target)
	a.log.Printf("下载 ip=%s user=%s path=%s size=%d", clientIP(r), userFrom(r.Context()).Username, clean, fi.Size())
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename*=UTF-8''%s", url.PathEscape(name)))
	http.ServeContent(w, r, name, fi.ModTime(), f)
}
