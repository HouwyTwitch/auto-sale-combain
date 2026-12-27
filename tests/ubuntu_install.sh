#!/usr/bin/env bash
# Полный путь пользователя на Ubuntu. Запускается в CI на временной машине:
# на рабочем компьютере сценарий удалил бы установленную программу.
set -euo pipefail
[ -n "${CI:-}" ] || { echo "Только для CI"; exit 1; }

U=http://127.0.0.1:8787
SVC=auto-sale-combain
JAR=$(mktemp)
ok() { echo "OK  $*"; }
bad() { echo "Не выполнено: $*"; sudo journalctl -u $SVC -n 40 --no-pager; exit 1; }
check() { local text=$1; shift; if "$@"; then ok "$text"; else bad "$text"; fi; }
call() { curl -fsS -b "$JAR" -c "$JAR" -H 'X-Combain: 1' -H 'Content-Type: application/json' "$@"; }
waits() { for _ in $(seq 40); do curl -fs $U/api/ping >/dev/null && return 0; sleep 0.5; done; return 1; }

# Ровно как у пользователя: скрипт приходит через конвейер, программа — с GitHub.
cat install.sh | sudo bash -s -- --ref "$GITHUB_SHA"

check "служба включена" systemctl is-enabled --quiet $SVC
check "панель отвечает" waits
listen=$(sudo ss -ltnpH | grep python3 | awk '{print $4}')
check "слушает только 127.0.0.1 ($listen)" [ "$listen" = 127.0.0.1:8787 ]
check "работает не от root" [ "$(ps -o user:32= -p "$(systemctl show -p MainPID --value $SVC)")" = $SVC ]
check "данные закрыты от других" [ "$(sudo stat -c '%a %U' /var/lib/$SVC)" = "700 $SVC" ]
check "код программы принадлежит root" [ "$(stat -c %U /opt/$SVC/app/combain/app.py)" = root ]

call -d '{"password":"ci-master-pass","autostart":true}' $U/api/setup >/dev/null
check "запуск без пароля включён" grep -q '"auto_unlock": true' <(call $U/api/settings)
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
