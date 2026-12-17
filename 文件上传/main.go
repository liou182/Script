package main

import (
	"context"
	"crypto/rand"
	"encoding/base32"
	"errors"
	"flag"
	"io"
	"io/fs"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

func main() {
	var (
		addr       = flag.String("addr", "", "监听地址，留空依次读取 FILEHUB_ADDR、PORT 环境变量，默认 :8080")
		dataDir    = flag.String("data", "data", "数据目录（用户库、配置与主目录）")
		uploadRoot = flag.String("upload", "", "主目录，留空使用 <data>/file")
		logDir     = flag.String("log", "logs", "日志目录，按天写入 filehub-YYYY-MM-DD.log")
		certFile   = flag.String("cert", "", "TLS 证书文件（可选）")
		keyFile    = flag.String("key", "", "TLS 私钥文件（可选）")
		adminPass  = flag.String("admin-pass", "", "首次启动时 admin 的初始密码，留空则随机生成")
	)
	flag.Parse()

	if *addr == "" {
		*addr = strings.TrimSpace(os.Getenv("FILEHUB_ADDR"))
	}
	if *addr == "" {
		if port := strings.TrimSpace(os.Getenv("PORT")); port != "" {
			*addr = ":" + port
		} else {
			*addr = ":8080"
		}
	}

	absLog, err := filepath.Abs(*logDir)
	if err != nil {
		log.Fatalf("解析日志目录失败: %v", err)
	}
	logWriter, err := newDailyLogWriter(absLog)
	if err != nil {
		log.Fatalf("初始化日志目录失败: %v", err)
	}
	logger := log.New(io.MultiWriter(os.Stdout, logWriter), "", log.LstdFlags)

	absData, err := filepath.Abs(*dataDir)
	if err != nil {
		logger.Fatalf("解析数据目录失败: %v", err)
	}
	if err := os.MkdirAll(absData, 0o750); err != nil {
		logger.Fatalf("创建数据目录失败: %v", err)
	}

	defUpload := *uploadRoot
	if defUpload == "" {
		defUpload = filepath.Join(absData, "file")
	}
	defUpload, err = resolveBaseDir(defUpload)
	if err != nil {
		logger.Fatalf("初始化主目录失败: %v", err)
	}

	store, err := OpenStore(filepath.Join(absData, "users.json"))
	if err != nil {
		logger.Fatalf("加载用户库失败: %v", err)
	}

	settings, err := OpenSettings(filepath.Join(absData, "config.json"), defUpload)
	if err != nil {
		logger.Fatalf("加载配置失败: %v", err)
	}

	app, err := NewApp(store, settings, logger)
	if err != nil {
		logger.Fatalf("初始化服务失败: %v", err)
	}

	if len(store.List()) == 0 {
		pass := *adminPass
		generated := false
		if pass == "" {
			pass = randomPassword(16)
			generated = true
		}
		if _, err := store.Create("admin", pass, roleAdmin); err != nil {
			logger.Fatalf("创建初始管理员失败: %v", err)
		}
		if generated {
			logger.Printf("首次启动：已创建管理员账号 admin，初始密码 %s（请登录后立即修改）", pass)
		} else {
			logger.Print("首次启动：已创建管理员账号 admin")
		}
	}

	srv := &http.Server{
		Addr:              *addr,
		Handler:           app.routes(),
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       120 * time.Second,
		MaxHeaderBytes:    1 << 20,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := srv.Shutdown(shutdownCtx); err != nil {
			logger.Printf("关闭服务超时: %v", err)
		}
	}()

	logger.Printf("FileHub 启动：监听 %s，数据目录 %s，主目录 %s，日志目录 %s", *addr, absData, settings.Get(), absLog)
	var serveErr error
	if *certFile != "" || *keyFile != "" {
		if *certFile == "" || *keyFile == "" {
			logger.Fatal("-cert 与 -key 必须同时指定")
		}
		serveErr = srv.ListenAndServeTLS(*certFile, *keyFile)
	} else {
		serveErr = srv.ListenAndServe()
	}
	if serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
		logger.Fatalf("服务异常退出: %v", serveErr)
	}
	logger.Print("服务已停止")
}

func (a *App) routes() http.Handler {
	mux := http.NewServeMux()

	staticRoot, err := fs.Sub(staticFS, "web/static")
	if err != nil {
		panic(err)
	}
	mux.Handle("GET /static/", http.StripPrefix("/static/", http.FileServerFS(staticRoot)))

	mux.HandleFunc("GET /{$}", a.handleRoot)
	mux.HandleFunc("GET /login", a.handleLoginPage)
	mux.HandleFunc("POST /login", a.handleLoginSubmit)
	mux.HandleFunc("POST /logout", a.requireAuth(a.handleLogout))
	mux.HandleFunc("GET /files", a.requireAuth(a.handleFilesPage))
	mux.HandleFunc("POST /upload", a.requireAuth(a.handleUpload))
	mux.HandleFunc("GET /api/list", a.requireUserJSON(a.apiList))
	mux.HandleFunc("GET /api/tree", a.requireUserJSON(a.apiTree))
	mux.HandleFunc("POST /api/mkdir", a.requireUserJSON(a.apiMkdir))
	mux.HandleFunc("POST /api/rename", a.requireUserJSON(a.apiRename))
	mux.HandleFunc("POST /api/delete", a.requireUserJSON(a.apiDelete))
	mux.HandleFunc("POST /api/copy", a.requireUserJSON(a.apiCopy))
	mux.HandleFunc("GET /download", a.requireUserJSON(a.handleDownload))
	mux.HandleFunc("GET /admin", a.requireAdmin(a.handleAdminPage))
	mux.HandleFunc("POST /admin/users/create", a.requireAdmin(a.handleAdminCreateUser))
	mux.HandleFunc("POST /admin/users/password", a.requireAdmin(a.handleAdminSetPassword))
	mux.HandleFunc("POST /admin/settings/root", a.requireAdmin(a.handleAdminSetRootDir))
	mux.HandleFunc("POST /admin/users/toggle", a.requireAdmin(a.handleAdminToggle))
	mux.HandleFunc("POST /admin/users/delete", a.requireAdmin(a.handleAdminDelete))
	mux.HandleFunc("/", a.handleNotFound)

	return securityHeaders(a.withLogging(mux))
}

func securityHeaders(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		h := w.Header()
		h.Set("Content-Security-Policy",
			"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "+
				"connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
		h.Set("X-Content-Type-Options", "nosniff")
		h.Set("X-Frame-Options", "DENY")
		h.Set("Referrer-Policy", "no-referrer")
		h.Set("Cross-Origin-Opener-Policy", "same-origin")
		h.Set("Cross-Origin-Resource-Policy", "same-origin")
		h.Set("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
		if r.TLS != nil {
			h.Set("Strict-Transport-Security", "max-age=31536000")
		}
		next.ServeHTTP(w, r)
	})
}

type statusWriter struct {
	http.ResponseWriter
	status int
	bytes  int
	wrote  bool
}

func (s *statusWriter) WriteHeader(code int) {
	if s.wrote {
		return
	}
	s.wrote = true
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

func (s *statusWriter) Write(b []byte) (int, error) {
	if !s.wrote {
		s.WriteHeader(http.StatusOK)
	}
	n, err := s.ResponseWriter.Write(b)
	s.bytes += n
	return n, err
}

type accessCounter struct {
	mu   sync.Mutex
	hits map[string]int
}

func newAccessCounter() *accessCounter {
	return &accessCounter{hits: make(map[string]int)}
}

// Hit 记录来源 IP 的累计访问次数，便于排查异常请求来源。
func (c *accessCounter) Hit(ip string) int {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.hits) > 20000 {
		c.hits = make(map[string]int)
	}
	c.hits[ip]++
	return c.hits[ip]
}

// withLogging 记录来源 IP、端口、时间、请求、状态码与累计访问次数。
func (a *App) withLogging(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		sw := &statusWriter{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(sw, r)
		ip, port := splitAddr(r.RemoteAddr)
		user := "-"
		if sess, ok := a.currentSession(r); ok {
			user = sess.Username
		}
		a.log.Printf("ip=%s port=%s method=%s path=%q status=%d bytes=%d dur=%s user=%s hits=%d",
			ip, port, r.Method, r.URL.Path, sw.status, sw.bytes,
			time.Since(start).Round(time.Millisecond), user, a.access.Hit(ip))
	})
}

func splitAddr(addr string) (string, string) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return addr, "-"
	}
	return host, port
}

func clientIP(r *http.Request) string {
	ip, _ := splitAddr(r.RemoteAddr)
	return ip
}

func randomPassword(n int) string {
	buf := make([]byte, 20)
	if _, err := rand.Read(buf); err != nil {
		panic("无法获取安全随机数: " + err.Error())
	}
	s := base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(buf)
	if len(s) > n {
		s = s[:n]
	}
	return s
}
