#!/bin/bash
# Изолированный стенд. Сканер нужно заранее установить в PATH.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/home"
stand=(env -i PATH="$PATH" HOME="$work/home" TMPDIR="$work" LC_ALL=C.UTF-8
       PYTHONDONTWRITEBYTECODE=1 GIT_TERMINAL_PROMPT=0 GIT_CONFIG_GLOBAL=/dev/null
       GIT_CONFIG_NOSYSTEM=1 DOCKER_HOST=unix:///nonexistent/atrice-stand.sock
       GOTOOLCHAIN=local GOPROXY=off GOTELEMETRY=off GOCACHE="${GOCACHE:-$work/go-cache}")
# Проверяем и запускаем тот же закреплённый бинарник до начала тестов.
# Без него стенд завершается ошибкой, даже если unittest допускает пропуск.
"${stand[@]}" python3 - <<'PY'
from v2.host.projection_scanner import Denied, Gitleaks, VERSION
try:
    with Gitleaks() as scan:
        scan.add(b'local startup check')
except Denied as reason:
    raise SystemExit(f'Gitleaks: {reason}') from None
print(f'Gitleaks {VERSION} OK')
PY
"${stand[@]}" go build -buildvcs=false -trimpath -o "$work/atrice" ./cli
"${stand[@]}" "$work/atrice" version
"${stand[@]}" node --check v2/git-gateway.cjs
"${stand[@]}" python3 -m unittest -v v2.tests.test_git_projection
"${stand[@]}" python3 v2/tests/projection_corpus.py --atrice "$work/atrice"
