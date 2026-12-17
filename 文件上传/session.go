package main

import (
	"crypto/rand"
	"encoding/base64"
	"sync"
	"time"
)

const (
	sessionCookie  = "fh_sid"
	sessionIdleTTL = 30 * time.Minute
	sessionHardTTL = 12 * time.Hour
)

// Session 是暴露给处理函数的会话快照。
type Session struct {
	Token    string
	Username string
	CSRF     string
}

type sessionData struct {
	username string
	csrf     string
	created  time.Time
	seen     time.Time
	flash    string
}

type sessionStore struct {
	mu      sync.Mutex
	items   map[string]*sessionData
	idleTTL time.Duration
	hardTTL time.Duration
}

func newSessionStore() *sessionStore {
	return &sessionStore{
		items:   make(map[string]*sessionData),
		idleTTL: sessionIdleTTL,
		hardTTL: sessionHardTTL,
	}
}

func randomToken(n int) string {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		panic("无法获取安全随机数: " + err.Error())
	}
	return base64.RawURLEncoding.EncodeToString(b)
}

func (s *sessionStore) Create(username string) *Session {
	token := randomToken(32)
	csrf := randomToken(32)
	now := time.Now()
	s.mu.Lock()
	s.items[token] = &sessionData{username: username, csrf: csrf, created: now, seen: now}
	s.mu.Unlock()
	return &Session{Token: token, Username: username, CSRF: csrf}
}

func (s *sessionStore) Lookup(token string) (*Session, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	d, ok := s.items[token]
	if !ok {
		return nil, false
	}
	now := time.Now()
	if now.Sub(d.seen) > s.idleTTL || now.Sub(d.created) > s.hardTTL {
		delete(s.items, token)
		return nil, false
	}
	d.seen = now
	return &Session{Token: token, Username: d.username, CSRF: d.csrf}, true
}

func (s *sessionStore) Destroy(token string) {
	s.mu.Lock()
	delete(s.items, token)
	s.mu.Unlock()
}

func (s *sessionStore) SetFlash(token, msg string) {
	s.mu.Lock()
	if d, ok := s.items[token]; ok {
		d.flash = msg
	}
	s.mu.Unlock()
}

func (s *sessionStore) PopFlash(token string) string {
	s.mu.Lock()
	defer s.mu.Unlock()
	d, ok := s.items[token]
	if !ok {
		return ""
	}
	msg := d.flash
	d.flash = ""
	return msg
}

// GC 清理过期会话，避免内存长期增长。
func (s *sessionStore) GC() {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	for k, d := range s.items {
		if now.Sub(d.seen) > s.idleTTL || now.Sub(d.created) > s.hardTTL {
			delete(s.items, k)
		}
	}
}

const (
	maxLoginFails = 5
	loginLockout  = 5 * time.Minute
	maxLimitKeys  = 10000
)

type loginAttempt struct {
	fails int
	until time.Time
}

// loginLimiter 按 IP + 账号限制暴力破解。
type loginLimiter struct {
	mu      sync.Mutex
	entries map[string]*loginAttempt
}

func newLoginLimiter() *loginLimiter {
	return &loginLimiter{entries: make(map[string]*loginAttempt)}
}

func (l *loginLimiter) Allow(key string) (bool, time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	e, ok := l.entries[key]
	if !ok {
		return true, 0
	}
	if wait := time.Until(e.until); wait > 0 {
		return false, wait
	}
	return true, 0
}

func (l *loginLimiter) Fail(key string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	e, ok := l.entries[key]
	if !ok {
		if len(l.entries) >= maxLimitKeys {
			l.entries = make(map[string]*loginAttempt)
		}
		e = &loginAttempt{}
		l.entries[key] = e
	}
	e.fails++
	if e.fails >= maxLoginFails {
		e.fails = 0
		e.until = time.Now().Add(loginLockout)
	}
}

func (l *loginLimiter) Reset(key string) {
	l.mu.Lock()
	delete(l.entries, key)
	l.mu.Unlock()
}
