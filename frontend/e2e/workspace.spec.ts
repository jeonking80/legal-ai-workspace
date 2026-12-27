import { expect, test, type Page } from "@playwright/test";

const CONTRACT = `부동산 임대차 계약서 😀
제1조(목적) 임대인 홍길동과 임차인 김철수는 아래 주택에 관하여 계약을 맺는다.
제2조(보증금) 보증금은 금 일억원으로 하고 계약과 동시에 지급한다. 담당 코드명은 푸른고래이다.
제3조(확인) 푸른고래는 계약을 확인한다. 임대인 연락처는 010-1234-5678 이다.
특약사항
1. 반려동물은 사육하지 않기로 한다.
`;

async function login(page: Page, name = "worker") {
  await page.goto("/login");
  await page.getByLabel("이메일").fill(`${name}@example.com`);
  await page.getByLabel("비밀번호").fill("e2e-only-password");
  await page.getByRole("button", { name: "로그인" }).click();
  await expect(page.getByRole("heading", { name: "리걸AI 워크스페이스" })).toBeVisible();
  await expect(page.getByRole("button", { name: "로그아웃" })).toBeVisible();
}

const viewer = (page: Page) => page.getByRole("region", { name: "문서 보기" });
const work = (page: Page) => page.getByRole("region", { name: "작업", exact: true });

test("로그인하지 않으면 로그인 화면으로 간다", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByText("법률 자문 아님(검토용 보조 도구)")).toBeVisible();
  await page.getByLabel("이메일").fill("worker@example.com");
  await page.getByLabel("비밀번호").fill("wrong-password");
  await page.getByRole("button", { name: "로그인" }).click();
  await expect(page.getByRole("alert").filter({ hasText: /비밀번호/ })).toBeVisible();
});

test("다른 출처의 변경 요청은 프록시가 막는다", async ({ request }) => {
  const body = { email: "worker@example.com", password: "e2e-only-password" };
  const forged = await request.post("/api/auth/login", { data: body, headers: { origin: "http://evil.example" } });
  expect(forged.status()).toBe(403);
  expect((await request.post("/api/auth/login", { data: body })).status()).toBe(403);
  const downgraded = await request.post("/api/auth/login", { data: body, headers: { origin: "https://127.0.0.1:3130" } });
  expect(downgraded.status()).toBe(403);
});

test("답변의 인용을 누르면 원문 구절로 이동하고, 미확인 내용은 따로 보인다", async ({ page }) => {
  await login(page);
  await expect(page.getByText("법률 자문 아님(검토용 보조 도구)")).toBeVisible();
  await expect(page.getByRole("meter")).toHaveCount(2);
  await page.getByLabel("무엇을 확인할까요?").fill("보증금은 한 번에 얼마까지 올릴 수 있나요?");
  await page.getByRole("button", { name: "질문하기" }).click();
  await expect(page.getByText("조건에 따라 다릅니다")).toBeVisible();

  const warning = page.getByRole("region", { name: "근거 미확인" });
  await expect(warning).toContainText("두 배로 올릴 수 있습니다");
  await expect(warning.getByRole("button")).toHaveCount(0);
  await expect(page.getByText("지어낸 구절")).toHaveCount(0);

  await page.getByRole("button", { name: "주택임대차보호법 시행령 제8조 제1항" }).click();
  const mark = page.getByTestId("citation-highlight");
  await expect(mark).toHaveText("20분의 1의 금액을 초과하지 못한다");
  await expect(mark).toBeInViewport();
  await expect(viewer(page).getByRole("heading", { level: 2 })).toHaveText("주택임대차보호법 시행령");
});

test("근거가 없으면 보류를 알린다", async ({ page }) => {
  await login(page);
  await page.getByLabel("무엇을 확인할까요?").fill("임대인의 보증금 예치 의무를 정한 조문은 무엇인가요?");
  await page.getByRole("button", { name: "질문하기" }).click();
  await expect(page.getByText("답변을 보류했습니다")).toBeVisible();
  await expect(page.getByText("예치 의무를 정한 조문이 없습니다")).toBeVisible();
});

test("올리기, 직접 가리기, 검수, 내 문서 인용까지 이어진다", async ({ page }) => {
  await login(page);
  await page.getByLabel("올릴 문서").setInputFiles({
    name: "홍길동_계약서.txt",
    mimeType: "text/plain",
    buffer: Buffer.from(CONTRACT),
  });
  await expect(page.getByRole("heading", { name: "가릴 개인정보를 확인해 주세요" })).toBeVisible();
  const original = viewer(page).getByLabel("본문에서 가릴 부분 선택");
  await expect(original.locator("mark", { hasText: "010-1234-5678" })).toBeVisible();

  // 이모지 뒤의 글자를 마우스로 끌어 선택한다.
  const box = await original.evaluate((node) => {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let t = walker.nextNode(); t; t = walker.nextNode()) {
      const at = t.textContent?.indexOf("푸른고래") ?? -1;
      if (at < 0) continue;
      const range = document.createRange();
      range.setStart(t, at);
      range.setEnd(t, at + 4);
      const r = range.getBoundingClientRect();
      return { left: r.left, right: r.right, y: r.top + r.height / 2 };
    }
    throw new Error("없음");
  });
  const toolbar = page.getByRole("toolbar", { name: "가릴 유형" });
  const drag = async () => {
    await page.mouse.move(box.left + 1, box.y);
    await page.mouse.down();
    await page.mouse.move(box.right - 1, box.y, { steps: 5 });
    await page.mouse.up();
    await expect(toolbar).toBeVisible();
  };
  await drag();
  await page.keyboard.press("Escape");
  await expect(toolbar).toHaveCount(0);
  await page.mouse.click(box.left, box.y + 200); // 남은 선택을 푼다
  await drag();
  await toolbar.getByRole("button", { name: "인물" }).click();
  await expect(original.locator("mark", { hasText: "푸른고래" })).toHaveCount(2);

  const done = page.getByRole("button", { name: "검수 완료" });
  await expect(done).toBeDisabled();
  await page.getByLabel(/올린 원본이 즉시 폐기되는 것에 동의/).check();
  await done.click();

  const heading = viewer(page).getByRole("heading", { level: 2 });
  await expect(heading).toContainText("[인물");
  const saved = page.getByRole("region", { name: "문서 본문" });
  await expect(saved).toContainText("[연락처1]");
  for (const secret of ["홍길동", "김철수", "푸른고래", "010-1234-5678"]) {
    await expect(page.locator("body")).not.toContainText(secret);
  }

  await page.getByLabel("무엇을 확인할까요?").fill("계약서 특약에서 반려동물을 키울 수 있나요?");
  await page.getByRole("button", { name: "질문하기" }).click();
  await page.getByRole("button", { name: /특약1/ }).click();
  await expect(page.getByTestId("citation-highlight")).toHaveText("반려동물은 사육하지");
});

test("질문의 개인정보는 확인 창을 거쳐 가명으로 바뀐다", async ({ page }) => {
  await login(page);
  await page.getByLabel("무엇을 확인할까요?").fill("010-9999-8888 임대인이 보증금을 얼마까지 올릴 수 있나요?");
  await page.getByRole("button", { name: "질문하기" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "가리지 않기" }).click();
  await dialog.getByRole("button", { name: "가리지 않고 질문하기" }).click();
  await expect(dialog.getByRole("alert")).toBeVisible(); // 서버가 한 번 더 막는다
  await dialog.getByLabel("직접 가릴 표현").fill("010-9999-8888");
  await dialog.getByLabel("유형").selectOption("연락처");
  await dialog.getByRole("button", { name: "추가" }).click();
  await dialog.getByRole("button", { name: "가리고 질문하기" }).click();
  await expect(work(page).getByRole("heading", { name: /\[질문:연락처1\] 임대인이/ })).toBeVisible();
});

test("초안을 쓰고, 반려를 반영하고, 승인까지 간다", async ({ page, browser }) => {
  await login(page);
  await page.getByLabel("올릴 문서").setInputFiles({
    name: "초안용_계약서.txt",
    mimeType: "text/plain",
    buffer: Buffer.from(CONTRACT),
  });
  await page.getByLabel(/올린 원본이 즉시 폐기되는 것에 동의/).check();
  await page.getByRole("button", { name: "검수 완료" }).click();

  await page.getByRole("tab", { name: "서면 초안" }).click();
  await page.getByRole("button", { name: "새 초안 쓰기" }).click();
  await page
    .getByLabel("사실관계", { exact: true })
    .fill("😀 임대인 홍길동은 임차인 김철수에게 보증금을 두 배로 올려 달라고 했다. 연락처는 010-1234-5678 이다.");
  await page.getByRole("checkbox", { name: "초안용 계약서" }).check();
  await page.getByRole("button", { name: "다음: 개인정보 확인" }).click();
  const facts = work(page).getByLabel("사실관계에서 가릴 부분 선택");
  await expect(facts.locator("mark", { hasText: "010-1234-5678" })).toBeVisible();
  for (const name of ["홍길동", "김철수"]) {
    if (await facts.locator("mark", { hasText: name }).count()) continue;
    await work(page).getByLabel("직접 가릴 표현").fill(name);
    await work(page).getByRole("button", { name: "추가" }).click();
  }
  await page.getByRole("button", { name: "다음: 당사자 확인" }).click();

  // 인물은 모두 정해야 하고, 같은 자료의 두 사람을 같은 역할로 묶을 수 없다.
  const binding = page.getByRole("dialog", { name: "누가 누구인지 정해 주세요" });
  const start = binding.getByRole("button", { name: "초안 작성 시작" });
  await expect(start).toBeDisabled();
  await binding.getByLabel("사실관계 [인물A]").selectOption("임대인1");
  await expect(
    binding.getByLabel("사실관계 [인물B]").locator("option", { hasText: /^임대인1$/ }),
  ).toBeDisabled();
  await binding.getByLabel("사실관계 [인물B]").selectOption("임차인1");
  const people = binding.getByLabel(/^문서1 \[인물/);
  for (let i = 0; i < (await people.count()); i++) {
    await people.nth(i).selectOption(["임대인1", "임차인1", "기타인물1"][i] ?? "보증인1");
  }
  // 가린 곳이 그대로면 뒤로 갔다 와도 고른 역할이 남는다.
  await binding.getByRole("button", { name: "뒤로" }).click();
  await page.getByRole("button", { name: "다음: 당사자 확인" }).click();
  await expect(binding.getByLabel("사실관계 [인물B]")).toHaveValue("[케이스:임차인1]");
  await start.click();

  const status = (name: string) => work(page).getByRole("heading", { level: 2 }).filter({ hasText: name });
  await expect(status("승인 대기")).toBeVisible();
  const body = page.getByRole("article", { name: "초안 본문" });
  await expect(body.locator('[data-status="contradicted"]')).toContainText("불일치");
  await expect(body).not.toContainText("두 배로");
  await expect(page.getByRole("region", { name: "본문에서 뺀 내용" })).toContainText("두 배로 올려도 됩니다");
  for (const secret of ["홍길동", "김철수", "010-1234-5678"]) {
    await expect(page.locator("body")).not.toContainText(secret);
  }
  await body.getByRole("button", { name: "주택임대차보호법 시행령 제8조 제1항" }).click();
  await expect(page.getByTestId("citation-highlight")).toHaveText("20분의 1의 금액을 초과하지 못한다");

  // 검토자: 스스로 맡고, 첨부 문서를 열고, 개인정보를 가린 의견으로 반려한다.
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: "ko-KR" });
  const other = await context.newPage();
  await login(other, "reviewer");
  const openDraft = async () => {
    await other.getByRole("tab", { name: "서면 초안" }).click();
    await other.getByRole("button", { name: /내용증명.*승인 대기/ }).click();
  };
  await openDraft();
  await expect(other.getByRole("button", { name: "승인하기" })).toHaveCount(0);
  await other.getByText("사실관계와 가명").click();
  await expect(other.getByRole("button", { name: "문서1 열기" })).toBeDisabled();
  await other.getByRole("button", { name: "내가 검토하기" }).click();
  await expect(other.getByRole("button", { name: "승인하기" })).toBeVisible();
  await other.getByRole("button", { name: "문서1 열기" }).click();
  await expect(viewer(other).getByRole("heading", { level: 2 })).toHaveText("초안용 계약서");
  await other.getByLabel("반려 의견").fill("증액 한도를 고쳐 주세요. 문의 010-9999-8888");
  await other.getByRole("button", { name: "반려하기" }).click();
  await other.getByRole("dialog").getByRole("button", { name: "가리고 반려하기" }).click();
  await expect(other.getByRole("region", { name: "반려 의견" })).toContainText("[의견:연락처1]");

  // 작성자: 의견대로 다시 쓰게 하고, 글을 직접 고친다. 고칠 때마다 다시 검증한다.
  await page.getByRole("button", { name: "← 초안 목록" }).click();
  await page.getByRole("button", { name: /내용증명.*반려됨/ }).click();
  await expect(page.getByRole("region", { name: "반려 의견" })).toContainText("증액 한도를 고쳐 주세요");
  await page.getByRole("button", { name: "다시 쓰기" }).click();
  await expect(status("승인 대기")).toBeVisible();
  await expect(body.locator('[data-status="supported"]')).toContainText("20분의 1까지만");
  await page.getByRole("button", { name: "직접 고치기" }).click();
  await page.getByLabel("1번째 항목 2번째 문단").fill("임차인 김철수에게 답하여 주시기 바랍니다.");
  await page.getByRole("button", { name: "저장하고 재검증" }).click();
  await expect(work(page).getByRole("alert")).toContainText("개인정보로 보이는 표현이 있습니다: 김철수");
  await page.getByLabel("1번째 항목 2번째 문단").fill("민법에 따라 10일 안에 답하여 주시기 바랍니다.");
  await page.getByRole("button", { name: "저장하고 재검증" }).click();
  await expect(body.locator('[data-status="needs_source"]')).toContainText("10일 안에");
  await expect(status("승인 대기")).toBeVisible();

  // 확인이 필요한 문단이 남았으면 직접 확인했다고 표시해야 승인할 수 있다.
  await other.getByRole("button", { name: "← 초안 목록" }).click();
  await other.getByRole("tab", { name: "질문" }).click();
  await openDraft();
  await other.getByRole("button", { name: "승인하기" }).click();
  const approval = other.getByRole("dialog", { name: "이 초안을 승인할까요?" });
  await expect(approval).toContainText("확인필요 1개");
  await expect(approval.getByRole("button", { name: "승인" })).toBeDisabled();
  await approval.getByLabel(/직접 확인했습니다/).check();
  await approval.getByRole("button", { name: "승인" }).click();
  await expect(work(other)).toContainText("승인이 끝난 초안입니다");
  await expect(work(other)).toContainText("시스템 외부 수작업");
  await other.goto("/roi");
  const finished = other.getByRole("table", { name: "최근 끝낸 과업" }).getByRole("row", { name: /내용증명/ });
  await expect(finished).toContainText("승인");
  await expect(finished).not.toContainText("기록 없음");
  await context.close();
});

test("멈춘 초안은 이유를 알리고 멈춘 단계부터 이어서 한다", async ({ page }) => {
  await login(page);
  await page.getByRole("tab", { name: "서면 초안" }).click();
  await page.getByRole("button", { name: "새 초안 쓰기" }).click();
  await page
    .getByLabel("사실관계", { exact: true })
    .fill("보증금을 5퍼센트 넘게 올려 달라는 요구를 받았다. 계약 기간은 아직 남아 있다.");
  await page.getByRole("button", { name: "다음: 개인정보 확인" }).click();
  await page.getByRole("button", { name: "다음: 당사자 확인" }).click();
  let calls = 0;
  const report = {
    exceeded_scope: "daily",
    stopped_at_step: "RETRIEVAL",
    consumed_tokens: 900,
    requested_tokens: 200,
    max_tokens: 1000,
    reason: "limit",
  };
  await page.route("**/api/drafts/*/run", async (route) => {
    if (++calls === 2) return route.fulfill({ status: 503, json: { code: "X", message: "잠시 멈췄습니다" } });
    if (calls === 3) return route.fulfill({ json: { status: "PAUSED_BUDGET", stopped: { error: "BUDGET_HARD_STOP", report } } });
    return route.continue();
  });
  await page.getByRole("dialog").getByRole("button", { name: "초안 작성 시작" }).click();
  await expect(work(page).getByRole("alert")).toHaveText("잠시 멈췄습니다");
  const current = page.getByRole("list", { name: "진행 단계" }).locator('[aria-current="step"]');
  await expect(current).toContainText("조문·판례 찾기");
  const resume = page.getByRole("button", { name: "이어서 진행" });
  await resume.click();
  const stopped = page.getByRole("dialog", { name: "예산 한도에 도달해 작업을 멈췄습니다" });
  await expect(stopped).toContainText("조문·판례 찾기, 요청 200토큰");
  await stopped.getByRole("button", { name: "확인" }).click();
  await resume.click();
  await expect(current).toContainText("검토자 승인");
  expect(calls).toBe(7); // 단계 5번 + 멈춤 2번. 끝난 단계를 다시 하지 않는다.
});

test("관리자는 열람만 한다", async ({ page }) => {
  await login(page, "admin");
  await expect(page.getByRole("button", { name: "문서 올리기" })).toHaveCount(0);
  await expect(page.getByLabel("무엇을 확인할까요?")).toHaveCount(0);
  await expect(page.getByText("다른 사람이 올린 문서를 열면 감사 기록이 남습니다")).toBeVisible();
  await page.getByRole("tab", { name: "서면 초안" }).click();
  await expect(page.getByRole("heading", { name: "모든 초안" })).toBeVisible();
  await expect(page.getByRole("button", { name: "새 초안 쓰기" })).toHaveCount(0);
});

test("80% 경고와 100% 중단 안내", async ({ page }) => {
  const daily = (used: number, locked: boolean) => [
    {
      scope: "daily",
      calibration_status: "calibrated",
      max_tokens: 1000,
      max_cost_usd: null,
      hard_stop_locked: locked,
      locked_reason: locked ? "limit_reached" : null,
      consumed_tokens: used,
      reserved_tokens: 0,
      consumed_cost_usd: "0",
      reserved_cost_usd: "0",
    },
  ];
  await page.route("**/api/budget/status", (route) => route.fulfill({ json: daily(850, false) }));
  await login(page);
  await expect(page.getByText("오늘 예산의 85%")).toBeVisible();
  await page.route("**/api/budget/status", (route) => route.fulfill({ json: daily(1000, true) }));
  await page.reload();
  const dialog = page.getByRole("dialog", { name: "예산 한도에 도달해 작업을 멈췄습니다" });
  await expect(dialog).toContainText("1,000토큰 사용 / 1,000");
  await dialog.getByRole("button", { name: "확인" }).click();
  await expect(dialog).toHaveCount(0);
});

test("좁은 화면에서 가로로 넘치지 않는다", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page);
  await expect(viewer(page).getByRole("heading", { level: 2 })).toBeVisible();
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
  await expect(page.getByText("법률 자문 아님(검토용 보조 도구)")).toBeInViewport();
});
