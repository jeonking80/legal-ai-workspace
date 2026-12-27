# 리걸AI 워크스페이스 기술 설계서 (Tech Design) — v1.0 확정본

- **상태**: **확정본 v1.0** (`REVIEWER` v0.2 조건부 승인 반영 · 해당 diff 최종 확인 후 Phase 1 구현 착수)
- **기준 문서**: [PRD.md](PRD.md) v1.0 확정본 (commit `c255fe3`), [AGENTS.md](../AGENTS.md) (commit `c3be186`), `docs/TECH_DESIGN.md` v0.2 (`64eee91`), `REVIEWER` 조건부 승인 (Supermemory `fFLKTPmwo4D6mczkrwfrLX`)
- **대상 도메인**: `주택임대차` (`주택임대차보호법` · `민법 임대차` · 표준임대차계약서 · Phase 2 관련 공개 판례 10~20건 정적 스냅샷)
- **범위**: PRD 8.3 인계 항목 전체 · v0.1 검토 20건 · v0.2 조건부 승인 보완 13건(중간 6 · 낮음 7) 반영 완료

---

## 1. 기술 스택 및 시스템 아키텍처

### 1.1 기술 스택 선정 (v1.0)

| 계층 | 선정 기술 | 선정 근거 |
| --- | --- | --- |
| **Backend API** | `Python 3.12` · `FastAPI` · `Pydantic v2` · `SQLAlchemy 2.0 (async)` · `Alembic` | 한국어 NLP/PDF/DOCX 생태계(`kiwipiepy`, `pypdfium2`, `pypdf`, `python-docx`), LLM SDK, Eval 스크립트 단일 언어 통합. 비동기 I/O 및 구조화 JSON 검증 내장. |
| **PDF 파서** | **`pypdfium2`** (Apache-2.0 / BSD-3-Clause) 기본 + **`pypdf`** (BSD) 보조 | AGPL-3.0 네트워크 카피레프트 리스크가 있는 패키지를 배제하고 허용적(Permissive) 라이선스 파서로 통일. |
| **Frontend UI** | **`Next.js 16 (App Router, TypeScript)`** · `Tailwind CSS` · `shadcn/ui` | 공식 지원 정책상 직전 메이저 보안 지원 종료(2027-01-31)에 대비해 LTS가 2028년 말까지 연장된 Next.js 16 채택. 현업 법률 워크스페이스 UI 구축에 적합. |
| **DB · 벡터 · 키워드** | `PostgreSQL 16` + `pgvector` (Docker Compose 로컬 구동) | 관계형 데이터·벡터·키워드를 단일 DB 트랜잭션으로 통합. **초기 코퍼스 규모에서는 근사 인덱스 없이 정확 코사인 검색(Sequential Scan) 사용**(대규모 확장 시점, 예: 세그먼트 50,000건 초과 시 근사 인덱스 전환 검토). |
| **DB 계정 분리** | `app_owner` (마이그레이션 전용) vs `app_runtime` (런타임 전용) vs `app_console` (평가 화면 전용, 0008) | `app_runtime` 계정에 `audit_logs`·`token_usage_ledger`의 `UPDATE`/`DELETE` 권한을 원천 회수해 Append-only 무결성을 DB 수준에서 보장. |
| **한국어 키워드 토크나이저** | `kiwipiepy` (경량 로컬 형태소 분석 + 조문 패턴 정규식 보조) | 색인/질의 시 형태소·조문번호 토큰을 공백 분리해 `tsvector`(GIN 인덱스)에 저장 후 RRF 결합(순위 산정 전용). |
| **Embedding** | `EmbeddingProvider` 추상화 — 기본값 **로컬 CPU 다국어 임베딩** (`intfloat/multilingual-e5-small`, 384차원, 최대 512토큰) | 외부 전송 0 · API 비용 0 · 결정론적 재현성. **`"query: "` / `"passage: "` 접두어 필수**, **Parent-Child 세그먼트(≤450토큰) 분할로 잘림 방지**. Phase 1 `Recall@K` 기준 미달 시 장문(8,192토큰) 로컬 모델(`BAAI/bge-m3`) 비교 전환. *외부 임베딩 API는 인터페이스만 정의하고 구현은 보류.* |
| **PII 탐지** | **규칙/정규식 + 로컬 한국어 NER 혼합** (비-LLM, 외부 API 호출 0) | 1차 결정론적 정규식 + 체크섬 + Allowlist(생년월일 제외) / 2차 경량 로컬 한국어 NER. **선정 기준: 허용적 라이선스(비-AGPL) · 메모리 상한 · CPU 지연 · 리비전 해시 고정**. NER 미설치·로드 실패 시 업로드 차단(Fail-closed). |
| **LLM Provider** | **1순위 Claude API (Anthropic) → 2순위 Gemini API (Google)** | `LLMGateway` 단일 추상 계층으로 감싸고, `ALLOW_LIVE_LLM=false` 기본 Fail-closed 차단 강제. |
| **테스트 · 품질 도구** | `pytest` + `respx`/`monkeypatch` (외부 HTTP 전체 기본 차단), `Playwright`/`Vitest` (UI), `ruff` + `mypy` | 모든 `코드 회귀 테스트`는 실호출 0(Mock/Replay 전용). |

### 1.2 전체 아키텍처

```mermaid
flowchart TD
    UI["Next.js 16 Workspace UI (Split View / Stepper / Console)"]
    API["FastAPI Backend (Auth / RBAC / Audit / Budget Guard)"]
    EP["EphemeralReviewStore (원본 임시보관, TTL 30분, DB 커밋 후 폐기)"]
    PII["PII Engine (정규식 + 로컬 한국어 NER Fail-closed + Allowlist)"]
    ING["Ingestion & Legal Chunker (pypdfium2/DOCX/MD + 세그먼트/인용단위 분리)"]
    RAG["Hybrid Retriever (정확 코사인 Max-pool + kiwipiepy/FTS + RRF)"]
    CV["CitationVerifier (허용청크·ID대응·역변환·최소길이·Claim 격리)"]
    WF["DraftWorkflowEngine (상태 머신 + PAUSED_BUDGET/USER_EDITING)"]
    BIND["DraftEntityBinding (문서별 1:1 단사 매핑 · 가명 충돌 방지)"]
    EVAL["Eval Runner (dev_tuning_10 / A 50문항 / B 6건 / Phase 3 콘솔)"]
    GW["LLMGateway (예약·정산·오류분류·7단계 Fail-closed Pipeline)"]
    DB["PostgreSQL 16 + pgvector (app_runtime Append-only 권한 분리)"]
    CLAUDE["Claude API (1순위)"]
    GEMINI["Gemini API (2순위 · 일시 장애 폴백 전용)"]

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
├── docker-compose.yml              # PostgreSQL 16 + pgvector (app_owner/app_runtime 초기화)
├── config/
│   ├── models.yaml                 # 경량/주력 모델 티어 · 단가표 · 임베딩 모델 리비전
│   ├── budget.yaml                 # 작업별/기간별/임시 시연 상한 설정(1회 실측 후 확정)
│   └── pii_model.yaml              # NER 모델 리비전(예외 규칙은 0010 부터 DB)
├── corpus/
│   └── housing_lease/
│       ├── manifest.json           # 출처·시행일/선고일·버전·sha256·phase(1|2)
│       ├── statutes/               # Phase 1: 주택임대차보호법, 민법 임대차 발췌
│       ├── templates/              # Phase 1: 표준임대차계약서
│       └── precedents/             # Phase 2: 공개 판례 10~20건 정적 스냅샷
├── evals/
│   ├── dev_tuning_10.json          # 임계치·프롬프트 튜닝 전용(과적합 방지)
│   ├── scenario_a_50.json          # 시나리오 A 50문항 Holdout (정상 35 : 적대적 15)
│   ├── scenario_b_drafts.json      # 시나리오 B 6건 (루브릭 포함)
│   ├── pii_benchmark.json          # 삽입 PII 100+건 & 오탐 트랩 50+건
│   └── replay_fixtures/            # Mock/Replay 전용(실응답 캐시와 물리 분리)
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── cli.py                  # ingest / eval / demo / budget unlock
│   │   ├── api/                    # FastAPI routers (Auth + Phase 1~3)
│   │   ├── core/                   # config, auth(Argon2id/cookie), RBAC, audit, exceptions
│   │   ├── db/                     # SQLAlchemy models, migrations (Alembic)
│   │   ├── pii/                    # regex, ner(fail-closed), allowlist, ephemeral_store, sanitizer
│   │   ├── ingestion/              # pypdfium2/pypdf/docx, scanned_pdf_guard, legal_chunker
│   │   ├── retrieval/              # embedding_provider, segmenter, kiwi_tokenizer, hybrid_search
│   │   ├── citations/              # unit_extractor, verifier
│   │   ├── agents/                 # draft_workflow, entity_binding, independent_verifier
│   │   ├── llm/
│   │   │   ├── gateway.py          # 유일한 LLM 호출 진입점
│   │   │   ├── circuit_breaker.py  # 원자적 예약·정산·3단계 스코프 차단
│   │   │   ├── error_classifier.py # 지출 한도/결제 vs 일시 장애 분류
│   │   │   ├── cache.py            # 실응답 전용 캐시 (eval_* 읽기 Bypass)
│   │   │   └── providers/          # claude.py, gemini.py, mock.py (외부 직접 import 금지)
│   │   └── eval/                   # runner, grader, metrics, repeatability
│   └── tests/                      # conftest.py (ALLOW_LIVE_LLM=false + 외부 HTTP 전체 차단)
└── frontend/
    └── src/
        ├── app/                    # login, documents(P1), drafts(P2), eval/admin(P3)
        ├── components/             # design system, split-viewer, pii-reviewer, badges
        └── lib/                    # typed API client, budget banner state
```

---

## 2. 법률 문서 인제스천 · 청킹 · 임베딩 · 세부 인용 스키마

### 2.1 파일 파서 및 스캔 PDF Fail-fast 차단
- 지원 확장자: `.pdf`, `.docx`, `.md`, `.txt` (그 외 `HWP`/`HWPX` 등은 `UNSUPPORTED_FILE_FORMAT` HTTP `415` 반환 및 *"사전 변환 후 등록"* 안내).
- PDF 텍스트 레이어 검사 (`pypdfium2` 기본, `pypdf` 보조):
  - 페이지별 추출 문자 수(공백 제외)가 최소 임계치 미만(평균 `< 30자/페이지` 또는 전체 `< 50자`)이면 빈 문서를 인덱싱하지 않고 `SCANNED_PDF_UNSUPPORTED` HTTP `422`로 즉시 차단.
- 정적 코퍼스(`corpus/housing_lease/manifest.json`) 스키마: `doc_key`, `doc_type`, `title`, `source`, `effective_date`, `version`, `phase (1|2)`, `path`, `sha256`.

### 2.2 3계층 분리: 검색 청크(`document_chunks`) · 임베딩 세그먼트(`embedding_segments`) · 인용 단위(`citation_units`)
조 전체 청크(≤1,200자)나 단서 병합 청크에 항 단위 인용 ID가 매핑되지 않던 문제와 512토큰 임베딩 잘림 문제를 동시에 해결하기 위해 3개 테이블로 분리한다.

| 계층 (테이블) | 역할 | 규칙 |
| --- | --- | --- |
| **검색 청크** (`document_chunks`) | LLM 컨텍스트에 주입하는 **문맥 보존 단위** | - **`statute` (법령)**: `제N조(제목)` 단위(≤1,200자는 1청크; 초과 시 항 분할 + 조 제목/상위 본문 prepend + `"다만"`·`"그러나"`·`"전항"`·`"제M항에도 불구하고"` 단서·예외 항은 직전 본문 항과 강제 병합). `"제O조를 준용한다"` 패턴은 `cross_references` JSONB에 저장하며 코퍼스 외 법령은 `{"ref": "...", "in_corpus": false}`(`"코퍼스 외 참조"`)로 표시.<br>- **`contract` (계약서)**: `제N조`, `특약사항 제K항`(`is_special_clause=true`), `별표` 단위.<br>- **`precedent` (판례, Phase 2)**: 사건 메타 + `판시사항` + `판결요지 [N]`(사건번호·선고일·법원명 prepend).<br>- **`case_doc` (사건 문서·사실관계)**: `masked_text` 기준 문단·날짜별 타임라인 단위(500~800자, 오버랩 10~15%). |
| **임베딩 세그먼트** (`embedding_segments`) | 512토큰 한도 내 **무손실 벡터 색인 단위** | - 부모 `document_chunks`를 **모델 토크나이저 기준 최대 `450토큰` 이하**(문장·항 경계 우선, 오버랩 50토큰)로 분할하고 **`"passage: "` 접두어를 포함한 실제 입력 토큰 수가 `512` 이하**인지 검사.<br>- 초과 시 Silent Truncation을 금지하고 **`EmbeddingTokenLimitError`로 색인 즉시 실패(Fail-fast)**. |
| **인용 단위** (`citation_units` + **`chunk_citation_units`**) | 조·항·호 단위 **결정론적 인용 식별자·오프셋 기준 (N:M 매핑)** | - `document_chunks` 내부의 세부 조·항·호·특약·판결요지·문단마다 독립 `citation_units` 행을 생성(`canonical_citation_id UNIQUE`, `char_start`, `char_end`, `span_sha256`, `content`)하고, 조 분할 시 상위 본문 prepend·`case_doc` 10~15% 오버랩으로 **한 인용 단위가 여러 청크에 속할 수 있으므로 다대다 연결 테이블 `chunk_citation_units(chunk_id, citation_unit_id)`**로 연결한다.<br>- **포함 범위 규칙**: 항 단위(`제6조의3:제1항`)의 `content`는 **항 본문 + 하위 호 및 단서 전체**를 포함하고, 호 단위(`제6조의3:제1항:제1호`)는 **해당 호 텍스트만** 별도 `citation_unit`으로 등록한다. |

### 2.3 하이브리드 검색 (정확 코사인 Max-pool + `kiwipiepy`/FTS + RRF)
1. **키워드 검색**: 색인/질의 텍스트를 `kiwipiepy`로 명사·동사 어간 + 조문 패턴(`제3조`, `제6조의3`, `2020다12345`) 토큰으로 변환해 `document_chunks.kiwi_tokens_tsv`(GIN 인덱스) 검색 수행.
2. **의미 검색**: 질의에 **`"query: "` 접두어**를 붙여 384차원 벡터 생성 → `embedding_segments`에 **정확 코사인 유사도(Sequential Scan)** 수행 → 부모 `document_chunk_id`별 최고 유사도로 Max-pool 집계(Top-K=20).
3. **결합 및 필터**: RRF(`score = 1/(k + r_vec) + 1/(k + r_fts)`, `k=60`)는 **순위 결합 전용**으로만 사용해 상위 `N=6~8` 부모 청크 선별(Phase 1은 `phase <= 1` 코퍼스 + 접근 권한 있는 선택 문서만 대상).
4. **보류 1차 신호 (RRF 제외)**: RRF는 순위만 반영하므로 보류 판단에서 **완전히 제외**한다. 검색 결과가 0건이거나 **`max_cosine_sim`과 키워드/조문번호 일치 점수가 `evals/dev_tuning_10.json`으로 보정한 임계치 미만**이면 저신뢰/보류 경로로 유도한다.
5. **Phase 1 검색 품질 게이트**: `Recall@6` / `Recall@8`을 측정해 임계치 미달 시 장문 로컬 임베딩 모델(`BAAI/bge-m3`, 1024차원)과 비교한다. *(전환 시 Alembic 벡터 차원 마이그레이션 `VECTOR(384) → VECTOR(1024)` 및 `embedding_segments` 전체 재색인 필수.)*

### 2.4 세부 인용 식별 스키마 및 결정론적 `CitationVerifier`
- **표준 인용 식별자 (`citation_units.canonical_citation_id`)**:
  - 법령: `statute:{doc_key}:{effective_date}:제{art}조[:제{para}항][:제{item}호]`
  - 계약서: `contract:{doc_id}:v{ver}:{제N조|특약K|별표M}`
  - 판례(Phase 2): `precedent:{court}:{case_no}:{판시사항|판결요지N}`
  - 사건 문서: `case_doc:{doc_id}:v{ver}:p{para}`
- **LLM 출력 계약 (Structured JSON)**:
  ```json
  {
    "abstained": false,
    "abstain_reason": null,
    "conclusion_polarity": "affirmative",
    "answer_segments": [
      {
        "claim": "주장 문장",
        "citations": [
          {
            "chunk_id": "uuid",
            "canonical_citation_id": "statute:kr-housing-lease-act:2026-01-01:제6조의3:제5항",
            "quoted_span": "기준본에 포함된 연속 인용 구절"
          }
        ]
      }
    ]
  }
  ```
  - `conclusion_polarity` 허용 값: `"affirmative"` | `"negative"` | `"conditional"` | `"not_applicable"` (`abstained=true`일 때 `"not_applicable"` 고정).
- **결정론적 검증 (`CitationVerifier.verify()`, 토큰 0 — 6단계)**:
  1. **허용 청크 제한**: `chunk_id`가 실제 프롬프트에 주입된 `allowed_prompt_chunk_ids`에 포함되는지 확인(미주입 청크 인용 차단).
  2. **ID 상호 대응 확인 (N:M)**: `citation_units`에 `canonical_citation_id`가 실존하고, **`chunk_citation_units`에 `(citation.chunk_id, unit.id)` 연결 행이 존재하는지** 확인.
  3. **시나리오 B 전 가명 역변환**: 인물(`[케이스:임대인1]` 등) 및 비인물(`[문서1:주소1]`, `[케이스:목적물주소1]`, `[문서1:연락처1]`, `[문서1:계좌1]` 등) 별칭으로 치환된 텍스트에서 생성된 `quoted_span`은, 해당 문서의 **1:1 단사 역매핑(`DraftEntityBinding`)**을 통해 원래 문서 가명 토큰(`[인물A]`, `[주소1]` 등) 기준으로 역변환한 뒤 기준본과 비교하고 원문 기준 오프셋(`char_start`~`char_end`)을 산출한다.
  4. **최소 길이 · 무의미 구절 차단**: 공백·문장부호 제외 `quoted_span` 길이가 **`≥ 8자`**여야 한다(단, 인용 단위 `unit.content` 자체가 8자 미만인 단문 조항/특약에 한해 단위 전문 완전 일치를 예외 허용). 단독 일반 명사(`임대인`, `임차인`, `보증금`)나 가명 토큰 단독(`[인물A]`, `[주소1]`) 인용은 즉시 거부.
  5. **정규화 부분문자열 일치**: 공백·줄바꿈 정규화 후 `unit.content`의 연속 부분문자열인지 대조해 기준본 오프셋과 `span_sha256` 계산.
  6. **Claim 단위 격리 및 전체 실패 보류 강등**:
     - 개별 `citation` 실패 → `rejected_citations`로 격리(**미검증 인용 정상 노출 0건**).
     - 개별 `claim` 내 유효 인용이 `0건`이면 해당 `claim`은 **정상 근거 문장으로 노출하지 않고 숨김 또는 `"근거 미확인"` 경고로 강제 분리**.
     - 답변(`abstained=false`) 전체에서 유효 인용을 가진 `claim`이 `0건`이면 답변 상태를 **`abstained=true` (`reason="CITATION_VERIFICATION_FAILED"`)로 자동 강등**.

---

## 3. PII 비식별화 · 임시 원본 폐기 · 가명 충돌 방지

### 3.1 PII 탐지 파이프라인 (정규식 + 로컬 한국어 NER + Allowlist)
1. **1차 정규식(결정론적, 체크섬 검증)**: 주민/외국인등록번호(체크섬), 휴대전화/유선전화, 이메일, 계좌번호, 사업자등록번호, 카드번호(Luhn), 도로명/지번 주소 패턴.
2. **법률 오탐 방어 Allowlist (`pii_rule_versions`)**:
   - `제\d+조(의\d+)?`, `제\d+항`, 사건번호(`\d{4}[가-힣]{1,2}\d+`), 계약/법령 날짜·기간, 보증금/차임 금액, 공공기관명.
   - **생년월일 보호 우선순위**: `"생년월일"`, `"출생"`, `"출생일"`, `"주민등록번호"` 문맥과 결합된 날짜, 6자리 숫자(예: `850101`), 또는 **성명/인물 엔티티 직후 괄호 내 날짜(예: `홍길동(1985.03.12)`)**는 **날짜 Allowlist에서 명시적으로 제외**하고 항상 PII로 탐지한다.
3. **2차 로컬 한국어 NER (비-LLM, CPU 추론, Fail-closed)**:
   - 선정 기준: 허용적 라이선스(비-AGPL) · 메모리 상한 · CPU 지연 · Hugging Face 리비전 SHA 고정(`config/pii_model.yaml`).
   - Phase 1 구현 시 `evals/pii_benchmark.json`으로 후보 비교 후 확정(Recall `≥ 98%`, Precision `≥ 90%`).
   - **Fail-closed 원칙**: NER 모델이 미설치되었거나 로드에 실패하면 정규식 단독으로 우회하지 않고 **`PiiEngineUnavailableError`로 업로드 및 사실관계 접수를 즉시 차단**.
4. **치환 규칙 (유형+인덱스형 가명, 복원 매핑 영구 미저장)**:
   - 동일 문서/세션 내 정규화된 동일 표면형에 일관된 토큰 부여: `[인물A]`, `[인물B]`, `[연락처1]`, `[주소1]`, `[계좌1]`, `[식별번호1]`. 복원용 `원본 ↔ 가명` 매핑 테이블은 영구 DB에 생성하지 않는다.

### 3.2 `EphemeralReviewStore` (원본 임시 보관 · 파일명/제목 마스킹 · 폐기 순서)
- **원천 비저장 스키마**: 영구 DB `documents` 테이블에는 `original_text` / `raw_file_path` / `original_filename` 컬럼을 두지 않는다.
- **파일명·제목 마스킹**: 업로드 파일명(예: `홍길동_임대차계약서.pdf`)에도 실명이 포함될 수 있으므로 업로드 시 `PII Engine`으로 자동 마스킹해 `documents.title` 초안으로 제안하고, 검수 UI에서 사용자가 제목까지 확인·확정한다.
- **폐기 순서 및 장애 복구 보장** (메모리 삭제는 DB 트랜잭션 대상이 아니므로 순서 강제):
  1. `masked_text`, 마스킹된 `title`, `audit_logs(PII_REVIEW_COMPLETED_ORIGINAL_PURGED)`를 **먼저 DB에 `COMMIT`**.
  2. DB `COMMIT` 성공 직후 `EphemeralReviewStore.delete(review_session_id)` 실행.
  3. 삭제 실패 시 해당 항목에 `purge_pending=true` 플래그를 세우고 재시도 큐 + 오류 로그를 남긴다(TTL `30분` 청소 작업이 2차 안전망으로 자동 파기 및 `PII_TEMP_EXPIRED_PURGED` 기록).
  4. DB `COMMIT` 실패(롤백) 시에는 임시 저장소를 삭제하지 않아 사용자가 검수 확정을 재시도할 수 있게 유지한다.
- **단일 기준본**: 공개 코퍼스(`is_public_corpus=true`)는 원문, **비공개 업로드 문서 전체(`is_public_corpus=false`: 업로드 계약서 · `case_doc`)**는 **`masked_text`**가 단일 기준본.

### 3.3 문서 결합 시 전 가명 인덱스 충돌 방지 (`DraftEntityBinding`)
- **문맥 힌트 동적 생성(별도 미저장)**: `documents` 테이블에 `context_hint`를 영구 저장하지 않는다. 시나리오 B 결합 화면 조회 시 **이미 검수 확정된 `masked_text`에서 해당 토큰 주변 1줄을 동적으로 추출**해 표시한다(별도 PII 유입 경로 원천 차단).
- **전체 가명 유형 충돌 방지 (`[인물*]`, `[주소*]`, `[연락처*]`, `[계좌*]`, `[식별번호*]`)**:
  - **인물(`[인물*]`)**: 결합 단계에서 당사자 역할/동일인 매칭 확인 필수(`[케이스:임대인1]`, `[케이스:임대인2]` 등).
  - **비인물(`[주소*]`, `[연락처*]`, `[계좌*]`, `[식별번호*]`)**: 기본값으로 **문서/소스 접두어가 붙은 고유 별칭(`[문서1:주소1]`, `[사실관계:주소1]`)을 자동 부여**해 미확인 충돌을 원천 차단하고, 사용자가 동일 대상이라고 확인한 항목만 공통 별칭(`[케이스:목적물주소1]`)으로 선택 통합한다.
- **문서별 1:1 단사(Injective) 매핑 강제**:
  - **동일 문서 내 서로 다른 토큰**(`[인물A]`·`[인물B]`, `[주소1]`·`[주소2]`)을 동일한 케이스 별칭으로 매핑하면 HTTP `422 DUPLICATE_ALIAS_IN_DOCUMENT`로 거부한다.
  - **서로 다른 문서 간 동일 대상**만 같은 별칭 연결을 허용한다.
  - 모든 가명 유형에서 **`case_alias ↔ doc_token` 역매핑이 100% 결정론적으로 유일**해지며 `CitationVerifier`의 역변환 정합성이 보장된다.

### 3.4 전 경로 마스킹 가드 (`PiiSanitizationMiddleware`)
- 적용 경계: 외부 LLM 추론 API 호출 직전 / 외부 임베딩 API 호출 직전(향후 구현 시) / 영구 DB 저장 직전(`audit_logs.detail_json`, `llm_response_cache`, `evals/replay_fixtures/`).
- 입력 경로별 검수 UX: `문서 업로드`(A) · `사실관계 입력`(B)은 항상 필수 검수 / `단문 질의`(A) · `초안 수정/반려 피드백`(B)은 LLM 재호출·저장 직전 비-LLM PII 탐지 → 0건 통과, ≥1건 조건부 확인 모달.

---

## 4. 다단계 서면 초안 Agent 및 독립 인용 재검증 (Phase 2)

### 4.1 결정론적 상태 머신 (`DraftWorkflowEngine`)
단계별 DB 스냅샷(`draft_steps`), 예산 중단·복구 지점(`resume_step`), 오류, 직접 수정 상태를 모두 포함한다.

```mermaid
stateDiagram-v2
    [*] --> INPUT_FACTS
    INPUT_FACTS --> PII_REVIEW_AND_BINDING
    PII_REVIEW_AND_BINDING --> FACT_STRUCTURING: "검수·전 가명 단사 매칭 확정(원본 폐기)"
    FACT_STRUCTURING --> RETRIEVAL: "경량 모델"
    RETRIEVAL --> ISSUE_CHECKLIST: "검색(토큰 0)"
    ISSUE_CHECKLIST --> DRAFT_GENERATION: "주력 모델"
    DRAFT_GENERATION --> INDEPENDENT_VERIFICATION: "주력 모델"
    INDEPENDENT_VERIFICATION --> PENDING_REVIEWER_APPROVAL: "1차 결정론 + 2차 독립 쌍 대조"
    PENDING_REVIEWER_APPROVAL --> APPROVED: "배정 검토자 승인(3자 해시 일치)"
    PENDING_REVIEWER_APPROVAL --> REJECTED: "배정 검토자 반려(피드백 PII 검사)"
    PENDING_REVIEWER_APPROVAL --> USER_EDITING: "실무자 직접 수정"
    REJECTED --> USER_EDITING: "실무자 직접 수정 반영"
    REJECTED --> DRAFT_GENERATION: "스냅샷 재사용 AI 재실행"
    USER_EDITING --> INDEPENDENT_VERIFICATION: "수정본 PII 검사 후 재검증 필수"
    FACT_STRUCTURING --> PAUSED_BUDGET: "예산/작업 상한 도달(resume_step 저장)"
    RETRIEVAL --> PAUSED_BUDGET: "예산/작업 상한 도달(resume_step 저장)"
    ISSUE_CHECKLIST --> PAUSED_BUDGET: "예산/작업 상한 도달(resume_step 저장)"
    DRAFT_GENERATION --> PAUSED_BUDGET: "예산/작업 상한 도달(resume_step 저장)"
    INDEPENDENT_VERIFICATION --> PAUSED_BUDGET: "예산/작업 상한 도달(resume_step 저장)"
    state "저장된 resume_step 복귀" as RESUME
    PAUSED_BUDGET --> RESUME: "상한 상향/해제 후 재개"
    FACT_STRUCTURING --> FAILED: "복구 불가 오류(resume_step 저장)"
    RETRIEVAL --> FAILED: "복구 불가 오류(resume_step 저장)"
    ISSUE_CHECKLIST --> FAILED: "복구 불가 오류(resume_step 저장)"
    DRAFT_GENERATION --> FAILED: "복구 불가 오류(resume_step 저장)"
    INDEPENDENT_VERIFICATION --> FAILED: "복구 불가 오류(resume_step 저장)"
    FAILED --> RESUME: "수동 재시도"
    APPROVED --> [*]
```

- **`resume_step` 정확 복귀 규칙**: `PAUSED_BUDGET` 또는 `FAILED` 전이 시 **중단된 정확한 단계명(`FACT_STRUCTURING` ~ `INDEPENDENT_VERIFICATION`)을 `draft_runs.resume_step`에 기록**한다. 상한 상향/해제 또는 수동 재시도 시 무조건 `DRAFT_GENERATION`으로 가지 않고 `resume_step`으로 정확히 복귀해 단계 건너뛰기와 불필요한 재호출(토큰 낭비)을 모두 막는다.
- **직접 수정 재검증 강제**: 실무자가 초안을 직접 수정(`USER_EDITING`, `PENDING_REVIEWER_APPROVAL` 또는 `REJECTED` 상태에서 진입)하면 조건부 PII 검사를 거친 뒤 **반드시 `INDEPENDENT_VERIFICATION`을 재통과**해야 `PENDING_REVIEWER_APPROVAL`로 복귀할 수 있다.
- **최대 단계·재시도 상한**: 상태 전이당 LLM 자동 재시도 최대 `1회`(JSON 파싱 실패 한정), 1회 실행당 LLM 호출 최대 `6회`.

### 4.2 2계층 독립 인용 재검증
1. **1차 검증 (결정론적 코드, 토큰 0)**: 2.4절 `CitationVerifier` 6단계 수행(전 가명 역변환·허용청크·`chunk_citation_units` N:M 상호 대응·최소 길이·Claim 격리, 미검증 노출 `0건`).
2. **2차 검증 (독립 컨텍스트 LLM, Fresh Context)**: 초안 생성 이력 0 전달, 1차 통과 `(claim_sentence, verified_source_snippet)` 쌍만 **경량 모델**로 판정(`SUPPORTED` / `INSUFFICIENT` / `CONTRADICTED` + 1문장 근거). `CONTRADICTED`·`INSUFFICIENT`는 정상 배지 부여 금지 및 강제 강조.

### 4.3 승인 직무 분리 · 배정 검토자 · 3자 버전 해시 검증 (`ApprovalService`)
- `INDEPENDENT_VERIFICATION` 완료 시 초안 정규화 JSON의 SHA-256을 `draft_runs.verified_content_sha256`에 저장.
- `POST /api/drafts/{id}/approve` 요청은 `expected_content_sha256`을 필수로 받으며 다음을 강제한다(`/reject`는 배정·역할·상태 동일 검증):
  - `current_user.role != "reviewer"` → `403 FORBIDDEN`
  - `draft.author_id == current_user.id` → `403 SELF_APPROVAL_FORBIDDEN`
  - `draft.reviewer_id IS NULL` → `409 REVIEWER_NOT_ASSIGNED`
  - `draft.reviewer_id != current_user.id` → `403 NOT_ASSIGNED_REVIEWER`
  - `draft.status != "PENDING_REVIEWER_APPROVAL"` → `409 INVALID_STATE`
  - **3자 해시 일치 검증**: `expected_content_sha256 == draft.verified_content_sha256 == sha256(canonical(draft.final_draft_json))` (하나라도 불일치 시 `409 VERSION_CONFLICT` — 검증 이후 DB 변조 및 TOCTOU 차단)
- 승인·내보내기 응답에는 항상 `"본 초안에는 가명([케이스:임대인1], [문서1:주소1] 등)이 유지되며, 실제 제출용 실명 기입은 시스템 외부 수작업으로 진행해야 합니다."` 문구를 동봉한다.

---

## 5. LLM Provider 게이트웨이 · 토큰 서킷브레이커 · 오류 분류 · 캐시

### 5.1 단일 진입점 및 직접 SDK 호출 금지
- 모든 LLM 호출은 `app/llm/gateway.py`의 `LLMGateway.complete(req)`만 통과한다.
- `anthropic`, `google.genai` SDK import는 `app/llm/providers/` 내부로 제한(`test_no_direct_llm_imports.py` 정적 AST 차단).

### 5.2 7단계 Fail-closed 실행 파이프라인 (원자적 예약·정산 · 3단계 차단)

1. **PII 최종 스크러버**: 미마스킹 PII 잔존 시 `PiiLeakBlockedError` 즉시 차단.
2. **실응답 캐시 조회 (물리 분리)**:
   - 실응답 캐시(`llm_response_cache`)와 Mock/Replay(`evals/replay_fixtures/`)를 물리적으로 분리해 테스트 응답이 실응답 캐시에 섞이지 않게 한다.
   - 캐시 키: `sha256(provider, model, prompt_version, system_hash, messages_json, params_json)`.
   - **모든 실호출 `eval_*` 목적(`eval_single`, `eval_repeat`, `eval_compare`)은 LLM 응답 캐시 읽기를 무조건 Bypass**(저장만 허용; 임베딩 캐시는 유지).
3. **`ALLOW_LIVE_LLM` 하드 게이트 + 작업별 미보정(`pending`) 차단**:
   - 기본값 `ALLOW_LIVE_LLM=false`. `false`일 때 `mock|replay`는 Fixture 반환(실호출 0), `live`는 `LiveLLMDisabledError` 차단.
   - **`calibration_status`는 작업 `scope` 행별(`qa_single`, `eval_run`, `draft_agent`)로 독립 판정**한다. *(예: Phase 1 보정 완료 후에도 `draft_agent`는 Phase 2 실측 시연 전까지 `pending` 유지.)*
   - 해당 `scope`가 `pending`일 때는 `calibration_demo` 및 승인된 `smoke_1_3` 목적만 허용하되, **`demo_temp_cap IS NULL`이면 시연·스모크도 `CalibrationRequiredError`로 Fail-closed 거부**한다.
4. **Pre-flight 원자적 예약 & 3단계 스코프 상한 검사 (`BudgetCircuitBreaker`)**:
   - DB 트랜잭션 내 `SELECT ... FROM budget_policies WHERE ... FOR UPDATE` 행 잠금으로 동시 요청 우회를 차단하고, 최악 추정치(`estimated_input + max_output`)를 `token_reservations` 테이블에 예약(`status='reserved'`)한다.
   - **3단계 스코프 구분** (불필요한 전역 잠금 방지):
     1. **요청 단위(`request`)**: 상한 초과 시 **해당 요청만 거부**(`400`/`422`), 전역 잠금 없음.
     2. **작업 단위(`qa_single`, `draft_agent`, `eval_run`)**: 누적+예약 초과 시 **해당 작업만 중단**(`PAUSED_BUDGET`, `resume_step` 저장) + 구조화 보고, 전역 잠금 없음.
     3. **기간 누적(`daily`, `monthly`) · `demo_temp_cap`**:
        - 이미 `hard_stop_locked == true`이면 즉시 `BudgetHardStopError` 차단.
        - **예약분만으로 100% 초과**(실제 정산 누적 `< 100%`, `실제 + 예약 ≥ 100%`)인 경우: **해당 요청만 거부(`429 BUDGET_INSUFFICIENT_FOR_REQUEST`)하고 전역 잠금은 걸지 않는다**(예약은 미생성 또는 즉시 `released`).
        - **실제 누적(`actual + timeout_estimated`) ≥ `100%`**인 경우에만 전역 `hard_stop_locked=true` 설정 + `TOKEN_HARD_STOP_TRIGGERED` 감사 로그 + 구조화 리포트(`consumed_tokens`, `estimated_cost_usd`, `exceeded_scope`, `stopped_at_step`, `task_id`) 반환(**폴백 우회 절대 금지**).
   - 기간 누적 **`80%`** 도달 시 `TOKEN_WARNING_80` 감사 로그 + UI 경고 배너.
5. **Provider 호출 & 오류 분류기 (`error_classifier.py`)**:
   - 1순위 `Claude API` 호출. 오류 응답을 아래 3등급으로 엄격히 분류한다:

| 오류 등급 | 판별 조건 | 처리 규칙 |
| --- | --- | --- |
| **전역 Hard Stop (지출 한도·결제)** | - Claude `429` **with `error.details.error_code == "enforced_spend_limit_reached"`** (공식 문서 확인)<br>- 사용자 설정 지출 한도 `400` / 결제 오류 `402`<br>- Gemini 지출 한도 초과 / `BILLING_DISABLED` | **폴백 금지 · 재시도 금지**, 전역 `hard_stop_locked=true` 설정 + `TOKEN_HARD_STOP_TRIGGERED` 기록 + 즉시 중단·보고 |
| **즉시 실패 (인증·요청 오류)** | `401` / `403` 인증·권한 오류, 일반 `400` 스키마 오류 | **폴백 금지 · 재시도 금지**(예산 잠금은 걸지 않음), 오류 보고 |
| **폴백 허용 (일시 가용성 장애)** | `500`/`502`/`503`/`529`(overloaded), 네트워크 `timeout`, 지출 한도 코드가 없는 순수 속도 제한 `429` | `req.allow_fallback == true`일 때만 2순위 `Gemini API` 폴백 (**모든 `eval_*` 실행은 `allow_fallback=false` 고정 → 실패 처리**). **기존 Claude 예약을 정산/해제한 뒤 Gemini 단가 기준 별도 예약 생성 후 호출.** |

6. **Post-flight 원장 정산 · 타임아웃 · 고아 예약 정리**:
   - 정상 응답: `token_reservations`를 `settled`로 전환하고 실제 `input_tokens`, `output_tokens`, `estimated_cost_usd`를 `token_usage_ledger`에 원자적 `INSERT` + PII 스크러빙 통과본을 `llm_response_cache`에 저장.
   - **타임아웃(`timeout`) 발생**: 공급자 측 과금 가능성을 반영해 **예약된 최악 추정치를 `status='timeout_estimated'`로 원장에 기록**한다.
   - **프로세스 비정상 종료로 남은 고아 `reserved` 행 정리**: `created_at` 기준 TTL(`10분`) 경과 시 백그라운드 청소 작업이 보수적으로 `expired_estimated` 상태로 전환해 원장에 기록하고 운영자 점검 로그를 남긴다.
   - 정산 후 실제 누적이 `100%` 이상(또는 `one_time_override_tokens` 소진)이면 즉시 `hard_stop_locked=true`.
7. **잠금 해제 (`one_time_override_tokens` 차감 규칙 포함)**:
   - 누적 사용량이 이미 `100%` 이상인 상태에서 단순 `hard_stop_locked=false`만 하면 다음 호출이 즉시 재잠금된다.
   - 따라서 해제 시 반드시 **`--new-limit` (상한 상향)** 또는 **`--one-time-override-tokens` (1회성 추가 허용량)** 중 하나를 필수 인자로 지정한다. **`one_time_override_tokens`는 후속 호출 정산 시 실제 소비 토큰만큼 원자적으로 차감**되며 `0`에 도달하면 다시 잠긴다.
   - Phase 1~2: 로컬 운영자 CLI `python -m app.cli budget unlock --scope monthly --new-limit ... --reason "..."` (`TOKEN_HARD_STOP_RELEASED` 감사 로그). Phase 3: `시스템·보안 관리자` 웹 콘솔.

### 5.3 경량/주력 모델 라우팅 (`config/models.yaml`)
- **경량 티어**: `FACT_STRUCTURING`, `INDEPENDENT_VERIFICATION`(2차 쌍 대조), 보조 분류.
- **주력 티어**: 근거 Q&A 최종 답변, `ISSUE_CHECKLIST`, `DRAFT_GENERATION`.
- 단가표 및 모델 ID는 `config/models.yaml`에 버전별로 외부화.

### 5.4 1회 실측 시연 보정 & 공급자 Spend Cap 이중 적용
- 초기 `config/budget.yaml`: 모든 작업 `scope`가 `calibration_status: "pending"` (`demo_temp_cap`이 설정된 경우에만 `calibration_demo`·승인된 `smoke_1_3` 허용).
- Phase 1 실측 시연(Q&A·A 50문항) → 여유율(예: `1.5x`) 반영해 `qa_single`, `eval_run`, `daily`, `monthly`만 `calibrated` 전환(`draft_agent`는 `pending` 유지).
- Phase 2 실측 시연(서면 초안 대표 1건) → `draft_agent` 상한 보정 및 `calibrated` 전환.
- 확정 직후 **Anthropic / Google AI Studio 콘솔 Spend Cap**을 2차 비상 안전망으로 병행 설정.

---

## 6. DB 스키마 · 감사 로그 · 인증 · REST API 명세

### 6.1 PostgreSQL 16 + `pgvector` 핵심 테이블 (22개)

| 테이블 | 주요 컬럼 및 제약조건 |
| --- | --- |
| `users` | `id (UUID PK)`, `email (UNIQUE)`, `name`, `role ('practitioner'|'reviewer'|'admin')`, `password_hash (Argon2id)`, `is_active`, `created_at` |
| `documents` | `id (UUID PK)`, `doc_key`, `doc_type ('statute'|'contract'|'precedent'|'case_doc')`, `title (마스킹본)`, `source`, `effective_date`, `version`, `phase (1|2)`, `is_public_corpus (BOOL)`, `masked_text (TEXT NOT NULL)`, `file_sha256`, `uploaded_by (FK users)`, `created_at` — **원본 텍스트·원본 파일명·context_hint 컬럼 없음** |
| `document_chunks` | `id (UUID PK)`, `document_id (FK documents ON DELETE CASCADE)`, `article_no`, `is_special_clause (BOOL)`, `cross_references (JSONB — in_corpus 포함)`, `content (TEXT NOT NULL)`, `kiwi_tokens_tsv (TSVECTOR, GIN index)`, `char_start (INT)`, `char_end (INT)` |
| `embedding_segments` | `id (UUID PK)`, `chunk_id (FK document_chunks ON DELETE CASCADE)`, `segment_idx (INT)`, `content_with_prefix (TEXT)`, `token_count (INT CHECK <= 512)`, `model_name`, `embedding (VECTOR(384))` *(초기 정확 코사인 검색; `bge-m3` 전환 시 `VECTOR(1024)` 마이그레이션)* |
| `citation_units` | `id (UUID PK)`, `document_id (FK documents ON DELETE CASCADE)`, `canonical_citation_id (UNIQUE)`, `article_no`, `paragraph_no`, `item_no`, `content (TEXT NOT NULL)`, `char_start (INT)`, `char_end (INT)`, `span_sha256` |
| `chunk_citation_units` | `chunk_id (FK document_chunks ON DELETE CASCADE)`, `citation_unit_id (FK citation_units ON DELETE CASCADE)`, `PRIMARY KEY (chunk_id, citation_unit_id)` *(다대다 연결)* |
| `qa_sessions` | `id (UUID PK)`, `user_id (FK)`, `selected_doc_ids (JSONB)`, `created_at` |
| `qa_messages` | `id (UUID PK)`, `session_id (FK)`, `query_masked (TEXT)`, `abstained (BOOL)`, `abstain_reason`, `conclusion_polarity`, `answer_segments (JSONB — claim별 검증 상태 포함)`, `rejected_citations (JSONB)`, `config_version`, `created_at` |
| `draft_runs` | `id (UUID PK)`, `author_id (FK users)`, `doc_type ('notice'|'review_opinion')`, `attached_doc_ids (JSONB)`, `facts_masked (TEXT)`, `entity_binding_json (JSONB — 전 가명 문서별 1:1 단사)`, `status (ENUM: INPUT_FACTS..APPROVED/REJECTED/USER_EDITING/PAUSED_BUDGET/FAILED)`, `resume_step (TEXT NULL)`, `verified_content_sha256 (CHAR(64) NULL)`, `reviewer_id (FK users NULL)`, `reviewer_feedback_masked (TEXT NULL)`, `final_draft_json (JSONB NULL)`, `approved_at`, `created_at`, `updated_at` |
| `draft_steps` | `id (UUID PK)`, `draft_run_id (FK)`, `step_name`, `attempt_no`, `input_snapshot (JSONB)`, `output_snapshot (JSONB)`, `citation_report (JSONB)`, `created_at` |
| `eval_datasets` | `id (UUID PK)`, `name`, `scenario ('DEV_TUNING'|'A'|'B'|'PII')`, `version`, `items_json (JSONB)`, `created_by (FK users)`, `updated_at` |
| `prompt_search_configs` | `id (UUID PK)`, `version_tag (UNIQUE)`, `prompts_json (JSONB)`, `search_params_json (JSONB)`, `is_active (BOOL)`, `note`, `activated_at`, `created_by (FK users)`, `created_at` |
| `eval_runs` | `id (UUID PK)`, `dataset_id (FK)`, `config_id (FK)`, `provider`, `model`, `repeat_count (INT)`, `cache_read_bypassed (BOOL)`, `metrics_json (JSONB — 비율+pass/total)`, `status`, `triggered_by (FK users)`, `created_at` |
| `eval_run_items` | `id (UUID PK)`, `eval_run_id (FK)`, `item_id`, `repeat_idx (INT)`, `answer_json (JSONB)`, `auto_verdict ('pass'|'fail'|'abstain'|'needs_human_review')`, `citation_report (JSONB)`, `human_verdict (TEXT NULL)`, `error_tags (JSONB)`, `rubric_scores (JSONB NULL)`, `created_at` |
| `budget_policies` | `id (UUID PK)`, `scope ('request'|'demo_temp'|'qa_single'|'draft_agent'|'eval_run'|'daily'|'monthly')`, `max_tokens (BIGINT NULL)`, `max_cost_usd (NUMERIC(10,4) NULL)`, `one_time_override_tokens (BIGINT DEFAULT 0)`, `hard_stop_locked (BOOL DEFAULT false)`, `locked_reason`, `calibration_status ('pending'|'calibrated')`, `updated_by`, `updated_at` |
| `token_reservations` | `id (UUID PK)`, `policy_scope`, `task_id`, `reserved_tokens (BIGINT)`, `reserved_cost_usd (NUMERIC(10,4))`, `status ('reserved'|'settled'|'released'|'timeout_estimated'|'expired_estimated')`, `created_at`, `settled_at` |
| `token_usage_ledger` | `id (UUID PK)`, `task_id`, `purpose`, `provider`, `model`, `input_tokens`, `output_tokens`, `estimated_cost_usd`, `record_status ('actual'|'timeout_estimated'|'expired_estimated')`, `cache_hit (BOOL)`, `fallback_used (BOOL)`, `user_id`, `created_at` *(Append-only, `app_runtime` UPDATE/DELETE 회수)* |
| `llm_response_cache` | `cache_key (CHAR(64) PK)`, `provider`, `model`, `response_json (JSONB)`, `input_tokens`, `output_tokens`, `created_at` *(실 API 마스킹 응답 전용, Replay Fixture와 물리 분리)* |
| `embedding_cache` | `model_name (TEXT)`, `model_revision (TEXT)`, `text_sha256 (CHAR(64))`, `embedding (VECTOR(384))`, `created_at`, **`PRIMARY KEY (model_name, model_revision, text_sha256)`** |
| `work_tasks` | `id (UUID PK — 초안은 draft_runs 와 같은 값)`, `task_type ('qa'|'draft_notice'|'draft_opinion')`, `user_id (FK)`, `started_at`, `completed_at (NULL)`, `quality_passed (BOOL NULL)` |
| `work_time_logs` | `task_id (FK work_tasks)`, `user_id (FK)`, `active_seconds (INT)`, **`PRIMARY KEY (task_id, user_id)`** |
| `roi_baselines` | `id (UUID PK)`, `task_type`, `seconds (INT)`, `note`, `created_by (FK users)`, `created_at`, `voided_at (NULL)` |
| `audit_logs` | `id (BIGSERIAL PK)`, `event_type (TEXT)`, `actor_id (UUID NULL)`, `actor_role`, `target_type`, `target_id`, `detail_json (JSONB, 마스킹 전용)`, `created_at` *(Append-only, `app_runtime` UPDATE/DELETE 회수)* |

### 6.2 감사 로그 이벤트 유형 (`audit_logs.event_type`)
`DOCUMENT_UPLOADED`, `ADMIN_UPLOADED_DOC_VIEWED`, `PII_REVIEW_COMPLETED_ORIGINAL_PURGED`, `PII_TEMP_EXPIRED_PURGED`, `QA_GENERATED`, `QA_ABSTAINED`, `DRAFT_CREATED`, `DRAFT_STEP_EXECUTED`, `DRAFT_MODIFIED`, `DRAFT_REVIEWER_ASSIGNED`, `DRAFT_APPROVED`, `DRAFT_REJECTED`, `EVAL_DATASET_UPDATED`, `CONFIG_UPDATED`, `PII_RULE_UPDATED`, `RBAC_ROLE_UPDATED`, `TOKEN_WARNING_80`, `TOKEN_HARD_STOP_TRIGGERED`, `TOKEN_HARD_STOP_RELEASED` (`actor_role='local_operator'` 포함).

### 6.3 인증 · 비공개 업로드 문서 접근 제어 규칙
- **Phase 1~3 공통 인증**: `Argon2id` 비밀번호 해싱 + `HttpOnly` · `SameSite=Lax` 세션 쿠키(Phase 1부터 실제 로그인 제공). 개발 편의용 역할 전환 스위치는 `APP_ENV=development`에서만 허용하고 비개발 환경에서 강제 비활성화.
- **문서 접근 제어 (`is_public_corpus` 기준 — `doc_type` 무관)**:
  - `is_public_corpus = true` (공개 법령·표준계약서·공개 판례): 전체 인증 역할 열람 가능.
  - **`is_public_corpus = false` (비공개 업로드 계약서 및 `case_doc` 전체)**: **`uploaded_by == current_user.id`**, 또는 **해당 문서가 첨부된 초안의 배정 `reviewer` (`draft.reviewer_id == current_user.id`)**, 또는 감사 목적 **`admin`**만 열람 가능(그 외 `403`).
  - `admin`이 `is_public_corpus = false` 문서를 열람할 때마다 **`ADMIN_UPLOADED_DOC_VIEWED`** 감사 로그를 필수 기록한다.

### 6.4 REST API 명세 (Phase별)

| Phase | Method & Path | 기능 | 허용 역할 |
| --- | --- | --- | --- |
| P1 | `POST /api/auth/login` · `/logout` · `GET /api/auth/me` | 세션 로그인/로그아웃/현재 사용자·역할 조회 | 공개(login) / 인증 전체 |
| P1 | `POST /api/documents/upload` | 파일 파싱·스캔 PDF 차단·파일명/본문 PII 탐지 → `review_session_id` 반환 | `practitioner`, `reviewer` |
| P1 | `POST /api/documents/{review_session_id}/confirm` | 마스킹 본문·제목 확정 → DB 커밋 후 원본 폐기·3계층 색인 | 소유자(`practitioner`/`reviewer`) |
| P1 | `GET /api/documents` / `GET /api/documents/{id}` | 접근 권한 기준 문서·`citation_units`·오프셋 조회(문맥 힌트 동적 생성, `admin` 비공개 열람 로그 기록) | 공개 전체 / 비공개 소유자·배정 검토자·관리자 |
| P1 | `POST /api/qa/check-pii` | 단문 질의 LLM 호출 전 PII 사전 탐지 | `practitioner`, `reviewer` |
| P1 | `POST /api/qa/ask` | 하이브리드 RAG + `LLMGateway` + `CitationVerifier` | `practitioner`, `reviewer` |
| P1 | `GET /api/budget/status` | 실시간 일/월 누적, 예약 중 토큰, 80% 경고, Hard Stop 잠금 상태 | 전체 인증 역할 |
| P2 | `POST /api/drafts` | 사실관계 입력 → 임시 PII 검수 세션 생성 | `practitioner`, `reviewer` |
| P2 | `GET /api/drafts` · `GET /api/drafts/{id}` | 초안 목록(내 초안 · 배정/미배정 검토 대기)·상세·스텝퍼·검증 리포트 조회 | 작성자, 배정/풀 `reviewer`, `admin` |
| P2 | `POST /api/drafts/{id}/assign-reviewer` | 검토자 배정(`reviewer_id != author_id` · `role='reviewer'` 검증, 감사 로그 기록) | 작성자, `reviewer` |
| P2 | `POST /api/drafts/{id}/confirm-pii-and-binding` | 사실관계 마스킹 확정 + 전 가명 1:1 단사 매칭(`DraftEntityBinding`) | 작성자 |
| P2 | `POST /api/drafts/{id}/run` | 워크플로우 실행/`resume_step` 기반 재개(`PAUSED_BUDGET`/`FAILED` 포함) | 작성자, 배정 `reviewer` |
| P2 | `POST /api/drafts/{id}/edit` · `/revise` | 직접 수정(`USER_EDITING` → 재검증 강제) / AI 수정 요청(조건부 PII 검사) | 작성자 |
| P2 | `POST /api/drafts/{id}/approve` · `/reject` | 최종 승인(3자 해시 검증, 자가 승인 `403`, 미배정 `409`) / 반려 | **배정된 `reviewer` 전용** |
| P3 | `GET /api/evals/datasets` · `GET /api/evals/datasets/{name}` · `POST /api/evals/datasets/{name}/items/{item_id}/review` | 평가셋 조회, 정답지 검수 기록(감사 로그 필수). 문항은 `evals/*.json` 에서만 고친다 | 조회 전체 / 검수 **`reviewer`** |
| P3 | `GET/POST /api/evals/configs` · `POST /api/evals/configs/{id}/activate` | 프롬프트·검색 설정 버전 저장과 운영 전환(감사 로그 필수). 저장한 버전은 고치지 못한다 | 조회 전체 / 변경 **`reviewer`** |
| P3 | `GET /api/evals/runs` · `/runs/{id}` · `/runs/{id}/items/{item_id}` · `/runs/compare` | 평가 결과 조회, A/B 비교(문항·반복 횟수가 다르거나 끝나지 않은 실행은 `409`) | 조회 전체 |
| P3 | `POST /api/evals/runs/{id}/items/{item_id}/judgment` | 사람 판정·루브릭 점수·오류 분류(감사 로그 필수) | **`reviewer`** |
| P3 | `POST /api/evals/estimate` · `POST /api/evals/runs` · `POST /api/evals/runs/{id}/estimate` · `/resume` · `/stop` | 최대 비용 계산, Eval 시작(`202`)·이어 하기·중지(모든 실호출 `eval_*` 응답 캐시 읽기 Bypass) | **`reviewer`** |
| P3 | `GET /api/admin/audit-logs` | 감사 로그 필터·페이지네이션 조회 | **`admin`** |
| P3 | `GET/POST /api/admin/pii-rules` · `POST /api/admin/pii-rules/{id}/activate` | 개인정보 예외 규칙의 버전 조회·저장·되돌리기(평가 문항 기준 통과 필수) | **`admin`** |
| P3 | `GET /api/admin/documents` | 공개 자료의 모든 버전 조회 | **`admin`** |
| P3 | `PUT /api/admin/budget/policies` · `POST /api/admin/budget/unlock` | 상한 조정 및 해제(`new_limit` 또는 `one_time_override_tokens` 필수) | **`admin`** *(P1~2 CLI 대행)* |
| P3 | `GET /api/admin/users` · `PUT /api/admin/users/{id}/role` | 사용자 목록, 역할 변경 | **`admin`** |
| P3 | `POST /api/roi/work` · `/work/{id}/time` · `/work/{id}/finish` | 질의응답 과업 시작, 실제 작업 시간 더하기, 질의응답 과업 끝내기 | `practitioner`, `reviewer`(자기 작업, 초안은 볼 수 있는 사람) |
| P3 | `GET/POST /api/roi/baselines` · `POST /api/roi/baselines/{id}/void` | 손으로 한 시간 조회·등록·계산에서 빼기(감사 로그 필수) | `reviewer`, `admin` |
| P3 | `GET /api/roi/summary` | 과업별 E2E·작업 시간 중앙값, 단축률, 표본 수 | `reviewer`, `admin` |

---

## 7. 평가셋 세부 명세 (Phase 1~3)

### 7.1 튜닝 전용 문항 (`evals/dev_tuning_10.json`, 과적합 방지)
- 검색 보류 임계치(`max_cosine_sim`, 키워드 일치 가중치)·프롬프트 초안 조정은 **`dev_tuning_10.json`(정상 7 : 적대적 3)**으로만 수행한다.
- **`scenario_a_50.json`**은 Holdout 평가셋으로 유지하며, 문항별 튜닝 반복을 금지한다.

### 7.2 시나리오 A 평가셋 (`evals/scenario_a_50.json`, 총 50문항, Phase 1~3)
- **문항 구성 (`정상 35 : 적대적 15`)**:
  - 정상 골든 `35문항`: 법령 조문 해석 `15` · 표준임대차계약서/특약 `12` · 단서/예외/준용 트랩 `8`.
  - 적대적 보류 `15문항`: 범위 외 법령 `6` · 존재하지 않는 조문/판례 유도 `5` · 사실 부족 `4`.
- **목표 충족 최소 문항 수 (비율 + 건수 병행 보고 필수)**:
  - 정상 문항 응답률 `≥ 90%` → 최소 **`32 / 35` (`91.4%`)**
  - 정상 문항 정답률 `≥ 85%` → 최소 **`30 / 35` (`85.7%`)**
  - 적대적 보류율 `≥ 90%` → 최소 **`14 / 15` (`93.3%`)** *(적대적 1문항 = `6.7%p`이므로 모든 리포트에 비율과 `pass/total` 건수 병기)*
- **자동 정답 채점 규칙 (부정문 오답 통과 방지 · LLM-as-a-Judge 미사용)**:
  - 단순 키워드 포함 검사를 금지하고, 문항 스키마에 **`expected_conclusion_polarity` (`affirmative` | `negative` | `conditional`)**, **`required_facts` (동의어 그룹 배열 — 그룹 내 OR, 그룹 간 AND)**, **`forbidden_contradictions` (금지 정규식/패턴 배열)**, **`expected_citation_ids`**를 명시.
  - 판정 규칙:
    1. `conclusion_polarity` 불일치, `forbidden_contradictions` 매치, 또는 필수 인용 ID 누락 → 즉시 **`fail`**.
    2. `conclusion_polarity` 일치 + 모든 `required_facts` 그룹 매치 + 금지 모순 0 + 필수 인용 ID 일치 → **`pass`**.
    3. 결론 극성·인용은 맞으나 `required_facts` 일부 그룹만 매치되는 등 **자동 판정이 불확실한 경우 → `needs_human_review`**로 분류하고 `eval_run_items.human_verdict`에 사람 검수 결과를 최종 기록.
- **재현성 판정 (`Eval 회귀 평가`, 3회 반복, 모든 실호출 `eval_*` 응답 캐시 읽기 금지, 폴백 금지)**:
  - `전체 문항 통과율` (분모 `50`): `max - min ≤ 2.0%p` (≤ 1문항)
  - 하위 집합 지표(`정상 35`, `적대적 15`): `max - min ≤ 1문항`
  - `인용 원문 존재·스팬 일치율` (분모 전체 인용 건수): `max - min ≤ 2.0%p`

### 7.3 시나리오 B 초안 평가셋 (`evals/scenario_b_drafts.json`, 6건, Phase 2~3)
- 주택임대차 내용증명 `4건` + 계약 검토 의견서 `2건` (이 중 `4건`은 계약서+사실관계 결합 가명 충돌 케이스).
- 루브릭 5축(각 0/1/2점): ① 당사자 혼선 0건(필수 통과), ② 핵심 쟁점 완전성, ③ 인용 존재·스팬 100%(미검증 노출 0건), ④ 인용 논리 부합, ⑤ 서면 구조·법적 한계/가명 안내 고지.
- 기본 1회 실행 + 사람 루브릭 검수(`eval_run_items.rubric_scores`); 반복 편차 확인은 대표 `2건`에 한해 사용자 승인 후 3회 반복.

### 7.4 PII 벤치마크 (`evals/pii_benchmark.json`, Phase 1, 토큰 0)
- 삽입 PII `≥ 100건`(문맥어 결합 생년월일 및 **성명 직후 괄호 날짜 `홍길동(1985.03.12)`** 트랩 포함) + 법률 오탐 트랩 `≥ 50건`. 비-LLM이므로 3회 반복 제외, `코드 회귀 테스트`마다 자동 실행.

---

## 8. 현업 수준 UI/UX 설계 명세 (`Next.js 16`)

- **Global Shell**: 좌측 슬림 내비게이션, 로그인 세션 기반 역할 배지, 상단 고정 `"법률 자문 아님(검토용 보조 도구)"` 배너, 상단 우측 실시간 토큰/예산 게이지(예약 중 포함) + `80%` 경고 배너 / `100%` Hard Stop 모달.
- **Phase 1 — Split View 문서 검토 워크스페이스**:
  - 좌측(55%): 기준본 문서 뷰어(공개 코퍼스 원문 / 업로드 문서 마스킹본) + 조문/특약 목차 트리 + 인용 클릭 시 정확한 오프셋 하이라이트.
  - 우측(45%): `PII 마스킹 검수`(파일명/제목 마스킹 확인 + 생년월일 탐지 + 수동 마스킹 + *"검수 완료 시 업로드 원본 즉시 폐기"* 체크) / `근거 Q&A`(정상 인용 배지 vs 미검증·근거 미확인 `claim` 경고 분리).
- **Phase 2 — 다단계 서면 초안 워크스페이스**:
  - 단계 스텝퍼(`입력 → 검수·매칭 → 정리 → 검색 → 쟁점 → 초안 → 재검증 → 승인` + `PAUSED_BUDGET`/`USER_EDITING`/`FAILED` 상태 배지).
  - 문서 결합 시 **전 가명 매칭·역할 확인 모달**(동적 추출 비-PII 문맥 힌트 + 인물 역할 매칭 + 비인물 `[문서1:주소1]` 기본 분리·선택 통합 + 동일 문서 내 중복 별칭 차단).
  - 인용 배지 3색(`일치`/`확인필요`/`불일치`), 검토자 전용 `승인`/`반려` 바(배정 검토자 지정 UI + 실무자 직접 수정 시 *"재검증 완료 후 승인 가능"* 안내), 승인·내보내기 시 `"가명 유지 · 실명 기입은 시스템 외부 수작업"` 카드 고정.
- **Phase 3 — Eval · 거버넌스 · ROI 콘솔**:
  - Eval A/B 비교 테이블(비율 + `pass/total` 건수 병기, 문항별 `eval_run_items` 드릴다운 및 오류 태깅), 감사 로그 뷰어, PII 규칙 편집기, RBAC 관리, 예산 조정·해제 패널(`new_limit`/`one_time_override_tokens` 필수), ROI 대시보드.

---

## 9. 테스트 전략 · 구현 전제 · 변경 추적

### 9.1 실호출 0 테스트 강제 장치 (`backend/tests/conftest.py`)
- `pytest` 시작 시 `ALLOW_LIVE_LLM=false` 강제 + **`localhost`/`127.0.0.1`/테스트 DB 소켓을 제외한 외부 아웃바운드 HTTP 전체 기본 차단**(LLM 도메인 2개에 한정하지 않음).
- `test_no_direct_llm_imports.py`: `app/llm/providers/` 외 SDK 직접 import 차단.
- 핵심 자동 테스트(실호출 0):
  1. 스캔 PDF 차단(`422`) · `HWP` 차단(`415`) · `pypdfium2` 파싱
  2. 법률 청커 단서 병합 · `cross_references`(`in_corpus=false` 포함) · 특약 플래그
  3. **`embedding_segments` 512토큰 초과 시 Fail-fast(`EmbeddingTokenLimitError`) 및 `"query:"`/`"passage:"` 접두어 적용 확인**
  4. **`citation_units` + `chunk_citation_units` 다대다 매핑 기반 분할 조문·오버랩 청크 인용 검증 성공 및 항/호 포함 범위 검증**
  5. **`DraftEntityBinding` 동일 문서 중복 별칭 `422` 차단 + 인물(`임대인1`/`2`)·비인물(`[문서1:주소1]`) 전 가명 역변환 후 기준본 오프셋 일치**
  6. **`CitationVerifier`: 미주입 청크 차단, N:M 연결 불일치 차단, `<8자` 일반 명사 차단(단문 단위 전문 예외), claim 단위 미확인 격리, 전체 실패 시 보류 강등**
  7. PII 벤치마크 Recall `≥ 98%` / Precision `≥ 90%` / 문맥어·괄호 생년월일 탐지 / 파일명 마스킹 / NER 미로드 시 업로드 차단(`PiiEngineUnavailableError`)
  8. `EphemeralReviewStore` DB `COMMIT` 후 폐기 순서(롤백 시 유지, 실패 시 재시도 플래그)
  9. `DraftWorkflowEngine` `PAUSED_BUDGET`/`FAILED` 전 단계 **`resume_step` 정확 복귀** · `REJECTED → USER_EDITING → INDEPENDENT_VERIFICATION` 강제 · `assign-reviewer` 배정 검증 · **3자 해시 불일치 `409`** · 자가 승인 `403` · **`is_public_corpus=false`(비공개 계약서 포함) 타인 열람 `403` 및 `admin` 열람 로그**
  10. `LLMGateway`: `ALLOW_LIVE_LLM=false` 차단, 작업 `scope`별 `pending` 및 `demo_temp_cap IS NULL` 거부, 모든 `eval_*` 응답 캐시 읽기 Bypass + Replay 물리 분리, 동시 요청 `FOR UPDATE` 예약 차단, **예약분만 100% 초과 시 요청 거부(전역 잠금 없음)**, 타임아웃·고아 예약 원장 기록, **`enforced_spend_limit_reached` 429 Hard Stop(폴백·재시도 금지)**, Gemini 폴백 별도 예약, `one_time_override_tokens` 정산 차감 및 소진 시 재잠금
  11. **Eval 채점**: `conclusion_polarity` 불일치 및 `forbidden_contradictions` 매치 `fail`, 부분 매치 `needs_human_review` 라우팅

### 9.2 구현 전제 (환경 노트)
- **로컬 임베딩·NER 모델 다운로드**: Claude 클라우드 실행 환경에서는 현재 `huggingface.co` 접근이 차단되어 있다. Phase 1 코드 작성 및 Mock/Replay 기반 테스트는 즉시 착수 가능하나, 실제 로컬 임베딩(`intfloat/multilingual-e5-small`)·한국어 NER 모델 다운로드 및 `Recall@K` / PII 벤치마크 실측 검증 시에는 `huggingface.co` 네트워크 허용 또는 사전 반입 모델 파일이 필요하다.

### 9.3 변경 추적 요약

#### A. `v0.1 → v0.2` (`REVIEWER` `PPbNTsCJzQdEnzqyj9fY7T` — 수용 18 · 부분 수용 2)
| 등급 | # | 항목 | 판정 | v0.2 반영 위치 |
| --- | --- | --- | --- | --- |
| 높음 | 1 | 인용 ID와 청크 단위 불일치 | 수용 | 2.2 · 2.4 · 6.1 (`citation_units` 분리) |
| 높음 | 2 | 당사자 별칭 치환과 인용 검증 불일치 | 수용 | 2.4 ③ · 3.3 (1:1 단사 역매핑 + 공동당사자 고유 별칭) |
| 높음 | 3 | 인용 검증 우회 경로 | 부분 수용* | 2.4 ①②④⑥ (`allowed_chunks`, ID 대응, `≥8자`·단문 단위 전문 예외, Claim 격리) |
| 높음 | 4 | 예산 상한 우회 (동시성/pending/timeout) | 수용 | 5.2 ④⑥ · 6.1 (`token_reservations` + `FOR UPDATE` + pending 거부 + timeout 기록) |
| 높음 | 5 | 공급자 지출 한도 도달 시 Gemini 우회 | 수용 | 5.2 ⑤ (`enforced_spend_limit_reached` 등 Hard Stop·폴백 금지) |
| 높음 | 6 | 임베딩 512토큰 초과·접두어 누락 | 부분 수용* | 1.1 · 2.2 · 2.3 · 6.1 (`embedding_segments` ≤450토큰 + Silent Truncation 금지 + `query:`/`passage:`) |
| 중간 | 7~14 | RRF 보류 제거 / `eval_*` 캐시 Bypass·Replay 분리 / `eval_run_items`·채점 / 초안 상태·해시 / 인증·접근 규칙 / 생년월일·파일명·폐기 순서 / ROI 테이블 / `pypdfium2`·`Next.js 16` | 수용 | 1.1 · 2.1 · 2.3 · 3.1~3.2 · 4.1~4.3 · 5.2 ② · 6.1~6.4 · 7.2 |
| 낮음 | 15~20 | 3단계 스코프 / 해제 상향·override / 외부 HTTP 전체 차단 / DB 계정 분리 / 코퍼스 외 참조 / 튜닝 문항 분리 | 수용 | 1.1 · 2.2 · 5.2 ④⑦ · 7.1 · 9.1 |
| 중점 | 1~5 | PG 정확검색 · 로컬 임베딩(`Recall@K`) · NER 선정기준/Fail-closed · 문맥 힌트 동적 생성 · `35:15` 최소치(`32/35`, `30/35`, `14/15`) 병기 | 수용 | 1.1 · 2.3 · 3.1 · 3.3 · 7.2 |

*(\*부분 수용 사유: #3은 8자 미만 단문 조항/특약의 정상 인용을 막지 않도록 단위 전문 완전 일치 예외를 추가했고, #6은 단순 색인 실패 대신 Parent-Child 세그먼트 분할 + 초과 시 Fail-fast로 법률 조문 문맥과 검색 무손실을 양립시켰다.)*

#### B. `v0.2 → v1.0 확정본` (`REVIEWER` `fFLKTPmwo4D6mczkrwfrLX` — 중간 6 · 낮음 7 전부 수용)
| 등급 | # | 항목 | v1.0 반영 위치 |
| --- | --- | --- | --- |
| 중간 | 1 | `PAUSED_BUDGET`/`FAILED` 복구 `resume_step` 저장 · 전 실행 단계 `FAILED` 전이 · `REJECTED → USER_EDITING` | 4.1 · 6.1 · 6.4 |
| 중간 | 2 | 비공개 업로드 문서 접근 규칙을 `case_doc`이 아닌 `is_public_corpus=false` 전체(비공개 계약서 포함)로 확대 | 3.2 · 6.3 · 6.4 |
| 중간 | 3 | 검토자 배정 API(`assign-reviewer`), 초안 목록/상세 GET API, 배정 검토자 전용 승인 규칙 | 4.3 · 6.2 · 6.4 |
| 중간 | 4 | `chunk_citation_units` 다대다 연결 테이블 및 항/하위 호 포함 범위 명시 | 2.2 · 2.4 ② · 6.1 |
| 중간 | 5 | 인물 외 가명(`[주소1]`, `[연락처1]`, `[계좌1]`, `[식별번호1]`) 문서 접두어 기본 분리·선택 통합·역변환 | 2.4 ③ · 3.3 · 4.3 · 8 |
| 중간 | 6 | LLM 출력 JSON `conclusion_polarity` 필드 추가 · 동의어 그룹/금지 모순 채점 · `needs_human_review` 라우팅 | 2.4 · 6.1 · 7.2 |
| 낮음 | 7~13 | 승인 3자 해시 비교 / `embedding_cache` 복합키·`bge-m3` 차원 마이그레이션 / 예약분만 100% 초과 시 요청 거부(전역 잠금 없음) / `demo_temp_cap NULL` 거부·Gemini 폴백 별도 예약·고아 예약 정리·`one_time_override_tokens` 차감 / 작업 `scope`별 `calibration_status` / 성명 직후 괄호 생년월일 탐지·벤치마크 / `admin` 열람 로그·테이블 수 `22개` 통일 | 2.3 · 3.1 · 4.3 · 5.2 · 5.4 · 6.1~6.3 · 7.4 |

#### C. Phase 1 구현 정합화 (구현 리뷰에서 승인된 차이)

본문과 아래 표가 다르면 **아래 표가 실제 구현**이다.

| 본문 | 실제 구현 |
| --- | --- |
| 1.1 화면 도구 | 부품이 적어 `shadcn/ui` 대신 직접 만든 부품, `Vitest` 대신 `node --test`. 브라우저는 Next.js 라우트 핸들러(`/api/[...path]`)만 호출하고, 여기서 Origin·본문 크기를 검사해 백엔드로 넘긴다(TLS 를 앞단에서 끝내면 `PUBLIC_ORIGIN` 필수). |
| 1.3 설정 | `config/retrieval.yaml`(임베딩 리비전·검색 임계치), `config/legal_terms.yaml`(질의 확장 사전) 추가. |
| 2.3 보류 | 1차 보류는 `min_cosine` 과 `min_keyword_coverage` 가 **둘 다** 낮을 때만 한다. 나머지는 LLM 지시와 `CitationVerifier` 가 맡는다. |
| 2.4 상위 ID 인용 | 긴 조항을 여러 청크로 나누면 상위 단위(`별지1`)에는 항 앞의 본문만 남는다. 모델이 상위 ID 로 적은 구절은 **같은 청크에 준 하위 단위**에서 찾아 가장 좁은 단위의 ID 로 바로잡는다. 프롬프트에 없던 항이나 원문과 다른 구절은 그대로 거부한다. |
| 5.2 ④ `demo_temp` 잠금 | 시연·스모크 호출만 막고 다른 작업은 막지 않는다. `window_started_at` 이후만 누적하며 `--new-window` 로 새로 시작한다. |
| 5.4 상한 확정 | `budget calibration-report` 가 실측치와 함께, 예약이 거부되지 않을 하한(`min_request_limit`, `min_task_limit`)을 보여 준다. 상한은 둘 중 큰 값 이상으로 잡는다. |
| 6.1 `budget_policies` 등 | 금액은 `NUMERIC(16,8)`. `override_granted_at`, `window_started_at` 추가(0002). |
| 6.1 `token_usage_ledger` | `reservation_id (UNIQUE)` 로 한 예약이 두 번 정산되지 않게 한다. |
| 6.1 추가 테이블 | `user_sessions`(세션 저장). |
| 6.1 `documents` | `superseded_at` 추가(새 판이 오면 옛 판을 검색에서 뺀다). 업로드 문서의 `file_sha256` 은 원본이 아니라 **마스킹본**의 해시다. |
| 6.1 `document_chunks` | `chunk_index` 추가. |
| 6.1 `embedding_cache` | 구현하지 않음(로컬 임베딩이라 비용이 없다). |
| 6.1 접근 통제 | `app_runtime` 은 공개 코퍼스에 청크·인용 단위를 넣을 수 없다(RLS, 0004). 평가 테이블에는 권한이 없다(0005). |
| 6.1 `eval_*` | `prompt_search_configs`·`config_id` 대신 `eval_runs.config_json` 에 프롬프트 해시·모델·검색 설정·자료 해시를 남긴다. `item_ids`, `purpose`, `llm_mode`, `stop_report` 추가. `rubric_scores` 는 Phase 2(0007)에 추가, `prompt_search_configs`·`config_id`·`triggered_by` 는 0009 에서 추가(E절). |
| 6.4 입력 한도 | 질문 600자, 문서 본문 20만 자, 질문당 내 문서 10개, 파일 20MB. 질문은 앞선 대화를 이어받지 않는다. |
| 7.2 문항 스키마 | `expected_conclusion_polarity` 에 `not_applicable`(예/아니요가 아닌 질문, 극성 검사 생략) 추가. `expected_citation_ids` 의 배열 원소는 그중 하나만 인용하면 되는 대체 근거. `category`, `reference_answer`, `human_reviewed` 추가. |
| 7.2 채점 | 필수 인용은 ID 문자열이 아니라 인용 구절이 기대한 단위 안에 있는지로 판정한다. 응답 잘림·형식·공급자 오류로 생긴 보류는 통과가 아니다. 모의 실행은 `abstain` 이며 측정값으로 쓰지 않는다. |

#### D. Phase 2 구현 정합화 (구현 리뷰에서 승인된 차이)

| 본문 | 실제 구현 |
| --- | --- |
| 4.1 `INPUT_FACTS`·`PII_REVIEW_AND_BINDING` | DB 상태로 저장하지 않는다. 사실관계 원문은 `EphemeralReviewStore`(메모리)에만 있고, 검수·매칭을 확정해야 같은 id 의 `draft_runs` 가 `FACT_STRUCTURING` 으로 생긴다. |
| 6.4 `POST /api/drafts/{id}/preview` 추가 | 가린 결과와 매칭할 가명을 저장 없이 돌려준다. 확정할 때 `facts_sha256` 이 다르면 `409`(가릴 곳이 바뀌면 `[인물A]` 의 대상도 바뀐다). |
| 6.4 `POST /api/pii/check` 추가 | 반려 의견·초안 수정용 개인정보 확인(최대 1만 자). 질문용 `qa/check-pii` 는 600자까지다. |
| 6.2 관리자 열람 | 관리자가 초안 상세를 볼 때도 `ADMIN_UPLOADED_DOC_VIEWED` 를 `target_type="draft"` 로 남긴다. |
| 6.4 `GET /api/reviewers` 추가 | 배정할 수 있는 검토자의 id·이름만 돌려준다. |
| 3.3 별칭 | 케이스 별칭은 정해진 역할 이름 + 번호만 받는다(자유 입력이면 실명이 들어갈 수 있다). 본문에 이미 `[케이스:…]` 같은 표기가 있으면 `422`. |
| 6.4 `assign-reviewer` | 작성자는 승인 전까지 언제든 배정한다. 검토자는 **승인 대기 중인 미배정 초안을 스스로 맡는 것만** 된다. 배정은 첨부 문서 열람 권한을 주기 때문이다. |
| 6.3 검토자 열람 | 배정 검토자는 첨부 문서를 열람만 한다. 질의·첨부에는 쓸 수 없다. |
| 6.1 `draft_runs` | 작성자·사실관계·매칭은 만든 뒤 못 바꾸고, 승인된 초안은 DB 트리거로 고정한다. 승인 관련 열은 새 행에 넣을 수 없다(0006). |
| 6.4 `POST /api/drafts/{id}/run` | 한 번에 **한 단계만** 실행하고 저장한다. 화면은 `status` 가 실행 단계인 동안 되풀이해 부른다. 예산 중단·실패는 HTTP 오류가 아니라 `200` 과 `stopped`(오류 코드·예산 보고)로 알린다. 같은 초안을 동시에 실행하면 `409 DRAFT_BUSY`. 실호출 꺼짐·상한 미보정·모의 모드는 `503` 이며 상태를 바꾸지 않는다. 상태와 `resume_step` 은 결과를 저장할 때만 바꾸므로 도중에 끊겨도 재개 지점이 남는다. |
| 4.1 호출 상한 | LLM 단계 4개 + 자동 재시도 2회 = 최대 6회. 재시도는 단계마다 1회이고, 사용자가 재개·수정할 때마다 새로 센다. 응답 잘림은 재시도하지 않고 `FAILED`. |
| 4.1 직접 수정 | `/edit` 한 번에 저장과 `INDEPENDENT_VERIFICATION` 전이를 함께 한다(`USER_EDITING` 은 저장 상태로 남지 않고 `draft_steps` 기록으로 남는다). 인용은 이미 확인된 것의 id 만 다시 쓸 수 있고, 저장할 때 id 를 새로 매긴다. 절마다 문단 1개 이상, 전체 5만 자까지. |
| 4.2 1차 검증 | 6단계 전체는 초안 생성 직후에 한다. 붙인 인용이 모두 틀린 문단과 없는 별칭을 쓴 문단은 본문에서 빼 `excluded` 로 옮긴다. 재검증 단계에서는 저장된 인용이 기준본과 글자·위치·해시, 별칭으로 바꾼 표시 구절까지 같은지 다시 본다. 본문에 남은 문단이 없으면 `FAILED`. |
| 4.2 2차 검증 | 판정이 빠진 쌍은 `INSUFFICIENT`, 엇갈리면 나쁜 쪽으로 본다. 한 문단의 인용은 함께 보여 주고 판정은 인용마다 받는다(따로 견주면 여러 항을 이어 쓴 문단이 `불일치`로 나왔다). 이유를 먼저 쓰고 판정을 고르게 한다(반대 순서에서는 이유가 일치인데 판정이 `CONTRADICTED` 인 답이 있었다). 초안 지시문은 조항마다 문단을 나누고 쓴 날짜·금액을 인용 구절에 담게 한다. 최대 60쌍이며 넘친 수는 `truncated_pairs` 로 남긴다. 인용 없이 법령·판례를 말하는 문단은 `needs_source` 로 표시한다. |
| 2.1·2.2 판례 | 별개·반대의견이 있는 판결은 싣지 않는다(적재 거부). `판결요지N` 마다 한 청크이고 사건 표시와 같은 번호의 `판시사항N` 을 앞에 붙인다. 인용 ID 는 `precedent:{법원}:{사건번호}:{판시사항N|판결요지N}` 이며, 나뉘지 않은 요지는 번호가 없다. 참조 목록에는 법령 이름을 밝힌 조문만 적는다. 질의응답(`qa-v2`)과 초안(`draft-v7`) 지시문은 현행 법령을 판례보다 앞세우고 법리를 판결요지에서 인용하게 한다. |
| 2.3 판례 검색 | 법령·계약서 8청크와 따로, 법령 1위와 유사도 차이가 0.02 안이고 `min_cosine` 이상인 판례를 최대 2청크 덧붙인다(한데 섞으면 조문 Recall@8 이 0.83 으로 떨어진다). 질문에 적힌 사건번호는 먼저 넣는다(병합 사건은 뒤 번호로도 찾는다). 보류 판단은 판례를 뺀 점수로 한다. 초안은 조문 15 + 판례 3청크까지. |
| 6.4 `GET /api/drafts` | 목록에서 초안을 구별하도록 본문 제목(`title`, 작성 전에는 `null`)도 돌려준다. |
| 4.1 자동 진행 | 화면이 `/run` 을 한 단계씩 되풀이해 부른다. 화면을 벗어나면 하던 단계까지만 저장하고 멈추며 `이어서 진행` 으로 재개한다. |
| 4.2 재검증 배지 | 문단마다 `일치`(모든 인용 `SUPPORTED`)·`불일치`(하나라도 `CONTRADICTED`)·`확인필요`(근거 부족, 또는 법을 말하지만 인용 없음). 법을 말하지 않는 문단은 `인용 없음`. |
| 4.3 승인 | `불일치`·`확인필요` 문단이 남아도 승인할 수 있으나, 검토자가 근거를 직접 확인했다고 표시해야 승인 버튼이 켜진다(화면에서만 확인하고 서버는 막지 않는다). |
| 5.2 PII 차단 | 게이트웨이는 근거 ID(UUID)를 빼고 검사한다. 구절 ID 의 숫자가 약 0.16% 확률로 전화번호 모양이 되어, 그 구절을 담은 정상 요청이 늘 막혔다(당시 색인 244개 중 1개). |
| 4.2 첨부 문서 | 첨부 문서는 검색 순위와 상관없이 24,000바이트까지 모두 넣는다. b-04 실측에서 보증금·차임·기간 조항이 법령에 밀려 빠지고 초안이 "(확인 필요)"로 비었기 때문이다. 넘치면 검색 점수가 높은 것부터 담고, 못 담은 구절 수와 문서를 `missing_facts` 로 알린다. 첨부 문서가 대체되었거나 작성자의 것이 아니면 빼고 쓰지 않고 `SOURCES_CHANGED` 로 멈춘다. 빠진 사실은 첨부 문서까지 본 쟁점 단계가 정리한다. |
| 4.1 초안 검색 | 첫 단계가 첨부 문서까지 읽고 쟁점마다 검색 문장을 쓴다(최대 8개). 첨부 문서가 있으면 강행규정을 찾는 문장을 늘 더한다. 공개 자료는 첨부 문서와 따로 찾고, 점수 합이 아니라 질의마다 1위부터 담는다. 검색 문장이 법 이름과 조문 번호를 밝히면 찾은 결과 가운데 그 조문도 1위로 친다(그 조문을 인용한 다른 조문이 1위가 되어 주택임대차보호법 제7조·민법 제623조가 빠졌다). b-03·b-05 실측에서 조항에 맞는 법령(민법 제652조 등)이 빠졌기 때문이다. |
| 4.2 출처 표시 | 재검증 쌍에 프로그램이 확인한 출처(`문서1 제5조`)를 함께 준다. 구절만 주면 "이 사건 계약서 제5조"라고 쓴 옳은 문단이 조항 번호를 확인할 수 없다는 이유로 `확인필요`가 된다. |
| 4.1 출력 한도 | 초안 20,000·쟁점 8,000토큰(추론 포함). 조항이 많은 검토 의견서(b-05)가 12,000에서 잘렸다. 호출 제한 시간 180초 안에 끝날 크기로 정했다. |
| 4.3 승인 감사 | 확인되지 않은 문단을 안고 승인하면 `DRAFT_APPROVED` 의 `detail` 에 상태별 문단 수(`unresolved`)를 남긴다. |
| 7.3 실행 | 평가도 화면과 같은 `DraftWorkflowEngine` 으로 쓴다. 가린 글과 매칭까지 정해진 사건을 임시 문서·초안으로 넣고, 끝나면 결과만 `eval_run_items` 로 옮긴 뒤 지운다(로그인할 수 없는 전용 계정 명의). 예산 중단·공급자 장애 때는 초안을 남겨 두어 `eval resume` 이 멈춘 단계부터 잇는다. |
| 7.3 채점 | `eval_run_items.rubric_scores`(0007). `eval review --scores` 로 다섯 축을 매기면 판정이 정해진다: **①·③은 2점, 나머지는 1점 이상**이면 통과. 초안이 만들어지지 않았거나 본문에 미검증 인용이 남으면 자동 실패이고, 그 밖에는 사람이 채점하기 전까지 통과로 세지 않는다. 쟁점별 근거 인용·역할과 별칭이 어긋난 표기·재검증 판정 수는 채점을 돕는 자료일 뿐이다. |
| 7.3 문항 | `issues`(쟁점과 대체 가능한 근거), `pitfalls`, `reference` 를 둔다. 첨부 문서의 인용은 `doc1:제5조` 처럼 적는다. |
| 5.4 확정 상한 | b-04 재실측(49,501토큰 / $0.361, 한 요청 예약 최대 50,004 / $0.392)으로 정했다. `request` 130,000 / $0.72, `draft_agent` 200,000 / $1.20. 질의응답은 `qa_single` 40,000 / $0.30 이 따로 막는다. |
| 5.4 초안 실측 | `eval run --dataset scenario_b_drafts --items <1건> --calibration-demo`. `CALIBRATION_DEMO` 로 `demo_temp` 상한을 쓰되 `draft_agent` 칸에 기록해 `budget calibration-report` 에 상한 하한값이 나온다. 평가와 실측에서는 다른 모델로 폴백하지 않는다. 반려 후 다시 쓰기·재검증도 같은 초안의 누적에 더해지므로 상한은 그만큼 여유를 둔다. |

**알려진 한계**: 준용 조문을 따라가는 검색이 없다(예: 민법 제654조 → 제616조). 표준계약서 `별지1` 의 인용 단위가 커서 인용
위치 판정이 느슨하다. 로그인 시도 제한과 nonce 기반 CSP 는 배포 전에 넣어야 한다.

#### E. Phase 3 구현 정합화

| 본문 | 실제 구현 |
| --- | --- |
| 6.1 `app_console` | 평가 화면만 쓰는 DB 계정(0008). 평가 표 조회, 판정 열(`human_verdict`·`human_tags`·`rubric_scores`)과 `eval_runs.metrics_json` 변경, `eval_dataset_reviews`·`audit_logs` 추가만 된다. 사용자는 id·이름만 읽는다. 계정이 없으면 마이그레이션이 이유를 알리고 멈춘다. |
| 6.1 `eval_dataset_reviews` 추가 | 정답지 검수 기록(추가 전용). 평가셋이 아니라 **문항**의 해시(`item_sha256`)에 묶어, 문항 하나를 고쳐도 나머지 검수는 남는다. 같은 문항은 마지막 기록을 쓴다. 틀림에는 메모가 꼭 있어야 한다. |
| 6.1 `eval_run_items.human_tags` 추가 | 사람이 붙인 오류 분류. 자동 태그(`error_tags`)와 섞지 않는다. |
| 7.2 `human_reviewed` | 쓰지 않는다. 보고서의 검수 여부는 모든 문항의 마지막 검수가 `맞음` 인지로 정한다. 해시가 바뀌지 않게 필드만 남겼다. |
| 6.2 감사 이벤트 | `EVAL_DATASET_REVIEWED` 추가. 화면의 판정은 `EVAL_HUMAN_VERDICT_RECORDED` 에 실제 검토자의 id 와 바꾸기 전후 값을 남긴다. CLI 판정은 지금처럼 `local_operator` 다. |
| 6.4 비교 | 문항별로 통과 횟수를 먼저 보고, 같으면 루브릭 총점으로 좋아짐·나빠짐을 가린다. 어느 쪽이든 판정 대기가 있으면 `판정 대기` 로 따로 센다. 여러 번 돌린 실행은 모든 회차를 합친 건수로 비율을 낸다. |
| 6.4 판정·검수 메모 | 저장 전에 개인정보를 검사한다. 이름처럼 보이는 말은 사람이 확인하면 저장되고, 번호 형식은 확인해도 막는다. |
| 6.1 `prompt_search_configs` | 0009. 지시문의 업무 규칙과 검색 수치 다섯 개를 버전(`v1`, `v2`…)으로 둔다. 내용은 추가만 되고 `is_active`·`activated_at` 만 바뀐다. 고정 문구와 재검증 지시문은 코드(`app/aiconfig/templates.py`)에 있다. `v1` 은 이전 지시문과 글자까지 같다. 그 값은 `0009_first_config.json` 에 고정했다. |
| 6.1 `config_id` | `eval_runs`·`draft_runs` 에 둔다. `NULL` 은 0009 이전의 기록이며 `v1` 로 잇는다. 질의응답은 `config_version` 에 `v1/qa-v2/retrieval-2` 처럼 남긴다. `eval_runs.triggered_by` 가 `NULL` 이면 명령줄에서 시작한 것이다. |
| 6.1 `app_console` 권한(0009) | 평가 실행에 필요한 추가·진행 열 변경, 예산 예약과 원장 추가, 평가용 초안·문서 삭제. 예산 상한, 설정 내용, 사용자, 초안 승인 열은 바꾸지 못하고 평가 기록은 지우지 못한다. |
| 6.1 행 보안(0009) | `documents`·`draft_runs`·`draft_steps` 에 켰다. `app_console` 은 공개 자료와 평가용 계정의 행만 보고, 공개 자료는 고치거나 지우지 못한다. `app_runtime` 은 평가용 계정의 행만 보지 못한다. 평가용 계정은 마이그레이션이 만들고 `eval_account_id()` 로 찾는다. |
| 7.x 실행 | 전역·실행별 잠금을 한 연결이 쥐고 문항과 초안 단계마다, 그리고 결과를 저장하기 전에 그 연결을 확인한다. 잠금을 잃으면 상태를 건드리지 않고 멈춘다. 죽은 실행은 서버가 켜질 때나 다음 실행이 시작될 때 두 잠금을 얻은 뒤 `interrupted` 로 바꾸고, 열린 예약을 `expired_estimated` 로 적는다. 보고서에 추정분을 따로 보인다. |
| 7.x 운영 전환 | 운영 버전과 달라진 부분에 따라 A·B 평가를 요구한다. 지금 평가셋 파일·고정 문구·모델·자료와 조건이 같고 캐시를 읽지 않은 전체 실행 중 **가장 최근 것**으로 정한다. 측정값이 없거나, 미검증 인용이 노출됐거나, 완성하지 못한 초안·답을 받지 못한 문항·판정 대기가 남으면 막는다. 한 번 운영한 버전은 평가 없이 되돌린다. |
| 6.1 `pii_rule_versions` | 0010. 개인정보 탐지의 예외 표현과 이름이 아닌 낱말을 버전으로 둔다. 내용은 추가만 되고 `is_active` 만 바뀐다. 첫 값은 `0010_first_pii_rules.json` 에 고정했고, YAML(`config/pii_model.yaml`)에는 모델 정보만 남겼다. 운영 규칙은 요청마다 DB 에서 읽고 모델은 한 번만 불러온다. |
| 6.1 `app_console` 권한(0010) | 사용자의 이메일·역할 조회와 `role` 변경, 세션 삭제, 예산 상한·확정 상태 변경, 감사 기록 조회, 규칙 버전 추가. 비밀번호·세션 해시는 읽지 못하고, 시연 누적 구간과 저장한 규칙 내용은 고치지 못한다. |
| 6.3 역할 변경 | 관리자 행을 모두 잠근 거래 안에서 관리자 확인, 변경, 세션 삭제, 배정 해제, 감사 기록을 함께 한다. 자기 역할은 바꿀 수 없으므로 관리자는 늘 한 명 이상 남는다. 배정은 `release_reviews()`(주인 권한 함수)가 풀며, 검토자가 아닌 사용자의 승인·반려 전 초안에만 듣는다. 반려된 초안은 이력을 남기고, 작성자가 다시 낼 때 검토자가 아니면 배정을 푼다. 다시 내기와 겹치면 초안 행을 먼저 잠가 끝난 상태를 보고 푼다. 검토자 배정은 역할 변경과 같은 권고 잠금을 쓰고, 둘 다 역할 → 초안 순서로 잠근다. |
| 5.x PII 정규식 | 표준 `re` 대신 `google-re2`. 식 50개, 하나에 200자까지. 되풀이해 찾는 시간은 문서마다 5초로 막고, 넘으면 예외를 덜 적용한다(더 많이 가린다). 빈 글에도 맞는 식은 거부하고 빈 구간은 모으지 않는다. 후보가 예외 하나에 완전히 들어갈 때만 빼며, 맞닿은 예외를 합치지 않는다. 규칙 저장과 되돌리기 모두 같은 기준을 통과해야 한다. 감사 기록에는 바뀐 개수와 점수만 남긴다. |
| 6.4 감사 기록 조회 | 번호 기준으로 쪽을 나눠 그사이 기록이 쌓여도 겹치거나 빠지지 않는다. 날짜는 한국 시각이다. |
| 6.1 `work_tasks` | 0011. 과업의 시작·완료와 사람마다 쓴 시간을 나눠 두 표에 둔다. 초안은 작성자와 검토자가 각자 시간을 쓰기 때문이다. `app_runtime` 은 시작 시각을 고치거나 기록을 지우지 못하고, `app_console` 은 조회만 한다. 0011 전에 만든 초안은 접수 시각이 없어 재지 않는다. |
| 6.1 `roi_baselines` | 중앙값과 표본 수를 손으로 적는 대신 과업 한 건씩 등록하고 서버가 계산한다. 잘못 적은 값은 고치거나 지우지 않고 `voided_at` 으로 뺀다. |
| 6.4 과업의 시작과 완료 | 초안은 `POST /api/drafts` 부터 승인까지다. 사실관계를 고쳐 다시 접수하면(`previous_id`) 처음 접수한 때부터 잰다. 접수가 만료됐으면 새로 재고, 화면도 모은 시간을 버린다. 시각은 모두 DB 시계다. 질의응답은 질문을 쓰기 시작한 때부터 사용자가 답을 확인했다고(또는 얻지 못했다고) 알릴 때까지이고, 그사이 여러 번 물어도 한 과업이다. |
| 6.4 품질 기준 | 초안은 검토자의 승인, 질의응답은 질문한 사람의 확인이다. 통과하지 못한 과업과 끝내지 않은 과업은 단축률에서 빼고 건수를 함께 보인다. |
| 6.4 작업 시간 | 화면이 숨은 탭·다른 작업 탭·5분 넘게 멈춘 시간을 빼고 1분마다 보낸다. 서버는 한 사람의 합이 과업을 시작한 뒤 흐른 시간을 넘으면 거부한다. 초안은 두 사람의 합이라 E2E 시간보다 길 수 있다. 검토를 맡기 전에 열어 본 검토자의 시간도 넣는다. 시간을 받지 못한 과업은 0초로 세지 않는다. 목표(35%)는 E2E 시간으로 판정하고, 어느 쪽이든 표본이 5건보다 적으면 참고값이라고 적는다. |
