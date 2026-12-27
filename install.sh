#!/usr/bin/env bash
# Установка, обновление и удаление Auto Sale Combain на Ubuntu и Debian.
#
#   curl -fsSL https://raw.githubusercontent.com/HouwyTwitch/auto-sale-combain/main/install.sh | sudo bash
#
# В Debian без sudo и curl — из-под root:
#   wget -qO- https://raw.githubusercontent.com/HouwyTwitch/auto-sale-combain/main/install.sh | bash
#
# Ставит программу в /opt и запускает службой systemd под отдельным
# пользователем без прав входа. Системный Python не используется и не меняется.
set -euo pipefail
# В Debian после «su» в PATH нет каталогов sbin, где лежит useradd.
export PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"

REPO="HouwyTwitch/auto-sale-combain"
NAME="auto-sale-combain"          # служба, пользователь и имена каталогов
PREFIX="/opt/$NAME"
DATA="/var/lib/$NAME"
UNIT="/etc/systemd/system/$NAME.service"

PY_VERSION="3.13.18"
PY_BUILD="20261215"
PY_SHA_x86_64="ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7"
PY_SHA_aarch64="6ba18019c976442543df14609e3c8d32943a85dff417900cea3fc9290a61748d"

STAGE=""

step() { printf '  %s\n' "$*"; }
fail() { printf '\n  Ошибка: %s\n' "$*" >&2; exit 1; }

cleanup() {
  if [ -n "$STAGE" ] && [ -d "$STAGE" ]; then rm -rf -- "$STAGE"; fi
}

download() { # url файл
  curl -fsSL --proto '=https' --tlsv1.2 --connect-timeout 20 --retry 3 --retry-delay 2 -o "$2" "$1"
}

run_logged() { # сообщение команда...
  local message=$1; shift
  if ! "$@" >"$STAGE/install.log" 2>&1; then
    tail -n 25 "$STAGE/install.log" >&2
    fail "$message"
  fi
}

check_system() {
  [ "$(id -u)" = 0 ] || fail "нужны права администратора. Запустите команду через sudo или из-под root (su -)."
  [ "$(uname -s)" = Linux ] || fail "этот установщик для Ubuntu и Debian. Для Windows используйте install.bat."
  [ -d /run/systemd/system ] || fail "не найден systemd. В WSL включите его в /etc/wsl.conf."
  case "$(uname -m)" in
    x86_64) PY_ARCH=x86_64; PY_SHA=$PY_SHA_x86_64 ;;
    aarch64 | arm64) PY_ARCH=aarch64; PY_SHA=$PY_SHA_aarch64 ;;
    *) fail "процессор $(uname -m) не поддерживается, нужен 64-разрядный x86 или ARM." ;;
  esac
}

ensure_tools() {
  local tool missing=()
  for tool in curl tar; do
    command -v "$tool" >/dev/null || missing+=("$tool")
  done
  [ -s /etc/ssl/certs/ca-certificates.crt ] || missing+=(ca-certificates)
  if [ ${#missing[@]} -gt 0 ]; then
    command -v apt-get >/dev/null || fail "не найдены программы: ${missing[*]}. Установите их и повторите."
    step "Доустанавливаю: ${missing[*]}"
    export DEBIAN_FRONTEND=noninteractive
    { apt-get -qq update && apt-get -qq install -y --no-install-recommends "${missing[@]}"; } >/dev/null ||
      fail "не удалось установить: ${missing[*]}. Проверьте интернет и источники apt."
  fi
}

fetch_app() { # ref; каталог исходников, если запускают из распакованного проекта
  local ref=$1 local_dir=$2
  mkdir -p "$STAGE/app"
  if [ -n "$local_dir" ]; then
    tar -C "$local_dir" --exclude=.git --exclude=.venv --exclude=runtime --exclude=__pycache__ -cf - . |
      tar -C "$STAGE/app" --no-same-owner -xf -
  else
    download "https://github.com/$REPO/archive/$ref.tar.gz" "$STAGE/app.tgz" ||
      fail "не удалось скачать программу с GitHub ($ref)."
    tar -C "$STAGE/app" --no-same-owner --strip-components=1 -xzf "$STAGE/app.tgz"
  fi
  [ -f "$STAGE/app/combain/app.py" ] || fail "в архиве нет программы. Проверьте ветку: $ref"
}

fetch_python() {
  local file="cpython-$PY_VERSION%2B$PY_BUILD-$PY_ARCH-unknown-linux-gnu-install_only_stripped.tar.gz"
  local path="astral-sh/python-build-standalone/releases/download/$PY_BUILD/$file"
  download "https://github.com/$path" "$STAGE/python.tgz" ||
    download "https://releases.astral.sh/github/${path#astral-sh/}" "$STAGE/python.tgz" ||
    fail "не удалось скачать Python."
  echo "$PY_SHA  $STAGE/python.tgz" | sha256sum --check --status ||
    fail "контрольная сумма Python не совпала, установка прервана."
  tar -C "$STAGE" --no-same-owner -xzf "$STAGE/python.tgz"
}

write_unit() {
  cat >"$UNIT" <<UNIT
[Unit]
Description=Auto Sale Combain
Wants=network-online.target
After=network-online.target

[Service]
User=$NAME
Group=$NAME
Environment=COMBAIN_DATA_DIR=$DATA COMBAIN_LAN=1 PYTHONUTF8=1
ExecStart=$PREFIX/python/bin/python3 $PREFIX/app/run.pyw --background
StateDirectory=$NAME
StateDirectoryMode=0700
UMask=0077
Restart=on-failure
RestartSec=10
TimeoutStopSec=60

# Программа может писать только в свой каталог данных
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
CapabilityBoundingSet=

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
}

panel_port() {
  sed -n 's/.*"port": *\([0-9]\{1,5\}\).*/\1/p' "$DATA/instance.json" 2>/dev/null || true
}

wait_panel() {
  local port answer
  for _ in $(seq 60); do
    port=$(panel_port)
    if [ -n "$port" ]; then
      answer=$(curl -fs --noproxy '*' -m 2 "http://127.0.0.1:$port/api/ping" 2>/dev/null || true)
      if [[ $answer == *"\"$NAME\""* ]]; then return 0; fi
    fi
    sleep 0.5
  done
  return 1
}

activate() {
  local old="$PREFIX.old"
  systemctl stop "$NAME" 2>/dev/null || true
  rm -rf -- "$old"
  if [ -d "$PREFIX" ]; then mv -- "$PREFIX" "$old"; fi
  mkdir -p "$PREFIX"
  mv -- "$STAGE/app" "$STAGE/python" "$PREFIX/"
  write_unit
  if systemctl enable --quiet "$NAME" && systemctl start "$NAME" && wait_panel; then
    rm -rf -- "$old"
    return
  fi
  journalctl -u "$NAME" -n 25 --no-pager >&2 || true
  systemctl stop "$NAME" 2>/dev/null || true
  if [ -d "$old" ]; then
    rm -rf -- "$PREFIX"
    mv -- "$old" "$PREFIX"
    systemctl start "$NAME" || true
    fail "новая версия не запустилась, возвращена прежняя."
  fi
  fail "программа не запустилась, подробности выше."
}

install_app() {
  local ref=$1 source=$2
  check_system
  printf '\n  Auto Sale Combain: установка\n\n'
  umask 022
  ensure_tools
  STAGE=$(mktemp -d "/opt/.$NAME.XXXXXX")
  trap cleanup EXIT

  step "1/4  Скачиваю программу и Python"
  fetch_app "$ref" "$source"
  fetch_python

  step "2/4  Ставлю компоненты и проверяю контрольные суммы"
  local python="$STAGE/python/bin/python3"
  run_logged "не удалось установить компоненты." \
    env -u PYTHONPATH -u PYTHONHOME PIP_CONFIG_FILE=/dev/null PIP_ROOT_USER_ACTION=ignore \
    "$python" -m pip install --require-hashes --only-binary :all: --no-cache-dir \
    --disable-pip-version-check --progress-bar off --index-url https://pypi.org/simple \
    -r "$STAGE/app/requirements.lock"

  step "3/4  Проверяю сборку"
  run_logged "проверка не пройдена." "$python" "$STAGE/app/scripts/check.py"

  step "4/4  Запускаю службу"
  id -u "$NAME" >/dev/null 2>&1 ||
    useradd --system --user-group --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin "$NAME"
  activate

  show_access
}

instance_value() { # ключ
  "$PREFIX/python/bin/python3" -I -c 'import json, sys
value = json.load(open(sys.argv[1])).get(sys.argv[2]) or ""
print(value if isinstance(value, (str, int)) else "\n".join(value))' "$DATA/instance.json" "$1"
}

show_access() {
  local port code urls url suffix=""
  port=$(instance_value port); code=$(instance_value setup_code); urls=$(instance_value lan)
  [ -z "$code" ] || suffix="/#code=$code"

  printf '\n  Готово. Программа запущена и будет стартовать вместе с системой.\n\n'
  printf '  На этом компьютере:     http://127.0.0.1:%s\n' "$port"
  if [ -n "$urls" ]; then
    for url in $urls; do printf '  Из локальной сети:      %s%s\n' "$url" "$suffix"; done
    printf '\n  Браузер один раз предупредит о сертификате: он создан этим сервером.\n'
    printf '  Отпечаток SHA-256 для сверки:\n  %s\n' "$(instance_value fingerprint)"
    if command -v ufw >/dev/null && ufw status 2>/dev/null | grep '^Status: active' >/dev/null; then
      printf '\n  Включён файрвол ufw. Чтобы открыть панель для локальной сети, выполните:\n'
      printf '    sudo ufw allow from <ваша подсеть, например 192.168.1.0/24> to any port %s proto tcp\n' "$port"
    fi
  else
    printf '\n  Локальная сеть не найдена. Если это сервер в интернете, выполните на своём\n'
    printf '  компьютере команду ниже и откройте там http://127.0.0.1:%s\n' "$port"
    printf '    ssh -N -L %s:127.0.0.1:%s %s@адрес-сервера\n' "$port" "$port" "${SUDO_USER:-root}"
  fi
  [ -z "$code" ] || printf '\n  Откройте панель и задайте мастер-пароль. Код установки: %s\n' "$code"
}

uninstall_app() {
  check_system
  systemctl disable --now --quiet "$NAME" 2>/dev/null || true
  rm -f -- "$UNIT"
  systemctl daemon-reload
  rm -rf -- "$PREFIX" "$PREFIX.old"
  printf '\n  Программа удалена. Зашифрованные данные остались в %s\n' "$DATA"
  printf '  Удалите этот каталог вручную, если аккаунты больше не нужны.\n'
}

main() {
  local ref=main source="" self="${BASH_SOURCE[0]:-}" action=install
  while [ $# -gt 0 ]; do
    case "$1" in
      --ref) [ $# -ge 2 ] || fail "после --ref укажите ветку или тег."; ref=$2; self=""; shift 2 ;;
      --uninstall) action=uninstall; shift ;;
      *) fail "неизвестный параметр: $1" ;;
    esac
  done
  [[ $ref =~ ^[A-Za-z0-9._/-]+$ ]] || fail "неверное имя ветки: $ref"
  if [ "$action" = uninstall ]; then uninstall_app; return; fi
  # Из распакованного проекта ставим его; установленная копия обновляется с GitHub.
  if [ -n "$self" ] && [ -f "$self" ]; then
    source=$(cd -- "$(dirname -- "$self")" && pwd)
    if [ ! -f "$source/combain/app.py" ] || [ "$source" = "$PREFIX/app" ]; then source=""; fi
  fi
  install_app "$ref" "$source" </dev/null
}

# Вызов последней строкой: оборванная загрузка ничего не выполнит.
main "$@"
