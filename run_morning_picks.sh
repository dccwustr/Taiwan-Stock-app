#!/bin/bash
# 本機產生早安精選並發布（launchd: com.stock.morning_picks，平日 08:20，08:30 前發布：含美股收盤與日韓開盤）。
# GitHub 排程常晚 4–6 小時，它留著當備援：這裡沒發布，它就會補上。
#   ./run_morning_picks.sh --dry-run   # 跑完整流程但不 push，也不做時間與休市檢查
set -u
REPO="$HOME/taiwan_stock_widget"
HOME_DIR="$HOME/.stock_picks"
WT="$HOME_DIR/worktree"
PY="$HOME_DIR/venv/bin/python"
LOG="$REPO/logs/morning_picks.log"
DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
mkdir -p "$REPO/logs"
exec >>"$LOG" 2>&1
export PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin

log() { echo "$(TZ=Asia/Taipei date '+%F %T') $*"; }
notify() { /usr/bin/osascript -e "display notification \"$1\" with title \"台股早安精選\"" >/dev/null 2>&1; }
fail() { log "FAIL: $1"; notify "$1；GitHub 備援稍後會補上"; exit 1; }

log "=== start (dry=$DRY)"
# 剛從睡眠喚醒時 DNS 常還沒好（2026-11-10 08:47 git fetch 因此失敗）→ 最多等 3 分鐘
for i in $(seq 1 18); do
  /usr/bin/host -W 3 github.com >/dev/null 2>&1 && break
  [ $i = 1 ] && log "network not ready, waiting..."
  sleep 10
done
if [ $DRY = 0 ]; then
  HHMM=$(TZ=Asia/Taipei date +%H%M)
  # Mac 睡過頭才醒：收盤後不再產生，交給 GitHub 備援
  if [ "$HHMM" -ge 1330 ]; then log "after close, skip"; exit 0; fi
  if ! "$PY" -I - <<'EOF'
import json, sys, urllib.request
from datetime import datetime, timezone, timedelta
now = datetime.now(timezone(timedelta(hours=8)))
if now.weekday() >= 5:
    sys.exit(1)
roc = f"{now.year - 1911}{now:%m%d}"
try:
    req = urllib.request.Request("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule",
                                 headers={"User-Agent": "Mozilla/5.0"})
    rows = json.load(urllib.request.urlopen(req, timeout=20))
except Exception as e:   # 抓不到一律當開市（和 flow_guard 同規則）
    print("holiday fetch failed:", e)
    sys.exit(0)
for r in rows:           # 名稱結尾「交易日」= 開始/最後交易日，仍有交易
    if r.get("Date") == roc and not r.get("Name", "").strip().endswith("交易日"):
        sys.exit(1)
EOF
  then log "market holiday, skip"; exit 0; fi
fi

git -C "$REPO" fetch -q origin || fail "git fetch 失敗"
[ -e "$WT/.git" ] || { git -C "$REPO" worktree prune; git -C "$REPO" worktree add -q --detach "$WT" origin/main || fail "worktree 建立失敗"; }
cd "$WT" || fail "找不到 worktree"
git reset -q --hard origin/main || fail "git reset 失敗"

# 喚醒後網路可能中途斷線（2026-11-11 08:20 開跑後 DNS 失效 → 4 個來源空白）→ 資料不全就等 90 秒重跑一次
for attempt in 1 2; do
  "$PY" morning_picks.py --output data/morning_picks.json || fail "morning_picks.py 執行失敗"
  PROBLEMS=$("$PY" -c "import json;print(','.join(json.load(open('data/morning_picks.json')).get('data_health',{}).get('problems',[])))") \
    || fail "輸出檔無法讀取"
  [ -z "$PROBLEMS" ] && break
  git reset -q --hard origin/main
  [ $attempt = 2 ] && fail "資料來源異常（$PROBLEMS），不發布"
  log "data problems ($PROBLEMS), retry in 90s"
  sleep 90
done
# 證交所 / 櫃買官方提醒（處置・注意・除權息・本益比）→ data/official_flags.json
# 失敗不擋早安精選發布，但一定留 log + 通知（不可默默失敗）
if [ -f tw_official.py ]; then
  "$PY" tw_official.py --output data/official_flags.json; RC=$?
  if [ $RC = 2 ]; then log "WARN: official flags 全部失敗，沿用舊檔"; notify "官方提醒資料抓取失敗，App 會沿用舊資料"
  elif [ $RC != 0 ]; then log "WARN: official flags 部分來源失敗（見上方）"; fi
fi
if [ $DRY = 1 ]; then
  log "dry-run ok: $("$PY" -c "import json;d=json.load(open('data/morning_picks.json'));print(d['generated_at'],[p['ticker'] for p in d['top_picks'][:3]])")"
  git reset -q --hard origin/main
  exit 0
fi

git add data/morning_picks.json data/pick_log.csv
[ -f data/dip_log.csv ] && git add data/dip_log.csv
[ -f data/official_flags.json ] && git add data/official_flags.json
if ! git diff --staged --quiet; then
  git -c core.hooksPath=/dev/null -c user.name="台股早安精選 Bot" -c user.email="bot@users.noreply.github.com" \
      commit -q -m "chore: morning picks $(TZ=Asia/Taipei date +%F)" || fail "git commit 失敗"
fi
for i in 1 2 3; do
  git -c core.hooksPath=/dev/null pull -q --rebase origin main && git push -q origin HEAD:main && { log "published"; exit 0; }
  sleep 10
done
fail "git push 失敗"
