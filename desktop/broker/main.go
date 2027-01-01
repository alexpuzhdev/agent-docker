// Локальный канал окна согласия Atrice Desktop. Не запускает Atrice CLI.
package main

import (
	"agent-docker/internal/botpanel"
	"os"
)

func main() {
	if len(os.Args) != 1 {
		os.Exit(2)
	}
	botpanel.ServeNotes(os.Stdin, os.Stdout)
}
