// Package botpanel — клиент личных диалогов локальной панели. Для работы
// с ней не нужны ВМ, консоль, репозиторий, модель или ключ ядра.
package botpanel

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"unicode"
	"unicode/utf8"
)

var (
	ErrChanged = errors.New("цель Bot изменилась · подключитесь заново")
	ErrFiles   = errors.New("нужен закрытый каталог панели с файлом login.code владельца")
	ErrConfig  = errors.New("не удалось проверить или сохранить привязку Bot")
	instanceID = regexp.MustCompile(`^bot_[0-9a-f]{32}$`)
	revisionID = regexp.MustCompile(`^rev_[0-9a-f]{32}$`)
	loginCode  = regexp.MustCompile(`^[A-Za-z0-9_-]{24}\n?$`)
)

// Target перечисляет все сохраняемые поля. При их изменении из другого
// терминала клиент закрывает доступ к прежней цели.
type Target struct {
	Port      int    `json:"port"`
	Directory string `json:"directory"`
	Device    uint64 `json:"device"`
	Inode     uint64 `json:"inode"`
	Instance  string `json:"instance"`
	Epoch     int64  `json:"epoch"`
	Revision  string `json:"revision"`
}

func (t Target) valid() bool {
	return t.validIdentity() && validDir(t.Directory) && t.Inode != 0
}

func (t Target) validIdentity() bool {
	return t.Port >= 1 && t.Port <= 65535 &&
		instanceID.MatchString(t.Instance) && validVersion(t.Epoch) && revisionID.MatchString(t.Revision)
}

func validDir(path string) bool {
	return filepath.IsAbs(path) && filepath.Clean(path) == path && len(path) <= 4096 &&
		utf8.ValidString(path) && strings.IndexFunc(path, func(r rune) bool { return !unicode.IsPrint(r) }) < 0
}

func private(info os.FileInfo) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && stat.Uid == uint32(os.Geteuid()) && info.Mode().Perm()&0077 == 0
}

func directory(path string) (*syscall.Stat_t, error) {
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() || !private(info) {
		return nil, ErrFiles
	}
	return info.Sys().(*syscall.Stat_t), nil
}

// Проверяем путь и уже открытый файл. Не следуем по ссылке, не ждём на
// именованном канале и не читаем файл с несколькими жёсткими ссылками.
func privateFile(path string, limit int64) ([]byte, error) {
	before, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !before.Mode().IsRegular() || !private(before) {
		return nil, ErrFiles
	}
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, ErrFiles
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !os.SameFile(info, before) || !private(info) || info.Sys().(*syscall.Stat_t).Nlink != 1 {
		return nil, ErrFiles
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil || int64(len(data)) > limit {
		return nil, ErrFiles
	}
	return data, nil
}

func (t Target) sameDir() bool {
	stat, err := directory(t.Directory)
	return err == nil && uint64(stat.Dev) == t.Device && stat.Ino == t.Inode
}

func (t Target) code() (string, error) {
	if !t.sameDir() {
		return "", ErrChanged
	}
	data, err := privateFile(filepath.Join(t.Directory, "login.code"), 25)
	if err != nil || !loginCode.Match(data) || !t.sameDir() {
		return "", ErrFiles
	}
	return strings.TrimSuffix(string(data), "\n"), nil
}

func configDir() (string, error) {
	base, err := os.UserConfigDir()
	if err != nil || !validDir(base) {
		return "", ErrConfig
	}
	return filepath.Join(base, "agent-docker", "bot"), nil
}

// Load читает только настройки Atrice, без обращения к каталогу панели и сети.
func Load() (Target, error) {
	dir, err := configDir()
	if err != nil {
		return Target{}, err
	}
	if _, err := os.Lstat(dir); os.IsNotExist(err) {
		return Target{}, nil
	}
	if _, err := directory(dir); err != nil {
		return Target{}, ErrConfig
	}
	data, err := privateFile(filepath.Join(dir, "target.json"), 32768)
	if os.IsNotExist(err) {
		return Target{}, nil
	}
	var t Target
	if err != nil || decode(data, &t) != nil || !t.valid() {
		return Target{}, ErrConfig
	}
	return t, nil
}

func Forget(previous Target) error {
	return replace(previous, Target{})
}

func replace(previous, next Target) error {
	dir, err := configDir()
	if err != nil || os.MkdirAll(dir, 0700) != nil {
		return ErrConfig
	}
	if _, err = directory(dir); err != nil {
		return ErrConfig
	}
	lock, err := os.OpenFile(dir, os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return ErrConfig
	}
	defer lock.Close()
	if syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
		return ErrConfig
	}
	current, err := Load()
	if err != nil || current != previous {
		return ErrChanged
	}
	path := filepath.Join(dir, "target.json")
	if next == (Target{}) {
		if current != (Target{}) && os.Remove(path) != nil {
			return ErrConfig
		}
		return nil
	}
	if !next.valid() || !next.sameDir() {
		return ErrChanged
	}
	data, err := json.Marshal(next)
	if err != nil {
		return ErrConfig
	}
	f, err := os.CreateTemp(dir, ".target-*")
	if err != nil {
		return ErrConfig
	}
	defer os.Remove(f.Name())
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	if f.Close() != nil || err != nil || os.Rename(f.Name(), path) != nil {
		return ErrConfig
	}
	return nil
}
