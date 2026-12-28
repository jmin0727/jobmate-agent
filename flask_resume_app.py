"""
JobMate — 이력서 지원 Agent Flask 웹 서비스
  - resume_agent.ipynb 의 툴(PDF 추출 / 매칭 분석 / 메일 발송) + Agent Loop 를 웹으로 구성
  - 화면 : templates/*.html  (index.html 레이아웃 + 페이지 조각을 jQuery ajax 로 비동기 로딩)
  - 실행 : python flask_resume_app.py  →  http://127.0.0.1:9899
"""
import json
import mimetypes
import os
import re
import smtplib
import threading
import uuid
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

import anthropic
import pymupdf
from bs4 import BeautifulSoup
from dotenv import load_dotenv, find_dotenv
from flask import Flask, render_template, request, jsonify, abort

# ---------------- 경로 -------------------
BASE_DIR   = Path(__file__).resolve().parent
RAG_DIR    = BASE_DIR / "docs"                        # 기본 이력서 · 채용공고
DATA_DIR   = BASE_DIR / "data"                  # 앱이 생성하는 데이터(업로드/캐시/발송내역)
UPLOAD_DIR = DATA_DIR / "uploads"
STATE_FILE = DATA_DIR / "state.json"                  # 첨부파일 목록 / 선택 상태 / 이력서 분석
MATCH_FILE = DATA_DIR / "match_cache.json"            # 매칭률 캐시 (이력서별)
MAIL_FILE  = DATA_DIR / "sent_mails.json"             # 메일 발송 리스트
DRAFT_FILE = DATA_DIR / "drafts.json"                 # 에이전트가 쓴 승인 대기 초안
# 채용공고: 크롤링 원본(내 PC 전용)이 있으면 원본, 없으면 샘플 사용
JOB_HTML   = RAG_DIR / "jobkorea_ai.html"             # 업체 채용공고 목록 (크롤링 원본)
JOB_CSV    = RAG_DIR / "jobkorea_ai.csv"              # 경력/급여 보강용
if not JOB_HTML.is_file():
    JOB_HTML = RAG_DIR / "sample_jobs.html"            # 깃허브 공개용 샘플 (가상 회사)
    JOB_CSV  = RAG_DIR / "sample_jobs.csv"

DEFAULT_FILES = {
    "default_resume":    {"kind": "resume",    "path": RAG_DIR / "이력서_홍길동_추천양식.pdf"},
    "default_portfolio": {"kind": "portfolio", "path": RAG_DIR / "이력서_홍길동_포트폴리오.pdf"},
}
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ---------------- API 인증 -------------------
load_dotenv(find_dotenv())
load_dotenv(BASE_DIR / ".env")

MODEL        = "claude-opus-5-5"      # 기본 (메인 에이전트)
MODEL_WORKER = "claude-sonnet-5-5"    # 작업자/서브에이전트
MODEL_FAST   = "claude-haiku-5-5"     # 분류·라우팅 등 단순작업

ENV_MAIL    = os.getenv("MAIL")
ENV_MAIL_ID = os.getenv("MAIL_ID")
ENV_MAIL_PW = os.getenv("MAIL_PW")
SENDER_NAME = os.getenv("SENDER_NAME", "이정민")       # 메일 맺음말 이름 (노트북: '감사합니다. 이정민 드림')

_client = None
# Anthropic 클라이언트를 최초 1회만 생성해 재사용 (지연 생성)
def CLIENT():
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client

_lock = threading.Lock()


# ==================================================================
# 공통함수
# ==================================================================
# Claude 응답에서 text 블록만 모아 문자열로 반환
def MY_TEXT(response):
    return "".join(b.text for b in response.content if b.type == "text")


# output 툴을 강제 호출시켜 LLM 결과를 JSON(dict)으로 받기
def MY_JSON(prompt, schema, system="너는 취업지원 전문 컨설턴트다.", model=MODEL_FAST, max_tokens=4000):
    """툴 강제 호출로 구조화(JSON) 응답 받기 (강제 호출 미지원 모델은 auto + 지시문으로 재시도)"""
    kw = dict(model=model, max_tokens=max_tokens, system=system,
              tools=[{"name": "output", "description": "분석 결과를 구조화해 반환한다.", "input_schema": schema}])
    try:
        res = CLIENT().messages.create(**kw, messages=[{"role": "user", "content": prompt}],
                                       tool_choice={"type": "tool", "name": "output"})
    except anthropic.BadRequestError as e:
        if "tool_choice" not in str(e):
            raise
        res = CLIENT().messages.create(**kw, tool_choice={"type": "auto"},
                                       messages=[{"role": "user", "content": prompt + "\n\n결과는 반드시 output 툴을 호출해 반환하시오."}])
    for b in res.content:
        if b.type == "tool_use":
            return b.input
    raise RuntimeError("LLM 구조화 응답을 받지 못했습니다.")


# JSON 파일 읽기 (파일이 없거나 깨졌으면 기본값 반환)
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


# 임시파일에 쓴 뒤 교체하는 방식으로 JSON 안전 저장
def save_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# 현재 시각 문자열 (YYYY-MM-DD HH:MM:SS)
def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ==================================================================
# [툴1] PDF 텍스트 추출  (노트북 tool_pdf_reader)
# ==================================================================
_pdf_cache = {}

# [툴1] PDF 텍스트 추출 (빈 파일/암호/손상 검사, 수정시각 기준 캐시)
def tool_pdf_reader(pdf_path):
    pdf_path = Path(pdf_path)
    if not pdf_path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {pdf_path.name}")
    key = (str(pdf_path), pdf_path.stat().st_mtime)
    if key in _pdf_cache:
        return _pdf_cache[key]
    try:
        doc = pymupdf.open(pdf_path)
    except Exception as e:
        raise ValueError(f"손상되었거나 유효하지 않은 PDF 파일입니다: {pdf_path.name} ({e})")
    try:
        if doc.needs_pass:
            raise ValueError("암호가 걸린 PDF입니다.")
        if len(doc) == 0:
            raise ValueError("페이지가 없는 빈 PDF입니다.")
        text = "\n".join(page.get_text() for page in doc).strip()
    finally:
        doc.close()
    _pdf_cache[key] = text
    return text


# ==================================================================
# [툴2] 이력서-채용공고 매칭 분석  (노트북 tool_match_job → 구조화 출력)
# ==================================================================
MATCH_PERSONA = "너는 다년간 해당 업무에 종사한 실무 팀장이거나 IT 채용 매칭 전문가이다."

MATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "fit_score":   {"type": "integer", "description": "적합도점수 1~5"},
        "strength":    {"type": "integer", "description": "강점 1~5"},
        "weakness":    {"type": "integer", "description": "부족한점 1~5 (클수록 부족)"},
        "match_rate":  {"type": "integer", "description": "종합 매칭률 0~100"},
        "probability": {"type": "number",  "description": "합격 확률 0.0~1.0"},
        "strengths":   {"type": "array", "items": {"type": "string"}, "description": "강점 키워드 3~5개"},
        "gaps":        {"type": "array", "items": {"type": "string"}, "description": "부족한점 키워드 2~4개"},
        "summary":     {"type": "string", "description": "적합도와 강점 총평 300자 이내"},
        "improve":     {"type": "string", "description": "개선 방향 및 보완 사항 100자 이내"},
    },
    "required": ["fit_score", "strength", "weakness", "match_rate", "probability",
                 "strengths", "gaps", "summary", "improve"],
}

# [툴2] 이력서와 채용공고(JD)의 적합도·매칭률·강점·보완점 분석
def tool_match_job(resume, jd):
    prompt = f"""0.이력서에 기재된 모든 프로젝트는 포트폴리오와 git URL를 첨부한 상태이다. 포트폴리오에 대한 분석은 제외한다.
1.이력서와 채용분야 내용을 분석후 적합도(1~5점), 강점(1~5점), 부족한점(1~5점)을 평가하시오.
2.적합도와 강점에 대한 총평 300자 이내로 요약하시오.
3.부족한점을 바탕으로 향후 개선 방향 및 보완 사항을 100자 이내로 요약하시오.
4.해당 공고에 지원하면 붙을 확률은?(0.0~1.0으로 추론) 및 종합 매칭률(0~100)

<resume>{resume[:8000]}</resume>
<jd>{jd}</jd>"""
    return MY_JSON(prompt, MATCH_SCHEMA, system=MATCH_PERSONA)


# ==================================================================
# [툴3] 메일 발송  (노트북 MY_SEND_GMAIL / tool_send_email + 첨부)
# ==================================================================
# [툴3] Gmail SMTP로 메일 발송 + 이력서/포트폴리오 첨부
def tool_send_email(to, title, content, file_paths=None):
    if not ENV_MAIL_ID:
        raise ValueError(f"{ENV_MAIL} 관련 MAIL_ID .env 설정이 없습니다.")
    if not ENV_MAIL_PW:
        raise ValueError(f"{ENV_MAIL} 관련 MAIL_PW .env 설정이 없습니다.")

    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"]    = ENV_MAIL_ID
    msg["To"]      = to
    msg.set_content(content)

    attached = []
    for p, display_name in (file_paths or []):
        p = Path(p)
        if not p.is_file():
            raise FileNotFoundError(f"첨부파일을 찾을 수 없습니다: {display_name}")
        mime_type, _ = mimetypes.guess_type(p.name)
        maintype, subtype = mime_type.split("/", 1) if mime_type else ("application", "octet-stream")
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype, filename=display_name)
        attached.append(display_name)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:   #------ Gmail SMTP 서버 연결
        smtp.login(ENV_MAIL_ID, ENV_MAIL_PW)                             #------ 구글 로그인
        smtp.send_message(msg)                                            #------ 메일발송
    return attached


# ==================================================================
# 채용공고 목록  (jobkorea_ai.html 또는 sample_jobs.html 파싱 + csv 로 경력/급여 보강)
# ==================================================================
JOB_ID_RE = re.compile(r"/Recruit/GI_Read/(\d+)")
_jobs_cache = {"mtime": None, "jobs": []}

# 채용공고 html 표를 파싱해 공고 목록 생성 (csv로 경력/급여 보강, 캐시)
def load_jobs():
    if not JOB_HTML.is_file():
        return []
    mtime = JOB_HTML.stat().st_mtime
    if _jobs_cache["mtime"] == mtime:
        return _jobs_cache["jobs"]

    extra = {}
    if JOB_CSV.is_file():
        import pandas as pd
        for r in pd.read_csv(JOB_CSV, encoding="utf-8-sig").fillna("").to_dict("records"):
            m = JOB_ID_RE.search(str(r.get("링크", "")))
            if m:
                extra[m[1]] = r

    soup = BeautifulSoup(JOB_HTML.read_text(encoding="utf-8"), "html.parser")
    table = soup.find("table")
    headers = [th.get_text(strip=True) for th in table.select("thead th")]
    jobs = []
    for tr in table.select("tbody tr"):
        tds = tr.find_all("td")
        row = {h: td.get_text(" ", strip=True) for h, td in zip(headers, tds)}
        a = tr.find("a", href=JOB_ID_RE)
        if not a:
            continue
        job_id = JOB_ID_RE.search(a["href"])[1]
        ex = extra.get(job_id, {})
        jobs.append({
            "id":       job_id,
            "company":  row.get("업체명", ""),
            "title":    row.get("공고명", ""),
            "entry_ok": row.get("신입지원가능", "") == "가능",
            "address":  row.get("주소", ""),
            "deadline": row.get("마감일", ""),
            "apply":    row.get("지원방식", "") or "공고 보기",
            "duty":     row.get("직무", ""),
            "career":   str(ex.get("경력", "") or ""),
            "salary":   str(ex.get("급여", "") or ""),
            "link":     a["href"].split("#")[0],
            "apply_url": a["href"],                       # 즉시지원은 #jk-apply 마크 유지
        })
    _jobs_cache.update(mtime=mtime, jobs=jobs)
    return jobs


# job_id로 공고 1건 조회 (없으면 404)
def get_job(job_id):
    job = next((j for j in load_jobs() if j["id"] == str(job_id)), None)
    if not job:
        abort(404, description="채용공고를 찾을 수 없습니다.")
    return job


# 공고 dict를 LLM에 넘길 JD 텍스트로 변환
def job_to_jd(job):
    return (f"회사명: {job['company']}\n공고명: {job['title']}\n직무: {job['duty']}\n"
            f"경력: {job['career'] or ('신입 지원 가능' if job['entry_ok'] else '-')}\n"
            f"근무지: {job['address']}\n급여: {job['salary'] or '-'}\n마감일: {job['deadline']}")


# 마감일(YYYY-MM-DD)까지 남은 일수 계산 (상시채용 등은 None)
def deadline_dday(deadline):
    try:
        return (datetime.strptime(deadline, "%Y-%m-%d").date() - datetime.now().date()).days
    except (TypeError, ValueError):
        return None


# ==================================================================
# 첨부파일 (기본 이력서/포트폴리오 + 드래그 업로드)
# ==================================================================
# state.json 로드 (업로드 파일 목록 / 선택 파일 / 이력서 분석 결과)
def get_state():
    st = load_json(STATE_FILE, {})
    st.setdefault("files", [])
    st.setdefault("active", {"resume": "default_resume", "portfolio": "default_portfolio"})
    st.setdefault("resume_analysis", {})
    return st


# 기본 제공 파일 + 업로드 파일 목록을 존재 여부·사용중 표시와 함께 반환
def all_files(st=None):
    st = st or get_state()
    files = []
    for fid, d in DEFAULT_FILES.items():
        p = d["path"]
        files.append({"id": fid, "kind": d["kind"], "name": p.name, "default": True,
                      "exists": p.is_file(), "size": p.stat().st_size if p.is_file() else 0,
                      "uploaded": "기본 제공"})
    for f in st["files"]:
        p = UPLOAD_DIR / f["stored"]
        files.append({**{k: f[k] for k in ("id", "kind", "name", "uploaded")},
                      "default": False, "exists": p.is_file(),
                      "size": p.stat().st_size if p.is_file() else 0})
    for f in files:
        f["active"] = st["active"].get(f["kind"]) == f["id"]
    return files


# 파일 id를 실제 경로로 변환
def file_path(fid, st=None):
    if fid in DEFAULT_FILES:
        return DEFAULT_FILES[fid]["path"]
    st = st or get_state()
    f = next((x for x in st["files"] if x["id"] == fid), None)
    return UPLOAD_DIR / f["stored"] if f else None


# 현재 선택된 이력서/포트폴리오의 (id, 경로, 이름) 반환
def active_file(kind, st=None):
    """선택된 파일 (id, 경로, 표시이름) - 파일이 없으면 None"""
    st = st or get_state()
    fid = st["active"].get(kind)
    f = next((x for x in all_files(st) if x["id"] == fid and x["exists"]), None)
    return (fid, file_path(fid, st), f["name"]) if f else None


# 선택된 이력서 PDF의 (id, 텍스트) 반환
def active_resume_text():
    af = active_file("resume")
    if not af:
        raise FileNotFoundError("선택된 이력서 PDF가 없습니다. 이력서/첨부 메뉴에서 이력서를 등록하세요.")
    return af[0], tool_pdf_reader(af[1])


# ==================================================================
# 매칭률 (AI 일괄분석 캐시 / 미분석 시 키워드 간이점수)
# ==================================================================
KEYWORDS = ["python", "ai", "llm", "머신러닝", "딥러닝", "nlp", "자연어", "데이터", "비전", "rag",
            "에이전트", "agent", "프롬프트", "챗봇", "api", "웹", "flask", "백엔드", "sql", "빅데이터",
            "생성형", "ml", "서비스개발", "ax", "자동화", "claude", "openai", "langchain", "pytorch"]

# AI 분석 전 키워드 일치 개수로 간이 매칭률 계산
def quick_score(job, resume_lower):
    text = f"{job['title']} {job['duty']}".lower()
    hits = [k for k in KEYWORDS if k in text and k in resume_lower]
    score = 20 + min(len(hits) * 8, 48) + (10 if job["entry_ok"] else 0)
    if "신입" in job["career"] or "신입" in job["title"]:
        score += 5
    return min(score, 90), hits


# 공고별 매칭률 결정 (상세분석 > AI 일괄분석 > 키워드 간이점수 순)
def get_scores():
    """모든 공고의 매칭률 dict + 분석모드"""
    jobs = load_jobs()
    try:
        rid, resume = active_resume_text()
    except Exception:
        return {j["id"]: {"score": 0, "reason": "이력서 없음", "mode": "none"} for j in jobs}, "none", None
    cache = load_json(MATCH_FILE, {}).get(rid, {})
    ai_scores = cache.get("scores", {})
    details = cache.get("details", {})
    low = resume.lower()
    out = {}
    for j in jobs:
        if j["id"] in details:
            d = details[j["id"]]
            out[j["id"]] = {"score": d["match_rate"], "reason": d["summary"][:60], "mode": "detail"}
        elif j["id"] in ai_scores:
            out[j["id"]] = {**ai_scores[j["id"]], "mode": "ai"}
        else:
            s, hits = quick_score(j, low)
            out[j["id"]] = {"score": s, "reason": "키워드 일치: " + (", ".join(hits) or "없음"), "mode": "quick"}
    return out, ("ai" if ai_scores else "quick"), cache.get("updated")


# 공고 목록에 매칭률·D-day·지원완료 여부를 합쳐 반환
def jobs_with_status():
    scores, mode, updated = get_scores()
    mails = load_json(MAIL_FILE, [])
    applied = {}
    for m in mails:
        if m["status"] == "success":
            applied.setdefault(m["job_id"], m)
    out = []
    for j in load_jobs():
        sm = applied.get(j["id"])
        out.append({**j, **scores[j["id"]], "dday": deadline_dday(j["deadline"]),
                    "applied": bool(sm), "applied_at": sm["sent_at"] if sm else None})
    return out, mode, updated


# ==================================================================
# [3] Agent Loop  (노트북 MY_AGENT_LOOP)
# ==================================================================
AGENT_TOOLS = [
    {
      "name": "MY_CALL_PDF"
    , "description": "선택된 이력서 PDF 파일의 내용을 텍스트로 추출한다."
    , "input_schema": {"type": "object", "properties": {}, "required": []}
    }
  , {
      "name": "MY_CALL_JOB_LIST"
    , "description": "수집된 업체 채용공고 목록(job_id, 업체명, 공고명, 직무, 마감일, 현재 매칭률, 지원여부)을 조회한다."
    , "input_schema": {"type": "object", "properties": {"top_n": {"type": "integer", "description": "매칭률 상위 n건 (기본 10)"}}, "required": []}
    }
  , {
      "name": "MY_CALL_MATCH_JOB"
    , "description": "이력서와 특정 채용공고(job_id)의 적합도를 분석한다."
    , "input_schema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}
    }
  , {
      "name": "MY_CALL_SAVE_DRAFT"
    , "description": f"""매칭 결과에서 사용자가 지정한 채용 공고(job_id)의 채용 담당자에게 보낼 지원 메일 초안을 저장한다.
                        실제 발송은 사람이 초안을 확인하고 승인해야 된다. 이력서/포트폴리오는 자동 첨부된다.
                        이때 메일 내용은 AI 말투는 금지하고, 신입 입사지원자 다운 정중한 톤을 갖춘다.
                        메일 내용은 200자 이내로 작성하고 맺음말은 '감사합니다. {SENDER_NAME} 드림'으로 맞춘다."""
    , "input_schema": {"type": "object"
                      , "properties": {"job_id": {"type": "string"}, "to": {"type": "string"},
                                       "title": {"type": "string"}, "content": {"type": "string"}}
                      , "required": ["job_id", "to", "title", "content"]}
    }
]


# Agent Loop: Claude가 툴을 골라 실행 → 결과 전달을 반복해 최종 보고 생성
def run_agent(user_msg, max_turns=10):
    logs = []

    # 에이전트 툴: 선택된 이력서 텍스트 반환
    def t_pdf(_):
        return active_resume_text()[1][:6000]

    # 에이전트 툴: 매칭률 상위 공고 목록 반환
    def t_list(x):
        jobs, _, _ = jobs_with_status()
        jobs.sort(key=lambda j: j["score"], reverse=True)
        return json.dumps([{k: j[k] for k in ("id", "company", "title", "duty", "deadline", "score", "applied")}
                           for j in jobs[: int(x.get("top_n") or 10)]], ensure_ascii=False)

    # 에이전트 툴: 특정 공고 상세 매칭 분석
    def t_match(x):
        return json.dumps(analyze_job(x["job_id"]), ensure_ascii=False)

    # 에이전트 툴: 지원 메일 초안 저장 (발송은 사람이 승인할 때만)
    def t_draft(x):   # x : AI가 넘긴 값 (공고 번호, 받는 사람, 제목, 본문)
        sent = find_sent(x["job_id"])   # 이미 지원한 공고인지 확인
        if sent:
            return f"{sent['sent_at']}에 이미 지원한 공고입니다."   # 이유를 AI에게 알려 주고 중단
        job = get_job(x["job_id"])   # 공고 정보 찾기 (없는 번호면 오류)
        draft = {"id": uuid.uuid4().hex[:12], "job_id": job["id"], "company": job["company"], "job_title": job["title"],
                 "to": x["to"], "title": x["title"], "content": x["content"], "created_at": now()}   # 초안 1건 (id는 겹치지 않는 임의 번호)
        with _lock:   # 한 번에 하나씩만 파일을 고치도록 잠금
            drafts = [d for d in load_json(DRAFT_FILE, []) if d["job_id"] != job["id"]]   # 같은 공고는 새 초안으로 교체
            save_json(DRAFT_FILE, [draft] + drafts)   # 새 초안을 맨 앞에 넣어 저장
        return "초안을 저장했습니다. 승인하면 발송됩니다."   # 화면이 아니라 AI에게 전달되는 결과

    funcs = {"MY_CALL_PDF": t_pdf, "MY_CALL_JOB_LIST": t_list,
             "MY_CALL_MATCH_JOB": t_match, "MY_CALL_SAVE_DRAFT": t_draft}

    history = [{"role": "user", "content": user_msg}]
    system = (f"너는 취업 지원 자동화 에이전트다. 지원자 이름은 {SENDER_NAME}이다. 필요하면 툴을 사용한다. "
              "최종 보고는 한국어로 간결하게 마크다운 없이 작성한다.")
    for turn in range(max_turns):
        res = CLIENT().messages.create(model=MODEL_FAST, max_tokens=8000, messages=history,
                                       system=system, tools=AGENT_TOOLS)
        history.append({"role": "assistant", "content": res.content})
        if res.stop_reason != "tool_use":
            return MY_TEXT(res), logs

        tool_res = []
        for b in res.content:
            if b.type != "tool_use":
                continue
            try:
                out, is_err = funcs[b.name](b.input), False
            except Exception as e:
                out, is_err = f"Error: {e}", True
            logs.append({"turn": turn, "tool": b.name, "input": b.input, "output": str(out)[:300], "error": is_err})
            tool_res.append({"type": "tool_result", "tool_use_id": b.id, "content": str(out), "is_error": is_err})
        history.append({"role": "user", "content": tool_res})
    return "최대 반복 횟수 초과", logs


# ==================================================================
# 서비스 로직
# ==================================================================
# 공고 1건 상세 매칭 분석 후 이력서별 캐시에 저장
def analyze_job(job_id):
    job = get_job(job_id)
    rid, resume = active_resume_text()
    result = tool_match_job(resume, job_to_jd(job))
    result["match_rate"] = max(0, min(100, int(result.get("match_rate", 0))))
    result["analyzed_at"] = now()
    with _lock:
        cache = load_json(MATCH_FILE, {})
        cache.setdefault(rid, {}).setdefault("details", {})[job["id"]] = result
        save_json(MATCH_FILE, cache)
    return result


# 이미 지원(발송 성공)한 공고인지 발송 이력에서 확인
def find_sent(job_id):
    for m in load_json(MAIL_FILE, []):   # 발송 이력을 한 건씩 꺼냄 (파일이 없으면 빈 목록)
        if m["job_id"] == str(job_id) and m["status"] == "success":   # 같은 공고이고 발송에 성공했다면 (실패한 공고는 재지원 가능)
            return m   # 그 기록을 돌려주고 끝
    return None   # 끝까지 없으면 "없음"


# 지원 메일 발송 후 결과(성공/실패)를 발송 리스트에 기록
def send_application(job_id, to, subject, content, attach_ids=None, via="manual"):
    job = get_job(job_id)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to or ""):
        raise ValueError("수신 이메일 주소 형식이 올바르지 않습니다.")      # 입력 오류는 발송내역에 남기지 않음
    st = get_state()
    if attach_ids is None:
        attach_ids = [a[0] for a in (active_file("resume", st), active_file("portfolio", st)) if a]
    files = {f["id"]: f for f in all_files(st)}
    paths = [(file_path(fid, st), files[fid]["name"]) for fid in attach_ids if fid in files and files[fid]["exists"]]

    rec = {"id": uuid.uuid4().hex[:12], "job_id": job["id"], "company": job["company"], "job_title": job["title"],
           "to": to, "subject": subject, "content": content, "attachments": [n for _, n in paths],
           "sent_at": now(), "via": via, "status": "success", "error": None}
    try:
        tool_send_email(to, subject, content, paths)
    except Exception as e:
        rec.update(status="fail", error=str(e))
    with _lock:
        mails = load_json(MAIL_FILE, [])
        mails.insert(0, rec)
        save_json(MAIL_FILE, mails)
    return rec


# ==================================================================
app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024        # 업로드 20MB 제한

PAGES = {"dashboard", "jobs", "resume", "mails", "agent"}


# /api 요청 오류를 {ok:false, error} JSON으로 통일해 응답
@app.errorhandler(Exception)
def handle_error(e):
    code = getattr(e, "code", 500)
    if request.path.startswith("/api/"):
        msg = getattr(e, "description", None) or str(e)
        if isinstance(e, anthropic.APIError):
            msg = f"Claude API 오류: {e}"
        return jsonify(ok=False, error=msg), code if isinstance(code, int) else 500
    return (str(e), code) if isinstance(code, int) else (str(e), 500)


# ---------------- 화면 -------------------
# 메인 레이아웃 페이지 (사이드바 + 콘텐츠 영역)
@app.route("/")
def index_page():
    return render_template("index.html", sender=SENDER_NAME, mail_to=ENV_MAIL_ID or "")


# ajax 페이지 이동용 HTML 조각 반환 (dashboard/jobs/resume/mails/agent)
@app.route("/page/<name>")
def page(name):
    if name not in PAGES:
        abort(404)
    return render_template(f"{name}.html", sender=SENDER_NAME, mail_to=ENV_MAIL_ID or "")


# ---------------- 대시보드 -------------------
# 대시보드 데이터 (통계, 매칭률 TOP5, 분포, 마감임박, 최근 메일)
@app.route("/api/summary")
def api_summary():
    jobs, mode, updated = jobs_with_status()
    ranked = sorted(jobs, key=lambda j: j["score"], reverse=True)
    mails = load_json(MAIL_FILE, [])
    st = get_state()
    af = active_file("resume", st)
    return jsonify(
        ok=True,
        top5=ranked[:5],
        mode=mode, updated=updated,
        stats={
            "total":    len(jobs),
            "entry_ok": sum(j["entry_ok"] for j in jobs),
            "applied":  sum(j["applied"] for j in jobs),
            "closing":  sum(1 for j in jobs if j["dday"] is not None and 0 <= j["dday"] <= 7),
            "avg":      round(sum(j["score"] for j in jobs) / len(jobs)) if jobs else 0,
            "mails":    len(mails),
            "fails":    sum(m["status"] != "success" for m in mails),
        },
        bands=[sum(1 for j in jobs if lo <= j["score"] < hi) for lo, hi in ((80, 101), (60, 80), (40, 60), (0, 40))],
        closing=sorted([j for j in jobs if j["dday"] is not None and j["dday"] >= 0 and not j["applied"]],
                       key=lambda j: j["dday"])[:5],
        recent_mails=mails[:5],
        resume=af[2] if af else None,
        portfolio=(active_file("portfolio", st) or [None, None, None])[2],
        analysis=st["resume_analysis"].get(af[0]) if af else None,
    )


# ---------------- 채용공고 -------------------
# 채용공고 전체 목록 + 매칭률 + 지원상태
@app.route("/api/jobs")
def api_jobs():
    jobs, mode, updated = jobs_with_status()
    return jsonify(ok=True, jobs=jobs, mode=mode, updated=updated)


# 전체 공고 매칭률을 한 번의 LLM 호출로 일괄 분석
@app.route("/api/match/run", methods=["POST"])
def api_match_run():
    """전체 공고 매칭률 AI 일괄 분석"""
    rid, resume = active_resume_text()
    jobs = load_jobs()
    compact = [{"job_id": j["id"], "업체": j["company"], "공고명": j["title"], "직무": j["duty"],
                "경력": j["career"] or ("신입가능" if j["entry_ok"] else ""), "근무지": j["address"]} for j in jobs]
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"job_id": {"type": "string"}, "score": {"type": "integer", "description": "매칭률 0~100"},
                       "reason": {"type": "string", "description": "핵심 근거 40자 이내"}},
        "required": ["job_id", "score", "reason"]}}}, "required": ["items"]}
    prompt = f"""아래 이력서와 채용공고 목록을 비교해 공고별 매칭률(0~100)과 근거를 평가하시오.
- 신입 지원 가능 여부, 직무 키워드와 이력서 기술 스택/프로젝트 일치도, 비전공·경력전환 여부를 고려한다.
- 모든 job_id 에 대해 빠짐없이 평가한다. 점수는 변별력 있게 분포시킨다.

<resume>{resume[:7000]}</resume>
<jobs>{json.dumps(compact, ensure_ascii=False)}</jobs>"""
    data = MY_JSON(prompt, schema, system=MATCH_PERSONA, max_tokens=12000)
    valid = {j["id"] for j in jobs}
    scores = {str(it["job_id"]): {"score": max(0, min(100, int(it["score"]))), "reason": it["reason"]}
              for it in data.get("items", []) if str(it.get("job_id")) in valid}
    with _lock:
        cache = load_json(MATCH_FILE, {})
        c = cache.setdefault(rid, {})
        c.update(scores=scores, updated=now())
        save_json(MATCH_FILE, cache)
    return jsonify(ok=True, count=len(scores), updated=c["updated"])


# 공고 상세 매칭 분석 조회(GET) / 실행(POST)
@app.route("/api/match/<job_id>", methods=["GET", "POST"])
def api_match_job(job_id):
    """공고 상세 매칭 분석 (GET: 캐시 조회 / POST: 새로 분석)"""
    job = get_job(job_id)
    if request.method == "GET":
        rid, _ = active_resume_text()
        d = load_json(MATCH_FILE, {}).get(rid, {}).get("details", {}).get(job["id"])
        return jsonify(ok=True, job=job, result=d)
    return jsonify(ok=True, job=job, result=analyze_job(job_id))


# ---------------- 이력서 / 첨부파일 -------------------
# 첨부파일 목록 조회
@app.route("/api/files")
def api_files():
    return jsonify(ok=True, files=all_files())


# 드래그 앤 드롭 파일 업로드 (형식 검사 후 바로 사용 파일로 지정)
@app.route("/api/files/upload", methods=["POST"])
def api_upload():
    kind = request.form.get("kind")
    if kind not in ("resume", "portfolio"):
        return jsonify(ok=False, error="파일 구분(resume/portfolio)이 올바르지 않습니다."), 400
    up = request.files.get("file")
    if not up or not up.filename:
        return jsonify(ok=False, error="파일이 없습니다."), 400
    name = Path(up.filename.replace("\\", "/")).name
    ext = Path(name).suffix.lower()
    allowed = {".pdf"} if kind == "resume" else {".pdf", ".pptx", ".docx", ".zip", ".hwp"}
    if ext not in allowed:
        return jsonify(ok=False, error=f"허용되지 않는 형식입니다. ({', '.join(sorted(allowed))})"), 400

    fid = uuid.uuid4().hex[:12]
    stored = f"{fid}{ext}"
    up.save(UPLOAD_DIR / stored)
    if ext == ".pdf":
        try:
            tool_pdf_reader(UPLOAD_DIR / stored)
        except Exception as e:
            (UPLOAD_DIR / stored).unlink(missing_ok=True)
            return jsonify(ok=False, error=str(e)), 400
    with _lock:
        st = get_state()
        st["files"].append({"id": fid, "kind": kind, "name": name, "stored": stored, "uploaded": now()})
        st["active"][kind] = fid                          # 업로드한 파일을 바로 사용
        save_json(STATE_FILE, st)
    return jsonify(ok=True, id=fid, files=all_files())


# 사용할 이력서/포트폴리오 변경
@app.route("/api/files/select", methods=["POST"])
def api_select():
    d = request.get_json(force=True)
    with _lock:
        st = get_state()
        f = next((x for x in all_files(st) if x["id"] == d.get("id")), None)
        if not f or not f["exists"]:
            return jsonify(ok=False, error="파일을 찾을 수 없습니다."), 404
        st["active"][f["kind"]] = f["id"]
        save_json(STATE_FILE, st)
    return jsonify(ok=True, files=all_files())


# 업로드한 파일 삭제 (기본 제공 파일은 삭제 불가)
@app.route("/api/files/<fid>", methods=["DELETE"])
def api_delete(fid):
    if fid in DEFAULT_FILES:
        return jsonify(ok=False, error="기본 제공 파일은 삭제할 수 없습니다."), 400
    with _lock:
        st = get_state()
        f = next((x for x in st["files"] if x["id"] == fid), None)
        if not f:
            return jsonify(ok=False, error="파일을 찾을 수 없습니다."), 404
        (UPLOAD_DIR / f["stored"]).unlink(missing_ok=True)
        st["files"].remove(f)
        if st["active"].get(f["kind"]) == fid:
            st["active"][f["kind"]] = "default_" + f["kind"]
        save_json(STATE_FILE, st)
    return jsonify(ok=True, files=all_files())


# 선택된 이력서의 PDF 추출 텍스트 반환
@app.route("/api/resume/text")
def api_resume_text():
    rid, text = active_resume_text()
    return jsonify(ok=True, id=rid, text=text)


# 이력서 AI 점검 (기술력·경력·학력 점수, 총평, 개선방향, 합격확률)
@app.route("/api/resume/analyze", methods=["POST"])
def api_resume_analyze():
    """노트북 'LLM 이력서 점검 테스트' 프롬프트 → 구조화 출력"""
    rid, resume = active_resume_text()
    schema = {"type": "object", "properties": {
        "tech":        {"type": "integer", "description": "기술력 1~5"},
        "career":      {"type": "integer", "description": "경력 1~5"},
        "etc":         {"type": "integer", "description": "기타_학력/자격등 1~5"},
        "skills":      {"type": "array", "items": {"type": "string"}, "description": "핵심 기술 키워드 5~8개"},
        "summary":     {"type": "string", "description": "이력서 총평 300자 이내"},
        "improve":     {"type": "string", "description": "향후 개선 방향 및 보완 사항 100자 이내"},
        "probability": {"type": "number", "description": "AI신입개발 직군 합격 확률 0.0~1.0"}},
        "required": ["tech", "career", "etc", "skills", "summary", "improve", "probability"]}
    prompt = f"""1.이력서 내용을 분석후 기술력(1~5점) 경력(1~5점) 기타_학력/자격등(1~5점)을 평가하시오.
2.이력서에 대한 총평 300자 이내로 요약하시오.
3.향후 개선 방향 및 보완 사항을 100자 이내로 요약하시오.
4.AI신입개발 직군에 지원하면 붙을 확률은?(0.0~1.0으로 추론)

<resume>{resume[:8000]}</resume>"""
    result = MY_JSON(prompt, schema)
    result["analyzed_at"] = now()
    with _lock:
        st = get_state()
        st["resume_analysis"][rid] = result
        save_json(STATE_FILE, st)
    return jsonify(ok=True, result=result)


# ---------------- 메일 -------------------
# 공고 맞춤 지원 메일 제목/본문 초안 AI 작성
@app.route("/api/mail/draft", methods=["POST"])
def api_mail_draft():
    job = get_job(request.get_json(force=True).get("job_id"))
    _, resume = active_resume_text()
    schema = {"type": "object", "properties": {"title": {"type": "string"}, "content": {"type": "string"}},
              "required": ["title", "content"]}
    prompt = f"""아래 채용공고의 채용 담당자에게 보낼 입사지원 메일의 제목과 본문을 작성하시오.
- AI 말투는 금지하고, 신입 입사지원자 다운 정중한 톤을 갖춘다.
- 본문은 200자 이내, 이력서에서 공고와 맞닿는 경험 1~2가지를 구체적으로 언급한다.
- 이력서와 포트폴리오를 첨부했다고 밝힌다.
- 맺음말은 '감사합니다. {SENDER_NAME} 드림'으로 맞춘다.
- 제목 형식: [입사지원] 공고명 요약 - {SENDER_NAME}

<jd>{job_to_jd(job)}</jd>
<resume>{resume[:5000]}</resume>"""
    return jsonify(ok=True, job=job, draft=MY_JSON(prompt, schema, model=MODEL_WORKER))


# 지원 메일 발송
@app.route("/api/mail/send", methods=["POST"])
def api_mail_send():
    d = request.get_json(force=True)
    if not (d.get("title") or "").strip() or not (d.get("content") or "").strip():
        return jsonify(ok=False, error="제목과 본문을 입력하세요."), 400
    rec = send_application(d.get("job_id"), (d.get("to") or "").strip(), d["title"].strip(),
                           d["content"].strip(), d.get("attach"))
    if rec["status"] != "success":
        return jsonify(ok=False, error=rec["error"], mail=rec), 500
    return jsonify(ok=True, mail=rec)


# 메일발송리스트 화면 데이터 (공고 목록 + 발송 이력)
@app.route("/api/mails")
def api_mails():
    jobs, mode, _ = jobs_with_status()
    return jsonify(ok=True, jobs=jobs, mails=load_json(MAIL_FILE, []))


# 발송 이력 1건 삭제
@app.route("/api/mails/<mid>", methods=["DELETE"])
def api_mail_delete(mid):
    with _lock:
        mails = [m for m in load_json(MAIL_FILE, []) if m["id"] != mid]
        save_json(MAIL_FILE, mails)
    return jsonify(ok=True)


# ---------------- Agent -------------------
# AI 에이전트 실행 (요청 문장 → 툴 호출 로그 + 최종 보고)
@app.route("/api/agent/run", methods=["POST"])
def api_agent():
    d = request.get_json(force=True)
    msg = (d.get("prompt") or "").strip()
    if not msg:
        return jsonify(ok=False, error="요청 내용을 입력하세요."), 400
    answer, logs = run_agent(msg)
    return jsonify(ok=True, answer=answer, logs=logs)


# 승인 대기 초안 목록 (승인하면 함께 나갈 첨부파일 이름 포함)
@app.route("/api/drafts")
def api_drafts():
    names = {f["id"]: f["name"] for f in all_files()}
    files = [names[a[0]] for a in (active_file("resume"), active_file("portfolio")) if a]
    return jsonify(ok=True, drafts=load_json(DRAFT_FILE, []), files=files)


# 초안 승인 → 사람이 확인(수정)한 내용으로 발송
@app.route("/api/drafts/<did>/approve", methods=["POST"])
def api_draft_approve(did):   # did : 승인한 초안의 id
    d = request.get_json(force=True)   # 화면에서 사람이 확인하고 고친 내용
    to, title, content = [(d.get(k) or "").strip() for k in ("to", "title", "content")]   # 세 값의 앞뒤 공백 제거
    if not title or not content:   # 제목이나 본문이 비었으면 거절
        return jsonify(ok=False, error="제목과 본문을 입력하세요."), 400

    # 1) 초안을 목록에서 먼저 꺼냄 (버튼을 두 번 눌러도 한 번만 발송)
    draft = pop_draft(did)
    if not draft:   # 없으면 이미 처리된 초안 → 중단
        return jsonify(ok=False, error="이미 처리된 초안입니다."), 404
    if find_sent(draft["job_id"]):   # 초안을 만든 뒤 다른 화면에서 지원했을 수 있어 다시 확인
        return jsonify(ok=False, error="이미 지원한 공고입니다."), 409

    # 2) 발송하고, 실패하면 초안을 다시 넣음
    try:
        error = send_application(draft["job_id"], to, title, content, via="agent")["error"]   # 실제 발송 (성공하면 error는 None)
    except Exception as e:
        error = getattr(e, "description", None) or str(e)   # 오류가 나면 이유를 저장
    if error:   # 발송에 실패했다면
        draft.update(to=to, title=title, content=content)   # 사람이 고친 내용을 담아
        with _lock:
            save_json(DRAFT_FILE, [draft] + load_json(DRAFT_FILE, []))   # 초안을 다시 넣음 (바로 재시도 가능)
        return jsonify(ok=False, error=error), 500
    return jsonify(ok=True)   # 성공


# 초안 반려 → 발송하지 않고 삭제
@app.route("/api/drafts/<did>", methods=["DELETE"])
def api_draft_delete(did):
    pop_draft(did)
    return jsonify(ok=True)


# 초안 1건을 목록에서 꺼냄 (없으면 None)
def pop_draft(did):
    with _lock:
        drafts = load_json(DRAFT_FILE, [])   # 현재 초안 목록 읽기
        save_json(DRAFT_FILE, [x for x in drafts if x["id"] != did])   # 꺼낼 초안만 빼고 저장
    return next((x for x in drafts if x["id"] == did), None)   # 꺼낸 초안을 돌려줌
# ==================================================================


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=9899, debug=True)
