#!/usr/bin/env bash
# Полный путь пользователя на Ubuntu и Debian. Запускается в CI на временной машине:
# на рабочем компьютере сценарий удалил бы установленную программу.
set -euo pipefail
[ -n "${CI:-}" ] || { echo "Только для CI"; exit 1; }

# В контейнере Debian мы уже root, а sudo там нет, как и на свежей системе.
command -v sudo >/dev/null || sudo() { "$@"; }

U=http://127.0.0.1:8787
SVC=auto-sale-combain
JAR=$(mktemp)
ok() { echo "OK  $*"; }
bad() { echo "Не выполнено: $*"; sudo journalctl -u $SVC -n 40 --no-pager; exit 1; }
check() { local text=$1; shift; if "$@"; then ok "$text"; else bad "$text"; fi; }
call() { curl -fsS -b "$JAR" -c "$JAR" -H 'X-Combain: 1' -H 'Content-Type: application/json' "$@"; }
waits() { for _ in $(seq 40); do curl -fs $U/api/ping >/dev/null && return 0; sleep 0.5; done; return 1; }

# Домашняя сеть 192.168.77.0/24 с соседним устройством и «интернет» 203.0.113.0/24.
sudo ip netns add device
sudo ip link add home0 type veth peer name eth0 netns device
sudo ip addr add 192.168.77.1/24 dev home0
sudo ip link set home0 up
sudo ip -n device addr add 192.168.77.2/24 dev eth0
sudo ip -n device addr add 203.0.113.9/24 dev eth0
sudo ip -n device link set eth0 up
sudo ip addr add 203.0.113.1/24 dev home0 label home0:pub
LAN=https://192.168.77.1:8787
device() { sudo ip netns exec device curl -ks -m 5 -H 'X-Combain: 1' -H 'Content-Type: application/json' "$@"; }

# Ровно как у пользователя: скрипт приходит через конвейер, программа — с GitHub.
# PATH без sbin — как после «su» в Debian.
cat install.sh | sudo env PATH=/usr/local/bin:/usr/bin:/bin bash -s -- --ref "$GITHUB_SHA"

check "служба включена" systemctl is-enabled --quiet $SVC
check "панель отвечает" waits
listen=$(sudo ss -ltnpH | grep python3 | awk '{print $4}' | sort | tr '\n' ' ')
check "слушает только свои адреса ($listen)" [ -z "$(tr ' ' '\n' <<<"$listen" | grep -vE '^(127\.0\.0\.1|10\..*|172\..*|192\.168\..*|):8787$|^$')" ]
check "сосед по сети видит панель" grep -q '"code_required": true' <(device $LAN/api/ping)
check "публичный адрес закрыт" [ "$(device -o /dev/null -w '%{http_code}' https://203.0.113.1:8787/ || true)" = 000 ]
sudo ip route add 203.0.113.9 dev home0 2>/dev/null || true
check "чужой адрес отклонён на частном порту" [ "$(device --interface 203.0.113.9 -o /dev/null -w '%{http_code}' $LAN/api/ping || true)" = 403 ]
check "без шифрования по сети не пускает" [ "$(device -o /dev/null -w '%{http_code}' http://192.168.77.1:8787/ || true)" != 200 ]
check "настройка без кода отклонена" [ "$(device -o /dev/null -w '%{http_code}' -d '{"password":"intruder-pass"}' $LAN/api/setup)" = 403 ]
code=$(sudo grep -o '"setup_code": "[0-9a-f]*"' /var/lib/$SVC/instance.json | cut -d'"' -f4)
check "работает не от root" [ "$(ps -o user:32= -p "$(systemctl show -p MainPID --value $SVC)")" = $SVC ]
check "данные закрыты от других" [ "$(sudo stat -c '%a %U' /var/lib/$SVC)" = "700 $SVC" ]
check "код программы принадлежит root" [ "$(stat -c %U /opt/$SVC/app/combain/app.py)" = root ]

check "настройка с кодом проходит" grep -q true <(device -d "{\"password\":\"ci-master-pass\",\"autostart\":true,\"code\":\"$code\"}" $LAN/api/setup)
call -d '{"password":"ci-master-pass"}' $U/api/login >/dev/null
check "запуск без пароля включён" grep -q '"auto_unlock": true' <(call $U/api/settings)
call -X PUT -d '{"lan":false}' $U/api/settings >/dev/null; sleep 2
check "доступ из сети выключается" [ "$(device -o /dev/null -w '%{http_code}' $LAN/ || true)" = 000 ]
call -X PUT -d '{"lan":true}' $U/api/settings >/dev/null
sudo systemctl restart $SVC
check "панель вернулась после перезапуска" waits
check "боты стартовали без пароля" [ "$(sudo grep -c 'Приложение запущено' /var/lib/$SVC/logs/combain.log)" = 2 ]

sudo kill -9 "$(systemctl show -p MainPID --value $SVC)"
sleep 11
check "после падения служба поднимается сама" waits

sudo ./install.sh
check "обновление проходит, данные на месте" grep -q '"initialized": true' <(curl -fsS $U/api/ping)

# Сломанная версия не должна заменить рабочую.
broken=$(mktemp -d)
cp -R . "$broken/src"
echo 'raise SystemExit(3)' >"$broken/src/run.pyw"
if sudo "$broken/src/install.sh"; then bad "сломанная версия отклонена"; fi
check "после неудачного обновления работает прежняя версия" waits

sudo /opt/$SVC/app/install.sh --uninstall
check "программа удалена" [ ! -e /opt/$SVC ]
check "данные пользователя сохранены" sudo test -f /var/lib/$SVC/combain.db
