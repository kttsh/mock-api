#!/usr/bin/env bash
# PORT（既定 8080）/tcp を、ALLOW_SOURCES に書いた送信元からだけ受けるようにする。root で実行する。
# 何度実行しても同じ結果になる（ALLOW_SOURCES から外した送信元の許可は消す）。
#
# 送信元ごとの rich rule で開ける。ポートを全体に開けたり、送信元を別のゾーンに移したりはしない
# （ほかのサービス、たとえば ssh への届き方を変えないため）。
# VM-B 自身からの呼び出し（127.0.0.1 と自分の IP）はループバックを通るので、firewalld では止まらない。
#
#   sudo deploy/firewalld.sh
#   sudo ENV_FILE=/etc/poc-mock/poc-mock.env FIREWALL_ZONE=public deploy/firewalld.sh
set -euo pipefail

ENV_FILE=${ENV_FILE:-/etc/poc-mock/poc-mock.env}

log() { echo "[firewalld] $*"; }
die() { echo "[firewalld] エラー: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "root で実行してください"
[[ -f "$ENV_FILE" ]] || die "$ENV_FILE がありません"
systemctl is-active --quiet firewalld || die "firewalld が動いていません（systemctl enable --now firewalld）"

env_value() {
  local key=$1 default=$2 line
  line=$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" | tail -n 1 || true)
  line=${line#*=}
  line=${line%\"}; line=${line#\"}
  echo "${line:-$default}"
}

PORT=$(env_value PORT 8080)
ALLOW=$(env_value ALLOW_SOURCES "")
[[ -n "$ALLOW" ]] || die "ALLOW_SOURCES が空です（$ENV_FILE）"

# 既定の経路のインターフェースが入っているゾーン。決められなければ既定のゾーン
if [[ -z "${FIREWALL_ZONE:-}" ]]; then
  iface=$(ip route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
  FIREWALL_ZONE=$( { [[ -n "$iface" ]] && firewall-cmd --get-zone-of-interface="$iface"; } 2>/dev/null || firewall-cmd --get-default-zone)
fi
ZONE=$FIREWALL_ZONE
fw=(firewall-cmd --permanent --zone "$ZONE")
log "ゾーン $ZONE で ${PORT}/tcp を開ける送信元: $ALLOW"

rule_for() {
  local src=$1 family=ipv4
  [[ $src == *:* ]] && family=ipv6
  echo "rule family=\"$family\" source address=\"$src\" port port=\"$PORT\" protocol=\"tcp\" accept"
}

desired=()
IFS=', ' read -r -a sources <<< "$ALLOW"
for src in "${sources[@]}"; do
  [[ -n $src ]] && desired+=("$(rule_for "$src")")
done

# ポートを誰にでも開けていたら閉じる（送信元を絞る意味がなくなるため）
if "${fw[@]}" --query-port "${PORT}/tcp" >/dev/null 2>&1; then
  log "${PORT}/tcp を全体に開ける設定を消す"
  "${fw[@]}" --remove-port "${PORT}/tcp" >/dev/null
fi

# このポートへの許可のうち、ALLOW_SOURCES にないものを消す
mapfile -t current < <("${fw[@]}" --list-rich-rules)
for rule in "${current[@]}"; do
  [[ $rule == *"port port=\"$PORT\" protocol=\"tcp\" accept"* ]] || continue
  keep=no
  for want in "${desired[@]}"; do
    [[ $rule == "$want" ]] && keep=yes
  done
  if [[ $keep == no ]]; then
    log "消す: $rule"
    "${fw[@]}" --remove-rich-rule "$rule" >/dev/null
  fi
done

for want in "${desired[@]}"; do
  if ! "${fw[@]}" --query-rich-rule "$want" >/dev/null 2>&1; then
    log "足す: $want"
    "${fw[@]}" --add-rich-rule "$want" >/dev/null
  fi
done

firewall-cmd --reload >/dev/null
log "今の設定:"
firewall-cmd --zone "$ZONE" --list-rich-rules
