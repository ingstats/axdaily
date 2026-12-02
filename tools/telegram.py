#!/usr/bin/env python3
"""텔레그램 채널 발송 — 오늘 호를 평일 08:00에 채널에 게시한다. (키트 v1.1, GitHub 자동 실행 telegram.yml이 실행)

사용법 (사이트 저장소 폴더 안에서)
  python3 kit/scripts/telegram.py                 자동 실행용: 점검 → 발송 판단 → 08:00까지 대기 → 게시(또는 수정) → 기록
  python3 kit/scripts/telegram.py --check         봇·채널 점검만 하고 기록
  python3 kit/scripts/telegram.py --preview [날짜] 게시 문구 미리 보기(네트워크 사용 안 함, Claude 작업 공간에서 사용)

설정
  newsletter.yaml  telegram: 채널 공개 주소(예 axdaily_report, @·t.me/ 없이) 또는 비공개 채널 번호(-100…)
                   name, site_url, schedule.send_at
                   (newsletter.yaml이 없는 저장소는 data/meta.json의 telegram, name, web_url, send_at)
  저장소 비밀값    TELEGRAM_BOT_TOKEN (「@BotFather」가 준 봇 토큰. 이 파일·대화·저장소에 적지 않음)
  telegram이 비어 있으면 아무것도 하지 않고 종료(카카오만 쓰는 저장소).

발송 규칙 (카카오 발송기 Code.gs todayDue_와 같음)
  - 오늘(KST) 날짜의 정식 발행호(status final)가 있을 때만 보냄
  - 평일: send_at(08:00)부터 10:00 사이에 보냄. 08:00 전에 발행되면 08:00까지 기다렸다가 게시
  - 설치 첫날(게시 기록 없음): 06:00~22:00이면 요일과 관계없이 바로 게시
  - 오늘 이미 게시했는데 내용이 바뀌면(정정 발행) 새 글을 올리지 않고 기존 글을 수정
기록: data/delivery/telegram.json (점검 결과, 날짜별 게시 번호). 자동 실행이 커밋한다.
종료 코드: 0 정상(보냄·보낼 것 없음·미설정), 1 점검 실패·발송 실패
"""
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "data").is_dir())   # kit/scripts/ 또는 tools/
STATE = ROOT / "data" / "delivery" / "telegram.json"
KST = timezone(timedelta(hours=9))
WEEKDAYS = "월화수목금토일"
SEND_UNTIL = "10:00"
FIRST_WINDOW = ("06:00", "22:00")
BUTTON_TITLE = "오늘 호 보기"
MAX_TEXT = 4096                 # 텔레그램 메시지 한도
KEEP_DAYS = 60


def kst_now() -> datetime:
    fake = os.environ.get("TG_NOW")             # 시험용: 2026-12-02T07:30
    return datetime.fromisoformat(fake).replace(tzinfo=KST) if fake else datetime.now(KST)


def load_config() -> dict:
    """newsletter.yaml(교육 키트 저장소)을 읽고, 없으면 data/meta.json(axdaily.site처럼 키트 이전 저장소)을 읽는다."""
    if (ROOT / "newsletter.yaml").exists():
        import yaml
        y = yaml.safe_load((ROOT / "newsletter.yaml").read_text(encoding="utf-8")) or {}
    else:
        m = json.loads((ROOT / "data" / "meta.json").read_text(encoding="utf-8"))
        y = {"name": m.get("name"), "site_url": m.get("web_url"), "telegram": m.get("telegram"),
             "schedule": {"send_at": m.get("send_at", "08:00")}}
    raw = str(y.get("telegram") or "").strip()
    chat = re.sub(r"^(https?://)?t\.me/|^@", "", raw)
    if chat and not re.fullmatch(r"-100\d{5,}|[A-Za-z][A-Za-z0-9_]{4,31}", chat):
        raise SystemExit(f"문제: newsletter.yaml telegram 값 형식이 맞지 않습니다: {raw}")
    return {
        "chat": ("" if not chat else chat if chat.startswith("-100") else "@" + chat),
        "name": y.get("name") or "팀 데일리",
        "site": (y.get("site_url") or "").rstrip("/"),
        "send_at": str((y.get("schedule") or {}).get("send_at") or "08:00"),
    }


# ── 문구 ──────────────────────────────────────────────────────

def build_message(issue: dict, cfg: dict) -> dict:
    d = date.fromisoformat(issue["issue_date"])
    label = f"제{issue['issue_no']}호" if issue.get("issue_no") else "시범호"
    head = f"[{cfg['name']}] {d.month}.{d.day}.({WEEKDAYS[d.weekday()]}) {label}"
    pts = [str(p).strip() for p in issue.get("key_points", []) if str(p).strip()]
    if not pts:
        raise ValueError(f"{issue['issue_date']} 호에 주요 소식(key_points)이 없습니다.")
    text = "\n".join([f"<b>{html.escape(head)}</b>", ""] + [f"· {html.escape(p)}" for p in pts])
    if len(text) > MAX_TEXT:
        raise ValueError(f"메시지가 {len(text)}자로 텔레그램 한도({MAX_TEXT}자)를 넘습니다.")
    msg = {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    if cfg["site"]:
        msg["reply_markup"] = {"inline_keyboard": [[{"text": BUTTON_TITLE, "url": cfg["site"]}]]}
    return msg


def digest(msg: dict) -> str:
    return hashlib.sha256(json.dumps(msg, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


# ── 텔레그램 API ─────────────────────────────────────────────

class TgError(Exception):
    pass


def api(method: str, **params):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise TgError("봇 토큰이 없습니다. 저장소 Settings › Secrets and variables › Actions에 TELEGRAM_BOT_TOKEN을 넣어 주세요.")
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            try:
                body = json.load(e)
            except Exception:
                body = {"description": str(e)}
            retry = (body.get("parameters") or {}).get("retry_after")
            if e.code == 429 and retry and attempt < 2:
                time.sleep(int(retry) + 1)
                continue
            if e.code >= 500 and attempt < 2:
                time.sleep(5)
                continue
            raise TgError(explain(e.code, body.get("description", "")))
        except urllib.error.URLError as e:
            if attempt < 2:
                time.sleep(5)
                continue
            raise TgError(f"텔레그램 서버에 연결하지 못했습니다: {e.reason}")
    raise TgError("텔레그램 요청을 세 번 시도했지만 실패했습니다.")


def explain(code: int, desc: str) -> str:
    d = desc.lower()
    if code == 401 or "unauthorized" in d:
        return "봇 토큰이 맞지 않습니다. 「@BotFather」에서 토큰을 다시 복사해 저장소 비밀값을 바꿔 주세요."
    if "chat not found" in d:
        return "채널을 찾지 못했습니다. 설정한 telegram 채널 주소와, 채널이 공개 채널인지 확인해 주세요."
    if "not enough rights" in d or "need administrator" in d or "not a member" in d or code == 403:
        return "봇이 채널 관리자가 아니거나 '메시지 게시' 권한이 없습니다. 채널 › 관리자에 봇을 추가해 주세요."
    return f"텔레그램 오류({code}): {desc}"


def check(cfg: dict) -> dict:
    me = api("getMe")
    chat = api("getChat", chat_id=cfg["chat"])
    if chat.get("type") != "channel":
        raise TgError(f"{cfg['chat']}은(는) 채널이 아닙니다({chat.get('type')}). 새 채널을 만들어 주세요.")
    member = api("getChatMember", chat_id=cfg["chat"], user_id=me["id"])
    if member.get("status") not in ("administrator", "creator") or member.get("can_post_messages") is False:
        raise TgError("봇이 채널 관리자가 아니거나 '메시지 게시' 권한이 없습니다. 채널 › 관리자에 봇을 추가해 주세요.")
    try:
        subs = api("getChatMemberCount", chat_id=cfg["chat"])
    except TgError:
        subs = None
    return {"ok": True, "bot": "@" + me.get("username", ""), "chat": cfg["chat"],
            "title": chat.get("title", ""), "subscribers": subs, "error": None}


# ── 기록 ─────────────────────────────────────────────────────

def load_state() -> dict:
    try:
        s = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        s = {}
    s.setdefault("schema", "ax-telegram/1")
    s.setdefault("posts", {})
    return s


def save_state(s: dict, today: str) -> None:
    cut = (date.fromisoformat(today) - timedelta(days=KEEP_DAYS)).isoformat()
    s["posts"] = {k: v for k, v in sorted(s["posts"].items()) if k >= cut}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def stamp() -> str:
    return kst_now().isoformat(timespec="seconds")


# ── 오늘 호 읽기 ─────────────────────────────────────────────

def read_issue(day: str, latest: bool) -> dict | None:
    """latest=True면 원격 main의 최신 파일을 읽는다(대기하는 동안 정정 발행이 있었을 수 있음)."""
    rel = f"data/issues/{day}.json"
    if latest and os.environ.get("GITHUB_ACTIONS"):
        subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "origin", "main"], check=False)
        r = subprocess.run(["git", "-C", str(ROOT), "show", f"origin/main:{rel}"], capture_output=True, text=True)
        if r.returncode:
            return None
        return json.loads(r.stdout)
    p = ROOT / rel
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


# ── 실행 ─────────────────────────────────────────────────────

def due(now: datetime, cfg: dict, state: dict) -> tuple[str, str]:
    """('send'|'wait'|'skip', 이유)"""
    hhmm = now.strftime("%H:%M")
    if not state["posts"] and FIRST_WINDOW[0] <= hhmm <= FIRST_WINDOW[1]:
        return "send", "설치 첫 게시"
    if now.weekday() >= 5:
        return "skip", "주말"
    if hhmm > SEND_UNTIL:
        return "skip", f"발송 시한({SEND_UNTIL})이 지남"
    if hhmm < cfg["send_at"]:
        return "wait", f"{cfg['send_at']}까지 대기"
    return "send", "정시 발송"


def wait_until(hhmm: str) -> None:
    h, m = map(int, hhmm.split(":"))
    while True:
        now = kst_now()
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        left = (target - now).total_seconds()
        if left <= 0 or os.environ.get("TG_NOW"):
            return
        print(f"  {target:%H:%M}까지 {int(left // 60)}분 남음", flush=True)
        time.sleep(min(left, 600))


def run(cfg: dict, state: dict) -> int:
    now = kst_now()
    today = now.date().isoformat()
    issue = read_issue(today, latest=False)
    if not issue or issue.get("status") != "final":
        print(f"오늘({today}) 정식 발행호가 없어 보낼 것이 없습니다.")
        return 0

    post = state["posts"].get(today)
    if not post:
        action, why = due(now, cfg, state)
        print(f"판단: {why}")
        if action == "skip":
            state["last"] = {"at": stamp(), "result": f"보내지 않음({why})"}
            return 0
        if action == "wait":
            wait_until(cfg["send_at"])
        issue = read_issue(today, latest=True) or issue
        if issue.get("status") != "final":
            print("대기하는 동안 오늘 호가 정식 발행호가 아니게 됐습니다. 보내지 않습니다.")
            return 0
    else:
        issue = read_issue(today, latest=True) or issue

    msg = build_message(issue, cfg)
    h = digest(msg)
    if post and post.get("hash") == h:
        print(f"오늘 호는 이미 게시했습니다(글 번호 {post['message_id']}). 바뀐 내용 없음.")
        return 0
    if post:
        try:
            api("editMessageText", chat_id=cfg["chat"], message_id=post["message_id"], **msg)
            post.update(hash=h, edited_at=stamp())
            state["last"] = {"at": stamp(), "result": f"{today} 게시글 수정(정정 발행)"}
            print(f"정정 발행을 반영해 기존 글(번호 {post['message_id']})을 수정했습니다.")
            return 0
        except TgError as e:
            if "message is not modified" in str(e):
                post["hash"] = h
                return 0
            if "message to edit not found" not in str(e):
                raise
            print("기존 글이 채널에서 지워져 있어 새로 게시합니다.")
    res = api("sendMessage", chat_id=cfg["chat"], **msg)
    state["posts"][today] = {"message_id": res["message_id"], "hash": h, "sent_at": stamp(), "edited_at": None}
    state["last"] = {"at": stamp(), "result": f"{today} 게시"}
    print(f"채널 {cfg['chat']}에 게시했습니다(글 번호 {res['message_id']}).")
    return 0


def main(argv: list[str]) -> int:
    cfg = load_config()
    if "--preview" in argv:
        rest = [a for a in argv if not a.startswith("--")]
        day = rest[0] if rest else kst_now().date().isoformat()
        issue = read_issue(day, latest=False)
        if not issue:
            print(f"문제: data/issues/{day}.json이 없습니다.")
            return 1
        msg = build_message(issue, cfg)
        print(f"채널: {cfg['chat'] or '(newsletter.yaml telegram 미설정)'}")
        print(f"버튼: {BUTTON_TITLE} → {cfg['site'] or '(site_url 미설정)'}")
        print(f"본문 {len(msg['text'])}자 ─────────────────────")
        print(re.sub(r"</?b>", "", html.unescape(msg["text"])))
        return 0
    if not cfg["chat"]:
        print("newsletter.yaml에 telegram 채널이 없어 텔레그램 발송을 하지 않습니다.")
        return 0

    state = load_state()
    today = kst_now().date().isoformat()
    try:
        state["check"] = dict(check(cfg), at=stamp())
    except TgError as e:
        print(f"문제: {e}")
        state["check"] = {"ok": False, "chat": cfg["chat"], "error": str(e), "at": stamp()}
        save_state(state, today)
        return 1
    c = state["check"]
    print(f"점검 통과: 봇 {c['bot']}, 채널 {c['chat']}({c['title']}), 구독자 {c['subscribers']}명")
    code = 0
    if "--check" not in argv:
        try:
            code = run(cfg, state)
        except (TgError, ValueError) as e:
            print(f"문제: {e}")
            state["last"] = {"at": stamp(), "result": f"실패: {e}"}
            code = 1
    save_state(state, today)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
