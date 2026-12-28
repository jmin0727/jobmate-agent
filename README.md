# JobMate — AI 채용 매칭 · 자동 지원 에이전트

> 이력서와 채용공고를 AI로 분석해 **맞춤 공고 추천 → 적합도 분석 → 지원메일 초안 작성**까지 자동화하고, **발송은 사람이 승인**하는 웹 서비스

![메인 대시보드](docs/images/1.%20메인대시보드.png)

`resume_agent.ipynb`에서 만든 툴(PDF 추출 · 매칭 분석 · 메일 발송)과 Agent Loop를 Flask 웹 서비스로 구현한 1인 프로젝트입니다.
수업 실습에서 출발해 **중복 지원 차단 · 메일 건별 승인**을 추가했습니다.

---

## 1. 왜 만들었나

**"어떤 공고가 나와 맞는지"와 "지원메일 작성"을 AI에게 맡기고, 최종 판단과 발송 승인은 사람이 하는 구조**를 목표로 만들었습니다.

## 2. 한눈에 보기

| 항목 | 내용 |
|---|---|
| 주요기능 | 매칭률 TOP5 추천, 공고별 적합도 분석, 이력서 AI 점검, AI 지원메일 작성 · 발송 · 이력관리 |
| 핵심 원리 | Claude가 **Tool Use**로 PDF 추출 · 공고 조회 · 매칭 분석 · 메일 초안 저장 툴을 스스로 골라 실행하는 **Agent Loop** |
| 안전장치 | 에이전트에게는 **발송 툴이 없음**. 초안만 저장하고, 사람이 **한 건씩 확인 · 승인한 메일만** 발송. 이미 지원한 공고는 코드로 차단 |
| 기간 / 인원 | 2026.12 / 1인 (기획 · 백엔드 · 프론트 · AI 연동) |

## 3. 화면

> 캡처는 실제 채용공고를 수집해 실행한 화면입니다. 저장소에는 가상 회사 샘플 공고만 포함되어 있습니다.

| 채용공고 | AI 에이전트 |
|---|---|
| ![채용공고](docs/images/2.%20채용공고리스트.png) | ![AI 에이전트](docs/images/5.%20AI에이전트.png) |

| 이력서 · 첨부 | 메일발송리스트 |
|---|---|
| ![이력서 첨부](docs/images/3.%20이력서%26포트폴리오첨부.png) | ![메일발송리스트](docs/images/4.%20메일발송리스트.png) |

| 메뉴 | 기능 |
|---|---|
| **대시보드** | 매칭률 TOP5 배너, 통계(전체 · 신입가능 · 지원완료 · 7일 내 마감 · 평균 매칭률), 매칭률 분포, 마감 임박 공고, 최근 발송 메일 |
| **채용공고** | 공고 목록 + 매칭률, 검색 · 필터 · 정렬, 전체 AI 매칭 분석, 공고별 상세 분석, 메일 지원 |
| **이력서 · 첨부** | 드래그 앤 드롭 업로드 · 선택 · 삭제, AI 이력서 점검, PDF 추출 텍스트 확인 |
| **메일발송리스트** | 공고 + 지원완료 상태, 발송 이력 · 내용 보기 · 재발송 · 삭제 |
| **AI 에이전트** | 자연어 요청 → Claude가 툴을 골라 실행, 툴 호출 타임라인 + 최종 보고, **승인 대기 초안 확인 · 수정 · 승인 · 반려** |

## 4. 동작 구조

```
[브라우저]  index.html (레이아웃)
    │  jQuery ajax  ──  /page/<name>  → 페이지 조각(HTML) 비동기 로딩
    │               ──  /api/*        → JSON 데이터
    ▼
[Flask]  flask_resume_app.py
    ├─ MY_CALL_PDF        : PyMuPDF로 이력서 PDF 텍스트 추출
    ├─ MY_CALL_JOB_LIST   : 매칭률 상위 공고 목록 조회
    ├─ MY_CALL_MATCH_JOB  : Claude로 이력서-공고 적합도 분석 (JSON)
    ├─ MY_CALL_SAVE_DRAFT : 지원메일 초안 저장 (중복 지원이면 거절)
    └─ run_agent (Agent Loop)
         Claude ─ tool_use ─▶ 툴 실행 ─ tool_result ─▶ Claude ... ─▶ 최종 보고

[메일 승인]  초안 저장 ─▶ 사람이 확인 · 수정 ─▶ 승인 ─▶ Gmail SMTP 발송 + 이력 기록
                                        └▶ 반려 ─▶ 삭제
```

## 5. 핵심 설계 결정

| 결정 | 이유 |
|---|---|
| **사람이 발송을 승인 (Human-in-the-loop)** | 메일은 보내면 되돌릴 수 없음. 처음에는 허용 스위치 방식이었지만, 켜 두면 내용을 보지 않은 메일도 나갈 수 있어 **받는 사람 · 제목 · 본문 · 첨부를 확인하는 건별 승인**으로 변경 |
| **중복 지원은 코드로 차단** | 프롬프트로 부탁하면 AI가 놓칠 수 있음. 초안 저장과 승인 시점에 발송 이력을 두 번 확인 |
| **모델 역할 분리** — 분석 `claude-haiku-5-5` / 메일 작성 `claude-sonnet-5-5` | 반복 호출이 많은 분석은 빠르고 저렴한 모델, 문장 품질이 중요한 메일은 상위 모델 |
| **매칭률 3단계** — 상세분석 > AI 일괄분석 > 키워드 점수 | AI 분석 전에도 화면이 비지 않도록 키워드 점수를 기본값으로 쓰고, 일괄분석은 **LLM 1회 호출로 전체 공고 채점**해 비용 절감 |
| **이력서별 매칭 캐시** | 같은 이력서로 같은 공고를 다시 분석하지 않음. 이력서를 바꾸면 자동으로 새로 분석 |
| **구조화 출력** — `output` 툴 강제 호출 → JSON | 자유 문장 대신 정해진 형식(점수 · 요약 · 강점 · 보완점)으로 받아 화면에 바로 표시 |

## 6. 트러블슈팅

<!-- ✏️ 실제로 겪은 문제로 1~2개 더 추가하기 (문제 → 원인 → 해결) -->

**① 일부 모델에서 구조화 출력 실패**
- 문제: 툴 강제 호출(`tool_choice: tool`)을 지원하지 않는 모델에서 `BadRequestError` 발생
- 해결: 오류 메시지에 `tool_choice`가 있으면 `auto` + "반드시 output 툴로 반환" 지시문으로 **자동 재시도** (`MY_JSON`)

**② 동시 요청 시 JSON 파일 손상 위험**
- 문제: 일괄분석과 상세분석이 동시에 캐시 파일을 쓰면 내용이 깨질 수 있음
- 해결: `threading.Lock`으로 쓰기를 한 번에 하나만 허용하고, **임시 파일에 쓴 뒤 교체**하는 방식으로 저장 (`save_json`)

**③ 승인 버튼을 여러 번 누르면 같은 메일이 중복 발송될 위험**
- 문제: 발송이 끝나기 전에 승인 요청이 또 들어오면 같은 초안이 다시 발송될 수 있음
- 해결: 초안을 목록에서 **먼저 꺼낸 뒤 발송**하고, 실패하면 다시 넣음. 가짜 메일로 동시에 8번 승인해 1번만 발송되는 것을 확인 (`api_draft_approve`)

## 7. 실행 방법

```bash
pip install -r requirements.txt
cp .env.example .env        # 값 채우기 (Windows: copy .env.example .env)
python flask_resume_app.py  # → http://127.0.0.1:9899
```

| `.env` 항목 | 설명 |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API 키 |
| `MAIL_ID` / `MAIL_PW` | 보내는 Gmail 주소 / Gmail **앱 비밀번호** |
| `SENDER_NAME` | (선택) 메일 맺음말 이름 |

## 8. 폴더 구조

```
jobmate-agent/
├─ flask_resume_app.py     # Flask 앱 (툴, Agent Loop, API)
├─ resume_agent.ipynb      # 실습 노트북 (툴 정의 → 호출 테스트 → Agent Loop)
├─ requirements.txt
├─ .env.example            # 환경변수 견본 (.env 는 올리지 않음)
├─ templates/              # index(레이아웃) · dashboard · jobs · resume · mails · agent
├─ docs/
│   ├─ images/             # README 화면 캡처
│   ├─ sample_jobs.html / .csv         # 채용공고 샘플 (가상 회사 12건)
│   └─ 이력서_홍길동_*.pdf               # 샘플 이력서 · 포트폴리오
└─ data/                   # 실행 시 자동 생성 (업로드 · 매칭 캐시 · 승인 대기 초안 · 발송 이력)
```

<details>
<summary><b>API 목록</b></summary>

| Method | URL | 설명 |
|---|---|---|
| GET | `/` | 메인 레이아웃 |
| GET | `/page/<name>` | 페이지 조각 (dashboard / jobs / resume / mails / agent) |
| GET | `/api/summary` | 대시보드 데이터 |
| GET | `/api/jobs` | 채용공고 목록 + 매칭률 + 지원상태 |
| POST | `/api/match/run` | 전체 공고 AI 일괄 매칭 |
| GET / POST | `/api/match/<job_id>` | 공고 상세 분석 조회 / 실행 |
| GET | `/api/files` | 첨부파일 목록 |
| POST | `/api/files/upload` | 파일 업로드 (`kind`: resume / portfolio) |
| POST | `/api/files/select` | 사용할 파일 변경 |
| DELETE | `/api/files/<fid>` | 업로드 파일 삭제 |
| GET | `/api/resume/text` | 이력서 PDF 추출 텍스트 |
| POST | `/api/resume/analyze` | AI 이력서 점검 |
| POST | `/api/mail/draft` | AI 지원메일 초안 작성 |
| POST | `/api/mail/send` | 지원메일 발송 |
| GET | `/api/mails` | 메일발송리스트 (공고 + 발송 이력) |
| DELETE | `/api/mails/<mid>` | 발송 이력 삭제 |
| POST | `/api/agent/run` | AI 에이전트 실행 |
| GET | `/api/drafts` | 승인 대기 초안 목록 |
| POST | `/api/drafts/<did>/approve` | 초안 승인 → 발송 |
| DELETE | `/api/drafts/<did>` | 초안 반려 (삭제) |

</details>

## 9. 적용 기술

| 구분 | 기술 |
|---|---|
| Backend | Python, Flask (REST API) |
| AI | Claude API, Tool Use (Agent Loop), 구조화 출력 |
| 데이터 처리 | PyMuPDF, BeautifulSoup, pandas, Selenium (잡코리아 크롤링 — 노트북) |
| 메일 | smtplib (Gmail SMTP, 첨부 발송) |
| Frontend | HTML/CSS, jQuery · Ajax (화면 전환 없는 페이지 이동, 드래그 앤 드롭 업로드) |

## 10. 한계와 향후 과제

- **저장소가 JSON 파일** → 여러 사용자 · 동시 접속에 약함. **DB(SQLite/PostgreSQL)로 전환** 예정
- **매칭률의 정확도를 검증하지 않음** → 채점 기준을 정해 사람이 매긴 점수와 비교하기
- 채용공고가 **저장된 HTML 파일** → 정기 수집(스케줄러)으로 최신 공고 반영
- 저장소에는 **가상 회사 샘플 공고**만 포함. 실제 공고는 노트북의 크롤링 코드로 수집해 `docs/jobkorea_ai.html`로 저장하면 앱이 자동으로 원본을 사용
- 채용공고에 담당자 이메일이 없어 받는 사람은 직접 입력 (기본값: `.env`의 `MAIL_ID`)

## 관련 프로젝트

- 프로필 · 전체 프로젝트: [github.com/jmin0727](https://github.com/jmin0727)
- [용종 검출 AI의 병원 간 격차](https://github.com/jmin0727/polyp-generalization-gap) — 컴퓨터 비전 · 성능 분석
- [SalesFlow](https://github.com/jmin0727/SalesFlow) — Kafka 기반 실시간 영업관리 대시보드
- [GitDrop](https://github.com/jmin0727/GitDrop_Agent) — 드래그로 하는 Git, AI 에이전트
- [NPMS](https://github.com/jmin0727/NPMS_PoC) — YOLO · OCR 기반 주차통합관리시스템
