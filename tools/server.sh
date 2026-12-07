#!/usr/bin/env bash
# 把 WorkPal 同步服务端（wpservice.py）装到 Linux 服务器上常驻运行。不用浏览器：D365 用微软设备代码登录，
# WorkPal 用工作台登录后传过去的 token。装好后在工作台「WorkPal 同步」页填服务器地址和密钥，就能查看和操作。
#
# 服务器地址和密钥写在 tools/server.local.env（不提交到 git）：
#   ES_SERVER=ubuntu@1.2.3.4
#   ES_SERVER_KEY=/path/to/key.pem
#
#   tools/server.sh deploy     把当前提交（HEAD）装 / 更新到服务器，重启服务
#   tools/server.sh status     服务状态、内存、同步状态
#   tools/server.sh logs       最近的服务日志
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f tools/server.local.env ] && . tools/server.local.env
: "${ES_SERVER:?在 tools/server.local.env 里写 ES_SERVER=用户@地址}"
: "${ES_SERVER_KEY:?在 tools/server.local.env 里写 ES_SERVER_KEY=密钥路径}"
SSH=(ssh -i "$ES_SERVER_KEY" -o BatchMode=yes "$ES_SERVER")
USER_NAME=${ES_SERVER%@*}
REMOTE=/home/$USER_NAME/engineer-scheduler
PY="$REMOTE/.venv/bin/python"

deploy() {
  local ver
  ver=$(git describe --tags --always HEAD)
  echo "部署 $ver → $ES_SERVER"
  git archive HEAD | "${SSH[@]}" "set -e; mkdir -p $REMOTE && cd $REMOTE
    [ -d .venv ] || python3 -m venv .venv
    rm -rf app.new && mkdir app.new && tar -x -C app.new
    .venv/bin/pip install -q -r app.new/requirements-server.txt
    sed -i 's/__version__ = .*/__version__ = \"${ver#v}\"/' app.new/backend/version.py
    rm -rf app.old && { [ -d app ] && mv app app.old || true; } && mv app.new app
    sudo tee /etc/systemd/system/engineer-scheduler.service >/dev/null <<UNIT
[Unit]
Description=WorkPal - D365 sync service
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$REMOTE/app
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY wpservice.py run
Restart=always
RestartSec=30
# 内存紧张时先停这个，别影响服务器上别的程序
MemoryMax=300M
OOMScoreAdjust=500
Nice=10

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload && sudo systemctl enable -q engineer-scheduler && sudo systemctl restart engineer-scheduler
    sleep 3 && systemctl is-active engineer-scheduler"
}

case "${1:-}" in
  deploy) deploy ;;
  status) "${SSH[@]}" "systemctl status engineer-scheduler --no-pager | head -8; free -m; cd $REMOTE/app && $PY wpservice.py status" ;;
  logs) "${SSH[@]}" "journalctl -u engineer-scheduler -n 100 --no-pager" ;;
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac
