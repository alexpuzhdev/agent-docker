package dialog

import (
	"slices"
	"strings"
	"testing"
)

func TestPlansAddressOnlyTheirParticipants(t *testing.T) {
	for _, vm := range []string{"vm-01", "vm-02"} {
		for _, mode := range []string{Split, Compare, Review} {
			t.Run(vm+"/"+mode, func(t *testing.T) {
				room := Room{}
				briefs := []Brief{}
				copies := []Solution{}
				for i, name := range []string{"vm-01", vm} {
					role := []string{"код", "тесты"}[i]
					if err := room.Join(Member{Address: Address{VM: name, Instance: name, Conversation: role}, Role: role}); err != nil {
						t.Fatal(err)
					}
					briefs = append(briefs, Brief{Index: i, Part: role, Access: role, Branch: "work-01", Profile: role, Generation: role})
					copies = append(copies, Solution{Base: "source", Profile: role, Generation: role})
				}
				p := Plan{Mode: mode, Goal: "общая", Tests: "check.sh", Base: "source", Briefs: briefs}
				copies[1].Base = "other"
				if _, err := room.Assign(p, copies); err == nil || len(room.Entries) != 0 {
					t.Fatal("неверная база")
				}
				copies[1].Base = "source"
				recipients, err := room.Assign(p, copies)
				if err != nil {
					t.Fatal(err)
				}
				if mode == Review {
					if !slices.Equal(recipients, []int{0}) || room.Members[1].Pending != nil {
						t.Fatal("проверяющий получил поручение автора")
					}
					return
				}
				if len(recipients) != 2 {
					t.Fatal(recipients)
				}
				a, b := room.Members[0].Pending, room.Members[1].Pending
				if a.Turn == b.Turn || a.Scope == b.Scope || !strings.Contains(a.Prompt, "check.sh") || !strings.Contains(b.Prompt, "check.sh") {
					t.Fatal(a, b)
				}
				if mode == Compare && a.Prompt != b.Prompt {
					t.Fatal("разные условия")
				}
				if mode == Split && (!strings.Contains(a.Prompt, "код") || strings.Contains(b.Prompt, "код") || !strings.Contains(b.Prompt, "тесты")) {
					t.Fatal("перемешаны части")
				}
			})
		}
	}
}
func TestSolutionPathsIncludeDeletedNames(t *testing.T) {
	files := Overlap([]Solution{{Files: []string{"old", "new", "a"}}, {Files: []string{"a", "old", "c"}}})
	if !slices.Equal(files, []string{"a", "old"}) {
		t.Fatal(files)
	}
}
