#!/bin/bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd -P)
manager=${1:-$root/v2/manage.sh}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/project/v2" "$work/bin" "$work/state/vm-01"
cp "$root/.env.example" "$work/project/"
cp "$manager" "$work/project/v2/manage.sh"
printf '2 4096 12\n' > "$work/state/vm-01/resources"
touch "$work/state/vm-01/upstream"
cat > "$work/bin/docker" <<'STUB'
#!/bin/bash
exit 0
STUB
cat > "$work/bin/dirname" <<'STUB'
#!/bin/bash
if test -e "/proc/$$/fd/3"; then printf 'inherited\n' >> "$FD_CHECK"; fi
exec /usr/bin/dirname "$@"
STUB
chmod +x "$work/bin/docker" "$work/bin/dirname"
token=fixture_git_descriptor_token
export PATH="$work/bin:$PATH" V2_STATE_DIR="$work/state" FD_CHECK="$work/descriptor.log"
export VM=vm-01 REPO=owner/project GIT_PROVIDER=github GIT_TOKEN_FD=3
if ! bash -x "$work/project/v2/manage.sh" vm-git 3<<< "$token" > "$work/output" 2>&1; then
    echo 'Шлюз не принял токен через дескриптор.' >&2
    exit 1
fi
if test -e "$FD_CHECK" || grep -Fq -- "$token" "$work/output"; then
    echo 'Токен или его открытый дескриптор попал за пределы manage.sh.' >&2
    exit 1
fi
python3 - "$work/state/vm-01/git/repository.json" "$token" <<'PY'
import json
import sys
from pathlib import Path
assert json.loads(Path(sys.argv[1]).read_text())['token'] == sys.argv[2]
PY
config="$work/state/vm-01/git/repository.json"
before=$(sha256sum "$config")
invalid='fixture_bad_token!'
if bash -x "$work/project/v2/manage.sh" vm-git 3<<< "$invalid" > "$work/rejected" 2>&1; then
    echo 'Шлюз принял недопустимый токен.' >&2
    exit 1
fi
grep -Fq 'Недопустимый формат токена GitHub.' "$work/rejected"
if grep -Fq -- "$invalid" "$work/rejected"; then
    echo 'Шлюз вывел отклонённый токен.' >&2
    exit 1
fi
test "$before" = "$(sha256sum "$config")"
printf 'test_vm_git_token_fd: ok\n'
