#!/usr/bin/env bash
# poc-mock を VM-B（RHEL 9 系）に置く。root で実行する。何度実行しても同じ結果になる。
#
#   sudo deploy/install.sh
#       PyPI から（社内の外向きプロキシを通して）ライブラリを取る。
#       プロキシと証明書は、実行する人の環境変数で渡す:
#       sudo HTTPS_PROXY=http://proxy.example:8080 PIP_CERT=/etc/pki/tls/certs/ca-bundle.crt deploy/install.sh
#
#   sudo WHEELHOUSE=/path/to/wheels deploy/install.sh
#       外で集めて持ち込んだ wheel から入れる（deploy/offline-install.md）。
#
#   SKIP_FIREWALL=1 を付けると firewalld の設定を飛ばす。
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_ROOT=/opt/poc-mock
DATA_DIR=/var/lib/poc-mock
CONF_DIR=/etc/poc-mock
ENV_FILE="$CONF_DIR/poc-mock.env"
UNIT_FILE=/etc/systemd/system/poc-mock.service
SERVICE_USER=pocmock
PYTHON=${PYTHON:-python3.11}

log() { echo "[install] $*"; }
die() { echo "[install] エラー: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "root で実行してください（sudo deploy/install.sh）"

# ファイルを実行せずに、KEY=VALUE の値を読む
env_value() {
  local key=$1 default=$2 line
  line=$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)
  line=${line#*=}
  line=${line%\"}; line=${line#\"}
  echo "${line:-$default}"
}

# 1. Python 3.11（RHEL 9 の AppStream）
if ! rpm -q python3.11 python3.11-pip >/dev/null 2>&1; then
  log "python3.11 と python3.11-pip を入れる"
  dnf install -y python3.11 python3.11-pip
fi
command -v "$PYTHON" >/dev/null || die "$PYTHON が見つかりません"

# 2. 実行ユーザー（ログインできないシステムユーザー）
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  log "ユーザー $SERVICE_USER を作る"
  useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /sbin/nologin "$SERVICE_USER"
fi

# 3. ディレクトリ
install -d -m 0755 -o root -g root "$APP_ROOT"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR"
install -d -m 0750 -o root -g "$SERVICE_USER" "$CONF_DIR"

# 4. プログラム（毎回置き直す）
log "プログラムを $APP_ROOT/app に置く"
rm -rf "$APP_ROOT/app.new"
install -d -m 0755 "$APP_ROOT/app.new"
cp -r "$REPO_DIR/src/poc_mock" "$APP_ROOT/app.new/"
find "$APP_ROOT/app.new" -name __pycache__ -type d -prune -exec rm -rf {} +
rm -rf "$APP_ROOT/app"
mv "$APP_ROOT/app.new" "$APP_ROOT/app"
install -m 0644 "$REPO_DIR/README.md" "$REPO_DIR/requirements.txt" "$APP_ROOT/"
install -d -m 0755 "$APP_ROOT/spec"
install -m 0644 "$REPO_DIR"/spec/*.yaml "$APP_ROOT/spec/"
chown -R root:root "$APP_ROOT/app"

# 5. venv とライブラリ
if [[ ! -x "$APP_ROOT/venv/bin/python" ]]; then
  log "venv を作る"
  "$PYTHON" -m venv "$APP_ROOT/venv"
fi
pip=("$APP_ROOT/venv/bin/python" -m pip --disable-pip-version-check)
if [[ -n "${WHEELHOUSE:-}" ]]; then
  log "ライブラリを $WHEELHOUSE から入れる"
  "${pip[@]}" install --no-index --find-links "$WHEELHOUSE" -r "$REPO_DIR/requirements.txt"
else
  log "ライブラリを PyPI から入れる"
  "${pip[@]}" install -r "$REPO_DIR/requirements.txt"
fi
"${pip[@]}" check
"$APP_ROOT/venv/bin/python" -m compileall -q "$APP_ROOT/app"
PYTHONPATH="$APP_ROOT/app" "$APP_ROOT/venv/bin/python" -c "import poc_mock.main" \
  || die "poc_mock を読み込めません"

# 6. 設定（あれば残す）
if [[ ! -f "$ENV_FILE" ]]; then
  install -m 0640 -o root -g "$SERVICE_USER" "$REPO_DIR/deploy/poc-mock.env.example" "$ENV_FILE"
  log "$ENV_FILE に設定の例を置いた。ALLOW_SOURCES を実際の IP に直してから、もう一度実行すること"
fi

# 7. SELinux（enforcing のまま）。コピーしたファイルに、置き場所の既定のラベルを付け直す
if command -v restorecon >/dev/null 2>&1; then
  restorecon -R "$APP_ROOT" "$DATA_DIR" "$CONF_DIR"
fi

# 8. systemd
install -m 0644 "$REPO_DIR/deploy/poc-mock.service" "$UNIT_FILE"
command -v restorecon >/dev/null 2>&1 && restorecon "$UNIT_FILE"
systemctl daemon-reload
systemctl enable poc-mock.service
log "poc-mock を起動し直す"
systemctl restart poc-mock.service

# 9. firewalld
if [[ -z "${SKIP_FIREWALL:-}" ]]; then
  ENV_FILE="$ENV_FILE" bash "$REPO_DIR/deploy/firewalld.sh"
fi

# 10. 起動の確認
port=$(env_value PORT 8080)
for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
    log "起動した: $(curl -fsS "http://127.0.0.1:${port}/health")"
    exit 0
  fi
  sleep 1
done
systemctl status poc-mock.service --no-pager || true
die "30 秒たっても /health が 200 になりません（journalctl -u poc-mock を見る）"
