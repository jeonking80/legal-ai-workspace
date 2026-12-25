# 화면

문서 뷰어와 개인정보 검수·근거 Q&A 를 나란히 보여 주는 Next.js 앱이다.

```bash
npm ci
npm run dev                                           # 개발. 백엔드는 http://127.0.0.1:8000
npm run build && BACKEND_URL=http://내부주소:8000 npm start   # 운영. 실행할 때 주소를 읽는다
```

브라우저는 이 서버의 `/api` 만 호출하고 `src/app/api/[...path]/route.ts` 가 백엔드로 넘긴다. 세션 쿠키가 같은
출처에만 머물며, Origin(스킴·호스트·포트)이 다르거나 없는 변경 요청은 여기서 거부한다. TLS 를 앞단 프록시에서
끝내면 `PUBLIC_ORIGIN=https://서비스주소` 를 반드시 준다(정확히 일치해야 통과). 백엔드는 외부에 직접 노출하지 않는다.

서버의 글자 위치는 코드포인트 기준이고 JS 는 UTF-16 기준이다. 경계에서 `src/lib/offsets.ts` 로만 변환한다.

## 검사 (실호출 0)

```bash
npm run lint && npm run typecheck && npm test
npm run build && npm run e2e -- --trace off
```

E2E 는 `backend/tests/e2e_server.py` 를 띄운다. 임시 PostgreSQL 과 실제 검색·개인정보 모델을 쓰고 LLM 만
정해진 답을 내는 가짜이다. 로컬 PostgreSQL 16 + pgvector 와 모델 파일(`backend/README.md`)이 필요하다.
다른 Chromium 을 쓰려면 `CHROMIUM_PATH` 를 준다.
