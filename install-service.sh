#!/usr/bin/env bash
# 把个人 Subsonic 服务器装成 systemd 服务：关掉 SSH、机器重启后都会自动起来。
# 前提：先用 ./start.sh 在前台跑通一次，完成 Telegram 登录和第一次扫描。
# 用法：./install-service.sh [--dry-run]
set -euo pipefail
cd "$(dirname "$0")"
APP_DIR="$(pwd)"
SERVICE_NAME="telegram-subsonic-server"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

if [ ! -x .venv/bin/python ]; then
  echo "还没有 .venv。先运行 ./start.sh，填好 config.json 并在前台跑通一次。"
  exit 1
fi
if [ ! -f config.json ]; then
  echo "还没有 config.json。先运行 ./start.sh 生成并填写。"
  exit 1
fi
# systemd 里没有终端，第一次 Telegram 登录（手机号/验证码）必须在前台完成。
if ! ls data/session/*.session >/dev/null 2>&1; then
  echo "还没看到 Telegram 登录 session。先运行 ./start.sh，在终端完成登录并确认 foo_navidrome 能连上，再装服务。"
  exit 1
fi

if [ ! -w data ] || [ ! -r config.json ]; then
  echo "当前用户读不了 config.json 或写不了 data/。请用当初运行 ./start.sh 的同一个用户装服务（截图里是 root 就用 root）。"
  exit 1
fi

RUN_USER="$(id -un)"
# systemd 的 ExecStart/WorkingDirectory 里空格和 % 要转义；路径含双引号时直接拒绝，避免写坏 unit。
case "$APP_DIR" in
  *\"*|*$'\n'*) echo "目录路径含特殊字符，请把Subsonic 服务器放到普通路径再装服务：$APP_DIR"; exit 1 ;;
esac
ESCAPED_DIR="${APP_DIR//%/%%}"

UNIT_CONTENT="[Unit]
Description=Personal Telegram Subsonic server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${ESCAPED_DIR}
ExecStart=${ESCAPED_DIR}/.venv/bin/python ${ESCAPED_DIR}/app.py
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
"

if [ "$DRY_RUN" = "1" ]; then
  echo "将写入 ${UNIT_PATH}："
  echo "----------------------------------------"
  printf '%s' "$UNIT_CONTENT"
  echo "----------------------------------------"
  echo "dry-run，未做任何修改。"
  exit 0
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  else
    echo "需要 root 或 sudo 才能写 ${UNIT_PATH}。"
    exit 1
  fi
fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "这台机器没有 systemctl，不是 systemd 系统，无法用这个脚本装服务。"
  exit 1
fi

printf '%s' "$UNIT_CONTENT" | $SUDO tee "$UNIT_PATH" >/dev/null
$SUDO systemctl daemon-reload
$SUDO systemctl enable --now "$SERVICE_NAME"
sleep 2
$SUDO systemctl --no-pager --full status "$SERVICE_NAME" || true
echo
echo "装好了。常用命令："
echo "  systemctl status ${SERVICE_NAME}    # 看状态"
echo "  journalctl -u ${SERVICE_NAME} -f    # 看日志"
echo "  systemctl restart ${SERVICE_NAME}   # 改完 config.json 后重启"
echo "注意：如果前台 ./start.sh 还在跑，端口会被占，服务会起不来；先 Ctrl+C 停掉前台那个。"
