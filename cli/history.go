package main

import (
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
)

// История разговоров Claude приходит из гостя читающей целью
// vm-sessions-history. Её источник — файлы самого Claude Code в госте, на хост
// попадает минимум: точный идентификатор, рабочий каталог, время последней
// записи, статус, сессия tmux живого разговора и имя, заданное пользователем.
// Текста переписки в отчёте нет по контракту. Отчёт — данные недоверенного
// гостя: каталог потом уходит в claude --resume, поэтому запись с
// неподходящим каталогом отбрасывается целиком.
const (
	historyLoaded      = "history"
	historyEmpty       = "no-history"
	historyUnsupported = "unsupported"
	historyOldImage    = "old-image"
	historyNoReport    = "no-report"
)

// Статусы разговора в истории.
const (
	conversationLive     = "live"
	conversationFinished = "finished"
	conversationUnknown  = "unknown"
)

var conversationID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

var tmuxSessionName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9-]{0,63}$`)

// historyLimit — сколько разговоров показывается; гость отдаёт не больше 50.
const historyLimit = 256

// pathLimit — предел рабочего каталога в байтах UTF-8, общий с гостем и с
// кадром управления прямого входа: длиннее путь не передать в resume.
const pathLimit = 1024

// Conversation — один разговор из истории гостя.
type Conversation struct {
	ID      string
	Dir     string
	Updated int64
	Status  string
	// Session — сессия tmux, в которой разговор идёт сейчас; пусто у
	// завершённого и у идущего вне tmux Atrice.
	Session string
	// Name — имя от пользователя (--name, /rename); пусто, если не задано.
	Name string
}

// History — отчёт об истории одного гостя.
type History struct {
	Cursor    string
	Next      string
	Paged     bool
	Number    int
	State     string
	Hint      string
	Detail    string
	LiveKnown bool
	Skipped   int
	// Truncated — записи, которые в госте есть, но в ответ не уместились.
	Truncated int
	Entries   []Conversation
}

// historyTexts — короткое объяснение состояния истории для экрана сессий.
var historyTexts = map[string]string{
	historyEmpty:       "истории разговоров в госте ещё нет",
	historyUnsupported: "гость прежней сборки не отдаёт историю: завершённые разговоры не видны",
	historyOldImage:    "образ гостя без канала сессий: истории нет",
	historyNoReport:    "история не получена",
	"unreadable":       "каталог истории в госте не читается",
}

// parseHistory разбирает отчёт цели. Строго проверяются версия, состояние и
// каждое поле записи, остальное расширяемо.
func parseHistory(output []byte) (*History, error) {
	line := lastLine(output)
	if line == "" {
		return nil, errors.New("история не получена: цель ничего не ответила")
	}
	var stored struct {
		API       int     `json:"api"`
		State     string  `json:"state"`
		Hint      string  `json:"hint"`
		Detail    string  `json:"detail"`
		LiveKnown bool    `json:"liveKnown"`
		Skipped   int     `json:"skipped"`
		Truncated int     `json:"truncated"`
		Cursor    *string `json:"cursor"`
		Next      string  `json:"nextCursor"`
		History   []struct {
			ID      string `json:"id"`
			Cwd     string `json:"cwd"`
			Updated int64  `json:"updated"`
			Status  string `json:"status"`
			Session string `json:"session"`
			Name    string `json:"name"`
		} `json:"history"`
	}
	if err := json.Unmarshal([]byte(line), &stored); err != nil {
		return nil, errors.New("отчёт истории не является строкой JSON")
	}
	if stored.API != liveAPI || strings.TrimSpace(stored.State) == "" {
		return nil, errors.New("отчёт истории не соответствует контракту")
	}
	report := &History{State: liveField(stored.State), Hint: liveField(stored.Hint),
		Detail: liveField(stored.Detail), LiveKnown: stored.LiveKnown}
	if stored.Cursor != nil {
		report.Cursor, report.Paged = *stored.Cursor, true
	}
	if (report.Cursor != "" && !validHistoryCursor(report.Cursor)) ||
		(stored.Next != "" && (!report.Paged || !validHistoryCursor(stored.Next) ||
			report.Cursor != "" && stored.Next >= report.Cursor || stored.Truncated <= 0)) {
		return nil, errors.New("неверная отметка страницы истории")
	}
	report.Next = stored.Next
	if stored.Skipped > 0 {
		report.Skipped = stored.Skipped
	}
	if stored.Truncated > 0 {
		report.Truncated = stored.Truncated
	}
	for _, entry := range stored.History {
		if len(report.Entries) >= historyLimit {
			report.Skipped++
			continue
		}
		valid := conversationID.MatchString(entry.ID) && strings.HasPrefix(entry.Cwd, "/") &&
			len(entry.Cwd) <= pathLimit && utf8.ValidString(entry.Cwd) && clean(entry.Cwd) == entry.Cwd && entry.Updated >= 0 &&
			(entry.Session == "" || tmuxSessionName.MatchString(entry.Session))
		switch entry.Status {
		case conversationLive, conversationFinished, conversationUnknown:
		default:
			valid = false
		}
		if !valid {
			report.Skipped++
			continue
		}
		session := entry.Session
		if entry.Status != conversationLive {
			session = ""
		}
		report.Entries = append(report.Entries, Conversation{ID: entry.ID, Dir: entry.Cwd,
			Updated: entry.Updated, Status: entry.Status, Session: session,
			Name: truncate(strings.TrimSpace(clean(entry.Name)), 64)})
	}
	return report, nil
}

func validHistoryCursor(s string) bool {
	if len(s) != 56 || s[19] != ':' || !conversationID.MatchString(s[20:]) {
		return false
	}
	for _, r := range s[:19] {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func readHistoryPage(ctx context.Context, root, vm, cursor string) *History {
	output, err := captureManageContext(ctx, root, "vm-sessions-history",
		map[string]string{"VM": vm, "HISTORY_CURSOR": cursor}, liveTimeout)
	report, parseErr := parseHistory(output)
	if parseErr == nil && err == nil {
		if (report.State == historyLoaded || report.State == historyEmpty) && report.Cursor != cursor {
			return &History{State: historyNoReport, Detail: "гость не подтвердил страницу, обновите службу истории"}
		}
		return report
	}
	trouble := parseErr
	if err != nil {
		trouble = err
	}
	return &History{State: historyNoReport, Detail: liveField(trouble.Error())}
}

// sessionItem — строка экрана сессий: живая сессия tmux, разговор из
// истории или оба сразу, если разговор идёт в этой сессии.
type sessionItem struct {
	live         *LiveSession
	conversation *Conversation
	// labelID — разговор живой сессии, известный только по подписи Atrice:
	// гость ещё не записал транскрипт, но идентификатор задан при создании.
	labelID string
}

// key — то, за чем держится курсор. Разговор узнаётся по точному
// идентификатору, поэтому закрытая сессия остаётся под курсором уже
// завершённым разговором, а одинаковые имена не путаются.
func (item sessionItem) key() string {
	if id := item.itemID(); id != "" {
		return "conversation:" + id
	}
	if item.live != nil {
		return "tmux:" + item.live.Name
	}
	return ""
}

// Подписи статусов в списке и карточке сессии: online — сессия или разговор
// идёт, offline — разговор завершён, unknown — гость не может сказать, идёт
// ли он. Подключённость и «вне tmux» — дополнительные признаки после запятой.
// Семантика состояний прежняя: меняются только подписи.
const (
	statusOnline  = "online"
	statusOffline = "offline"
	statusUnknown = "unknown"
)

// status — явный статус строки.
func (item sessionItem) status() string {
	switch {
	case item.live != nil && item.live.Attached:
		return statusOnline + ", подключена"
	case item.live != nil:
		return statusOnline
	case item.conversation.Status == conversationLive:
		return statusOnline + ", вне tmux"
	case item.conversation.Status == conversationUnknown:
		return statusUnknown
	}
	return statusOffline
}

// sessionItems собирает строки: сначала живые сессии tmux в порядке канала,
// затем разговоры истории, которые ни в одной из них не идут.
func sessionItems(vm VM) []sessionItem {
	byID := map[string]bool{}
	byConversation := map[string]*Conversation{}
	bySession := map[string]*Conversation{}
	var entries []Conversation
	if vm.History != nil {
		entries = vm.History.Entries
	}
	for index := range entries {
		byConversation[entries[index].ID] = &entries[index]
		if entries[index].Status == conversationLive && entries[index].Session != "" {
			bySession[entries[index].Session] = &entries[index]
		}
	}
	live := liveSessions(vm)
	items := make([]sessionItem, 0, len(live)+len(entries))
	byLabel := map[string]string{}
	for id, label := range vm.Labels {
		if label.Session != "" {
			byLabel[label.Session] = id
		}
	}
	for index := range live {
		item := sessionItem{live: &live[index]}
		if conversation, found := bySession[live[index].Name]; found {
			item.conversation = conversation
			byID[conversation.ID] = true
		} else {
			id := byLabel[live[index].Name]
			for _, prefix := range []string{"resume-", "chat-"} {
				if suffix, reserved := strings.CutPrefix(live[index].Name, prefix); reserved && conversationID.MatchString(suffix) {
					id = suffix
					break
				}
			}
			entry := byConversation[id]
			if id != "" && !byID[id] && (entry == nil || entry.Status != conversationLive || entry.Session == "") {
				item.labelID, item.conversation = id, entry
				byID[id] = true
			}
		}
		items = append(items, item)
	}
	for index := range entries {
		if !byID[entries[index].ID] {
			items = append(items, sessionItem{conversation: &entries[index]})
		}
	}
	return items
}

// selectItem держит курсор за ключом строки.
func selectItem(items []sessionItem, key string, fallback int) int {
	for index, item := range items {
		if key != "" && item.key() == key {
			return index
		}
	}
	return moveCursor(fallback, 0, len(items))
}

func selectedItem(items []sessionItem, cursor int) (sessionItem, bool) {
	if cursor < 0 || cursor >= len(items) {
		return sessionItem{}, false
	}
	return items[cursor], true
}

// shortID — начало идентификатора: его хватает, чтобы различить строки
// с одинаковыми именами, а выбор всё равно идёт по полному.
func shortID(id string) string {
	if len(id) > 8 {
		return id[:8]
	}
	return id
}

// homeDir сокращает домашний каталог агента для колонки.
func homeDir(dir string) string {
	const home = "/home/agent"
	if dir == home {
		return "~"
	}
	if strings.HasPrefix(dir, home+"/") {
		return "~" + dir[len(home):]
	}
	return dir
}

// historyLine — строка состояния истории, если о ней есть что сказать.
func historyLine(vm VM) string {
	if vm.History == nil {
		return ""
	}
	text, known := historyTexts[vm.History.State]
	if vm.History.State == historyLoaded {
		text, known = "", true
	}
	if !known {
		text = "история: " + vm.History.State
	}
	if vm.History.Skipped > 0 {
		if text != "" {
			text += "; "
		}
		text += "пропущено записей истории: " + strconv.Itoa(vm.History.Skipped)
	}
	if vm.History.Next != "" || vm.History.Number > 1 {
		page := "Страница " + strconv.Itoa(max(vm.History.Number, 1))
		if vm.History.Number > 1 {
			page += " · влево к новым"
		}
		if vm.History.Next != "" {
			page += " · вправо ещё " + strconv.Itoa(vm.History.Truncated)
		}
		if text != "" {
			page += " · " + text
		}
		text = page
	} else if vm.History.Truncated > 0 {
		if text != "" {
			text += "; "
		}
		text += "показаны не все: ещё " + strconv.Itoa(vm.History.Truncated) + " не уместились в ответ гостя"
	}
	if !vm.History.Paged && (len(vm.History.Entries) >= 50 || vm.History.Truncated > 0) {
		if text != "" {
			text += " · "
		}
		text += "Для всех страниц обновите службу гостя"
	}
	if !vm.History.LiveKnown && vm.History.State == historyLoaded {
		if text != "" {
			text += "; "
		}
		text += "Claude Code в госте не сообщает живые разговоры: их статус неизвестен"
	}
	if vm.History.Detail != "" && vm.History.State != historyLoaded {
		text += " (" + vm.History.Detail + ")"
	}
	return text
}
