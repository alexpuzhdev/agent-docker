package main

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
)

const (
	selectAgentKey = 1  // Ctrl+A
	newAgentKey    = 14 // Ctrl+N
	openAgentKey   = 15 // Ctrl+O
)

type dialogPosition struct {
	pages    []string
	instance os.FileInfo
	chosen   string
	cursor   int
}

// Пустой список ВМ сохраняет привычный экран /sessions.
type dialogPanel struct {
	notice            string
	guest             string
	names             []string
	orchestrator      bool
	settings, picking bool
	selected          *consoleSelection
}

func (panel dialogPanel) active() bool { return len(panel.names) > 0 }

func (panel *dialogPanel) next() string {
	panel.guest = panel.names[(slices.Index(panel.names, panel.guest)+1)%len(panel.names)]
	return panel.guest
}

const draftLimit = 16 * 1024

// В архив гостя каталог хоста не входит. У двух копий одного разговора
// разные каталоги состояния, даже если совпадают все идентификаторы Claude.
type dialogDraft struct {
	dir      string
	instance os.FileInfo
	id       string
}

func (d dialogDraft) path() (string, error) {
	info, err := os.Stat(d.dir)
	if err != nil || !os.SameFile(info, d.instance) || !conversationID.MatchString(d.id) {
		return "", errors.New("экземпляр ВМ или диалог изменился")
	}
	return filepath.Join(d.dir, "draft-claude-"+d.id), nil
}

func (d dialogDraft) load() (string, error) {
	path, err := d.path()
	if err != nil {
		return "", err
	}
	info, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return "", nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Size() > draftLimit {
		return "", errors.New("недоступный черновик")
	}
	data, err := readRegular(path, draftLimit+1, true)
	if err != nil || len(data) > draftLimit || draftText(string(data)) != string(data) {
		return "", errors.New("повреждённый черновик")
	}
	return string(data), nil
}

func (d dialogDraft) save(value string) error {
	path, err := d.path()
	if err != nil {
		return err
	}
	if len(value) > draftLimit {
		return errors.New("предел черновика 16 КиБ")
	}
	if value == "" {
		if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
			return err
		}
		return nil
	}
	tmp, err := os.CreateTemp(d.dir, ".draft-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, err = tmp.WriteString(value)
	closeErr := tmp.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(tmp.Name(), path)
}
