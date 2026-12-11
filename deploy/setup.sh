#!/usr/bin/env bash
# Первая установка на сервер с Ubuntu/Debian. Запускать из папки репозитория:
#   sudo bash deploy/setup.sh
set -e
cd "$(dirname "$0")/.."

if ! command -v docker >/dev/null; then
  echo "Ставлю Docker..."
  curl -fsSL https://get.docker.com | sh
fi

if [ ! -f .env ]; then
  cp .env.example .env
  echo
  echo "Создал файл .env. Заполни его (nano .env) и запусти этот скрипт ещё раз."
  exit 0
fi

mkdir -p data
docker compose up -d --build
echo
echo "Готово! Логи: docker compose logs -f"
