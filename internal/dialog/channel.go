package dialog

import (
	"bytes"
	"context"
	"encoding/json"
	"os/exec"
	"path/filepath"
	"time"
)

type Request struct {
	Action       string `json:"action"`
	Conversation string `json:"conversation"`
	Dir          string `json:"cwd,omitempty"`
	Turn         string `json:"turn,omitempty"`
	Prompt       string `json:"prompt,omitempty"`
	Ticket       string `json:"ticket,omitempty"`
}

type Message struct{ Role, Text string }
type Reply struct {
	State, Text, Ticket, Reason string
	Messages                    []Message
}

type Channel struct{ Root, VM string }

func (channel Channel) Exchange(parent context.Context, req Request) Reply {
	data, _ := json.Marshal(req)
	ctx, cancel := context.WithTimeout(parent, 38*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "python3", "-E", "-s", "-B", "-m", "taskd.dialog", channel.VM)
	cmd.Dir = filepath.Join(channel.Root, "v2")
	cmd.Stdin = bytes.NewReader(data)
	out, err := cmd.Output()
	var reply Reply
	if err != nil || json.Unmarshal(out, &reply) != nil {
		return Reply{State: "unknown", Reason: "Канал недоступен. Проверьте состояние ВМ и обновление служб."}
	}
	return reply
}

func (result Reply) Partial() string {
	if result.State == "running" {
		return result.Text
	}
	return ""
}

func (channel Channel) Poll(ctx context.Context, req Request) <-chan Reply {
	result := make(chan Reply, 1)
	go func() {
		defer close(result)
		req.Action = "status"
		req.Prompt, req.Ticket = "", ""
		result <- channel.Exchange(ctx, req)
	}()
	return result
}
