//go:build !linux

package main

import "time"

// stdinReady без select(2) не знает, есть ли ввод, и отвечает «нет»: клавиши
// во время действия тогда не читаются, зато ни одно чтение не остаётся висеть.
func stdinReady(wait time.Duration) bool {
	time.Sleep(wait)
	return false
}
