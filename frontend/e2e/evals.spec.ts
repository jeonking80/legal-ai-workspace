import { expect, test, type Page } from "@playwright/test";

async function open(page: Page, name: string) {
  await page.goto("/login");
  await page.getByLabel("이메일").fill(`${name}@example.com`);
  await page.getByLabel("비밀번호").fill("e2e-only-password");
  await page.getByRole("button", { name: "로그인" }).click();
  await page.getByRole("link", { name: "평가" }).click();
  await expect(page.getByRole("heading", { name: "평가", level: 1 })).toBeVisible();
}

const list = (page: Page) => page.getByRole("region", { name: "평가 실행 목록" });

test("검토자가 판정하면 두 실행의 비교에 반영된다", async ({ page }) => {
  await open(page, "reviewer");
  await list(page).getByRole("button", { name: "시험 질문" }).first().click();
  await page.getByRole("button", { name: /^n1/ }).click();
  const form = page.getByRole("form", { name: "사람 판정" });
  await expect(form.getByRole("button", { name: "판정 저장" })).toBeDisabled();
  await form.getByLabel("통과").check();
  await form.getByLabel("누락").check();
  await form.getByLabel("판정 이유(선택)").fill("010-1234-5678 로 물어봄");
  await form.getByRole("button", { name: "판정 저장" }).click();
  await expect(form.getByRole("alert")).toContainText("개인정보");
  await form.getByLabel("판정 이유(선택)").fill("표현만 다르고 뜻은 같음");
  await form.getByRole("button", { name: "판정 저장" }).click();
  await expect(page.getByText("판정을 저장했습니다.")).toBeVisible();
  await expect(page.getByText("(사람이 판정함)")).toBeVisible();

  await page.getByRole("button", { name: "문항 목록으로" }).click();
  await expect(page.getByRole("row", { name: /^n1/ })).toContainText("누락");
  await page.getByRole("button", { name: "목록으로" }).click();

  const boxes = list(page).getByRole("row", { name: /시험 질문/ }).getByRole("checkbox");
  await boxes.nth(0).check();
  // 다른 평가셋의 실행은 고를 수 없다.
  await expect(list(page).getByRole("row").filter({ hasNotText: "시험 질문" }).getByRole("checkbox")).toBeDisabled();
  await boxes.nth(1).check();
  await page.getByRole("button", { name: "두 실행 비교" }).click();
  const comparison = page.getByRole("region", { name: "실행 비교" });
  await expect(comparison.getByRole("row", { name: /전체 통과율/ })).toContainText("50.0% (1/2)");
  await expect(comparison.getByRole("row", { name: /전체 통과율/ })).toContainText("+50.0%p");
  await expect(comparison.getByText("retrieval.top_k")).toBeVisible();
  await expect(comparison.getByRole("region", { name: "좋아짐" })).toContainText("n1");
});

test("초안은 다섯 축을 모두 골라야 저장된다", async ({ page }) => {
  await open(page, "reviewer");
  await list(page).getByRole("button", { name: "시험", exact: true }).click();
  await page.getByRole("button", { name: /^t1/ }).click();
  const form = page.getByRole("form", { name: "사람 판정" });
  const save = form.getByRole("button", { name: "판정 저장" });
  for (const axis of ["당사자", "쟁점", "인용", "논리"]) {
    await form.getByRole("group", { name: axis, exact: true }).getByLabel("2점").check();
    await expect(save).toBeDisabled();
  }
  await form.getByRole("group", { name: "형식" }).getByLabel("1점").check();
  await save.click();
  await expect(page.getByRole("heading", { name: "t1" })).toContainText("통과");
});

test("정답지를 원문과 견주어 검수하고 다음 문항으로 넘어간다", async ({ page }) => {
  await open(page, "reviewer");
  await page.getByRole("tab", { name: "정답지 검수" }).click();
  await page.getByRole("button", { name: "질의응답 50문항 검수" }).click();
  await expect(page.getByRole("heading", { name: "a-01 문항과 정답" })).toBeVisible();
  await expect(page.getByRole("region", { name: "근거 원문" })).toContainText("다음 날부터");
  await page.getByRole("button", { name: "정답이 맞음" }).click();
  await expect(page.getByRole("heading", { name: "a-02 문항과 정답" })).toBeVisible();
  await expect(page.getByText("50문항 중 1문항 검수함")).toBeVisible();

  await expect(page.getByRole("button", { name: "정답이 틀림" })).toBeDisabled();
  await page.getByLabel("메모(틀림이면 꼭 적어 주세요)").fill("기간이 다릅니다");
  await page.getByRole("button", { name: "정답이 틀림" }).click();
  await expect(page.getByRole("heading", { name: "a-03 문항과 정답" })).toBeVisible();
  await page.getByRole("button", { name: "평가셋 목록으로" }).click();
  await expect(page.getByText("50문항 중 맞음 1, 틀림 1, 남음 48")).toBeVisible();
});

test("실무자와 관리자는 보기만 한다", async ({ page }) => {
  for (const name of ["worker", "admin"]) {
    await page.context().clearCookies();
    await open(page, name);
    await expect(page.getByText("실행, 설정, 판정, 검수는 검토자만 합니다.")).toBeVisible();
    await list(page).getByRole("button", { name: "시험 질문" }).first().click();
    await page.getByRole("button", { name: /^x1/ }).click();
    await expect(page.getByRole("region", { name: "문항과 정답" })).toBeVisible();
    await expect(page.getByRole("form", { name: "사람 판정" })).toHaveCount(0);
    await page.getByRole("tab", { name: "정답지 검수" }).click();
    await page.getByRole("button", { name: "질의응답 50문항 보기" }).click();
    await expect(page.getByRole("region", { name: "근거 원문" })).toBeVisible();
    await expect(page.getByRole("button", { name: "정답이 맞음" })).toHaveCount(0);
  }
});

test("규칙을 고치면 새 버전이 되고 평가 전에는 운영할 수 없다", async ({ page }) => {
  await open(page, "reviewer");
  await page.getByRole("tab", { name: "설정 버전" }).click();
  await expect(page.getByRole("row", { name: /^v1/ })).toContainText("운영 중");
  await page.getByRole("button", { name: "v1", exact: true }).click();
  const draft = page.getByRole("region", { name: "초안 3단계: 서면 작성" });
  await expect(draft.getByText(/^고칠 수 없는 문구/).first()).toBeVisible();
  const extra = draft.getByRole("textbox", { name: /선택/ });
  await extra.fill("홍길동 사건처럼 증명책임을 적습니다.");
  const form = page.getByRole("form", { name: "새 버전 저장" });
  await form.getByLabel("무엇을 왜 바꿨나요").fill("증명책임 누락을 고침");
  await form.getByRole("button", { name: "새 버전으로 저장" }).click();
  await expect(form.getByRole("alert")).toContainText("개인정보");
  await extra.fill("증명책임이 누구에게 있는지 적습니다.");
  await form.getByRole("button", { name: "새 버전으로 저장" }).click();

  await expect(page.getByRole("heading", { name: /^v2/ })).toContainText("평가 필요");
  await expect(page.getByRole("list", { name: "운영 조건" })).toContainText("서면 초안 6건");
  await expect(page.getByRole("button", { name: "이 버전으로 운영" })).toBeDisabled();
  await expect(page.getByText("실제 AI 호출이 꺼져 있어")).toBeVisible();
  await expect(page.getByRole("button", { name: "서면 초안 6건 평가" })).toBeDisabled();

  await page.getByLabel(/^최소 의미 유사도/).fill("0.2");
  await expect(page.getByRole("button", { name: "새 버전으로 저장" })).toBeDisabled();
});

test("실무자는 설정 버전을 보기만 한다", async ({ page }) => {
  await open(page, "worker");
  await page.getByRole("tab", { name: "설정 버전" }).click();
  await page.getByRole("button", { name: "v1", exact: true }).click();
  await expect(page.getByRole("region", { name: "검색 수치" })).toBeVisible();
  await expect(page.getByLabel(/^최소 의미 유사도/)).not.toBeEditable();
  await expect(page.getByRole("button", { name: "서면 초안 6건 평가" })).toHaveCount(0);
});

test("최대 비용을 확인해야 평가가 시작되고, 값이 바뀌면 다시 보여 준다", async ({ page }) => {
  let round = 0;
  const confirmed: string[] = [];
  await page.route("**/api/evals/configs", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), can_run: true } });
  });
  await page.route("**/api/evals/estimate", (route) =>
    route.fulfill({ json: { items: 6, calls: 42, max_cost_usd: ["4.60", "4.80"][round++] } }),
  );
  await page.route("**/api/evals/runs", async (route) => {
    if (route.request().method() === "GET") return route.continue();
    confirmed.push(route.request().postDataJSON().confirmed_cost_usd);
    return confirmed.length === 1
      ? route.fulfill({ status: 409, json: { code: "EVAL_COST_CHANGED", message: "최대 비용이 달라졌습니다." } })
      : route.fulfill({ status: 202, json: { run_id: "x" } });
  });
  await open(page, "reviewer");
  await page.getByRole("tab", { name: "설정 버전" }).click();
  await page.getByRole("button", { name: "v1", exact: true }).click();
  await page.getByRole("button", { name: "서면 초안 6건 평가" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("$4.60");
  await dialog.getByRole("button", { name: "비용 확인하고 실행" }).click();
  await expect(dialog).toContainText("$4.80");
  await dialog.getByRole("button", { name: "비용 확인하고 실행" }).click();
  await expect(list(page)).toBeVisible();
  expect(confirmed).toEqual(["4.60", "4.80"]);
});
