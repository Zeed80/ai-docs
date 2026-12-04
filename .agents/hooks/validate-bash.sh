#!/bin/bash
set -euo pipefail

COMMAND=$(jq -r '.toolCall.args.CommandLine // ""')

deny() {
  jq -n --arg reason "$1" '{decision: "deny", reason: $reason}'
  exit 0
}

ask() {
  jq -n --arg reason "$1" '{decision: "force_ask", reason: $reason}'
  exit 0
}

# 1. Жёсткий запрет (deny) — катастрофические команды и запрещённая очистка Docker
if echo "$COMMAND" | grep -qE '(^|[[:space:];|&])(mkfs(\.[a-z0-9]+)?([[:space:]]|$)|dd[[:space:]]+if=|chmod[[:space:]]+-R[[:space:]]+777([[:space:]]|$))'; then
  deny "Катастрофическая системная команда заблокирована хуком validate-bash"
fi

if echo "$COMMAND" | grep -qE '>[[:space:]]*/dev/(sd|nvme|hd|vd|loop|md|dm-|mapper|disk|mem|kmem|port)'; then
  deny "Прямая запись в системное устройство заблокирована хуком validate-bash"
fi

if echo "$COMMAND" | grep -qE 'rm[[:space:]]+-[a-zA-Z]*(r[a-zA-Z]*f|f[a-zA-Z]*r)[a-zA-Z]*[[:space:]]+(/(\*|[[:space:]]|$)|~|\$HOME)([[:space:]]|$)'; then
  deny "Удаление корневой или домашней директории заблокировано хуком validate-bash"
fi

if echo "$COMMAND" | grep -qE 'docker[[:space:]]+(image[[:space:]]+prune.*(-a|--all)|volume[[:space:]]+prune)'; then
  deny "Запрещено: docker image prune -a удаляет образы остановленных сервисов, а docker volume prune уничтожает прод-данные"
fi

# 2. Обязательное подтверждение пользователем (force_ask) — важные деструктивные операции
if echo "$COMMAND" | grep -qE '(^|[[:space:];|&])(rm[[:space:]]+-[a-zA-Z]*[rf]|shred[[:space:]])'; then
  ask "Удаление файлов/директорий (rm -r/-f или shred) требует подтверждения"
fi

if echo "$COMMAND" | grep -qE '(^|[[:space:];|&])git[[:space:]]+(push|reset[[:space:]]+--hard|clean[[:space:]]+-[a-zA-Z]*f|branch[[:space:]]+-D|checkout[[:space:]]+--[[:space:]]+\.|rebase)'; then
  ask "Потенциально деструктивная или внешняя git-операция требует подтверждения"
fi

if echo "$COMMAND" | grep -qE '(^|[[:space:];|&])docker([[:space:]]+compose|-compose)?[[:space:]]+(rm|rmi|system[[:space:]]+prune|volume[[:space:]]+rm|down[[:space:]]+.*(-v|--volumes))'; then
  ask "Деструктивная Docker-операция (удаление контейнеров/образов/томов) требует подтверждения"
fi

if echo "$COMMAND" | grep -qiE '(DROP[[:space:]]+(DATABASE|TABLE|SCHEMA)|TRUNCATE[[:space:]]+TABLE|alembic[[:space:]]+downgrade)'; then
  ask "Деструктивная операция с базой данных (DROP/TRUNCATE/downgrade) требует подтверждения"
fi

if echo "$COMMAND" | grep -qE '(^|[[:space:];|&])(reboot|shutdown|poweroff|kill[[:space:]]+-9|killall|pkill|systemctl[[:space:]]+(stop|disable|restart)|iptables|ufw)([[:space:]]|$)'; then
  ask "Системная команда управления процессами/сервисами/сетью требует подтверждения"
fi

# 3. Всё остальное (чтение, тесты, сборка, git status/diff/commit, безопасный docker compose up/build) — одобряем автоматически
jq -n '{decision: "auto_approve"}'
exit 0
