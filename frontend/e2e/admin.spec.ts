import { expect, test, type Page } from "@playwright/test";

async function login(page: Page, name: string) {
  await page.goto("/login");
  await page.getByLabel("이메일").fill(`${name}@example.com`);
  await page.getByLabel("비밀번호").fill("e2e-only-password");
  await page.getByRole("button", { name: "로그인" }).click();
  await expect(page.getByRole("button", { name: "로그아웃" })).toBeVisible();
}

async function open(page: Page, tab: string) {
  await login(page, "admin");
  await page.getByRole("link", { name: "관리" }).click();
  await expect(page.getByRole("heading", { name: "관리", level: 1 })).toBeVisible();
  await page.getByRole("tab", { name: tab }).click();
}

test("관리자가 아니면 메뉴도 화면도 열리지 않는다", async ({ page }) => {
  await login(page, "worker");
  await expect(page.getByRole("link", { name: "관리" })).toHaveCount(0);
  await page.goto("/admin");
  await expect(page.getByText("관리 화면은 관리자만 쓸 수 있습니다.")).toBeVisible();
  await expect(page.getByRole("tab")).toHaveCount(0);
});

test("역할을 바꾸면 그 사용자는 로그아웃되고 감사 기록이 남는다", async ({ page, browser }) => {
  const other = await browser.newContext();
  const worker = await other.newPage();
  await login(worker, "worker");

  await open(page, "사용자");
  // 자기 역할에는 고르는 칸이 없다.
  await expect(page.getByRole("combobox")).toHaveCount(2);
  const role = page.getByLabel("시험 practitioner 역할");
  for (const next of ["reviewer", "practitioner"]) {
    await role.selectOption(next);
    await page.getByRole("dialog").getByRole("button", { name: "역할 바꾸기" }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(role).toHaveValue(next);
  }
  await worker.reload();
  await expect(worker).toHaveURL(/login/);
  await other.close();

  await page.getByRole("tab", { name: "감사 기록" }).click();
  await page.getByLabel("종류").selectOption("RBAC_ROLE_UPDATED");
  const rows = page.getByRole("row", { name: /역할 변경/ });
  await expect(rows).toHaveCount(2);
  await rows.first().getByText("자세히").click();
  await expect(rows.first()).toContainText("reviewer");
  await page.getByLabel("종료일").fill("2020-01-01");
  await expect(page.getByText("조건에 맞는 기록이 없습니다.")).toBeVisible();
});

test("한도를 사유와 함께 바꾼다", async ({ page }) => {
  await open(page, "예산");
  await page.getByRole("button", { name: "이번 달 한도 바꾸기" }).click();
  const form = page.getByRole("dialog");
  await form.getByLabel("금액 한도(달러)").fill("40");
  await expect(form.getByRole("button", { name: "한도 저장" })).toBeDisabled();
  await form.getByLabel("사유").fill("운영 한도 확정");
  await form.getByRole("button", { name: "한도 저장" }).click();
  await expect(page.getByRole("row", { name: /^이번 달/ })).toContainText("$40.00");
});

test("중단된 한도만 풀 수 있다", async ({ page }) => {
  let locked = true;
  await page.route("**/api/budget/status", (route) =>
    route.fulfill({
      json: [
        {
          scope: "daily",
          calibration_status: "calibrated",
          max_tokens: 1000,
          max_cost_usd: null,
          hard_stop_locked: locked,
          locked_reason: null,
          consumed_tokens: 1000,
          consumed_cost_usd: "0.0012",
        },
      ],
    }),
  );
  let sent: unknown;
  await page.route("**/api/admin/budget/unlock", (route) => {
    sent = route.request().postDataJSON();
    locked = false;
    return route.fulfill({ status: 204 });
  });
  await login(page, "admin");
  await page.goto("/admin");
  await page.getByRole("tab", { name: "예산" }).click();
  await page.getByRole("button", { name: "오늘 중단 풀기" }).click();
  const form = page.getByRole("dialog");
  await form.getByLabel("새 토큰 한도").fill("2,000");
  await expect(form.getByText("0보다 큰 숫자를 쉼표 없이")).toBeVisible();
  await form.getByLabel("새 토큰 한도").fill("10.5");
  await expect(form.getByText("토큰은 소수로 적을 수 없습니다.")).toBeVisible();
  await form.getByLabel("새 토큰 한도").fill("2000");
  await form.getByLabel("사유").fill("시연 계속");
  await form.getByRole("button", { name: "중단 풀기" }).click();
  await expect(page.getByRole("button", { name: "오늘 중단 풀기" })).toHaveCount(0);
  expect(sent).toEqual({
    scope: "daily",
    new_limit_tokens: 2000,
    new_limit_cost_usd: null,
    one_time_override_tokens: null,
    note: "시연 계속",
    pii_confirmed: false,
  });
});

test("개인정보 규칙은 기준을 통과해야 적용되고 되돌릴 수 있다", async ({ page }) => {
  await open(page, "개인정보 규칙");
  const form = page.getByRole("form", { name: "규칙 고치기" });
  const patterns = form.getByLabel("개인정보가 아닌 표현");
  const words = form.getByLabel("이름이 아닌 말");
  const original = await patterns.inputValue();
  await patterns.fill(`${original}\n[가-힣]{2,4}`);
  await form.getByLabel("무엇을 왜 바꿨나요").fill("규칙 조정");
  await form.getByRole("button", { name: "확인하고 적용" }).click();
  await expect(form.getByRole("alert")).toContainText("기준에 못 미칩니다", { timeout: 30_000 });

  await patterns.fill(original);
  await words.fill(`${await words.inputValue()}, 서민`);
  await form.getByRole("button", { name: "확인하고 적용" }).click();
  await expect(page.getByText(/새 규칙을 쓰고 있습니다. 재현율/)).toBeVisible({ timeout: 30_000 });
  const versions = page.getByRole("table", { name: "규칙 버전" });
  await expect(versions.getByRole("row", { name: /^v2/ })).toContainText("쓰는 중");
  await versions.getByRole("button", { name: "v1로 되돌리기" }).click();
  await expect(versions.getByRole("row", { name: /^v1/ })).toContainText("쓰는 중", { timeout: 30_000 });
});

test("자료의 버전을 본다", async ({ page }) => {
  await open(page, "자료 버전");
  const row = page.getByRole("row", { name: /^주택임대차보호법/ }).first();
  await expect(row).toContainText("법령");
  await expect(row).toContainText("쓰는 중");
});
