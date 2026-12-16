#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
即時資金流向收集器（盤中執行）
────────────────────────────
每 ~25 秒掃描一輪（證交所 MIS 即時報價，每批 100 檔）：成交額前 500 檔每輪都掃，其餘輪流掃 1/6，
依內外盤判斷每筆新增成交量是流入還是流出，按「分鐘 × 個股」累加寫入 data/flow.db。
每 30 秒輸出 data/flow_snapshot.json 並推送到 GitHub flow-data 分支（給雲端 App 讀）。

launchd: com.stock.flow_collector — 週一至五 08:55 啟動，13:35 自動結束。
手動：python3 flow_collector.py [--once] [--no-push]
"""
import argparse, json, logging, subprocess, sys, threading, time, traceback
from datetime import datetime
from typing import Dict, List, Optional

import requests

import flow_core as fc

MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
BATCH = 100            # MIS 單次上限約 100–150 檔
GAP = 2.0              # 每次請求「開始」至少相隔幾秒 — MIS 約限 3 次/5 秒，太快會被封 IP
SWEEP_EVERY = 20       # 每輪掃描最短間隔（秒）
BLOCK_COOLDOWN = 120   # 被擋時暫停秒數（連續被擋會加倍，上限 900）
PUBLISH_EVERY = 15     # 秒（實際上 = 每輪掃完就推，約 20–35 秒）
HOT_N = 500            # 成交額前 N 檔每輪都掃
COLD_PARTS = 6         # 其餘股票分 6 組輪流掃（每組約每 3 分鐘一次）
END_HHMM = "13:35"
PUB_DIR = fc.BASE / ".flow_pub"   # flow-data 分支的 git worktree

LOG_DIR = fc.BASE / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_DIR / "flow_collector.log", encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("flow")


def _is_local_net_error(e: Exception) -> bool:
    """DNS 解析失敗或連不上網路 = 本機問題，不是證交所封鎖。"""
    s = str(e)
    return any(k in s for k in ("NameResolutionError", "nodename nor servname", "Failed to resolve",
                                "Network is unreachable", "No route to host"))


def _wait_for_network(max_wait: int = 3600) -> None:
    """每 10 秒用 DNS 探測一次（不打證交所），恢復就立刻返回。"""
    import socket
    t0 = time.time()
    while time.time() - t0 < max_wait:
        try:
            socket.getaddrinfo("mis.twse.com.tw", 443)
            log.info("network back after %ds", int(time.time() - t0))
            return
        except OSError:
            time.sleep(10)


def _f(x) -> Optional[float]:
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _first(s: str) -> Optional[float]:
    return _f((s or "").split("_")[0])


def est_price(z, pz, ask, bid, open_px=None) -> Optional[float]:
    """本輪成交價估計。MIS 的 z 在多數更新都是 "-"，只有撮合當下才有值 → 退回 pz → 買賣中間價。"""
    if _f(z):
        return _f(z)
    if _f(pz):
        return _f(pz)
    if ask and bid:
        return (ask + bid) / 2
    return bid or ask or _f(open_px)


def classify(has_trade_px: bool, px: float, prev: Dict, ask, bid, closing: bool) -> int:
    """
    新增成交量的方向。+1 主動買、-1 主動賣、0 無法判斷（沿用上一次）。
    有成交價：內外盤法 + tick rule。
    只有報價（z="-"）：看五檔移動 — 買價升到前一刻賣價以上 = 買方吃掉賣單；賣價降到前一刻買價以下 = 賣方砸掉買單；
    否則比較中間價變化。
    """
    pa, pb, pz = prev.get("ask"), prev.get("bid"), prev.get("z")
    if closing and pz:
        return (px > pz) - (px < pz)
    if has_trade_px:
        if pa and px >= pa:
            return 1
        if pb and px <= pb:
            return -1
    else:
        if pa and bid and bid >= pa:
            return 1
        if pb and ask and ask <= pb:
            return -1
    if pz and px != pz:
        return 1 if px > pz else -1
    return 0


class Collector:
    def __init__(self, universe: List[Dict]):
        self.meta = {s["code"]: s for s in universe}
        self.symbols = [f'{s["market"]}_{s["code"]}.tw' for s in universe]
        self.n_sweep = 0
        self.next_req = 0.0
        self.prev: Dict[str, Dict] = {}     # code → {v, z, ask, bid, sign}
        self.sess = requests.Session()
        self.sess.headers["User-Agent"] = "Mozilla/5.0"
        self.today = fc.now_tw().strftime("%Y%m%d")
        self.date = fc.now_tw().strftime("%Y-%m-%d")
        self.cooldown = 0
        self.con = fc.connect()
        self._restore_state()

    def _restore_state(self):
        """重啟時：從 DB 還原各股最後成交量，避免把已計算過的量重算一次"""
        for code, price, vol in self.con.execute(
                "SELECT code, price, vol FROM stock_state WHERE date=? AND source='mis'", (self.date,)):
            self.prev[code] = {"v": vol or 0, "z": price, "ask": None, "bid": None, "sign": 0}
        if self.prev:
            log.info("restored state for %d stocks", len(self.prev))

    def targets(self) -> List[str]:
        """熱門股每輪都掃，冷門股分組輪流；剛啟動還沒有成交資料時先掃全部"""
        self.n_sweep += 1
        if len(self.prev) < len(self.symbols) // 2:
            return self.symbols
        def turnover(sym):
            p = self.prev.get(sym.split("_", 1)[1][:-3])
            return (p["v"] or 0) * (p["z"] or 0) if p else 0
        ranked = sorted(self.symbols, key=turnover, reverse=True)
        return ranked[:HOT_N] + ranked[HOT_N:][self.n_sweep % COLD_PARTS::COLD_PARTS]

    def fetch(self) -> List[Dict]:
        out, dead, local_net, slow = [], 0, False, True
        self.net_outage = False
        syms = self.targets()
        for i in range(0, len(syms), BATCH):
            chunk = "|".join(syms[i:i + BATCH])
            ok = False
            for attempt in range(2):
                time.sleep(max(0.0, self.next_req - time.time()))
                self.next_req = time.time() + GAP
                try:
                    r = self.sess.get(MIS_URL, params={"ex_ch": chunk, "json": 1, "delay": 0}, timeout=15)
                    out.extend(json.loads(r.text.strip()).get("msgArray", []))
                    ok = True
                    break
                except Exception as e:
                    log.warning("batch %d attempt %d failed: %s", i, attempt, e)
                    local_net = _is_local_net_error(e)
                    slow = slow and "timed out" in str(e).lower()
                    time.sleep(5)
            if ok:
                slow = True
            dead = 0 if ok else dead + 1
            if dead >= 2 and local_net:
                # 本機斷網／DNS 失效（不是證交所封鎖）→ 不要盲睡 15 分鐘，網路一回來就繼續
                log.error("local network down (DNS/connection) — waiting for it to return")
                _wait_for_network()
                self.net_outage = True   # 這輪空掃不算休市
                self.sess = requests.Session()
                self.sess.headers["User-Agent"] = "Mozilla/5.0"
                self.cooldown = 0
                return out
            if dead >= 2 and slow:
                # 全部都是逾時 = 證交所回應慢，不是封鎖：只短暫等待（30→60→120 秒），不要停 15 分鐘
                self.slow_wait = min(120, self.slow_wait * 2) if getattr(self, "slow_wait", 0) else 30
                log.error("MIS slow (timeouts) — retrying in %ds", self.slow_wait)
                time.sleep(self.slow_wait)
                self.sess = requests.Session()
                self.sess.headers["User-Agent"] = "Mozilla/5.0"
                return out
            if dead >= 2:
                # 連續兩批都失敗 → 多半是被證交所暫時封鎖，整輪放棄並冷卻
                self.cooldown = min(900, self.cooldown * 2) if self.cooldown else BLOCK_COOLDOWN
                log.error("MIS blocked/unreachable — cooling down %ds", self.cooldown)
                time.sleep(self.cooldown)
                self.sess = requests.Session()
                self.sess.headers["User-Agent"] = "Mozilla/5.0"
                return out
        self.cooldown = 0
        self.slow_wait = 0
        return out

    def sweep(self) -> int:
        msgs = self.fetch()
        flows, states = [], []
        stamp = fc.now_tw().strftime("%H:%M:%S")
        for m in msgs:
            code = m.get("c")
            if not code or code not in self.meta or m.get("d") != self.today:
                continue
            v = int(m.get("v") or 0)
            ask, bid, ref = _first(m.get("a")), _first(m.get("b")), _f(m.get("y"))
            has_trade_px = bool(_f(m.get("z")) or _f(m.get("pz")))
            z = est_price(m.get("z"), m.get("pz"), ask, bid, m.get("o"))
            t = (m.get("t") or "")[:5]
            p = self.prev.get(code)
            if p is None:
                # 第一次看到：開盤前後 → 開盤集合競價量依開盤價 vs 昨收判方向；盤中才開機 → 只當基準
                if v and z and t <= "09:05":
                    sign = (z > ref) - (z < ref) if ref else 0
                    amt = v * 1000 * z
                    if sign:
                        flows.append((t, code, amt if sign > 0 else 0.0, amt if sign < 0 else 0.0))
                p = {"v": v, "z": z, "ask": ask, "bid": bid, "sign": 0}
            else:
                dv = v - p["v"]
                if dv > 0 and z:
                    # 舊版在 z="-" 時整段成交量直接丟掉 → 2026-10 實測只算到官方成交額的 14–17%
                    sign = classify(has_trade_px, z, p, ask, bid, t >= "13:30") or p["sign"]
                    amt = dv * 1000 * z
                    if sign:
                        flows.append((t, code, amt if sign > 0 else 0.0, amt if sign < 0 else 0.0))
                    p["sign"] = sign or p["sign"]
                p.update(v=max(v, p["v"]), z=z or p["z"], ask=ask or p["ask"], bid=bid or p["bid"])
            self.prev[code] = p
            meta = self.meta[code]
            states.append((code, meta["name"], meta["ind"], meta["market"],
                           p["z"], ref, p["v"], stamp, "mis"))
        if states:
            fc.add_flows(self.con, self.date, flows)
            fc.upsert_states(self.con, self.date, states)
            self.con.commit()
        return len(states)


# ── 發布到 GitHub flow-data 分支 ──────────────────────────────────────────────
def _git(*args, cwd=None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd or fc.BASE), capture_output=True, text=True, timeout=60)


def ensure_pub_worktree() -> bool:
    if (PUB_DIR / ".git").exists():
        return True
    _git("worktree", "prune")
    r = _git("fetch", "origin", "flow-data")
    if r.returncode == 0:
        r = _git("worktree", "add", "-B", "flow-data", str(PUB_DIR), "origin/flow-data")
    else:
        r = _git("worktree", "add", "--orphan", "-b", "flow-data", str(PUB_DIR))
    if r.returncode != 0:
        log.error("worktree setup failed: %s", r.stderr.strip())
        return False
    return True


def publish(snap: Dict) -> None:
    try:
        if not ensure_pub_worktree():
            return
        (PUB_DIR / "flow_snapshot.json").write_text(
            json.dumps(snap, ensure_ascii=False, separators=(",", ":")), "utf-8")
        _git("add", "flow_snapshot.json", cwd=PUB_DIR)
        has_head = _git("rev-parse", "--verify", "HEAD", cwd=PUB_DIR).returncode == 0
        # 只保留一個 commit（amend + force push），分支不會越長越大
        msg = f"flow snapshot {snap['date']} {snap.get('updated')}"
        c = _git("commit", "-q", "--amend", "-m", msg, cwd=PUB_DIR) if has_head else \
            _git("commit", "-q", "-m", msg, cwd=PUB_DIR)
        if c.returncode != 0 and "nothing" not in c.stdout + c.stderr:
            log.error("publish commit failed: %s", c.stderr.strip())
            return
        p = _git("push", "-q", "-f", "origin", "flow-data", cwd=PUB_DIR)
        if p.returncode != 0:
            log.error("publish push failed: %s", p.stderr.strip())
        else:
            log.info("published snapshot (%s)", snap.get("updated"))
    except Exception:
        log.error("publish error\n%s", traceback.format_exc())


_pub_thread: Optional[threading.Thread] = None


def export(con, push: bool, wait: bool = False) -> None:
    global _pub_thread
    snap = fc.build_snapshot(con)
    if not snap:
        return
    fc.write_snapshot(snap)
    if not push:
        return
    # 推送放背景執行，不拖慢掃描；上一次還沒推完就跳過這次
    if _pub_thread and _pub_thread.is_alive():
        if not wait:
            return
        _pub_thread.join()
    _pub_thread = threading.Thread(target=publish, args=(snap,), daemon=True)
    _pub_thread.start()
    if wait:
        _pub_thread.join()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只掃一次（測試用）")
    ap.add_argument("--no-push", action="store_true", help="不推送到 GitHub")
    args = ap.parse_args()

    now = fc.now_tw()
    if now.weekday() >= 5 and not args.once:
        log.info("weekend — exit")
        return
    universe = fc.load_universe()
    col = Collector(universe)
    log.info("collector start: %d stocks", len(universe))

    # 等到 08:59 再開始（開盤前的報價沒有成交）
    while not args.once and fc.now_tw().strftime("%H:%M") < "08:59":
        time.sleep(15)

    last_pub, empty_sweeps = 0.0, 0
    while True:
        t0 = time.time()
        try:
            n = col.sweep()
        except Exception:
            log.error("sweep error\n%s", traceback.format_exc())
            n = 0
        if not col.cooldown and not getattr(col, "slow_wait", 0) and not getattr(col, "net_outage", False):   # 被封鎖／變慢／斷網造成的空掃不算休市
            empty_sweeps = empty_sweeps + 1 if n == 0 else 0
        if args.once:
            log.info("sweep: %d stocks in %.1fs", n, time.time() - t0)
            export(col.con, push=not args.no_push, wait=True)
            break
        # 休市日：開盤後 MIS 資料日期不是今天 → 連續空掃 → 結束
        if empty_sweeps >= 20 and fc.now_tw().strftime("%H:%M") > "09:10":
            log.warning("no data for today after 09:10 — market holiday? exit")
            break
        if time.time() - last_pub > PUBLISH_EVERY and n:
            log.info("sweep: %d stocks in %.1fs", n, time.time() - t0)
            export(col.con, push=not args.no_push)
            last_pub = time.time()
        if fc.now_tw().strftime("%H:%M") >= END_HHMM:
            export(col.con, push=not args.no_push, wait=True)
            log.info("market closed — final snapshot written, exit")
            break
        time.sleep(max(0.0, SWEEP_EVERY - (time.time() - t0)))


if __name__ == "__main__":
    main()
