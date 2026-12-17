package main

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const maxFilesPerBatch = 500

type App struct {
	store    *Store
	settings *Settings
	sessions *sessionStore
	limiter  *loginLimiter
	tmpl     *template.Template
	log      *log.Logger
	access   *accessCounter
}

func NewApp(store *Store, settings *Settings, logger *log.Logger) (*App, error) {
	tmpl, err := parseTemplates()
	if err != nil {
		return nil, err
	}
	a := &App{
		store:    store,
		settings: settings,
		sessions: newSessionStore(),
		limiter:  newLoginLimiter(),
		tmpl:     tmpl,
		log:      logger,
		access:   newAccessCounter(),
	}
	go func() {
		ticker := time.NewTicker(5 * time.Minute)
		defer ticker.Stop()
		for range ticker.C {
			a.sessions.GC()
		}
	}()
	return a, nil
}

type ctxKey int

const (
	ctxUser ctxKey = iota
	ctxSession
)

func userFrom(ctx context.Context) *User {
	u, _ := ctx.Value(ctxUser).(*User)
	return u
}

func sessionFrom(ctx context.Context) (*Session, bool) {
	s, ok := ctx.Value(ctxSession).(*Session)
	return s, ok
}

func (a *App) currentSession(r *http.Request) (*Session, bool) {
	c, err := r.Cookie(sessionCookie)
	if err != nil || c.Value == "" {
		return nil, false
	}
	return a.sessions.Lookup(c.Value)
}

func (a *App) requireAuth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		sess, ok := a.currentSession(r)
		if !ok {
			a.rejectUnauthenticated(w, r)
			return
		}
		u, ok := a.store.Get(sess.Username)
		if !ok || u.Disabled {
			a.sessions.Destroy(sess.Token)
			a.clearSessionCookie(w)
			a.rejectUnauthenticated(w, r)
			return
		}
		ctx := context.WithValue(r.Context(), ctxUser, u)
		ctx = context.WithValue(ctx, ctxSession, sess)
		next(w, r.WithContext(ctx))
	}
}

func (a *App) requireAdmin(next http.HandlerFunc) http.HandlerFunc {
	return a.requireAuth(func(w http.ResponseWriter, r *http.Request) {
		u := userFrom(r.Context())
		if u == nil || !u.IsAdmin() {
			name := "-"
			if u != nil {
				name = u.Username
			}
			a.log.Printf("拒绝非管理员访问 path=%q user=%s", r.URL.Path, name)
			a.renderError(w, http.StatusForbidden, "需要管理员权限")
			return
		}
		next(w, r)
	})
}

func (a *App) rejectUnauthenticated(w http.ResponseWriter, r *http.Request) {
	if strings.HasPrefix(r.URL.Path, "/upload") {
		writeJSON(w, http.StatusUnauthorized, uploadResp{Saved: []string{}, Errors: []string{"登录已过期，请重新登录"}})
		return
	}
	http.Redirect(w, r, "/login", http.StatusSeeOther)
}

func (a *App) setSessionCookie(w http.ResponseWriter, r *http.Request, token string) {
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookie,
		Value:    token,
		Path:     "/",
		HttpOnly: true,
		Secure:   r.TLS != nil,
		SameSite: http.SameSiteStrictMode,
	})
}

func (a *App) clearSessionCookie(w http.ResponseWriter) {
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookie,
		Value:    "",
		Path:     "/",
		MaxAge:   -1,
		HttpOnly: true,
		SameSite: http.SameSiteStrictMode,
	})
}

func (a *App) checkCSRF(r *http.Request) bool {
	sess, ok := sessionFrom(r.Context())
	if !ok {
		return false
	}
	token := r.Header.Get("X-CSRF-Token")
	if token == "" {
		if err := r.ParseForm(); err != nil {
			return false
		}
		token = r.PostFormValue("_csrf")
	}
	if token == "" || len(token) != len(sess.CSRF) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(token), []byte(sess.CSRF)) == 1
}

func (a *App) requireCSRF(w http.ResponseWriter, r *http.Request) bool {
	if a.checkCSRF(r) {
		return true
	}
	a.renderError(w, http.StatusForbidden, "请求校验失败，请刷新页面后重试")
	return false
}

func (a *App) render(w http.ResponseWriter, status int, name string, data any) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(status)
	if err := a.tmpl.ExecuteTemplate(w, name, data); err != nil {
		a.log.Printf("模板渲染失败 %s: %v", name, err)
	}
}

func (a *App) renderError(w http.ResponseWriter, status int, msg string) {
	a.render(w, status, "error.html", &errorPageData{Status: status, Message: msg})
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

type loginPageData struct {
	Username string
	Error    string
}

type errorPageData struct {
	Status  int
	Message string
}

type fileView struct {
	Path        string
	SizeText    string
	ModTimeText string
}

type filesPageData struct {
	User      *User
	CSRF      string
	Flash     string
	Error     string
	Files     []fileView
	Truncated bool
}

type userView struct {
	Username   string
	RoleText   string
	StatusText string
	Disabled   bool
	ToggleText string
	IsSelf     bool
}

type adminPageData struct {
	User    *User
	CSRF    string
	Flash   string
	Users   []userView
	RootDir string
}

type uploadResp struct {
	Saved  []string `json:"saved"`
	Errors []string `json:"errors"`
}

// homeURL 返回账号登录后的落地页：管理员只做用户与目录管理，普通用户进入上传页。
func (a *App) homeURL(sess *Session) string {
	if u, ok := a.store.Get(sess.Username); ok && u.IsAdmin() {
		return "/admin"
	}
	return "/files"
}

func (a *App) handleRoot(w http.ResponseWriter, r *http.Request) {
	if sess, ok := a.currentSession(r); ok {
		http.Redirect(w, r, a.homeURL(sess), http.StatusSeeOther)
		return
	}
	http.Redirect(w, r, "/login", http.StatusSeeOther)
}

func (a *App) handleNotFound(w http.ResponseWriter, r *http.Request) {
	a.renderError(w, http.StatusNotFound, "你访问的页面不存在")
}

func (a *App) renderLogin(w http.ResponseWriter, status int, username, msg string) {
	a.render(w, status, "login.html", &loginPageData{Username: username, Error: msg})
}

func (a *App) handleLoginPage(w http.ResponseWriter, r *http.Request) {
	if sess, ok := a.currentSession(r); ok {
		http.Redirect(w, r, a.homeURL(sess), http.StatusSeeOther)
		return
	}
	a.renderLogin(w, http.StatusOK, "", "")
}

func (a *App) handleLoginSubmit(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		a.renderLogin(w, http.StatusBadRequest, "", "请求格式错误")
		return
	}
	name := strings.TrimSpace(r.PostFormValue("username"))
	pass := r.PostFormValue("password")
	if name == "" || pass == "" {
		a.renderLogin(w, http.StatusBadRequest, name, "请输入账号和密码")
		return
	}
	ip := clientIP(r)
	key := ip + "|" + strings.ToLower(name)
	if ok, wait := a.limiter.Allow(key); !ok {
		a.log.Printf("登录被限流 ip=%s 账号=%s 剩余=%d秒", ip, name, int(wait.Seconds())+1)
		a.renderLogin(w, http.StatusTooManyRequests, name,
			fmt.Sprintf("尝试次数过多，请 %d 秒后再试", int(wait.Seconds())+1))
		return
	}
	u, ok := a.store.Authenticate(name, pass)
	if !ok {
		a.limiter.Fail(key)
		a.log.Printf("登录失败 ip=%s 账号=%s", ip, name)
		a.renderLogin(w, http.StatusUnauthorized, name, "账号或密码错误")
		return
	}
	a.limiter.Reset(key)
	sess := a.sessions.Create(u.Username)
	a.setSessionCookie(w, r, sess.Token)
	a.log.Printf("登录成功 ip=%s 账号=%s", ip, u.Username)
	http.Redirect(w, r, a.homeURL(sess), http.StatusSeeOther)
}

func (a *App) handleLogout(w http.ResponseWriter, r *http.Request) {
	if !a.requireCSRF(w, r) {
		return
	}
	if sess, ok := sessionFrom(r.Context()); ok {
		a.log.Printf("登出 ip=%s 账号=%s", clientIP(r), sess.Username)
		a.sessions.Destroy(sess.Token)
	}
	a.clearSessionCookie(w)
	http.Redirect(w, r, "/login", http.StatusSeeOther)
}

func (a *App) handleFilesPage(w http.ResponseWriter, r *http.Request) {
	u := userFrom(r.Context())
	if u.IsAdmin() {
		http.Redirect(w, r, "/admin", http.StatusSeeOther)
		return
	}
	sess, _ := sessionFrom(r.Context())
	data := &filesPageData{
		User:  u,
		CSRF:  sess.CSRF,
		Flash: a.sessions.PopFlash(sess.Token),
	}
	root, err := a.ensureUserRoot(u)
	if err != nil {
		data.Error = "上传目录不可用：" + err.Error()
	} else {
		files, truncated, err := listUserFiles(root, 200)
		if err != nil {
			data.Error = "读取文件列表失败：" + err.Error()
		}
		data.Files = files
		data.Truncated = truncated
	}
	a.render(w, http.StatusOK, "files.html", data)
}

// ensureUserRoot 返回 <主目录>/<账号> 的用户专属目录，并安全地创建。
func (a *App) ensureUserRoot(u *User) (string, error) {
	base, err := resolveBaseDir(a.settings.Get())
	if err != nil {
		return "", err
	}
	if err := ensureDir(base, u.Username); err != nil {
		return "", err
	}
	root := filepath.Join(base, u.Username)
	if !within(base, root) {
		return "", errUnsafePath
	}
	return root, nil
}

func listUserFiles(root string, limit int) ([]fileView, bool, error) {
	if _, err := os.Stat(root); err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, false, nil
		}
		return nil, false, err
	}
	out := make([]fileView, 0, 32)
	truncated := false
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			if d != nil && d.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 {
			if d.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return nil
		}
		out = append(out, fileView{
			Path:        filepath.ToSlash(rel),
			SizeText:    formatBytes(info.Size()),
			ModTimeText: info.ModTime().Local().Format("2006-01-02 15:04:05"),
		})
		if len(out) >= limit {
			truncated = true
			return fs.SkipAll
		}
		return nil
	})
	if err != nil {
		return nil, false, err
	}
	return out, truncated, nil
}

func formatBytes(n int64) string {
	const unit = 1024
	if n < unit {
		return fmt.Sprintf("%d B", n)
	}
	units := []string{"KB", "MB", "GB", "TB"}
	value := float64(n)
	for _, u := range units {
		value /= unit
		if value < unit {
			return fmt.Sprintf("%.1f %s", value, u)
		}
	}
	return fmt.Sprintf("%.1f PB", value/unit)
}

func (a *App) handleUpload(w http.ResponseWriter, r *http.Request) {
	u := userFrom(r.Context())
	if u.IsAdmin() {
		writeJSON(w, http.StatusForbidden, uploadResp{Saved: []string{}, Errors: []string{"管理员账号不开放文件上传"}})
		return
	}
	if !a.checkCSRF(r) {
		writeJSON(w, http.StatusForbidden, uploadResp{Saved: []string{}, Errors: []string{"请求校验失败，请刷新页面后重试"}})
		return
	}
	if !strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/form-data") {
		writeJSON(w, http.StatusBadRequest, uploadResp{Saved: []string{}, Errors: []string{"请使用 multipart/form-data 上传"}})
		return
	}
	ip := clientIP(r)
	mr, err := r.MultipartReader()
	if err != nil {
		writeJSON(w, http.StatusBadRequest, uploadResp{Saved: []string{}, Errors: []string{"无法解析上传内容"}})
		return
	}

	resp := uploadResp{Saved: []string{}, Errors: []string{}}
	var pending string
	count := 0
	for {
		part, err := mr.NextPart()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			resp.Errors = append(resp.Errors, "上传中断："+err.Error())
			break
		}
		switch part.FormName() {
		case "relpath":
			value, readErr := io.ReadAll(io.LimitReader(part, 4096))
			part.Close()
			if readErr != nil {
				resp.Errors = append(resp.Errors, "读取路径信息失败")
				continue
			}
			pending = strings.TrimSpace(string(value))
		case "file":
			count++
			if count > maxFilesPerBatch {
				part.Close()
				resp.Errors = append(resp.Errors, fmt.Sprintf("单次最多上传 %d 个文件", maxFilesPerBatch))
				continue
			}
			rel := pending
			pending = ""
			if rel == "" {
				rel = part.FileName()
			}
			if rel == "" {
				part.Close()
				continue
			}
			saved, err := a.saveUpload(u, rel, part, ip)
			part.Close()
			if err != nil {
				a.log.Printf("上传失败 ip=%s 账号=%s 路径=%s 原因=%s", ip, u.Username, rel, err.Error())
				resp.Errors = append(resp.Errors, fmt.Sprintf("%s：%s", rel, err.Error()))
				continue
			}
			resp.Saved = append(resp.Saved, saved)
		default:
			part.Close()
		}
	}
	if len(resp.Saved) == 0 && len(resp.Errors) == 0 {
		resp.Errors = append(resp.Errors, "没有收到任何文件")
	}
	writeJSON(w, http.StatusOK, resp)
}

// saveUpload 将单个文件流式写入 <根目录>/<账号>/<相对路径>，不做大小限制但全程校验路径。
func (a *App) saveUpload(u *User, rel string, src io.Reader, ip string) (string, error) {
	clean, err := cleanRel(rel)
	if err != nil {
		return "", err
	}
	root, err := a.ensureUserRoot(u)
	if err != nil {
		return "", err
	}
	dirRel := ""
	if i := strings.LastIndexByte(clean, '/'); i >= 0 {
		dirRel = clean[:i]
	}
	if err := ensureDir(root, dirRel); err != nil {
		return "", err
	}
	target, err := safeTarget(root, clean)
	if err != nil {
		return "", err
	}
	f, err := createFileNoSymlink(target)
	if err != nil {
		return "", err
	}
	n, copyErr := io.Copy(f, src)
	closeErr := f.Close()
	if copyErr != nil {
		os.Remove(target)
		return "", fmt.Errorf("写入失败：%w", copyErr)
	}
	if closeErr != nil {
		os.Remove(target)
		return "", fmt.Errorf("写入失败：%w", closeErr)
	}
	a.log.Printf("上传成功 ip=%s 账号=%s 路径=%s 大小=%d", ip, u.Username, clean, n)
	return clean, nil
}

func (a *App) handleAdminPage(w http.ResponseWriter, r *http.Request) {
	u := userFrom(r.Context())
	sess, _ := sessionFrom(r.Context())
	data := &adminPageData{
		User:    u,
		CSRF:    sess.CSRF,
		Flash:   a.sessions.PopFlash(sess.Token),
		RootDir: a.settings.Get(),
	}
	for _, x := range a.store.List() {
		data.Users = append(data.Users, newUserView(x, u.Username))
	}
	a.render(w, http.StatusOK, "admin.html", data)
}

func newUserView(u *User, self string) userView {
	v := userView{
		Username: u.Username,
		Disabled: u.Disabled,
		IsSelf:   strings.EqualFold(u.Username, self),
	}
	if u.IsAdmin() {
		v.RoleText = "管理员"
	} else {
		v.RoleText = "普通用户"
	}
	if u.Disabled {
		v.StatusText = "已禁用"
		v.ToggleText = "启用"
	} else {
		v.StatusText = "正常"
		v.ToggleText = "禁用"
	}
	return v
}

func (a *App) flashRedirect(w http.ResponseWriter, r *http.Request, msg string) {
	if sess, ok := sessionFrom(r.Context()); ok {
		a.sessions.SetFlash(sess.Token, msg)
	}
	http.Redirect(w, r, "/admin", http.StatusSeeOther)
}

func (a *App) handleAdminCreateUser(w http.ResponseWriter, r *http.Request) {
	if !a.requireCSRF(w, r) {
		return
	}
	name := strings.TrimSpace(r.PostFormValue("username"))
	pass := r.PostFormValue("password")
	role := r.PostFormValue("role")
	if _, err := a.store.Create(name, pass, role); err != nil {
		a.flashRedirect(w, r, "创建账号失败："+err.Error())
		return
	}
	a.log.Printf("管理员 %s 创建账号 %s", userFrom(r.Context()).Username, name)
	a.flashRedirect(w, r, fmt.Sprintf("已创建账号 %s", name))
}

func (a *App) handleAdminSetPassword(w http.ResponseWriter, r *http.Request) {
	if !a.requireCSRF(w, r) {
		return
	}
	name := strings.TrimSpace(r.PostFormValue("username"))
	pass := r.PostFormValue("password")
	if err := a.store.SetPassword(name, pass); err != nil {
		a.flashRedirect(w, r, "重置密码失败："+err.Error())
		return
	}
	a.log.Printf("管理员 %s 重置了账号 %s 的密码", userFrom(r.Context()).Username, name)
	a.flashRedirect(w, r, fmt.Sprintf("已重置账号 %s 的密码", name))
}

func (a *App) handleAdminSetRootDir(w http.ResponseWriter, r *http.Request) {
	if !a.requireCSRF(w, r) {
		return
	}
	dir := strings.TrimSpace(r.PostFormValue("upload_root"))
	if dir == "" {
		a.flashRedirect(w, r, "主目录不能为空")
		return
	}
	root, err := a.settings.Set(dir)
	if err != nil {
		a.flashRedirect(w, r, "主目录设置失败："+err.Error())
		return
	}
	a.log.Printf("管理员 %s 将主目录设置为 %s", userFrom(r.Context()).Username, root)
	a.flashRedirect(w, r, "主目录已更新为 "+root)
}

func (a *App) handleAdminToggle(w http.ResponseWriter, r *http.Request) {
	if !a.requireCSRF(w, r) {
		return
	}
	name := strings.TrimSpace(r.PostFormValue("username"))
	disable := r.PostFormValue("disabled") == "true"
	if strings.EqualFold(name, userFrom(r.Context()).Username) {
		a.flashRedirect(w, r, "不能修改当前登录账号的状态")
		return
	}
	if err := a.store.SetDisabled(name, disable); err != nil {
		a.flashRedirect(w, r, "更新账号状态失败："+err.Error())
		return
	}
	action := "启用"
	if disable {
		action = "禁用"
	}
	a.log.Printf("管理员 %s 将账号 %s %s", userFrom(r.Context()).Username, name, action)
	a.flashRedirect(w, r, fmt.Sprintf("已更新账号 %s 的状态", name))
}

func (a *App) handleAdminDelete(w http.ResponseWriter, r *http.Request) {
	if !a.requireCSRF(w, r) {
		return
	}
	name := strings.TrimSpace(r.PostFormValue("username"))
	if strings.EqualFold(name, userFrom(r.Context()).Username) {
		a.flashRedirect(w, r, "不能删除当前登录的账号")
		return
	}
	if err := a.store.Delete(name); err != nil {
		a.flashRedirect(w, r, "删除账号失败："+err.Error())
		return
	}
	a.log.Printf("管理员 %s 删除账号 %s", userFrom(r.Context()).Username, name)
	a.flashRedirect(w, r, fmt.Sprintf("已删除账号 %s（其已上传文件保留在磁盘上）", name))
}
