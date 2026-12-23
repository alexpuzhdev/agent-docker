package main

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
)

// manageScript выполняет всю работу с Docker, QEMU и шлюзом. CLI готовит
// для него окружение и не повторяет его проверки.
const manageScript = "v2/manage.sh"

// streams — потоки процесса, вынесенные ради тестируемости. Ввод хранится
// одним буфером: иначе строка, прочитанная одним запросом, терялась бы для
// следующего.
type streams struct {
	input  *bufio.Reader
	output io.Writer
	errors io.Writer
}

// managed — переменные, которыми CLI управляет при вызове manage.sh. Те, что
// команда не задаёт, передаются пустыми: экспортированная в оболочке VM или
// VCPU иначе незаметно изменила бы поведение цели.
var managed = []string{"VM", "HISTORY_CURSOR", "ARCHIVE", "ARCHIVE_KEY_FD", "VCPU", "RAM_MB", "DISK_GB", "REPO", "GIT_PROVIDER", "GIT_URL",
	"GIT_WRITE", "GIT_WRITE_BRANCH", "GIT_READ_BRANCHES", "PROJECT", "RESUME", "LOG_TAIL", "LOG_SERVICE",
	"LOG_FOLLOW", "DISK_KEEP", "GATEWAY_SNI_LOG", "GIT_TOKEN_FD", "PROXY_URL_FD", "CONVERSATION", "CONVERSATION_DIR", "SESSION_ID", "SESSION_TITLE"}

// runManage запускает цель manage.sh, наследуя терминал: консоль гостя и
// запросы прокси и токена получают тот же tty.
func runManage(root, target string, environment map[string]string) error {
	command := exec.Command("bash", filepath.Join(root, manageScript), target)
	command.Dir = root
	command.Env = append(os.Environ(), flatten(environment)...)
	command.Stdin = os.Stdin
	command.Stdout = os.Stdout
	command.Stderr = os.Stderr
	return command.Run()
}

// captureManage выполняет читающую цель manage.sh и возвращает её вывод.
// Терминал цели не достаётся: опрос канала идёт, пока список держит ввод в
// неформатированном режиме, и дочерний процесс не должен забирать клавиши.
// Отказ приходит с последней строкой stderr: она объясняет причину точнее,
// чем код возврата.
func captureManage(root, target string, environment map[string]string,
	limit time.Duration) ([]byte, error) {
	return captureManageContext(context.Background(), root, target, environment, limit)
}

// captureManageContext — то же с отменой извне. Цель запускается своей
// группой процессов, и отмена завершает всю группу: иначе остановился бы
// только bash, а docker compose exec под ним продолжал бы опрос.
func captureManageContext(parent context.Context, root, target string, environment map[string]string,
	limit time.Duration) ([]byte, error) {
	deadline, cancel := context.WithTimeout(parent, limit)
	defer cancel()
	command := exec.CommandContext(deadline, "bash", filepath.Join(root, manageScript), target)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	command.Cancel = func() error { return syscall.Kill(-command.Process.Pid, syscall.SIGKILL) }
	command.WaitDelay = 2 * time.Second
	command.Dir = root
	command.Env = append(os.Environ(), flatten(environment)...)
	command.Stdin = nil
	var output, failure bytes.Buffer
	command.Stdout = &output
	command.Stderr = &failure
	err := command.Run()
	data := output.Bytes()
	if len(data) > liveReplyLimit {
		data = data[:liveReplyLimit]
	}
	if err == nil {
		return data, nil
	}
	if parent.Err() != nil {
		return data, errCanceled
	}
	if deadline.Err() != nil {
		return data, errors.New(target + ": цель не ответила в отведённый срок")
	}
	if reason := lastLine(failure.Bytes()); reason != "" {
		return data, errors.New(reason)
	}
	return data, err
}

// runManageSecret выполняет цель manage.sh без терминала и передаёт ей
// секрет через отдельный канал — дескриптор 3, номер которого называет
// GIT_TOKEN_FD. В аргументы и окружение секрет не попадает, поэтому его не
// видно ни в списке процессов, ни дочерним процессам цели. Вывод цели
// возвращается целиком для показа в форме; отказ — с последней строкой.
func runManageSecret(root, target string, environment map[string]string, secret string,
	limit time.Duration) ([]byte, error) {
	reader, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	// Секрет короче буфера канала, поэтому запись не ждёт читателя.
	_, err = writer.WriteString(secret + "\n")
	writer.Close()
	if err != nil {
		return nil, err
	}
	deadline, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	command := exec.CommandContext(deadline, "bash", filepath.Join(root, manageScript), target)
	command.Dir = root
	values := make(map[string]string, len(environment)+1)
	for key, value := range environment {
		values[key] = value
	}
	values["GIT_TOKEN_FD"] = "3"
	// Запускаем скрипт без пользовательских startup hooks и трассировки,
	// пока дескриптор токена открыт.
	values["BASH_ENV"] = ""
	values["SHELLOPTS"] = ""
	command.Env = append(os.Environ(), flatten(values)...)
	command.Stdin = nil
	command.ExtraFiles = []*os.File{reader}
	var output bytes.Buffer
	command.Stdout = &output
	command.Stderr = &output
	err = command.Run()
	data := output.Bytes()
	if err == nil {
		return data, nil
	}
	if deadline.Err() != nil {
		return data, errors.New(target + ": цель не ответила в отведённый срок")
	}
	if reason := lastLine(data); reason != "" {
		return data, errors.New(reason)
	}
	return data, err
}

// runManageChannel выполняет цель manage.sh без терминала и передаёт ей
// секрет дескриптором 3, номер которого называет переменная channel — так
// форма прокси передаёт адрес через PROXY_URL_FD. В отличие от
// runManageSecret, цель можно прервать через ctx: она идёт своей группой
// процессов, и отмена завершает всю группу вместе с docker под ней. Вывод
// stdout и stderr возвращается вместе; отказ — с последней строкой.
func runManageChannel(ctx context.Context, root, target string, environment map[string]string, channel, secret string,
	limit time.Duration) ([]byte, error) {
	reader, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	// Секрет короче буфера канала, поэтому запись не ждёт читателя.
	_, err = writer.WriteString(secret + "\n")
	writer.Close()
	if err != nil {
		return nil, err
	}
	deadline, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	command := exec.CommandContext(deadline, "bash", filepath.Join(root, manageScript), target)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	command.Cancel = func() error { return syscall.Kill(-command.Process.Pid, syscall.SIGKILL) }
	command.WaitDelay = 2 * time.Second
	command.Dir = root
	values := make(map[string]string, len(environment)+1)
	for key, value := range environment {
		values[key] = value
	}
	values[channel] = "3"
	command.Env = append(os.Environ(), flatten(values)...)
	command.Stdin = nil
	command.ExtraFiles = []*os.File{reader}
	var output bytes.Buffer
	command.Stdout = &output
	command.Stderr = &output
	err = command.Run()
	data := output.Bytes()
	if err == nil {
		return data, nil
	}
	if ctx.Err() != nil {
		return data, errCanceled
	}
	if deadline.Err() != nil {
		return data, errors.New(target + ": цель не ответила в отведённый срок")
	}
	if reason := lastLine(data); reason != "" {
		return data, errors.New(reason)
	}
	return data, err
}

// flatten раскладывает переменные в отсортированный список KEY=VALUE,
// добавляя пустые значения для управляемых переменных, которых нет в наборе.
func flatten(environment map[string]string) []string {
	values := make(map[string]string, len(managed)+len(environment))
	for _, name := range managed {
		values[name] = ""
	}
	for key, value := range environment {
		values[key] = value
	}
	pairs := make([]string, 0, len(values))
	for key, value := range values {
		pairs = append(pairs, key+"="+value)
	}
	sort.Strings(pairs)
	return pairs
}

// exitCode достаёт код возврата дочернего процесса.
func exitCode(err error) int {
	if err == nil {
		return 0
	}
	var exit *exec.ExitError
	if errors.As(err, &exit) && exit.ExitCode() > 0 {
		return exit.ExitCode()
	}
	return 1
}

// confirmed просит подтвердить необратимое действие вводом имени VM.
func confirmed(prompt, vm string, console streams) bool {
	fmt.Fprintln(console.output, prompt)
	fmt.Fprintf(console.output, "Для подтверждения введите имя VM (%s) или пустую строку для отмены: ", vm)
	answer, err := console.input.ReadString('\n')
	if err != nil && answer == "" {
		return false
	}
	return strings.TrimSpace(answer) == vm
}
