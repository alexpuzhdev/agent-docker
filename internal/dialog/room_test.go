package dialog

import (
	"context"
	"encoding/json"
	"testing"
	"time"
)

func TestRoomRestoresLostReplyAcrossVMs(t *testing.T) {
	room := Room{}
	for _, vm := range []string{"vm-01", "vm-02"} {
		if err := room.Join(Member{Address: Address{VM: vm, Instance: vm, Conversation: "same"}, Role: vm}); err != nil {
			t.Fatal(err)
		}
	}
	if err := room.Prepare([]int{0, 1}, "текст", "scope"); err != nil {
		t.Fatal(err)
	}
	release := make(chan struct{})
	ch, err := room.Dispatch(context.Background(), []int{0, 1}, "send", func(ctx context.Context, m Member, req Request) Reply {
		if m.VM == "vm-01" {
			<-release
			return Reply{State: "unknown"}
		}
		return Reply{State: "done", Text: "первый ответ"}
	})
	if err != nil {
		t.Fatal(err)
	}
	select {
	case first := <-ch:
		if first.Index != 1 || !room.Apply(first) || room.Apply(first) {
			t.Fatal(first)
		}
	case <-time.After(time.Second):
		t.Fatal("другая ВМ заблокирована")
	}
	close(release)
	lost := <-ch
	if !room.Apply(lost) || room.Apply(lost) {
		t.Fatal("повтор состояния")
	}
	data, err := json.Marshal(room)
	if err != nil {
		t.Fatal(err)
	}
	var copy Room
	if json.Unmarshal(data, &copy) != nil {
		t.Fatal("нет журнала")
	}
	if _, err = copy.Members[0].Request("send"); err == nil {
		t.Fatal("повтор без проверки")
	}
	status, err := copy.Members[0].Request("status")
	if err != nil || status.Prompt != "" || status.Turn != lost.Turn {
		t.Fatal(status)
	}
	recovered := Result{Index: 0, Turn: status.Turn, Reply: Reply{State: "done", Text: "второй ответ"}}
	if !copy.Apply(recovered) || copy.Apply(recovered) || copy.Members[0].Pending != nil || len(copy.Entries) != 5 {
		t.Fatal(copy)
	}
	if copy.Entries[2].Member != 1 || copy.Entries[4].Number != 5 {
		t.Fatal(copy.Entries)
	}
}

func TestRoomTargetsCancelAndRetry(t *testing.T) {
	room := Room{Members: []Member{{Fresh: true}, {}}}
	if err := room.Prepare([]int{0, 1}, "текст", "scope"); err != nil {
		t.Fatal(err)
	}
	first := room.Members[0].Pending.Turn
	second := room.Members[1].Pending.Turn
	room.Apply(Result{0, first, Reply{State: "missing"}})
	retry, err := room.Members[0].Request("send")
	if err != nil || retry.Turn != first || retry.Action != "new" || retry.Prompt != "текст" {
		t.Fatal(retry)
	}
	if room.Apply(Result{1, first, Reply{State: "cancelled"}}) {
		t.Fatal("чужой адрес")
	}
	cancel, err := room.Members[1].Request("cancel")
	if err != nil || cancel.Turn != second || cancel.Prompt != "" {
		t.Fatal(cancel)
	}
	if !room.Apply(Result{1, second, Reply{State: "cancelled"}}) || room.Members[0].Pending == nil {
		t.Fatal(room)
	}
	if err := room.Prepare([]int{1, 0}, "следующий", "scope"); err == nil || room.Members[1].Pending != nil {
		t.Fatal("частичная запись")
	}
}
