#!/usr/bin/env bash
# Обновить бота после изменений в репозитории:  sudo bash deploy/update.sh
set -e
cd "$(dirname "$0")/.."
git pull
docker compose up -d --build
docker compose logs --tail 30
