package dialog

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"strings"
)

type Address struct {
	VM, Instance, Conversation, Dir string
}

type Member struct {
	Address
	Role    string
	Fresh   bool
	Draft   string
	Pending *Delivery
}

type Delivery struct {
	Turn, Prompt, Scope, State, Ticket string
	Planned                            bool
	CardDigest                         string
}

type Entry struct {
	Number            uint64
	Member            int
	Turn, State, Text string
}

type Room struct {
	Plan      *Plan
	ID, Title string
	Members   []Member
	Entries   []Entry
	Sequence  uint64
}

func (room *Room) Find(addr Address) int {
	for i, m := range room.Members {
		if m.Address == addr {
			return i
		}
	}
	return -1
}

func (room *Room) Join(member Member) error {
	if strings.TrimSpace(member.Role) == "" || member.VM == "" || member.Instance == "" || member.Conversation == "" {
		return errors.New("неполный адрес исполнителя")
	}
	for _, other := range room.Members {
		if other.VM == member.VM && other.Conversation == member.Conversation || other.Role == member.Role {
			return errors.New("роль или диалог уже заняты")
		}
	}
	room.Members = append(room.Members, member)
	return nil
}

func (room *Room) append(index int, state, text string) {
	room.Sequence++
	room.Entries = append(room.Entries, Entry{room.Sequence, index, room.Members[index].Pending.Turn, state, text})
}

func (room *Room) Prepare(targets []int, text, scope string) error {
	jobs := map[int]string{}
	for _, i := range targets {
		jobs[i] = text
	}
	return room.prepare(targets, jobs, scope)
}
func (room *Room) prepare(targets []int, jobs map[int]string, scope string) error {
	if len(targets) == 0 || scope == "" {
		return errors.New("выберите получателей")
	}
	for _, text := range jobs {
		if strings.TrimSpace(text) == "" || len(text) > 16384 {
			return errors.New("нужно сообщение до 16 КиБ")
		}
	}
	batch := make(map[int]string)
	for _, i := range targets {
		if i < 0 || i >= len(room.Members) || batch[i] != "" || room.Members[i].Pending != nil {
			return errors.New("получатель занят или указан повторно")
		}
		var nonce [16]byte
		if _, err := rand.Read(nonce[:]); err != nil {
			return err
		}
		batch[i] = fmt.Sprintf("%x", nonce)
	}
	for _, i := range targets {
		m := &room.Members[i]
		m.Pending = &Delivery{Turn: batch[i], Prompt: jobs[i], Scope: scope, State: "prepared"}
		m.Draft = ""
		room.append(i, "user", jobs[i])
	}
	return nil
}

func (m Member) Request(action string) (Request, error) {
	d := m.Pending
	if d == nil {
		return Request{}, errors.New("у получателя нет незавершённого хода")
	}
	request := Request{Action: action, Conversation: m.Conversation, Dir: m.Dir, Turn: d.Turn}
	switch action {
	case "send":
		if d.State != "prepared" && d.State != "missing" {
			return Request{}, errors.New("сначала проверьте состояние прежнего хода")
		}
		request.Action = "resume"
		if m.Fresh {
			request.Action = "new"
		}
		request.Prompt = d.Prompt
	case "allow", "deny":
		if d.State != "permission" || d.Ticket == "" {
			return Request{}, errors.New("разрешение устарело")
		}
		request.Ticket = d.Ticket
	case "status", "cancel":
	default:
		return Request{}, errors.New("неизвестное действие команды")
	}
	return request, nil
}

type Result struct {
	Index int
	Turn  string
	Reply Reply
}

type Exchange func(context.Context, Member, Request) Reply

func (room *Room) Dispatch(ctx context.Context, indices []int, action string, exchange Exchange) (<-chan Result, error) {
	batches := map[string][]Result{}
	requests := map[int]Request{}
	for _, i := range indices {
		if i < 0 || i >= len(room.Members) || requests[i].Action != "" {
			return nil, errors.New("укажите уникального получателя")
		}
		m := room.Members[i]
		req, err := m.Request(action)
		if err != nil {
			return nil, err
		}
		requests[i] = req
		batches[m.VM] = append(batches[m.VM], Result{Index: i, Turn: req.Turn})
	}
	members := append([]Member(nil), room.Members...)
	results := make(chan Result, len(indices))
	for _, batch := range batches {
		go func(jobs []Result) {
			for _, job := range jobs {
				job.Reply = exchange(ctx, members[job.Index], requests[job.Index])
				results <- job
			}
		}(batch)
	}
	return results, nil
}

func (room *Room) Apply(result Result) bool {
	if result.Index < 0 || result.Index >= len(room.Members) {
		return false
	}
	m := &room.Members[result.Index]
	d := m.Pending
	if d == nil || d.Turn != result.Turn {
		return false
	}
	reply := result.Reply
	if reply.State == d.State && d.Ticket == reply.Ticket {
		return false
	}
	text := reply.Reason
	switch reply.State {
	case "permission":
		text = reply.Text
	case "done":
		text = reply.Text
	case "running", "cancelled", "failed", "unknown", "missing", "refused":
	default:
		reply.State = "unknown"
		text = "Ответ канала не распознан"
	}
	d.State, d.Ticket = reply.State, reply.Ticket
	room.append(result.Index, d.State, text)
	switch d.State {
	case "done", "cancelled", "failed":
		if d.State != "failed" {
			m.Fresh = false
		}
		m.Pending = nil
	}
	return true
}
