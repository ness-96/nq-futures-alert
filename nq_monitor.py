import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytz
import requests
import yfinance as yf

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "nq_state.json"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
THREAD_ID = os.environ.get("NQ_THREAD_ID", "27")
FORCE_TEST = os.environ.get("FORCE_TEST", "").lower() == "true"

TICKER = "NQ=F"
FLIP_THRESHOLD_PCT = 0.15  # ±0.15% 완충 구간 (0% 부근 노이즈 방지)
LOOP_MINUTES = 14          # 15분 cron 안에서 14분 동안 1분 간격 체크
SLEEP_SEC = 60


def is_us_regular_market_open() -> bool:
    """미국 정규장 (09:30~16:00 ET, 평일) 여부 확인."""
    et = pytz.timezone("America/New_York")
    now_et = datetime.now(et)
    if now_et.weekday() >= 5:
        return False
    mins = now_et.hour * 60 + now_et.minute
    return (9 * 60 + 30) <= mins <= (16 * 60)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"trend": None}
    with STATE_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict) -> None:
    with STATE_FILE.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_nq_price_and_pct() -> tuple[float | None, float | None]:
    """NQ=F 최신가 및 전일 대비 등락률(%) 조회."""
    try:
        t = yf.Ticker(TICKER)
        fi = t.fast_info
        cur = fi.get("lastPrice") or fi.get("last_price")
        prev = fi.get("previousClose") or fi.get("regularMarketPreviousClose")
        if cur and prev:
            cur_f = float(cur)
            prev_f = float(prev)
            pct = (cur_f - prev_f) / prev_f * 100
            return cur_f, pct

        hist = t.history(period="2d", interval="1m")
        if not hist.empty:
            cur_f = float(hist["Close"].dropna().iloc[-1])
            daily = t.history(period="5d")
            prev_f = float(daily["Close"].dropna().iloc[-2]) if len(daily) >= 2 else cur_f
            pct = (cur_f - prev_f) / prev_f * 100 if prev_f else 0.0
            return cur_f, pct
    except Exception as e:
        print(f"[ERROR] NQ=F 조회 실패: {e}", file=sys.stderr, flush=True)
    return None, None


def send_telegram(message: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(f"[WARN] 텔레그램 Secrets 미설정:\n{message}", flush=True)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload: dict = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    if THREAD_ID:
        payload["message_thread_id"] = int(THREAD_ID)

    resp = requests.post(url, json=payload, timeout=15)
    if not resp.ok:
        print(f"[ERROR] 텔레그램 전송 실패: {resp.status_code} {resp.text}", file=sys.stderr, flush=True)
        return False
    return True


def main() -> None:
    kst = pytz.timezone("Asia/Seoul")
    state = load_state()
    current_trend: str | None = state.get("trend")
    state_changed = False

    # 수동 테스트 실행 시 즉시 1회 상태 보고 후 종료
    if FORCE_TEST:
        cur, pct = get_nq_price_and_pct()
        now_kst = datetime.now(timezone.utc).astimezone(kst).strftime("%m/%d %H:%M KST")
        if cur is not None and pct is not None:
            send_telegram(
                f"✅ <b>나스닥 100 선물(NQ=F) 1분 감시 테스트 성공</b> ({now_kst})\n"
                f"• 현재가: <b>{cur:,.2f}</b> (전일 대비 <b>{pct:+.2f}%</b>)\n"
                f"• 정규장 동안 1분마다 체크해 ±{FLIP_THRESHOLD_PCT:.2f}% 전환 시 즉시 알려드립니다."
            )
        return

    if not is_us_regular_market_open():
        print("[INFO] 미국 정규장 외 시간입니다. 종료합니다.", flush=True)
        return

    for step in range(LOOP_MINUTES):
        if not is_us_regular_market_open():
            print("[INFO] 미국 정규장 종료. 루프를 마칩니다.", flush=True)
            break

        cur, pct = get_nq_price_and_pct()
        if cur is not None and pct is not None:
            now_kst = datetime.now(timezone.utc).astimezone(kst).strftime("%m/%d %H:%M KST")
            print(f"[{step + 1}/{LOOP_MINUTES}] {now_kst} | NQ=F: {cur:,.2f} ({pct:+.2f}%) | trend={current_trend}", flush=True)

            if pct >= FLIP_THRESHOLD_PCT and current_trend != "UP":
                prev_label = "하락 → 상승" if current_trend == "DOWN" else "보합 → 상승"
                if send_telegram(
                    f"🟢 <b>나스닥 100 선물 상승 전환 ({prev_label})</b>\n"
                    f"• 현재가: <b>{cur:,.2f}</b> (전일 대비 <b>{pct:+.2f}%</b>)\n"
                    f"• 시각: {now_kst}"
                ):
                    current_trend = "UP"
                    state["trend"] = current_trend
                    state_changed = True

            elif pct <= -FLIP_THRESHOLD_PCT and current_trend != "DOWN":
                prev_label = "상승 → 하락" if current_trend == "UP" else "보합 → 하락"
                if send_telegram(
                    f"🔴 <b>나스닥 100 선물 하락 전환 ({prev_label})</b>\n"
                    f"• 현재가: <b>{cur:,.2f}</b> (전일 대비 <b>{pct:+.2f}%</b>)\n"
                    f"• 시각: {now_kst}"
                ):
                    current_trend = "DOWN"
                    state["trend"] = current_trend
                    state_changed = True

        if step < LOOP_MINUTES - 1:
            time.sleep(SLEEP_SEC)

    if state_changed:
        save_state(state)
        print("[INFO] nq_state.json 저장 완료.", flush=True)


if __name__ == "__main__":
    main()
