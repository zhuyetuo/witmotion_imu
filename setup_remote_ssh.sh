#!/bin/bash
# 一键开启 Windows OpenSSH Server 并建立到 192.168.2.140 的自动重连反向隧道
# 用法（在 Git Bash 中直接运行，会自动按主机名匹配端口 2201~2204）：
#   ./setup_remote_ssh.sh
# 或手动指定端口：
#   ./setup_remote_ssh.sh 2201

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PS_SCRIPT="$(cygpath -w "$SCRIPT_DIR/setup_remote_ssh.ps1" 2>/dev/null || echo "$SCRIPT_DIR/setup_remote_ssh.ps1")"

if [ "${1:-}" != "" ]; then
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$PS_SCRIPT" -Port "$1"
else
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$PS_SCRIPT"
fi
