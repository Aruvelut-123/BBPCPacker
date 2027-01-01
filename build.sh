#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${BBPC_VENV_DIR:-$SCRIPT_DIR/.build-tools/venv}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "错误: 未找到 python3，请先安装 Python 3" >&2
    exit 1
fi

PYTHON_BIN="python3"

# 如果系统未安装 7z/7zz 且当前 python3 缺少 py7zr，则自动在局部 venv 安装 py7zr 以解压 .7z 文件
if ! command -v 7z >/dev/null 2>&1 && ! command -v 7zz >/dev/null 2>&1; then
    if ! python3 -c "import py7zr" >/dev/null 2>&1; then
        if [ -x "$VENV_DIR/bin/python" ] && "$VENV_DIR/bin/python" -c "import py7zr" >/dev/null 2>&1; then
            PYTHON_BIN="$VENV_DIR/bin/python"
        else
            echo "[环境准备] 未检测到 7z/7zz，正在创建局部 venv 并安装 py7zr..."
            python3 -m venv "$VENV_DIR"
            "$VENV_DIR/bin/pip" install --quiet --upgrade pip py7zr
            PYTHON_BIN="$VENV_DIR/bin/python"
        fi
    fi
fi

exec "$PYTHON_BIN" -u "$SCRIPT_DIR/build.py" "$@"
