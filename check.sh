#!/usr/bin/env bash
# 一键核对：资料读取器 + 全部单元/集成测试。
set -euo pipefail
cd "$(dirname "$0")"

echo "== scenario_reader =="
python3 scenario_reader.py examples

echo
echo "== unittest discover =="
python3 -m unittest discover -v
