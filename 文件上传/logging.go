package main

import (
	"os"
	"path/filepath"
	"sync"
	"time"
)

// dailyLogWriter 把日志按天写入 <dir>/filehub-YYYY-MM-DD.log，跨天自动切文件。
type dailyLogWriter struct {
	mu   sync.Mutex
	dir  string
	day  string
	file *os.File
}

func newDailyLogWriter(dir string) (*dailyLogWriter, error) {
	if err := os.MkdirAll(dir, 0o750); err != nil {
		return nil, err
	}
	w := &dailyLogWriter{dir: dir}
	if err := w.rotateLocked(); err != nil {
		return nil, err
	}
	return w, nil
}

func (w *dailyLogWriter) rotateLocked() error {
	day := time.Now().Format("2006-01-02")
	if w.day == day && w.file != nil {
		return nil
	}
	f, err := os.OpenFile(filepath.Join(w.dir, "filehub-"+day+".log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o640)
	if err != nil {
		return err
	}
	if w.file != nil {
		w.file.Close()
	}
	w.file = f
	w.day = day
	return nil
}

func (w *dailyLogWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if err := w.rotateLocked(); err != nil {
		return 0, err
	}
	return w.file.Write(p)
}
