package main

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"sync"
)

// Settings 保存可在管理页在线修改的服务配置，目前包含全局主目录。
// 所有普通用户的文件都写入「主目录 / 账号名」。
type Settings struct {
	mu         sync.RWMutex
	path       string
	uploadRoot string
}

type settingsFile struct {
	UploadRoot string `json:"upload_root"`
}

func OpenSettings(path, defaultRoot string) (*Settings, error) {
	s := &Settings{path: path}
	data, err := os.ReadFile(path)
	switch {
	case err == nil:
		var cfg settingsFile
		if err := json.Unmarshal(data, &cfg); err != nil {
			return nil, err
		}
		if cfg.UploadRoot == "" {
			s.uploadRoot = defaultRoot
			return s, nil
		}
		root, err := resolveBaseDir(cfg.UploadRoot)
		if err != nil {
			return nil, err
		}
		s.uploadRoot = root
	case errors.Is(err, fs.ErrNotExist):
		s.uploadRoot = defaultRoot
	default:
		return nil, err
	}
	return s, nil
}

func (s *Settings) Get() string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.uploadRoot
}

func (s *Settings) Set(dir string) (string, error) {
	root, err := resolveBaseDir(dir)
	if err != nil {
		return "", err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	old := s.uploadRoot
	s.uploadRoot = root
	if err := s.saveLocked(); err != nil {
		s.uploadRoot = old
		return "", err
	}
	return root, nil
}

func (s *Settings) saveLocked() error {
	data, err := json.MarshalIndent(settingsFile{UploadRoot: s.uploadRoot}, "", "  ")
	if err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(s.path), ".config-*.tmp")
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
