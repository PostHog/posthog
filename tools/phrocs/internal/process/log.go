package process

import (
	"os"
	"sync"
)

const processLogMaxBytes = 50 << 20

type processLog struct {
	// A restart can close the log while the reader writes outside the process lock.
	mu       sync.Mutex
	file     *os.File
	size     int
	maxBytes int
}

func openProcessLog(path string, maxBytes int) (*processLog, error) {
	if maxBytes <= 0 {
		return nil, os.ErrInvalid
	}
	file, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return nil, err
	}
	_ = os.Remove(path + ".1")
	return &processLog{file: file, maxBytes: maxBytes}, nil
}

func (l *processLog) Close() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.file == nil {
		return nil
	}
	err := l.file.Close()
	l.file = nil
	return err
}

func (l *processLog) rotate() error {
	path := l.file.Name()
	if err := os.Rename(path, path+".1"); err != nil {
		return err
	}
	_ = l.file.Close()
	file, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_EXCL, 0o644)
	l.file = file
	l.size = 0
	return err
}

func (l *processLog) Write(data []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.file == nil {
		return 0, os.ErrClosed
	}
	written := 0
	for len(data) > 0 {
		if l.size == l.maxBytes {
			if err := l.rotate(); err != nil {
				return written, err
			}
		}
		n, err := l.file.Write(data[:min(len(data), l.maxBytes-l.size)])
		written += n
		l.size += n
		if err != nil {
			return written, err
		}
		data = data[n:]
	}
	return written, nil
}
