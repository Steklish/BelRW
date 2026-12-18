#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

echo "=== Установка BelRW Ticket Bot в Termux ==="

pkg update -y
pkg install -y python git tmux

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ ! -d ".venv" ]; then
    python -m venv .venv
fi

source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

if [ ! -f ".env" ] && [ -f "env.example" ]; then
    cp env.example .env
fi

chmod +x "$SCRIPT_DIR/start_termux.sh"

echo ""
echo "✅ Установка завершена!"
echo "При первом запуске бот сам проверит .env и попросит ввести BOT_TOKEN и USER_ID."
echo ""
echo "Первый запуск (ввод токена и USER_ID): ./start_termux.sh"
echo "Запуск в фоне (после настройки .env):  tmux new -d -s belrw './start_termux.sh'"
