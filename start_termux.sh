#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Удерживаем процессор от засыпания при выключенном экране Android
if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
    trap 'termux-wake-unlock >/dev/null 2>&1 || true' EXIT
fi

if [ -d ".venv" ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
fi

echo "🚆 Запуск BelRW бота (Ctrl+C для остановки)..."

# Автоперезапуск при временных обрывах мобильного интернета
while true; do
    python bot.py && break || true
    echo "⚠️  Бот завершился с ошибкой. Перезапуск через 10 сек..."
    sleep 10
done
