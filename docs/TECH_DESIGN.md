# 리걸AI 워크스페이스 기술 설계서 (Tech Design) — 초안 v0.1

- **상태**: 초안 v0.1 (**클로드 `REVIEWER` 검토 대기 · 에이전트 합의 후 사용자 보고**)
- **기준 문서**: [PRD.md](PRD.md) v1.0 확정본 (commit `c255fe3`), [AGENTS.md](../AGENTS.md) (commit `c3be186`)
- **대상 도메인**: `주택임대차` (`주택임대차보호법` · `민법 임대차` · 표준임대차계약서 · Phase 2 관련 공개 판례 10~20건 정적 스냅샷)
- **범위**: PRD 8.3 인계 항목 전체 (기술 스택 · 청킹/인용 스키마 · 독립 인용 재검증 · 가명 충돌 방지 · LLM 게이트웨이/토큰 서킷브레이커/캐시/모델 라우팅 · DB/감사 로그/API 스키마 · 평가셋 세부 명세 · 현업 수준 UI/UX · 테스트 전략)

---

## 1. 기술 스택 및 시스템 아키텍처

### 1.1 기술 스택 선정 (초안)

| 계층 | 선정 기술 | 선정 근거 |
| --- | --- | --- |
| **Backend API** | `Python 3.12` · `FastAPI` · `Pydantic v2` · `SQLAlchemy 2.0 (async)` · `Alembic` | 한국어 NLP/PDF/DOCX 생태계(`kiwipiepy`, `pymupdf`, `python-docx`), LLM SDK, Eval 스크립트 단일 언어 통합. 비동기 I/O 및 구조화 JSON 검증 내장. |
| **Frontend UI** | `Next.js 15 (App Router, TypeScript)` · `Tailwind CSS` · `shadcn/ui` | 현업 법률 실무 워크스페이스 수준의 Split View·워크플로우 스텝퍼·데이터 테이블·차트 컴포넌트 구축에 적합. |
| **DB · 벡터 · 키워드** | `PostgreSQL 16` + `pgvector` (Docker Compose 로컬 구동) | 관계형 데이터(RBAC·감사 로그·토큰 원장·버전) + 벡터 검색(`pgvector` HNSW/Cosine) + 키워드 검색(BM25/FTS)을 단일 DB 트랜잭션으로 통합. |
| **한국어 키워드 토크나이저** | `kiwipiepy` (경량 로컬 형태소 분석 + 조문 패턴 정규식 보조) | PostgreSQL 기본 `simple`/`english` FTS는 한국어 조사·어미 처리가 약하므로 색인/질의 시 형태소·조문번호 토큰을 공백 분리해 `tsvector`에 저장 후 RRF 결합. |
| **Embedding** | `EmbeddingProvider` 추상화 — 기본값 **로컬 CPU 다국어 임베딩** (`intfloat/multilingual-e5-small`, 384차원) | 외부 전송 0 · API 비용 0 · 결정론적 재현성. 필요 시 외부 임베딩 API 어댑터 전환 가능(전환 시 마스킹본 전용 · SHA-256 영구 캐시 · `ALLOW_LIVE_LLM` 게이트 동일 적용). |
| **PII 탐지** | **규칙/정규식 + 로컬 한국어 NER 혼합** (비-LLM, 외부 API 호출 0) | 1차 결정론적 정규식 + 체크섬 검증 + 법률 오탐 방어 Allowlist / 2차 경량 로컬 한국어 NER(ONNX 또는 `transformers` CPU 추론). |
| **LLM Provider** | **1순위 Claude API (Anthropic) → 2순위 Gemini API (Google)** | `LLMGateway` 단일 추상 계층으로 감싸고, `ALLOW_LIVE_LLM=false` 기본 Fail-closed 차단 강제. |
| **테스트 · 품질 도구** | `pytest` + `respx`/`monkeypatch` (HTTP 차단), `Playwright`/`Vitest` (UI), `ruff` + `mypy` | 모든 `코드 회귀 테스트`는 실호출 0(Mock/Replay 전용). |

### 1.2 전체 아키텍처

```mermaid
flowchart TD
    UI["Next.js 15 Workspace UI (Split View / Stepper / Console)"]
    API["FastAPI Backend (RBAC / Audit / Rate & Budget Guard)"]
    EP["EphemeralReviewStore (원본 임시보관, TTL 30분, 검수 후 즉시 폐기)"]
    PII["PII Engine (정규식 + 로컬 한국어 NER + Allowlist)"]
    ING["Ingestion & Legal Chunker (PDF/DOCX/MD + 스캔 PDF 차단)"]
    RAG["Hybrid Retriever (pgvector + kiwipiepy/FTS + RRF)"]
    CV["CitationVerifier (결정론적 ID·스팬 검증, 미검증 노출 0건)"]
    WF["DraftWorkflowEngine (상태 머신 + 단계별 스냅샷)"]
    BIND["DraftEntityBinding (문서 결합 가명 충돌 방지)"]
    EVAL["Eval Runner (A 50문항 CLI / B 6건 / Phase 3 콘솔)"]
    GW["LLMGateway (7단계 Fail-closed Pipeline)"]
    DB["PostgreSQL 16 + pgvector (영구 데이터 · 원장 · Append-only Audit)"]
    CLAUDE["Claude API (1순위)"]
    GEMINI["Gemini API (2순위 · 장애 폴백 전용)"]

    UI --> API
    API --> EP
    EP --> PII
    PII --> ING
    ING --> DB
    API --> RAG
    RAG --> DB
    RAG --> GW
    GW --> CV
    CV --> UI
    API --> WF
    WF --> BIND
    WF --> RAG
    WF --> GW
    WF --> CV
    API --> EVAL
    EVAL --> RAG
    EVAL --> GW
    EVAL --> CV
    GW --> DB
    GW --> CLAUDE
    GW --> GEMINI
```

### 1.3 모노레포 디렉터리 구조

```text
legal-ai-workspace/
├── docker-compose.yml              # PostgreSQL 16 + pgvector
├── config/
│   ├── models.yaml                 # 경량/주력 모델 티어 및 단가표
│   ├── budget.yaml                 # 작업별/기간별/임시 시연 상한 설정(1회 실측 후 확정)
│   └── pii_rules.yaml              # 정규식 패턴·법률 Allowlist
├── corpus/
│   └── housing_lease/
│       ├── manifest.json           # 출처·시행일/선고일·버전·sha256·phase(1|2)
│       ├── statutes/               # Phase 1: 주택임대차보호법, 민법 임대차 발췌
│       ├── templates/              # Phase 1: 표준임대차계약서
│       └── precedents/             # Phase 2: 공개 판례 10~20건 정적 스냅샷
├── evals/
│   ├── scenario_a_50.json          # 시나리오 A 50문항 (정상 35 : 적대적 15)
│   ├── scenario_b_drafts.json      # 시나리오 B 6건 (루브릭 포함)
│   ├── pii_benchmark.json          # 삽입 PII 100+건 & 오탐 트랩 50+건
│   └── replay_fixtures/            # 마스킹된 Mock/Replay 녹화 응답
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── cli.py                  # ingest / eval / demo / budget unlock
│   │   ├── api/                    # FastAPI routers (Phase 1~3)
│   │   ├── core/                   # config, auth/RBAC, audit, exceptions
│   │   ├── db/                     # SQLAlchemy models, migrations (Alembic)
│   │   ├── pii/                    # regex, ner, allowlist, ephemeral_store, sanitizer
│   │   ├── ingestion/              # parsers, scanned_pdf_guard, legal_chunker
│   │   ├── retrieval/              # embedding_provider, kiwi_tokenizer, hybrid_search
│   │   ├── citations/              # schema, verifier (deterministic span + ID)
│   │   ├── agents/                 # draft_workflow, entity_binding, independent_verifier
│   │   ├── llm/
│   │   │   ├── gateway.py          # 유일한 LLM 호출 진입점
│   │   │   ├── circuit_breaker.py  # 예산·토큰 하드 리밋 / 보고 / 잠금
│   │   │   ├── cache.py            # SHA-256 응답/임베딩 캐시
│   │   │   └── providers/          # claude.py, gemini.py, mock.py (외부 직접 import 금지)
│   │   └── eval/                   # runner, metrics, repeatability
│   └── tests/                      # conftest.py (ALLOW_LIVE_LLM=false + HTTP 차단)
└── frontend/
    └── src/
        ├── app/                    # documents(P1), drafts(P2), eval/admin(P3)
        ├── components/             # design system, split-viewer, pii-reviewer, badges
        └── lib/                    # typed API client, budget banner state
```

---

## 2. 법률 문서 인제스천 · 청킹 · 세부 인용 스키마

### 2.1 파일 파서 및 스캔 PDF Fail-fast 차단
- 지원 확장자: `.pdf`, `.docx`, `.md`, `.txt` (그 외 `HWP`/`HWPX` 등은 `UNSUPPORTED_FILE_FORMAT` HTTP `415` 반환 및 *"사전 변환 후 등록"* 안내).
- PDF 텍스트 레이어 검사 (`pymupdf` 기본, `pypdf` 보조):
  - 페이지별 추출 문자 수(공백 제외)가 최소 임계치 미만(예: 평균 `< 30자/페이지` 또는 전체 `< 50자`)이면서 이미지 객체 비율이 높으면 빈 문서를 인덱싱하지 않고 `SCANNED_PDF_UNSUPPORTED` HTTP `422`로 즉시 차단.
- 정적 코퍼스(`corpus/housing_lease/manifest.json`) 스키마:
  ```json
  {
    "doc_key": "kr-housing-lease-act",
    "doc_type": "statute",
    "title": "주택임대차보호법",
    "source": "국가법령정보센터 공개 원문",
    "effective_date": "2026-01-01",
    "version": "snapshot-2026-12",
    "phase": 1,
    "path": "statutes/housing_lease_act.md",
    "sha256": "<hex>"
  }
  ```

### 2.2 문서 유형별 법률 청킹 알고리즘 (단서·예외·준용 문맥 보존)
PRD 4.1 ②의 *"조·항·호 및 단서·예외·준용 문맥이 훼손되지 않는 단위"* 요구사항을 유형별 규칙으로 구현한다.

| 문서 유형 (`doc_type`) | 청킹 규칙 | 문맥 보존 장치 |
| --- | --- | --- |
| **`statute` (법령)** | 1차 `제N조(제목)` 단위 분리. **≤ 1,200자**는 조 전체를 1청크로 유지. | 초과 시 `항(①②...)` 단위로 분할하되 **조 제목 + 제1항/상위 본문 헤더를 prepend**. `"다만"`, `"그러나"`, `"전항"`, `"제M항에도 불구하고"`로 시작하는 단서·예외 항은 **직전 본문 항과 강제 병합**. 정규식으로 `"제O조를 준용한다"` / `"제O조의 규정에 따라"` 패턴을 `cross_references` JSONB에 저장하고 검색 시 **1-hop 준용 조문 요약/본문 자동 첨부**. |
| **`contract` (계약서)** | `제N조` 본문 조항, `특약사항 제K항`, `별표` 단위로 분리. | 특약사항에는 `is_special_clause = true` 플래그를 부여해 RAG 컨텍스트 주입 시 *"특약 우선 가능성 검토"* 메타 라벨 첨부. |
| **`precedent` (판례, Phase 2)** | `사건번호·선고일·법원 메타` / `판시사항` / `판결요지 [N]` 단위 분리. | 각 `판결요지 [N]` 청크 헤더에 사건번호·선고일·법원명을 항상 prepend해 독립 검색 시에도 식별 가능하게 유지. |
| **`case_doc` (사건 문서·사실관계)** | 마스킹 완료 기준본 기준 문단·날짜별 타임라인 단위(목표 500~800자, 문단 경계 우선, 오버랩 10~15%). | 원본 폐기 후 마스킹본(`masked_text`)의 문자 오프셋(`char_start`, `char_end`)을 고정 기록. |

### 2.3 하이브리드 검색 (`pgvector` + `kiwipiepy`/FTS + RRF)
1. **키워드 검색**: 색인/질의 텍스트를 `kiwipiepy`로 명사·동사 어간 + 조문 패턴(`제3조`, `제6조의3`, `2020다12345`) 토큰으로 변환해 PostgreSQL `tsvector`(GIN 인덱스) 검색 수행.
2. **의미 검색**: `EmbeddingProvider` 벡터(384차원)로 `pgvector` 코사인 유사도 Top-K(기본 `K=20`) 조회.
3. **결합 및 필터**: RRF(`score = 1/(k + r_vec) + 1/(k + r_fts)`, 기본 `k=60`)로 상위 `N=6~8` 청크 선별(Phase 1 코퍼스 + 선택된 업로드 마스킹본 문서만 검색 대상).
4. **Phase 제어**: Phase 1은 `phase <= 1` 코퍼스만 색인/조회하고, Phase 2에서 `precedent`(`phase=2`)를 활성화.
5. **보류 1차 신호**: 최고 유사도/RRF 점수가 보정 임계치 미만이거나 검색 결과가 0건이면 LLM 호출 전 또는 저신뢰 플래그와 함께 보류(Abstain) 경로로 유도(토큰 절감 병행).

### 2.4 세부 인용 식별 스키마 및 결정론적 `CitationVerifier`
- **표준 인용 식별자 (`canonical_citation_id`)**:
  - 법령: `statute:{doc_key}:{effective_date}:제{art}조[:제{para}항][:제{item}호]`
  - 계약서: `contract:{doc_id}:v{ver}:{제N조|특약K|별표M}`
  - 판례(Phase 2): `precedent:{court}:{case_no}:{판시사항|판결요지N}`
  - 사건 문서: `case_doc:{doc_id}:v{ver}:p{para}`
- **LLM 출력 계약 (Structured JSON)**:
  ```json
  {
    "abstained": false,
    "abstain_reason": null,
    "answer_segments": [
      {
        "claim": "주장 문장",
        "citations": [
          {
            "chunk_id": "uuid",
            "canonical_citation_id": "statute:kr-housing-lease-act:2026-01-01:제6조의3:제1항",
            "quoted_span": "기준본에 포함된 연속 인용 구절"
          }
        ]
      }
    ]
  }
  ```
- **결정론적 검증 (`CitationVerifier.verify()`, 토큰 0)**:
  1. `chunk_id`와 `canonical_citation_id`가 현재 허용 문서 집합의 `document_chunks`에 실존하는지 확인.
  2. 공백·줄바꿈 정규화 후 `quoted_span`이 해당 청크 기준본 텍스트의 연속 부분문자열인지 확인하고 `char_start`, `char_end`, `span_sha256`을 계산.
  3. **실패 처리 (미검증 인용 정상 노출 0건 강제)**:
     - 검증 실패 인용은 `verified_citations`에서 제외하고 `rejected_citations` 배열로 격리(UI에서는 정상 배지 미표시, 제거 또는 `"검증 실패/미확인"` 경고로 분리 표시).
     - 답변(`abstained=false`) 내 **모든** 인용이 실패하거나 근거 인용이 0건인 경우, 답변 상태를 **`abstained=true` (`reason="CITATION_VERIFICATION_FAILED"`)로 자동 강등**한다.

---

## 3. PII 비식별화 · 임시 원본 폐기 · 가명 충돌 방지

### 3.1 PII 탐지 파이프라인 (정규식 + 로컬 한국어 NER + Allowlist)
1. **1차 정규식(결정론적, 체크섬 검증)**:
   - 주민/외국인등록번호(체크섬 검증), 휴대전화/유선전화, 이메일, 계좌번호(은행별 하이픈/연속 숫자 패턴), 사업자등록번호, 카드번호(Luhn), 도로명/지번 주소 패턴.
2. **법률 오탐 방어 Allowlist (`config/pii_rules.yaml`)**:
   - `제\d+조(의\d+)?`, `제\d+항`, 사건번호(`\d{4}[가-힣]{1,2}\d+`), 날짜/기간(`2026년`, `30일`), 보증금/차임 금액(`금 100,000,000원`, `월 50만원`), 공공기관명(`법무부`, `대법원`, `주택임대차분쟁조정위원회`).
3. **2차 로컬 한국어 NER (비-LLM, CPU 추론)**:
   - 정규식이 놓치는 비정형 인명(`홍길동`), 상세 상호/주소 보완.
   - 경량 모델 선정 후보: KLUE-NER 기반 경량 양자화 ONNX 모델(Phase 1 구현 시 벤치마크 `evals/pii_benchmark.json`으로 Recall ≥ 98%, Precision ≥ 90% 검증).
4. **치환 규칙 (유형+인덱스형 가명, 복원 매핑 영구 미저장)**:
   - 동일 문서/세션 내 정규화된 동일 표면형에 일관된 토큰 부여: `[인물A]`, `[인물B]`, ..., `[연락처1]`, `[주소1]`, `[계좌1]`, `[식별번호1]`.
   - 복원용 `원본 ↔ 가명` 매핑 테이블은 영구 DB에 생성하지 않는다.

### 3.2 `EphemeralReviewStore` (원본 임시 보관 및 즉시 폐기)
- **원천 비저장 스키마**: 영구 DB `documents` 테이블에는 `original_text` / `raw_file_path` 컬럼 자체를 두지 않는다.
- **검수 전 임시 보관**: 업로드된 원본 텍스트와 탐지 후보 스팬 목록은 메모리/로컬 암호화 임시 저장소(`EphemeralReviewStore`, TTL `30분`)에만 `review_session_id` 키로 보관한다.
- **폐기 및 감사 로그**:
  - 사용자가 검수를 완료(`POST /api/documents/{review_session_id}/confirm`)하면 **동일 요청 처리 트랜잭션 내에서** `masked_text`만 DB에 저장하고 즉시 `EphemeralReviewStore.delete(review_session_id)`를 호출하며 `audit_logs`에 **`PII_REVIEW_COMPLETED_ORIGINAL_PURGED`**(원본 해시/바이트 크기만 기록, 원문 미저장) 이벤트를 남긴다.
  - 30분 내 미완료 시 백그라운드 청소 작업이 자동 파기하고 `PII_TEMP_EXPIRED_PURGED` 기록.
- **단일 기준본**: 공개 코퍼스(`statute`, `template`, `precedent`)는 원문, 사용자 업로드·가상 사건 문서(`case_doc`)는 **`masked_text`**가 인덱싱·Q&A·좌측 뷰어·인용 스팬 검증의 단일 기준본.

### 3.3 문서 결합 시 가명 인덱스 충돌 방지 (`DraftEntityBinding`)
- **문제**: 계약서 마스킹 시 `[인물A]`와 별도 사실관계 마스킹 시 `[인물A]`가 서로 다른 사람일 수 있어 결합 시 당사자 혼선 위험이 있음(PRD 4.1 ①).
- **데이터 모델**: 마스킹 완료 시 `documents.entity_placeholders` JSONB에 **비-PII 문맥 스니펫 1줄**과 토큰명만 저장:
  ```json
  [
    {"token": "[인물A]", "type": "PERSON", "context_hint": "임대인 [인물A]은 보증금을 수령한다"},
    {"token": "[인물B]", "type": "PERSON", "context_hint": "임차인 [인물B]은 2026년 입주한다"}
  ]
  ```
- **시나리오 B 결합 UX 및 정규화 규칙**:
  1. 사용자가 시나리오 B에서 기존 마스킹 문서를 1건 이상 첨부하고 사실관계 입력 검수를 마치면, **당사자 매칭·역할 확인 패널**이 필수 단계로 열린다.
  2. 각 문서의 토큰과 사실관계 토큰을 나란히 표시(문맥 힌트 포함)하고, 사용자가 케이스 통합 별칭(`임대인`, `임차인`, `제3자1`, `중개인` 등)으로 **동일인/별개인물 매핑(`draft_runs.entity_binding_json`)**을 확정해야 `다음 단계` 버튼이 활성화된다.
  3. 백엔드는 매핑 확정 후 각 소스의 텍스트 토큰을 **충돌 없는 케이스 통합 별칭**(예: `[케이스:임대인]`, `[케이스:임차인]`)으로 치환한 뒤에만 에이전트 프롬프트에 전달한다.

### 3.4 전 경로 마스킹 가드 (`PiiSanitizationMiddleware`)
- 적용 경계:
  1. 외부 LLM 추론 API 호출 직전(`LLMGateway` 1단계)
  2. 외부 임베딩 API 호출 직전(외부 어댑터 사용 시)
  3. 영구 DB 저장 직전(`audit_logs.detail_json`, `llm_response_cache`, `evals/replay_fixtures/`)
- 입력 경로별 검수 UX:
  - `문서 업로드`(A) · `사실관계 입력`(B): 자동 마스킹 + **항상 사용자 검수 필수**.
  - `단문 질의`(A) · `초안 수정/반려 피드백`(B): **LLM 재호출·저장 직전** 비-LLM PII 탐지 실행 → 탐지 건수가 `0`이면 바로 진행, `≥ 1`이면 조건부 확인 모달(마스킹 적용 / 수동 편집) 표시.

---

## 4. 다단계 서면 초안 Agent 및 독립 인용 재검증 (Phase 2)

### 4.1 결정론적 상태 머신 (`DraftWorkflowEngine`)
자유형 루프 에이전트(ReAct 등)는 토큰 폭주와 디버깅 어려움이 크므로, **단계별 상태 머신 + 단계별 DB 스냅샷(`draft_steps`)**으로 설계한다.

```mermaid
stateDiagram-v2
    [*] --> INPUT_FACTS
    INPUT_FACTS --> PII_REVIEW_AND_BINDING
    PII_REVIEW_AND_BINDING --> FACT_STRUCTURING: "검수·당사자 매칭 확정(원본 폐기)"
    FACT_STRUCTURING --> RETRIEVAL: "경량 모델"
    RETRIEVAL --> ISSUE_CHECKLIST: "조문·계약·판례 검색(토큰 0)"
    ISSUE_CHECKLIST --> DRAFT_GENERATION: "주력 모델"
    DRAFT_GENERATION --> INDEPENDENT_VERIFICATION: "주력 모델"
    INDEPENDENT_VERIFICATION --> PENDING_REVIEWER_APPROVAL: "1차 결정론 + 2차 독립 쌍 대조"
    PENDING_REVIEWER_APPROVAL --> APPROVED: "검토자 승인"
    PENDING_REVIEWER_APPROVAL --> REJECTED: "검토자 반려(피드백 조건부 PII 검사)"
    REJECTED --> DRAFT_GENERATION: "선택 단계 재실행(스냅샷 재사용)"
    APPROVED --> [*]
```

- **토큰 절감 효과**: 반려·재실행 시 전체 파이프라인을 다시 돌리지 않고 `DRAFT_GENERATION` 등 수정이 필요한 단계부터 스냅샷을 재사용해 실행한다.
- **최대 단계·재시도 상한**: 상태 전이당 LLM 자동 재시도 최대 `1회`(JSON 파싱 실패 한정), 전체 워크플로우 1회 실행당 LLM 호출 최대 `6회` 하드 캡.

### 4.2 2계층 독립 인용 재검증
1. **1차 검증 (결정론적 코드, 토큰 0)**: `CitationVerifier`로 `chunk_id`, `canonical_citation_id`, `quoted_span` 기준본 일치를 검증. 실패 인용은 즉시 격리(**미검증 인용 정상 노출 0건**).
2. **2차 검증 (독립 컨텍스트 LLM, Fresh Context)**:
   - 초안 생성 프롬프트·대화 이력을 **전혀 전달하지 않고**, 1차 통과한 `(claim_sentence, verified_source_snippet)` 쌍만 **경량 모델**에 배치 전달.
   - 출력 판정: `SUPPORTED` (`일치` 초록 배지) / `INSUFFICIENT` (`확인필요` 노랑 배지) / `CONTRADICTED` (`불일치` 빨강 배지) + 1문장 근거.
   - 2차 검증에서 `CONTRADICTED`·`INSUFFICIENT`가 나오면 정상 배지를 부여하지 않고 검토자에게 강제 강조 표시한다.

### 4.3 승인 직무 분리 (`ApprovalService`)
- `POST /api/drafts/{id}/approve` 및 `/reject` 가드:
  - `current_user.role != "reviewer"` → `403 FORBIDDEN`
  - `draft.author_id == current_user.id` → `403 SELF_APPROVAL_FORBIDDEN`
  - `draft.status != "PENDING_REVIEWER_APPROVAL"` → `409 INVALID_STATE`
- 승인/내보내기 응답에는 항상 `"본 초안에는 가명([케이스:임대인] 등)이 유지되며, 실제 제출용 실명 기입은 시스템 외부 수작업으로 진행해야 합니다."` 메타 문구를 동봉한다.

---

## 5. LLM Provider 게이트웨이 · 토큰 서킷브레이커 · 캐시/Replay

### 5.1 단일 진입점 및 직접 SDK 호출 금지
- 모든 LLM 호출은 `app/llm/gateway.py`의 `LLMGateway.complete(req)`만 통과한다.
- `anthropic`, `google.genai` SDK import는 `app/llm/providers/` 내부로만 제한하며, **정적 AST 테스트**(`tests/test_no_direct_llm_imports.py`)로 위반을 빌드/테스트 시점에 차단한다.

### 5.2 7단계 Fail-closed 실행 파이프라인

1. **PII 최종 스크러버**: `PiiSanitizationMiddleware` 통과. 미마스킹 주민번호 등 잔존 감지 시 `PiiLeakBlockedError` 즉시 차단.
2. **캐시 조회**:
   - 캐시 키: `sha256(provider, model, prompt_version, system_hash, messages_json, params_json)`.
   - **`req.purpose == "eval_repeat"`인 경우 LLM 응답 캐시 읽기를 무조건 Bypass**(저장만 허용). 임베딩 캐시는 유지.
   - 그 외 목적은 히트 시 토큰 소비 0으로 즉시 반환(`cache_hit=true`).
3. **`ALLOW_LIVE_LLM` 하드 게이트**:
   - 환경 변수 `ALLOW_LIVE_LLM` 기본값은 `false`.
   - `false`일 때: `LLM_MODE=mock|replay`면 Mock/Replay Fixture 반환(실호출 0), `live` 요청 시 즉시 `LiveLLMDisabledError` 차단.
4. **Pre-flight 예산·토큰 서킷브레이커 (`BudgetCircuitBreaker`)**:
   - DB `budget_policies`에서 `hard_stop_locked == true`이면 **즉시 `BudgetHardStopError` 차단**(폴백 절대 금지).
   - **요청당 상한**: `estimated_input_tokens <= max_input_tokens`, `max_output_tokens <= cap`, `step_count <= max_steps`, `retry_count <= max_retries`.
   - **임시 시연 상한(`demo_temp_cap`)**: `run_mode == "calibration_demo"`일 때 시연 전체 누적 상한 검사.
   - **작업 유형별 상한**: `qa_single` / `draft_agent` / `eval_run`(문항 수 × 반복 횟수 + 채점 호출 포함) 누적 검사.
   - **기간 누적 상한**: `daily_limit` / `monthly_limit` (현재 기간 누적 + 이번 요청 최악 추정치).
   - **경고·중단·보고**:
     - 기간 누적 **`80%`** 도달 시 `TOKEN_WARNING_80` 감사 로그 기록 및 응답 메타 `budget_warning=true` → UI 경고 배너 활성화.
     - **`100%`** 초과 예상 또는 실제 초과 시 DB 트랜잭션으로 `hard_stop_locked=true` 설정, `TOKEN_HARD_STOP_TRIGGERED` 감사 로그 기록, **`BudgetHardStopError`** 발생 + 구조화 리포트(`consumed_tokens`, `estimated_cost_usd`, `exceeded_scope`, `stopped_at_step`, `task_id`) 반환.
5. **Provider 호출 & 폴백 제한**:
   - 1순위 `Claude API` 호출 → **공급자 장애(`429`, `5xx`, `timeout`)에 한해서만** 2순위 `Gemini API` 폴백.
   - **`req.allow_fallback == false`** (모든 `eval_*` 및 `eval_repeat` 실행 고정)이면 장애 시 폴백하지 않고 실행 실패로 기록.
   - **`BudgetHardStopError`는 어떤 경우에도 폴백 트리거에서 제외**(즉시 중단).
6. **Post-flight 원장 정산 및 캐시 저장**:
   - `token_usage_ledger`에 실제 `input_tokens`, `output_tokens`, `estimated_cost_usd`, `provider`, `model`, `cache_hit`, `purpose`, `fallback_used`를 원자적 `INSERT`.
   - 실제 정산 후 기간 누적이 `100%` 이상이면 즉시 `hard_stop_locked=true` 전환.
   - 응답은 PII 스크러빙 통과본만 `llm_response_cache`에 저장.
7. **잠금 해제**:
   - Phase 1~2: 로컬 운영자 CLI `python -m app.cli budget unlock --scope daily --reason "<사유>"` (감사 로그 `TOKEN_HARD_STOP_RELEASED` 필수 기록).
   - Phase 3: `시스템·보안 관리자` 웹 콘솔에서 해제(`POST /api/admin/budget/unlock`, 동일 감사 로그 기록).

### 5.3 경량/주력 모델 라우팅 (`config/models.yaml` 외부화)
| 티어 | 적용 작업 | 비고 |
| --- | --- | --- |
| **경량 티어** | 사실관계 구조화(`FACT_STRUCTURING`), 2차 인용 쌍 대조(`INDEPENDENT_VERIFICATION`), Eval 보조(필요 시) | 토큰 단가 절감 · 지연 단축. 구체 모델 ID는 `config/models.yaml`에서 버전 고정. |
| **주력 티어** | 근거 강제 Q&A 최종 답변, 쟁점 체크리스트(`ISSUE_CHECKLIST`), 서면 초안 생성(`DRAFT_GENERATION`) | 법률 논리·단서/예외 해석 품질 우선. |

- 모델 단가표 역시 `config/models.yaml`에 버전별로 외부화하며, API 응답의 실측 토큰 수(`usage.input_tokens`, `usage.output_tokens`)를 기준으로 계산한다.

### 5.4 1회 실측 시연 기반 상한 보정 & 공급자 Spend Cap 이중 적용
- `config/budget.yaml` 초기 상태: `calibration_status: "pending"` (운영 상한 미확정, 임시 `demo_temp_cap`만 활성).
- **Phase 1 실측 시연 절차** (사용자 승인 후 `ALLOW_LIVE_LLM=true`):
  1. Q&A 대표 3건 + 시나리오 A 50문항 1회(또는 스모크 → 승인 후 본 실행) 실측.
  2. 실측 평균·P95 토큰량에 **여유율(예: 1.5x)**을 적용해 `qa_single`, `eval_run`, `daily`, `monthly` 운영 상한 확정.
  3. **Phase 2 실측 시연**: 서면 초안 대표 1건 실측 → 여유율 반영해 `draft_agent` 상한 보정 및 기간 누적 상한 재검토.
  4. 확정 직후 **Anthropic 콘솔 / Google AI Studio 콘솔의 월간 Spend Cap**을 앱 월간 상한의 2차 비상 안전망으로 병행 설정한다(앱 내부 Hard Stop = 1차 차단, 콘솔 Spend Cap = 2차 비상망).

---

## 6. DB 스키마 · 감사 로그 · REST API 명세

### 6.1 PostgreSQL 16 + `pgvector` 핵심 테이블

| 테이블 | 주요 컬럼 및 제약조건 |
| --- | --- |
| `users` | `id (UUID PK)`, `email (UNIQUE)`, `name`, `role ('practitioner'|'reviewer'|'admin')`, `password_hash`, `is_active`, `created_at` |
| `documents` | `id (UUID PK)`, `doc_key`, `doc_type ('statute'|'contract'|'precedent'|'case_doc')`, `title`, `source`, `effective_date`, `version`, `phase (1|2)`, `is_public_corpus (BOOL)`, `masked_text (TEXT NOT NULL)`, `entity_placeholders (JSONB)`, `file_sha256`, `uploaded_by (FK users)`, `created_at` — **원본 텍스트 컬럼 없음** |
| `document_chunks` | `id (UUID PK)`, `document_id (FK documents ON DELETE CASCADE)`, `canonical_citation_id (UNIQUE)`, `article_no`, `paragraph_no`, `is_special_clause (BOOL)`, `cross_references (JSONB)`, `content (TEXT NOT NULL)`, `kiwi_tokens_tsv (TSVECTOR, GIN index)`, `embedding (VECTOR(384), HNSW index)`, `char_start (INT)`, `char_end (INT)`, `span_sha256` |
| `qa_sessions` | `id (UUID PK)`, `user_id (FK)`, `selected_doc_ids (JSONB)`, `created_at` |
| `qa_messages` | `id (UUID PK)`, `session_id (FK)`, `query_masked (TEXT)`, `abstained (BOOL)`, `abstain_reason`, `answer_segments (JSONB)`, `rejected_citations (JSONB)`, `config_version`, `created_at` |
| `draft_runs` | `id (UUID PK)`, `author_id (FK users)`, `doc_type ('notice'|'review_opinion')`, `attached_doc_ids (JSONB)`, `facts_masked (TEXT)`, `entity_binding_json (JSONB)`, `status (ENUM state machine)`, `reviewer_id (FK users NULL)`, `reviewer_feedback_masked (TEXT NULL)`, `final_draft_json (JSONB NULL)`, `approved_at`, `created_at`, `updated_at` |
| `draft_steps` | `id (UUID PK)`, `draft_run_id (FK)`, `step_name`, `attempt_no`, `input_snapshot (JSONB)`, `output_snapshot (JSONB)`, `citation_report (JSONB)`, `created_at` |
| `eval_datasets` | `id (UUID PK)`, `name`, `scenario ('A'|'B'|'PII')`, `version`, `items_json (JSONB)`, `created_by (FK users)`, `updated_at` |
| `prompt_search_configs` | `id (UUID PK)`, `version_tag (UNIQUE)`, `prompts_json (JSONB)`, `search_params_json (JSONB)`, `is_active (BOOL)`, `updated_by (FK users)`, `created_at` |
| `eval_runs` | `id (UUID PK)`, `dataset_id (FK)`, `config_id (FK)`, `provider`, `model`, `repeat_count (INT)`, `cache_read_bypassed (BOOL)`, `metrics_json (JSONB)`, `error_tags_json (JSONB)`, `status`, `triggered_by (FK users)`, `created_at` |
| `budget_policies` | `id (UUID PK)`, `scope ('request'|'demo_temp'|'qa_single'|'draft_agent'|'eval_run'|'daily'|'monthly')`, `max_tokens (BIGINT NULL)`, `max_cost_usd (NUMERIC(10,4) NULL)`, `hard_stop_locked (BOOL DEFAULT false)`, `locked_reason`, `calibration_status ('pending'|'calibrated')`, `updated_by`, `updated_at` |
| `token_usage_ledger` | `id (UUID PK)`, `task_id`, `purpose`, `provider`, `model`, `input_tokens`, `output_tokens`, `estimated_cost_usd`, `cache_hit (BOOL)`, `fallback_used (BOOL)`, `user_id`, `created_at` *(Append-only)* |
| `llm_response_cache` | `cache_key (CHAR(64) PK)`, `provider`, `model`, `response_json (JSONB)`, `input_tokens`, `output_tokens`, `created_at` *(마스킹본 전용)* |
| `embedding_cache` | `text_sha256 (CHAR(64) PK)`, `model_name`, `embedding (VECTOR(384))`, `created_at` |
| `audit_logs` | `id (BIGSERIAL PK)`, `event_type (TEXT)`, `actor_id (UUID NULL)`, `actor_role`, `target_type`, `target_id`, `detail_json (JSONB, 마스킹 전용)`, `created_at` *(Append-only, UPDATE/DELETE 권한 차단)* |

### 6.2 감사 로그 이벤트 유형 (`audit_logs.event_type`)
1. `DOCUMENT_UPLOADED`
2. `PII_REVIEW_COMPLETED_ORIGINAL_PURGED`
3. `PII_TEMP_EXPIRED_PURGED`
4. `QA_GENERATED` / `QA_ABSTAINED`
5. `DRAFT_CREATED` / `DRAFT_STEP_EXECUTED`
6. `DRAFT_MODIFIED` (수정·재호출 포함)
7. `DRAFT_APPROVED` / `DRAFT_REJECTED`
8. `EVAL_DATASET_UPDATED`
9. `CONFIG_UPDATED` (프롬프트·검색 설정 변경)
10. `PII_RULE_UPDATED`
11. `RBAC_ROLE_UPDATED`
12. `TOKEN_WARNING_80`
13. `TOKEN_HARD_STOP_TRIGGERED`
14. `TOKEN_HARD_STOP_RELEASED` (Phase 1~2 로컬 운영자 `actor_role='local_operator'` 포함)

### 6.3 REST API 명세 (Phase별)

| Phase | Method & Path | 기능 | 허용 역할 |
| --- | --- | --- | --- |
| P1 | `POST /api/documents/upload` | 파일 파싱·스캔 PDF 차단·PII 탐지 → `review_session_id` 반환(원본은 임시 저장) | `practitioner`, `reviewer` |
| P1 | `POST /api/documents/{review_session_id}/confirm` | 마스킹 검수 확정 → `masked_text` 저장·임시 원본 즉시 폐기·인덱싱 | `practitioner`, `reviewer` |
| P1 | `GET /api/documents` / `GET /api/documents/{id}` | 기준본 문서 목록·본문·청크 오프셋 조회 | 전체 인증 역할 |
| P1 | `POST /api/qa/check-pii` | 단문 질의 LLM 호출 전 PII 사전 탐지(조건부 확인용) | `practitioner`, `reviewer` |
| P1 | `POST /api/qa/ask` | 하이브리드 RAG + `LLMGateway` + `CitationVerifier` 답변/보류 | `practitioner`, `reviewer` |
| P1 | `GET /api/budget/status` | 실시간 일/월 누적 사용량, 80% 경고, Hard Stop 잠금 상태 | 전체 인증 역할 |
| P2 | `POST /api/drafts` | 사실관계 입력 → 임시 PII 검수 세션 생성 | `practitioner`, `reviewer` |
| P2 | `POST /api/drafts/{id}/confirm-pii-and-binding` | 사실관계 마스킹 확정 + 문서 결합 당사자 매칭(`DraftEntityBinding`) 확정 | `practitioner`, `reviewer` |
| P2 | `POST /api/drafts/{id}/run` | 워크플로우 실행/재개(스냅샷 기반) | `practitioner`, `reviewer` |
| P2 | `POST /api/drafts/{id}/revise` | 초안 수정 요청(피드백 조건부 PII 검사 포함) | `practitioner`, `reviewer` |
| P2 | `POST /api/drafts/{id}/approve` · `/reject` | 최종 승인/반려(자가 승인 403 차단) | **`reviewer` 전용** |
| P3 | `GET/POST/PUT /api/evals/datasets` | 골든·적대적 평가셋 조회/변경(감사 로그 필수) | 조회 전체 / 변경 **`reviewer`** |
| P3 | `GET/POST/PUT /api/configs` | 프롬프트·검색 설정 버전 관리(감사 로그 필수) | 조회 전체 / 변경 **`reviewer`** |
| P3 | `POST /api/evals/runs` · `GET /api/evals/runs/compare` | Eval 실행(승인 플래그 필수, 응답 캐시 읽기 금지) · A/B 비교 | **`reviewer`** |
| P3 | `GET /api/admin/audit-logs` | 감사 로그 필터·페이지네이션 조회 | **`admin`** |
| P3 | `GET/PUT /api/admin/pii-rules` | PII 정규식·Allowlist 규칙 관리 | **`admin`** |
| P3 | `PUT /api/admin/budget/policies` · `POST /api/admin/budget/unlock` | 토큰 상한 조정 및 Hard Stop 잠금 해제 | **`admin`** *(P1~2 CLI 대행)* |
| P3 | `GET/PUT /api/admin/users/{id}/role` | RBAC 역할 관리 | **`admin`** |
| P3 | `GET /api/roi/summary` | E2E 작업 시간 절감·오류 유형 집계 리포트 | `reviewer`, `admin` |

---

## 7. 평가셋 세부 명세 (Phase 1~3)

### 7.1 시나리오 A 평가셋 (`evals/scenario_a_50.json`, 총 50문항, Phase 1~3)
- **문항 구성 (정상 35 : 적대적 15)** — PRD 2장 분모 규칙 정합:
  - **정상 골든 문항 (`35문항`, 단일 정답 + 필수 인용 ID)**:
    - `주택임대차보호법`·`민법 임대차` 조문 해석: `15문항`
    - 표준임대차계약서 조항·특약 대조: `12문항`
    - 단서(`다만`)·예외·준용(`제O조를 준용한다`) 트랩 문항: `8문항`
  - **적대적 보류 문항 (`15문항`, 기대 결과 `abstained=true`)**:
    - 범위 외 법령(상가임대차·근로기준법·형법 등): `6문항`
    - 존재하지 않는 조문·허위 판례 유도 질문: `5문항`
    - 사실관계·전제 부족 질문: `4문항`
- **문항 스키마**:
  ```json
  {
    "id": "A-001",
    "category": "statute_exception",
    "is_adversarial": false,
    "question": "임대인이 실거주를 이유로 갱신요구를 거절한 뒤 제3자에게 임대한 경우...",
    "expected_abstain": false,
    "expected_keywords_or_facts": ["손해배상", "제6조의3 제5항"],
    "expected_citation_ids": ["statute:kr-housing-lease-act:2026-01-01:제6조의3:제5항"],
    "verified_by_human": true
  }
  ```
- **재현성 판정 (`Eval 회귀 평가`, 3회 반복, LLM 응답 캐시 읽기 금지, 폴백 금지)**:
  - `전체 문항 통과율` (분모 `50`): `max - min ≤ 2.0%p` (≤ 1문항 변동).
  - 하위 집합 지표(`정상 35문항`, `적대적 15문항`): `max - min ≤ 1문항` 변동.
  - `인용 원문 존재·스팬 일치율` (분모 전체 인용 건수): `max - min ≤ 2.0%p`.

### 7.2 시나리오 B 초안 평가셋 (`evals/scenario_b_drafts.json`, 6건, Phase 2~3)
- **문항 구성 (`6건`)**:
  - 주택임대차 내용증명 초안 `4건` (보증금 반환, 묵시적 갱신 해지, 계약갱신요구권 행사, 수선의무)
  - 임대차 계약 검토 의견서 `2건` (불리한 특약 점검, 중도해지/위약금 조항)
  - 이 중 **`4건`은 기존 마스킹 계약서 + 신규 사실관계 결합 케이스**(`DraftEntityBinding` 가명 충돌 방지 검증 포함).
- **루브릭 채점 항목 (5축, 각 0/1/2점)**: ① 당사자 혼선 0건(필수 통과), ② 핵심 쟁점 완전성, ③ 인용 존재·스팬 100%(미검증 노출 0건), ④ 인용 논리 부합, ⑤ 서면 구조·법적 한계/가명 안내 고지.
- **실행 정책**: 토큰 소비 억제를 위해 **기본 1회 실행 + 사람 루브릭 검수**를 표준으로 하고, 반복 편차 확인이 필요할 때만 대표 `2건`에 한해 사용자 승인 후 3회 반복을 수행한다.

### 7.3 PII 벤치마크 (`evals/pii_benchmark.json`, Phase 1, 토큰 0)
- 삽입 PII `≥ 100건`(성명·주민번호·연락처·이메일·계좌·주소 등) + 법률 오탐 트랩 `≥ 50건`(법조문·사건번호·금액·날짜·공공기관).
- 비-LLM 결정론적 파이프라인이므로 3회 반복 대상에서 제외하고 `코드 회귀 테스트`마다 실호출 0으로 자동 검증한다.

---

## 8. 현업 수준 UI/UX 설계 명세

- **Global Shell (전 화면 공통)**:
  - 좌측 슬림 내비게이션 (`문서 검토` · `서면 초안` · `평가 콘솔(P3)` · `보안/관리(P3)`), 현재 사용자 역할 배지(`실무자` / `검토자` / `보안 관리자`).
  - 상단 고정 배너: `"법률 자문 아님(검토용 보조 도구) — 모든 산출물은 원문 근거 확인 및 사람 승인이 필요합니다."`
  - 상단 우측 **실시간 토큰/예산 게이지**: 일/월 누적 진행률 표시, `80%` 도달 시 호박색 경고 배너, `100%` Hard Stop 시 적색 잠금 모달(소비량·초과 항목·중단 지점 표시).
- **Phase 1 — Split View 문서 검토 워크스페이스**:
  - 좌측(55%): **기준본 문서 뷰어**(공개 코퍼스 원문 / 업로드 문서 마스킹본) + 조문/특약 목차 트리 + 인용 클릭 시 정확한 문자 오프셋(`char_start`~`char_end`) 자동 스크롤·하이라이트.
  - 우측(45%): 탭 전환(`PII 마스킹 검수` / `근거 Q&A`). 검수 화면은 탐지 항목 리스트·유형 필터·수동 마스킹 드래그 선택·*"검수 완료 시 업로드 원본은 즉시 폐기됩니다"* 확인 체크박스 포함. Q&A 화면은 정상 인용 배지(클릭 시 좌측 점프)와 `검증 실패/미확인` 격리 경고 영역을 시각적으로 분리.
- **Phase 2 — 다단계 서면 초안 워크스페이스**:
  - 상단 단계 스텝퍼(`입력 → 검수·매칭 → 정리 → 검색 → 쟁점 → 초안 → 재검증 → 승인`).
  - 문서 결합 시 **당사자 매칭·역할 확인 모달**(문서별 가명 토큰 + 문맥 1줄 힌트 ↔ 통합 역할 드롭다운).
  - 초안 인용 배지 3색(`일치` 초록 / `확인필요` 노랑 / `불일치` 빨강), 우측 하단 검토자 전용 `승인` / `반려` 액션 바(작성자 화면에서는 비활성 + 사유 툴팁).
  - 승인·내보내기 화면에 `"가명 유지 · 실제 제출용 실명 기입은 시스템 외부 수작업"` 안내 카드 고정.
- **Phase 3 — Eval · 거버넌스 · ROI 콘솔**:
  - Eval A/B 비교 테이블(지표별 증감·하위 집합 문항 변화량 표시) 및 오류 유형 태깅(`환각`/`누락`/`과잉보류`/`인용오용`).
  - 관리자 감사 로그 필터 뷰어, PII 규칙 편집기, RBAC 관리, 토큰 상한 조정 및 Hard Stop 해제 패널.
  - ROI 요약 카드(수기 기준 vs 보조 도구 E2E 완료 시간, 승인·반려율).

---

## 9. 테스트 전략 및 `REVIEWER` 검토 요청 포인트

### 9.1 실호출 0 테스트 강제 장치 (`backend/tests/conftest.py`)
- `pytest` 시작 시 `ALLOW_LIVE_LLM=false` 강제 주입 + 외부 LLM 도메인(`api.anthropic.com`, `generativelanguage.googleapis.com`) 아웃바운드 HTTP 요청 차단 fixture.
- `test_no_direct_llm_imports.py`: `app/llm/providers/` 외 영역에서 SDK 직접 import 발견 시 실패.
- 핵심 자동 테스트(실호출 0):
  1. 스캔 PDF 차단(`422`) · `HWP` 차단(`415`)
  2. 법률 청커 단서(`다만`) 병합 · 준용(`cross_references`) 추출 · 특약 플래그
  3. PII 벤치마크 Recall `≥ 98%` / Precision `≥ 90%` · Allowlist 오탐 방어
  4. 검수 완료 즉시 `EphemeralReviewStore` 폐기 + DB 내 원본 텍스트 부재 확인
  5. `DraftEntityBinding` 서로 다른 문서 `[인물A]` 충돌 분리 확인
  6. `CitationVerifier` 미검증 인용 격리(`노출 0건`) + 전체 실패 시 보류 자동 강등
  7. `DraftWorkflowEngine` 상태 전이 + 자가 승인 `403` 차단
  8. `LLMGateway` 7단계: `ALLOW_LIVE_LLM=false` 차단, `eval_repeat` 응답 캐시 읽기 Bypass, `80%` 경고, `100%` Hard Stop 및 폴백 우회 금지, `eval` 장애 시 폴백 금지

### 9.2 클로드(`REVIEWER`) 중점 검토 요청 포인트
1. **DB 선택**: `PostgreSQL 16 + pgvector` (Docker Compose) vs 개발 편의용 `SQLite + 로컬 벡터` 중 구현 환경 적합성.
2. **임베딩**: 기본 로컬 CPU 모델(`intfloat/multilingual-e5-small`, 384차원)의 한국어 법률 검색 품질·속도 타당성 및 외부 임베딩 API 선택 옵션 필요성.
3. **로컬 한국어 NER**: Phase 1에서 채택할 경량 CPU NER 모델/라이브러리의 설치 복잡도·메모리·정확도 리스크.
4. **가명 충돌 방지 UX/스키마**: `DraftEntityBinding`의 비-PII 문맥 힌트 1줄 추출 시 **다른 PII가 힌트에 섞일 위험**과 방어 설계.
5. **평가셋 세부 비율 및 반복 전략**: 시나리오 A `35:15` 비율 및 B `6건`(기본 1회 + 대표 2건 선택 반복)의 통계·비용 균형.
