package main

import (
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"unicode"
)

// Профиль оркестратора — один на хост и общий для всех ВМ: адрес LiteLLM,
// имя модели, необязательный доверенный CA и ключ. Он лежит в каталоге
// состояния, но вне каталогов ВМ: в контейнеры монтируются только отдельные
// подкаталоги .v2-state/vm-NN, поэтому ни профиль, ни ключ в ВМ не попадают.
// Каталог состояния исключён из Git.
//
// Формат — тот, что читает пилот оркестратора (v2/pilot/provider_settings.py):
// litellm.json — настройки без секретов, litellm.key — одна строка с ключом,
// права 0600 (ApiKey.from_file). Пилот запускается прямо с этим файлом:
// python3 -m pilot.run_pilot probe --settings .v2-state/orchestrator/litellm.json
const (
	orchestratorDirName     = "orchestrator"
	orchestratorProfileName = "litellm.json"
	orchestratorKeyName     = "litellm.key"
	orchestratorKeyPrevious = ".litellm.key.previous"
	orchestratorLockName    = "lock"
	orchestratorFileLimit   = 64 * 1024
	orchestratorCALimit     = 1024 * 1024
)

var (
	// Имя модели в LiteLLM: печатные символы без пробелов, как в /v1/models.
	orchestratorModelName = regexp.MustCompile(`^[\x21-\x7e]{1,256}$`)
	// Ключ LiteLLM: печатный ASCII без пробелов. Длина проверяется отдельно:
	// RE2 не принимает повтор больше 1000.
	orchestratorKeyCharacters = regexp.MustCompile(`^[\x21-\x7e]+$`)
)

// orchestratorProfile — настройки профиля без секрета. StructuredOutput и
// Timeout форма не показывает: они переносятся из файла как есть, чтобы
// сохранение из TUI не сбрасывало настройку пилота, сделанную вручную.
type orchestratorProfile struct {
	BaseURL          string
	Model            string
	CAFile           string
	StructuredOutput string
	Timeout          int
}

// pilotSettings — файл настроек в формате пилота. Поля и их имена задаёт
// ProviderSettings: незнакомые пилот отклоняет, поэтому лишних здесь нет.
type pilotSettings struct {
	Provider         string `json:"provider"`
	BaseURL          string `json:"base_url"`
	Model            string `json:"model"`
	APIKeyFile       string `json:"api_key_file"`
	CAFile           string `json:"ca_file"`
	StructuredOutput string `json:"structured_output"`
	Timeout          int    `json:"timeout"`
}

var structuredOutputModes = map[string]bool{"json_schema": true, "json_object": true, "prompt": true}

// orchestratorStore — файлы профиля на хосте. rename подменяют тесты, чтобы
// проверить откат при сбое записи.
type orchestratorStore struct {
	dir    string
	rename func(from, to string) error
}

func newOrchestratorStore(root string) orchestratorStore {
	return orchestratorStore{dir: filepath.Join(stateRoot(root), orchestratorDirName), rename: os.Rename}
}

func (store orchestratorStore) profilePath() string {
	return filepath.Join(store.dir, orchestratorProfileName)
}

func (store orchestratorStore) keyPath() string {
	return filepath.Join(store.dir, orchestratorKeyName)
}

func (store orchestratorStore) previousPath() string {
	return filepath.Join(store.dir, orchestratorKeyPrevious)
}

// errProfileDamaged — профиль есть, но не читается или содержит значения,
// которые форма не приняла бы: форма открывается пустой, а файл не трогается
// до явного сохранения.
var errProfileDamaged = errors.New("файл профиля повреждён")

// errRollbackFailed — запись не удалась, и прежний ключ вернуть не вышло:
// говорить «прежние настройки остались» в этом случае нельзя.
var errRollbackFailed = errors.New("прежний ключ не восстановлен: проверьте ключ кнопкой «Проверить подключение» или введите его заново")

// errProfileBusy — профиль сейчас записывает другой экземпляр atrice.
var errProfileBusy = errors.New("профиль сейчас сохраняет другой экземпляр atrice: повторите позже")

// load читает профиль и состояние ключа. Отсутствие профиля — не ошибка:
// пустая форма для первой настройки. Профиль секрета не содержит, поэтому
// права шире 0600 его не делают нечитаемым (сохранение их сузит), но
// ссылка и необычный файл отклоняются, а значения проверяются теми же
// правилами, что и поля формы.
func (store orchestratorStore) load() (orchestratorProfile, keyState, error) {
	state := store.keyState()
	data, err := readRegular(store.profilePath(), orchestratorFileLimit, false)
	if errors.Is(err, os.ErrNotExist) {
		return orchestratorProfile{}, state, nil
	}
	if err != nil {
		return orchestratorProfile{}, state, err
	}
	var settings pilotSettings
	if json.Unmarshal(data, &settings) != nil || settings.Provider != "litellm" {
		return orchestratorProfile{}, state, errProfileDamaged
	}
	if checkOrchestratorURL(settings.BaseURL) != "" || checkOrchestratorModel(settings.Model) != "" ||
		checkOrchestratorCAPath(settings.CAFile) != "" {
		return orchestratorProfile{}, state, errProfileDamaged
	}
	profile := orchestratorProfile{BaseURL: settings.BaseURL, Model: settings.Model, CAFile: settings.CAFile}
	if structuredOutputModes[settings.StructuredOutput] {
		profile.StructuredOutput = settings.StructuredOutput
	}
	if settings.Timeout > 0 {
		profile.Timeout = settings.Timeout
	}
	return profile, state, nil
}

// keyState — что известно о сохранённом ключе без чтения значения.
type keyState int

const (
	keyMissing keyState = iota
	keySaved
	// keyLoose — ключ есть, но файл доступен не только владельцу: пилот и
	// проверка его не примут, а сохранение сузит права до 0600.
	keyLoose
)

func (store orchestratorStore) keyState() keyState {
	info, err := os.Lstat(store.keyPath())
	if err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
		return keyMissing
	}
	if info.Mode().Perm()&0o077 != 0 {
		return keyLoose
	}
	return keySaved
}

// keyPresent — есть ли сохранённый ключ. Значение не читается.
func (store orchestratorStore) keyPresent() bool {
	return store.keyState() != keyMissing
}

// readKey читает сохранённый ключ для проверки подключения. Ключ дальше
// процесса не уходит: ни в аргументы, ни в окружение, ни на экран.
func (store orchestratorStore) readKey() (string, error) {
	data, err := readRegular(store.keyPath(), 8192, true)
	if err != nil {
		return "", err
	}
	key := strings.TrimSpace(string(data))
	if !orchestratorKeyValid(key) {
		return "", errors.New("сохранённый ключ повреждён: введите его заново")
	}
	return key, nil
}

// readRegular читает обычный файл, не следуя символической ссылке. private
// требует, чтобы файл был доступен только владельцу.
func readRegular(path string, limit int64, private bool) ([]byte, error) {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New(path + " не обычный файл")
	}
	if private && info.Mode().Perm()&0o077 != 0 {
		return nil, errors.New(path + " доступен не только владельцу: нужно chmod 600")
	}
	return io.ReadAll(io.LimitReader(file, limit))
}

// ensureDir создаёт каталог профиля с правами 0700 и проверяет, что это
// каталог, а не ссылка. У существующего каталога права только сужаются до
// владельца: недостающих прав запись себе не добавляет.
func (store orchestratorStore) ensureDir() error {
	if err := os.MkdirAll(store.dir, 0o700); err != nil {
		return err
	}
	info, err := os.Lstat(store.dir)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return errors.New(store.dir + " не каталог")
	}
	if info.Mode().Perm()&0o077 != 0 {
		return os.Chmod(store.dir, info.Mode().Perm()&0o700)
	}
	return nil
}

// lock берёт исключительную блокировку профиля на время записи: второй
// экземпляр atrice не смешает свой ключ с чужим профилем. Блокировка не
// ждёт: занятый профиль — понятный отказ, а не зависший экран.
func (store orchestratorStore) lock() (func(), error) {
	if err := store.ensureDir(); err != nil {
		return nil, err
	}
	file, err := os.OpenFile(filepath.Join(store.dir, orchestratorLockName),
		os.O_RDWR|os.O_CREATE|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return nil, errProfileBusy
		}
		return nil, err
	}
	return func() {
		syscall.Flock(int(file.Fd()), syscall.LOCK_UN)
		file.Close()
	}, nil
}

// removeLeftovers удаляет остатки прерванной записи: временные файлы и,
// если keepPrevious не задан, резервную копию ключа. Вызывается под
// блокировкой, поэтому чужую запись не задевает.
func (store orchestratorStore) removeLeftovers(keepPrevious bool) {
	temporary, _ := filepath.Glob(filepath.Join(store.dir, ".litellm.*"))
	for _, name := range temporary {
		if keepPrevious && name == store.previousPath() {
			continue
		}
		os.Remove(name)
	}
}

// writeTemporary пишет содержимое во временный файл 0600 рядом с целью.
func (store orchestratorStore) writeTemporary(pattern string, content []byte) (string, error) {
	file, err := os.CreateTemp(store.dir, pattern)
	if err != nil {
		return "", err
	}
	name := file.Name()
	fail := func(err error) (string, error) {
		file.Close()
		os.Remove(name)
		return "", err
	}
	if err := file.Chmod(0o600); err != nil {
		return fail(err)
	}
	if _, err := file.Write(content); err != nil {
		return fail(err)
	}
	if err := file.Sync(); err != nil {
		return fail(err)
	}
	if err := file.Close(); err != nil {
		os.Remove(name)
		return "", err
	}
	return name, nil
}

// save записывает профиль и, если введён, новый ключ. Пустой newKey
// оставляет сохранённый ключ (права которого сужаются до 0600).
//
// Запись идёт под блокировкой. Каждый файл заменяется атомарно, а прежний
// ключ сохраняется жёсткой ссылкой, так что litellm.key не пропадает ни на
// одном шаге: при сбое он возвращается, а если вернуть не вышло —
// errRollbackFailed. Резервная копия и временные файлы удаляются после
// записи и в начале следующей.
func (store orchestratorStore) save(profile orchestratorProfile, newKey string) error {
	release, err := store.lock()
	if err != nil {
		return err
	}
	defer release()
	if newKey == "" && store.keyPresent() {
		if err := store.checkKeyTarget(profile); err != nil {
			return err
		}
	}
	store.removeLeftovers(false)
	// Если вернуть прежний ключ не удалось, его резервная копия — единственная:
	// она остаётся до следующего сохранения или удаления ключа.
	keepPrevious := false
	defer func() { store.removeLeftovers(keepPrevious) }()
	settings := pilotSettings{Provider: "litellm", BaseURL: profile.BaseURL, Model: profile.Model,
		APIKeyFile: store.keyPath(), CAFile: profile.CAFile, StructuredOutput: profile.StructuredOutput,
		Timeout: profile.Timeout}
	if !structuredOutputModes[settings.StructuredOutput] {
		settings.StructuredOutput = "json_schema"
	}
	if settings.Timeout <= 0 {
		settings.Timeout = 300
	}
	encoded, err := json.MarshalIndent(settings, "", "  ")
	if err != nil {
		return err
	}
	profileTemporary, err := store.writeTemporary(".litellm.json.*", append(encoded, '\n'))
	if err != nil {
		return err
	}
	if newKey == "" {
		if store.keyState() == keyLoose {
			if err := os.Chmod(store.keyPath(), 0o600); err != nil {
				return err
			}
		}
		if err := store.rename(profileTemporary, store.profilePath()); err != nil {
			return err
		}
		syncDir(store.dir)
		return nil
	}
	keyTemporary, err := store.writeTemporary(".litellm.key.*", []byte(newKey+"\n"))
	if err != nil {
		return err
	}
	hadKey := store.keyPresent()
	if hadKey {
		if err := os.Link(store.keyPath(), store.previousPath()); err != nil {
			return err
		}
	}
	if err := store.rename(keyTemporary, store.keyPath()); err != nil {
		// litellm.key не менялся: откатывать нечего.
		return err
	}
	if err := store.rename(profileTemporary, store.profilePath()); err != nil {
		if restoreErr := store.restoreKey(hadKey); restoreErr != nil {
			keepPrevious = true
			return fmt.Errorf("%w (%v; %v)", errRollbackFailed, err, restoreErr)
		}
		return err
	}
	syncDir(store.dir)
	return nil
}

// restoreKey возвращает ключ, бывший до неудачного сохранения, или убирает
// новый, если раньше ключа не было.
func (store orchestratorStore) restoreKey(hadKey bool) error {
	if hadKey {
		return store.rename(store.previousPath(), store.keyPath())
	}
	return os.Remove(store.keyPath())
}

// clearKey удаляет сохранённый ключ вместе с резервной копией и остатками
// прерванной записи. Профиль остаётся.
func (store orchestratorStore) clearKey() error {
	release, err := store.lock()
	if err != nil {
		return err
	}
	defer release()
	store.removeLeftovers(false)
	err = os.Remove(store.keyPath())
	if errors.Is(err, os.ErrNotExist) {
		err = nil
	}
	syncDir(store.dir)
	return err
}

func syncDir(dir string) {
	if handle, err := os.Open(dir); err == nil {
		handle.Sync()
		handle.Close()
	}
}

// Проверки полей. Каждая возвращает текст ошибки для показа под полем.

func checkOrchestratorURL(text string) string {
	value := strings.TrimSpace(text)
	parsed, err := url.Parse(value)
	switch {
	case value == "":
		return "укажите адрес LiteLLM, например https://litellm.example.com/v1"
	case len(value) > 2048 || !visibleText(value):
		return "адрес без пробелов, управляющих и невидимых символов, до 2048 символов"
	case strings.ContainsAny(value, "?#"):
		return "адрес без ? и #: только https://сервер[/префикс]/v1"
	case err != nil:
		return "адрес не разобран: проверьте, что он скопирован целиком"
	case parsed.Scheme != "https":
		return "только https://: проверка TLS всегда включена"
	case parsed.Hostname() == "":
		return "в адресе нет имени сервера: https://litellm.example.com/v1"
	case parsed.User != nil:
		return "логин и пароль в адресе не принимаются: ключ вводится отдельным полем"
	case parsed.RawQuery != "" || parsed.Fragment != "":
		return "адрес без ? и #: только https://сервер[/префикс]/v1"
	}
	return ""
}

// normalizedOrchestratorURL — адрес без пробелов по краям и конечного слеша.
func normalizedOrchestratorURL(text string) string {
	return strings.TrimRight(strings.TrimSpace(text), "/")
}

// orchestratorAPIBase — база OpenAI-совместимого API: как и пилот,
// дописывает /v1, если его нет.
func orchestratorAPIBase(text string) string {
	base := normalizedOrchestratorURL(text)
	if !strings.HasSuffix(base, "/v1") {
		base += "/v1"
	}
	return base
}

func checkOrchestratorModel(text string) string {
	value := strings.TrimSpace(text)
	switch {
	case value == "":
		return "укажите имя модели так, как оно задано в LiteLLM"
	case !orchestratorModelName.MatchString(value):
		return "имя модели — без пробелов и не длиннее 256 символов, как в /v1/models"
	}
	return ""
}

// visibleText — в тексте только видимые символы: без пробелов, управляющих
// последовательностей и невидимых символов форматирования (переключатели
// направления, нулевой ширины), которые подменяют вид строки на экране.
func visibleText(text string) bool {
	for _, symbol := range text {
		if !unicode.IsGraphic(symbol) || unicode.IsSpace(symbol) || unicode.Is(unicode.Cf, symbol) {
			return false
		}
	}
	return true
}

// checkOrchestratorCAPath проверяет запись пути к CA без обращения к файлу:
// пусто или абсолютный путь из видимых символов.
func checkOrchestratorCAPath(text string) string {
	path := strings.TrimSpace(text)
	switch {
	case path == "":
		return ""
	case !filepath.IsAbs(path):
		return "нужен абсолютный путь на хосте, например /etc/ssl/corp/ca.pem"
	case len(path) > 4096 || !visibleText(path):
		return "путь без пробелов, управляющих и невидимых символов"
	}
	return ""
}

// checkOrchestratorCA проверяет путь к доверенному CA на хосте: пусто —
// только системное хранилище; иначе абсолютный путь к PEM с сертификатом.
func checkOrchestratorCA(text string) string {
	path := strings.TrimSpace(text)
	if problem := checkOrchestratorCAPath(path); problem != "" || path == "" {
		return problem
	}
	if _, problem := loadCertificates(path); problem != "" {
		return problem
	}
	return ""
}

// loadCertificates читает PEM с хотя бы одним сертификатом.
func loadCertificates(path string) ([]*x509.Certificate, string) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, "файла CA нет или он недоступен: " + path
	}
	if !info.Mode().IsRegular() || info.Size() > orchestratorCALimit {
		return nil, "CA должен быть обычным файлом PEM не больше 1 МБ"
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, "файл CA не читается: " + clean(err.Error())
	}
	var certificates []*x509.Certificate
	for {
		var block *pem.Block
		block, data = pem.Decode(data)
		if block == nil {
			break
		}
		if block.Type != "CERTIFICATE" {
			continue
		}
		certificate, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			return nil, "в файле CA повреждённый сертификат"
		}
		certificates = append(certificates, certificate)
	}
	if len(certificates) == 0 {
		return nil, "в файле нет сертификата PEM (-----BEGIN CERTIFICATE-----)"
	}
	return certificates, ""
}

// orchestratorKeyValid — ключ от 8 до 4096 печатных символов ASCII без пробелов.
// Короче 8 — почти наверняка скопирован не целиком.
func orchestratorKeyValid(key string) bool {
	return len(key) >= 8 && len(key) <= 4096 && orchestratorKeyCharacters.MatchString(key)
}

// checkOrchestratorKey проверяет новый ключ. Пустое поле допустимо: тогда
// остаётся сохранённый ключ.
func checkOrchestratorKey(text string) string {
	switch {
	case text == "":
		return ""
	case len(text) < 8:
		return "ключ короче 8 символов — похоже, он скопирован не целиком"
	case !orchestratorKeyValid(text):
		return "в ключе пробелы или недопустимые символы — скопируйте его заново"
	}
	return ""
}
