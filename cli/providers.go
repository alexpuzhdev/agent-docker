package main

import (
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

func (store orchestratorStore) checkKeyTarget(next orchestratorProfile) error {
	current, _, err := store.load()
	if err != nil || current.BaseURL == "" || normalizedOrchestratorURL(current.BaseURL) != normalizedOrchestratorURL(next.BaseURL) || current.CAFile != next.CAFile {
		return errors.New("адрес или CA изменился, введите новый ключ")
	}
	return nil
}

func (store orchestratorStore) keyFor(profile orchestratorProfile) (string, error) {
	unlock, err := store.lock()
	if err != nil {
		return "", err
	}
	defer unlock()
	if err := store.checkKeyTarget(profile); err != nil {
		return "", err
	}
	return store.readKey()
}

var teamName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,23}$`)
var invalidTeamName = errors.New("имя от 1 до 24 символов, латиница, цифры, дефис или _, начало с буквы или цифры")

func (store orchestratorStore) child(name string) orchestratorStore {
	store.dir = filepath.Join(store.dir, name)
	return store
}

func (store orchestratorStore) provider(name string) (orchestratorStore, error) {
	if !teamName.MatchString(name) {
		return orchestratorStore{}, invalidTeamName
	}
	if err := store.ensureDir(); err != nil {
		return orchestratorStore{}, err
	}
	sub := store.child("provider-" + name)
	return sub, sub.ensureDir()
}

func (store orchestratorStore) transfer(target orchestratorStore, expected orchestratorProfile) error {
	unlock, err := store.lock()
	if err != nil {
		return err
	}
	defer unlock()
	profile, _, err := store.load()
	if err != nil {
		return err
	}
	if profile.BaseURL == "" || profile != expected {
		return errors.New("профиль изменён или пуст, откройте его заново")
	}
	if problem := checkOrchestratorCA(profile.CAFile); problem != "" {
		return errors.New(problem)
	}
	key, err := store.readKey()
	if err != nil {
		return errors.New("сохраните действующий ключ в профиле")
	}
	return target.save(profile, key)
}

func (ui teamUI) providers() error {
	main := ui.store
	if err := main.ensureDir(); err != nil {
		return err
	}
	files, err := os.ReadDir(main.dir)
	if err != nil {
		return err
	}
	options := []string{"Сохранить текущий профиль с ключом под именем"}
	var names []string
	for _, f := range files {
		name, ok := strings.CutPrefix(f.Name(), "provider-")
		if !ok || !f.IsDir() || !teamName.MatchString(name) {
			continue
		}
		sub := main.child(f.Name())
		profile, state, err := sub.load()
		if err == nil && state == keyMissing && profile.BaseURL == "" {
			continue
		}
		model := profile.Model
		if err != nil || state != keySaved {
			model = "проверьте профиль и ключ"
		}
		names = append(names, name)
		options = append(options, name+" / "+model)
	}
	i, err := ui.pick("Профили API на хосте", options)
	if err != nil {
		return err
	}
	if i == 0 {
		name, err := ui.input("Имя профиля", "Копия сохранённого профиля и ключа на хосте. Латиница и цифры.", "")
		if err != nil {
			return err
		}
		target, err := main.provider(name)
		if err != nil {
			return err
		}
		profile, _, err := main.load()
		if err != nil {
			return err
		}
		if err := ui.confirm("Записать профиль "+name+" с заменой?", []string{profile.Model, profile.BaseURL, profile.CAFile}); err != nil {
			return err
		}
		return main.transfer(target, profile)
	}
	name := names[i-1]
	sub, err := main.provider(name)
	if err != nil {
		return err
	}
	profile, _, err := sub.load()
	if err != nil {
		return err
	}
	action, err := ui.pick("Профиль "+name, []string{"Сделать активным для всех ВМ", "Удалить копию и её ключ"})
	if err != nil {
		return err
	}
	if err := ui.confirm([]string{"Заменить текущий профиль и ключ?", "Удалить копию " + name + "?"}[action], []string{profile.Model, profile.BaseURL, profile.CAFile}); err != nil {
		return err
	}
	if action == 0 {
		return sub.transfer(main, profile)
	}
	unlock, err := sub.lock()
	if err != nil {
		return err
	}
	defer unlock()
	sub.removeLeftovers(false)
	for _, path := range []string{sub.keyPath(), sub.profilePath()} {
		if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	syncDir(sub.dir)
	return nil
}
