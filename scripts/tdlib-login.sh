#!/usr/bin/env bash
# Вход сервисного аккаунта в TDLib. Запускать на сервере из своего терминала:
#   bash scripts/tdlib-login.sh            вход или проверка сессии
#   bash scripts/tdlib-login.sh --logout   отозвать сессию
# Секреты вводятся скрыто, в аргументы команд, историю shell и журналы не попадают. Боту UCS ничего не шлём.
set -euo pipefail
set +x
cd "$(dirname "$0")/.."
umask 077

[ -t 0 ] && [ -t 1 ] || { echo "Нужен интерактивный терминал: ssh -t …" >&2; exit 1; }
case "${1:-}" in ""|--logout) ;; *) echo "Использование: $0 [--logout]" >&2; exit 2 ;; esac
grep -q '^UCS_ADAPTER=mock$' .env || [ "${1:-}" = "--logout" ] || {
  echo "UCS_ADAPTER не mock: вход выполняется только при выключенном реальном UCS." >&2; exit 1; }

# ask_env ИМЯ РЕГУЛЯРКА ПОДСКАЗКА — спросить значение, только если в .env оно пустое
ask_env() {
  grep -Eq "^$1=.+" .env && return 0
  local value tmp
  while :; do
    read -rsp "$3 (ввод не отображается): " value; echo
    [[ $value =~ $2 ]] && break
    echo "Неверный формат, попробуйте ещё раз."
  done
  tmp=$(mktemp .env.XXXXXX)
  { grep -v "^$1=" .env || true; printf '%s=%s\n' "$1" "$value"; } > "$tmp"
  mv "$tmp" .env
}

if [ "${1:-}" != "--logout" ]; then
  ask_env TDLIB_API_ID '^[0-9]{1,10}$' "api_id"
  ask_env TDLIB_API_HASH '^[0-9a-f]{32}$' "api_hash"
fi

override=$(mktemp)
printf 'services:\n  worker:\n    logging: !override { driver: none }\n' > "$override"
restore() { rm -f "$override"; sudo docker compose up -d --no-deps worker >/dev/null 2>&1 || echo "Worker не запустился: sudo docker compose up -d worker"; }
trap restore EXIT
sudo docker compose stop worker >/dev/null 2>&1
sudo docker compose -f docker-compose.yml -f "$override" run --rm --no-deps worker python -m app.tdlib_login "$@"
