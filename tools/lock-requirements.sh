#!/usr/bin/env bash
# requirements.in と requirements-dev.in から、依存まで含めて版を固定した
# requirements.txt と requirements-dev.txt を作り直す。PyPI につながる場所で実行する。
#
#   tools/lock-requirements.sh            # python3.11 を使う
#   PYTHON=/usr/bin/python3.11 tools/lock-requirements.sh
#
# 社内の外向きプロキシ（SSL 検査あり）を通るときは、HTTPS_PROXY と PIP_CERT（社内 CA を含む証明書の束）を渡す。
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
PYTHON=${PYTHON:-python3.11}
today=$(date +%F)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

"$PYTHON" -m venv "$work/venv"
pip=("$work/venv/bin/python" -m pip --disable-pip-version-check)

"${pip[@]}" install --quiet -r requirements.in
"${pip[@]}" freeze --all --exclude pip --exclude setuptools --exclude wheel > "$work/runtime.txt"

"${pip[@]}" install --quiet -r requirements-dev.in
"${pip[@]}" freeze --all --exclude pip --exclude setuptools --exclude wheel > "$work/all.txt"

{
  echo "# 本番で入れるライブラリの版。tools/lock-requirements.sh で ${today} に作った（$("$PYTHON" -V)）。"
  echo "# 直接使うのは requirements.in の 3 つで、ほかはその依存。"
  cat "$work/runtime.txt"
} > requirements.txt

{
  echo "# 試験で使うライブラリの版。tools/lock-requirements.sh で ${today} に作った（$("$PYTHON" -V)）。"
  echo "-r requirements.txt"
  grep -vxF -f "$work/runtime.txt" "$work/all.txt" || true
} > requirements-dev.txt

echo "requirements.txt と requirements-dev.txt を作り直した。README の「版の記録」も直すこと。"
cat requirements.txt
