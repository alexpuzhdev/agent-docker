package main

import (
	"syscall"
	"time"
)

// stdinReady ждёт ввода терминала не дольше wait и сообщает, есть ли он.
// Сам ввод не читается: поэтому после действия не остаётся висящего чтения,
// которое отняло бы следующее нажатие у меню или у запущенной сессии.
func stdinReady(wait time.Duration) bool {
	var set syscall.FdSet
	set.Bits[0] = 1 // дескриптор 0
	timeout := syscall.NsecToTimeval(wait.Nanoseconds())
	count, err := syscall.Select(1, &set, nil, nil, &timeout)
	return err == nil && count > 0
}
