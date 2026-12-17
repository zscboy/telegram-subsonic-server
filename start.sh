#!/usr/bin/env bash
# Linux 一键启动：建 venv、装依赖、没有 config.json 时从模板复制，然后运行。
# 已有 config.json / data / session 不会被覆盖。
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv || { echo "建 venv 失败。Debian/Ubuntu 先装：apt update && apt install -y python3-venv"; exit 1; }
fi
.venv/bin/python -m pip install -r requirements.txt
if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "已生成 config.json，请先填 api_id / api_hash / subsonic_password（需要代理时再填 proxy），然后重新运行 ./start.sh"
  exit 0
fi
exec .venv/bin/python app.py "$@"
