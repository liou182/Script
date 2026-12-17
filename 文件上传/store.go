package main

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	roleAdmin = "admin"
	roleUser  = "user"

	pbkdf2Iterations = 120000
)

var (
	errUserExists = errors.New("该账号已存在")
	errUserMiss   = errors.New("账号不存在")
	errLastAdmin  = errors.New("必须保留至少一个可用的管理员")
	errBadName    = errors.New("账号只能包含字母、数字、下划线和短横线，长度 3-32")
	errEmptyPass  = errors.New("密码不能为空")
)

var usernamePattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{2,31}$`)

// User 表示一个可登录账号。所有账号共用服务主目录，文件写入「主目录 / 账号名」。
type User struct {
	Username  string    `json:"username"`
	Role      string    `json:"role"`
	PassHash  string    `json:"pass_hash"`
	Disabled  bool      `json:"disabled,omitempty"`
	CreatedAt time.Time `json:"created_at"`
	UpdatedAt time.Time `json:"updated_at"`
}

func (u *User) IsAdmin() bool { return u.Role == roleAdmin }

func cloneUser(u *User) *User {
	c := *u
	return &c
}

// Store 以 JSON 文件持久化账号信息，读写均在锁内完成。
type Store struct {
	mu    sync.RWMutex
	path  string
	users map[string]*User // key 为小写账号
}

func OpenStore(path string) (*Store, error) {
	s := &Store{path: path, users: make(map[string]*User)}
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return s, nil
		}
		return nil, err
	}
	var list []*User
	if err := json.Unmarshal(data, &list); err != nil {
		return nil, fmt.Errorf("解析用户库失败: %w", err)
	}
	for _, u := range list {
		if u == nil || u.Username == "" {
			continue
		}
		s.users[strings.ToLower(u.Username)] = u
	}
	return s, nil
}

func (s *Store) saveLocked() error {
	list := make([]*User, 0, len(s.users))
	for _, u := range s.users {
		list = append(list, u)
	}
	sort.Slice(list, func(i, j int) bool {
		return strings.ToLower(list[i].Username) < strings.ToLower(list[j].Username)
	})
	data, err := json.MarshalIndent(list, "", "  ")
	if err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(s.path), ".users-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	defer os.Remove(tmpName)
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmpName, s.path)
}

func (s *Store) Get(username string) (*User, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	u, ok := s.users[strings.ToLower(username)]
	if !ok {
		return nil, false
	}
	return cloneUser(u), true
}

func (s *Store) List() []*User {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]*User, 0, len(s.users))
	for _, u := range s.users {
		out = append(out, cloneUser(u))
	}
	sort.Slice(out, func(i, j int) bool {
		return strings.ToLower(out[i].Username) < strings.ToLower(out[j].Username)
	})
	return out
}

func (s *Store) Create(username, password, role string) (*User, error) {
	if !usernamePattern.MatchString(username) {
		return nil, errBadName
	}
	if err := checkPassword(password); err != nil {
		return nil, err
	}
	if role != roleAdmin {
		role = roleUser
	}
	hash, err := hashPassword(password)
	if err != nil {
		return nil, err
	}
	key := strings.ToLower(username)
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.users[key]; ok {
		return nil, errUserExists
	}
	now := time.Now().UTC()
	u := &User{
		Username:  username,
		Role:      role,
		PassHash:  hash,
		CreatedAt: now,
		UpdatedAt: now,
	}
	s.users[key] = u
	if err := s.saveLocked(); err != nil {
		delete(s.users, key)
		return nil, err
	}
	return cloneUser(u), nil
}

func (s *Store) SetPassword(username, password string) error {
	if err := checkPassword(password); err != nil {
		return err
	}
	hash, err := hashPassword(password)
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	u, ok := s.users[strings.ToLower(username)]
	if !ok {
		return errUserMiss
	}
	old, oldAt := u.PassHash, u.UpdatedAt
	u.PassHash = hash
	u.UpdatedAt = time.Now().UTC()
	if err := s.saveLocked(); err != nil {
		u.PassHash, u.UpdatedAt = old, oldAt
		return err
	}
	return nil
}

func (s *Store) SetDisabled(username string, disabled bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	u, ok := s.users[strings.ToLower(username)]
	if !ok {
		return errUserMiss
	}
	if u.Role == roleAdmin && disabled && !s.hasOtherEnabledAdminLocked(u.Username) {
		return errLastAdmin
	}
	old, oldAt := u.Disabled, u.UpdatedAt
	u.Disabled = disabled
	u.UpdatedAt = time.Now().UTC()
	if err := s.saveLocked(); err != nil {
		u.Disabled, u.UpdatedAt = old, oldAt
		return err
	}
	return nil
}

func (s *Store) Delete(username string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	key := strings.ToLower(username)
	u, ok := s.users[key]
	if !ok {
		return errUserMiss
	}
	if u.Role == roleAdmin && !s.hasOtherEnabledAdminLocked(u.Username) {
		return errLastAdmin
	}
	delete(s.users, key)
	if err := s.saveLocked(); err != nil {
		s.users[key] = u
		return err
	}
	return nil
}

func (s *Store) hasOtherEnabledAdminLocked(username string) bool {
	self := strings.ToLower(username)
	for k, u := range s.users {
		if k == self {
			continue
		}
		if u.Role == roleAdmin && !u.Disabled {
			return true
		}
	}
	return false
}

// Authenticate 校验账号密码。失败时也执行一次哈希运算，避免通过响应时间枚举账号。
func (s *Store) Authenticate(username, password string) (*User, bool) {
	u, ok := s.Get(username)
	if !ok {
		verifyPassword(dummyHash(), password)
		return nil, false
	}
	if !verifyPassword(u.PassHash, password) || u.Disabled {
		return nil, false
	}
	return u, true
}

var dummyHash = sync.OnceValue(func() string {
	h, err := hashPassword("dummy-password-for-timing")
	if err != nil {
		return ""
	}
	return h
})

// checkPassword 仅要求密码非空，长度不作限制。
func checkPassword(pw string) error {
	if pw == "" {
		return errEmptyPass
	}
	return nil
}

func hashPassword(password string) (string, error) {
	salt := make([]byte, 16)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	key := pbkdf2Key([]byte(password), salt, pbkdf2Iterations, 32)
	return fmt.Sprintf("pbkdf2-sha256$%d$%s$%s", pbkdf2Iterations,
		base64.RawStdEncoding.EncodeToString(salt),
		base64.RawStdEncoding.EncodeToString(key)), nil
}

func verifyPassword(stored, password string) bool {
	parts := strings.Split(stored, "$")
	if len(parts) != 4 || parts[0] != "pbkdf2-sha256" {
		return false
	}
	iter, err := strconv.Atoi(parts[1])
	if err != nil || iter < 1000 || iter > 1000000 {
		return false
	}
	salt, err := base64.RawStdEncoding.DecodeString(parts[2])
	if err != nil {
		return false
	}
	want, err := base64.RawStdEncoding.DecodeString(parts[3])
	if err != nil || len(want) == 0 {
		return false
	}
	got := pbkdf2Key([]byte(password), salt, iter, len(want))
	return subtle.ConstantTimeCompare(got, want) == 1
}

// pbkdf2Key 实现 PBKDF2-HMAC-SHA256，避免引入外部依赖。
func pbkdf2Key(password, salt []byte, iter, keyLen int) []byte {
	prf := hmac.New(sha256.New, password)
	hLen := prf.Size()
	blocks := (keyLen + hLen - 1) / hLen
	var buf [4]byte
	dk := make([]byte, 0, blocks*hLen)
	u := make([]byte, hLen)
	t := make([]byte, hLen)
	for block := 1; block <= blocks; block++ {
		prf.Reset()
		prf.Write(salt)
		binary.BigEndian.PutUint32(buf[:], uint32(block))
		prf.Write(buf[:])
		u = prf.Sum(u[:0])
		copy(t, u)
		for n := 1; n < iter; n++ {
			prf.Reset()
			prf.Write(u)
			u = prf.Sum(u[:0])
			for i := range t {
				t[i] ^= u[i]
			}
		}
		dk = append(dk, t...)
	}
	return dk[:keyLen]
}
