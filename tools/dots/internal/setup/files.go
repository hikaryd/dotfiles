package setup

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/user"
	"path/filepath"
	"strings"
	"time"
)

func home() string {
	if h := os.Getenv("HOME"); h != "" {
		return h
	}
	if u, err := user.Current(); err == nil {
		return u.HomeDir
	}
	return ""
}
func expand(s string) string {
	if s == "~" {
		return home()
	}
	if strings.HasPrefix(s, "~/") {
		return filepath.Join(home(), s[2:])
	}
	return s
}
func absolute(p string) string {
	v, e := filepath.Abs(expand(p))
	if e != nil {
		return expand(p)
	}
	return v
}
func resolve(p string) (string, error) {
	p = absolute(p)
	for i := 0; i < 64; i++ {
		q, e := filepath.EvalSymlinks(p)
		if e == nil {
			return q, nil
		}
		if !os.IsNotExist(e) {
			return "", e
		}
		info, e := os.Lstat(p)
		if e == nil && info.Mode()&os.ModeSymlink != 0 {
			q, e := os.Readlink(p)
			if e != nil {
				return "", e
			}
			if !filepath.IsAbs(q) {
				q = filepath.Join(filepath.Dir(p), q)
			}
			p = q
			continue
		}
		parent := filepath.Dir(p)
		if parent == p {
			return p, nil
		}
		q, e = resolve(parent)
		if e != nil {
			return "", e
		}
		return filepath.Join(q, filepath.Base(p)), nil
	}
	return "", errors.New("too many symbolic links")
}
func object(b []byte) (map[string]any, error) {
	var d map[string]any
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	if e := dec.Decode(&d); e != nil || d == nil {
		return nil, errors.New("expected a valid JSON object")
	}
	var tail any
	if e := dec.Decode(&tail); !errors.Is(e, io.EOF) {
		return nil, errors.New("expected a single JSON object")
	}
	return d, nil
}
func encode(d any) []byte {
	var b bytes.Buffer
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	e.SetIndent("", "  ")
	_ = e.Encode(d)
	return b.Bytes()
}
func stamp() string {
	return fmt.Sprintf("%s-%d", time.Now().Format("20060102-150405"), time.Now().UnixNano())
}
func privateBackup(group, p string) string {
	return filepath.Join(home(), ".config/dots-backups", group, stamp(), filepath.Base(p))
}

type change struct {
	path, backup   string
	data, expected []byte // expected == nil: файла ещё нет
}
type staged struct {
	change
	temp      string
	info      os.FileInfo
	backedUp  bool
	committed bool
}

var errChanged = errors.New("configuration changed during installation")

func writeSynced(f *os.File, data []byte, mode os.FileMode) error {
	e := f.Chmod(mode)
	if e == nil {
		_, e = f.Write(data)
	}
	if e == nil {
		e = f.Sync()
	}
	return errors.Join(e, f.Close())
}

// Файл тот же, что при подготовке, и содержит ожидаемое.
func (s *staged) unchanged() bool {
	info, e := os.Lstat(s.path)
	if s.info == nil {
		return os.IsNotExist(e)
	}
	if e != nil || !os.SameFile(info, s.info) {
		return false
	}
	b, e := os.ReadFile(s.path)
	return e == nil && bytes.Equal(b, s.expected)
}

func (s *staged) publish() error {
	if s.info != nil {
		// Копия, а не перенос: иначе есть окно, когда живого файла нет.
		f, e := os.OpenFile(s.backup, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if e != nil {
			return e
		}
		s.backedUp = true
		if e = writeSynced(f, s.expected, 0600); e != nil {
			return e
		}
		if e = os.Chtimes(s.backup, s.info.ModTime(), s.info.ModTime()); e != nil {
			return e
		}
	}
	if e := os.Rename(s.temp, s.path); e != nil {
		return e
	}
	s.temp = ""
	s.committed = true
	return nil
}

func (s *staged) rollback() error {
	switch {
	case s.committed && s.info == nil:
		return os.Remove(s.path)
	case s.committed:
		if e := os.Rename(s.backup, s.path); e != nil {
			return e
		}
		return os.Chmod(s.path, s.info.Mode().Perm())
	case s.backedUp:
		return os.Remove(s.backup)
	}
	return nil
}

// Всё готовится до публикации. Каждый rename атомарен; при сбое откатываются предыдущие шаги.
func commit(changes []change) error {
	var files []*staged
	defer func() {
		for _, s := range files {
			if s.temp != "" {
				_ = os.Remove(s.temp)
			}
		}
	}()
	seen := map[string]bool{}
	for _, c := range changes {
		parent, e := resolve(filepath.Dir(c.path))
		if e != nil {
			return e
		}
		identity := filepath.Join(parent, filepath.Base(c.path))
		if seen[identity] {
			return errors.New("duplicate installation destination")
		}
		seen[identity] = true
		s := &staged{change: c}
		s.info, e = os.Lstat(c.path)
		if e != nil && !os.IsNotExist(e) {
			return e
		}
		if e != nil {
			s.info = nil
		} else if !s.info.Mode().IsRegular() {
			return errors.New("expected a regular file")
		}
		if (c.expected == nil) != (s.info == nil) || !s.unchanged() {
			return errChanged
		}
		if s.info == nil || !bytes.Equal(c.expected, c.data) {
			files = append(files, s)
		}
	}
	for _, s := range files {
		mode := os.FileMode(0600)
		dirs := []string{filepath.Dir(s.path)}
		if s.info != nil {
			mode = s.info.Mode().Perm()
			dirs = append(dirs, filepath.Dir(s.backup))
		}
		for _, dir := range dirs {
			if e := os.MkdirAll(dir, 0700); e != nil {
				return e
			}
		}
		f, e := os.CreateTemp(filepath.Dir(s.path), "."+filepath.Base(s.path)+".dots-")
		if e != nil {
			return e
		}
		s.temp = f.Name()
		if e = writeSynced(f, s.data, mode); e != nil {
			return e
		}
	}
	// Проверяем все оригиналы до изменения первого.
	for _, s := range files {
		if !s.unchanged() {
			return errChanged
		}
	}
	for i, s := range files {
		if e := s.publish(); e != nil {
			for ; i >= 0; i-- {
				if re := files[i].rollback(); re != nil {
					e = fmt.Errorf("installation failed; rollback failed for %s: %w", filepath.Base(files[i].path), e)
				}
			}
			return e
		}
	}
	return nil
}
