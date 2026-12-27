import { expect, test, type Page } from "@playwright/test";

async function login(page: Page, name: string) {
  await page.goto("/login");
  await page.getByLabel("이메일").fill(`${name}@example.com`);
  await page.getByLabel("비밀번호").fill("e2e-only-password");
  await page.getByRole("button", { name: "로그인" }).click();
  await expect(page.getByRole("button", { name: "로그아웃" })).toBeVisible();
}

async function ask(page: Page) {
  await page.getByLabel("무엇을 확인할까요?").fill("보증금은 한 번에 얼마까지 올릴 수 있나요?");
  await page.getByRole("button", { name: "질문하기" }).click();
  await expect(page.getByText("조건에 따라 다릅니다").first()).toBeVisible();
}

const done = (page: Page) => page.getByRole("button", { name: "필요한 답을 확인했습니다" });

test("질문을 끝내면 걸린 시간이 남고, 손으로 한 시간과 견줄 수 있다", async ({ page, browser }) => {
  await login(page, "worker");
  await expect(page.getByRole("link", { name: "성과" })).toHaveCount(0);
  await expect(done(page)).toHaveCount(0);
  await ask(page);
  await done(page).click();
  await expect(page.getByText("걸린 시간을 기록했습니다")).toBeVisible();
  await expect(done(page)).toHaveCount(0);
  await page.goto("/roi");
  await expect(page.getByText("성과 화면은 검토자와 관리자가 볼 수 있습니다.")).toBeVisible();

  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: "ko-KR" });
  const other = await context.newPage();
  await login(other, "reviewer");
  await other.getByRole("link", { name: "성과" }).click();
  const row = other.getByRole("table", { name: "과업별 시간" }).getByRole("row", { name: /질의응답/ });
  await expect(row).toContainText("아직 비교할 수 없음");
  await expect(row).toContainText("손으로 한 시간이 필요합니다");

  await other.getByRole("tab", { name: "손으로 한 시간" }).click();
  const add = other.getByRole("button", { name: "등록하기" });
  await other.getByLabel("걸린 시간(분)").fill("0");
  await expect(other.getByText("0보다 크고 10,080 이하인 숫자를 적어 주세요.")).toBeVisible();
  for (const [minutes, note] of [["30", "가상 과업 하나"], ["900", "잘못 적음"]] as const) {
    await other.getByLabel("걸린 시간(분)").fill(minutes);
    await other.getByLabel("어떤 과업이었나요").fill(note);
    await add.click();
    await expect(other.getByRole("row", { name: new RegExp(note) })).toBeVisible();
  }
  const wrong = other.getByRole("row", { name: /잘못 적음/ });
  await wrong.getByRole("button", { name: "계산에서 빼기" }).click();
  await expect(wrong).toContainText("계산에서 뺌");

  await other.getByRole("tab", { name: "시간 비교" }).click();
  await expect(row).toContainText("30분 (1건)");
  await expect(row).toContainText("줄어듦");
  await expect(row).toContainText("표본이 적어 참고값입니다");
  await context.close();
});

test("숨긴 동안과 5분 넘게 멈춘 시간은 보내지 않는다", async ({ page }) => {
  await page.clock.install();
  const sent: number[] = [];
  await page.route("**/api/roi/work/*/time", async (route) => {
    sent.push(route.request().postDataJSON().seconds);
    await route.fulfill({ status: 204 });
  });
  const visibility = (state: string) =>
    page.evaluate((value) => {
      Object.defineProperty(document, "visibilityState", { value, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    }, state);
  const total = () => sent.reduce((a, b) => a + b, 0);

  await login(page, "worker");
  await ask(page);
  await page.mouse.move(100, 100);
  await page.clock.fastForward(120_000);
  await page.mouse.move(110, 100);
  await page.clock.fastForward(400_000); // 5분 넘게 멈춤
  await page.mouse.move(120, 100);
  await visibility("hidden");
  await page.clock.fastForward(200_000);
  await visibility("visible");
  await page.getByRole("tab", { name: "서면 초안" }).click(); // 질문이 아닌 화면
  await page.clock.fastForward(200_000);
  await page.getByRole("tab", { name: "질문" }).click();
  await done(page).click();
  await expect(page.getByText("걸린 시간을 기록했습니다")).toBeVisible();
  expect(total()).toBeGreaterThanOrEqual(120);
  expect(total()).toBeLessThan(150);
});

test("개인정보 확인이 늦어도 질문 하나에 과업을 하나만 만든다", async ({ page }) => {
  let started = 0;
  page.on("request", (r) => {
    if (r.method() === "POST" && r.url().endsWith("/api/roi/work")) started += 1;
  });
  // 과업이 만들어지기 전에 질문하고, 개인정보를 확인하는 사이에 만들어진다.
  for (const [path, delay] of [["roi/work", 400], ["qa/check-pii", 1_000]] as const) {
    await page.route(`**/api/${path}`, async (route) => {
      await new Promise((resolve) => setTimeout(resolve, delay));
      await route.continue();
    });
  }
  await login(page, "worker");
  await ask(page);
  expect(started).toBe(1);
  await done(page).click();
  await expect(page.getByText("걸린 시간을 기록했습니다")).toBeVisible();
  await ask(page);
  await expect(done(page)).toBeVisible();
  expect(started).toBe(2);
});

test("접수가 만료돼 서버가 시작 시각을 새로 잡으면 앞서 모은 시간을 버린다", async ({ page }) => {
  await page.clock.install();
  const sent: number[] = [];
  await page.route("**/api/roi/work/*/time", async (route) => {
    sent.push(route.request().postDataJSON().seconds);
    await route.fulfill({ status: 204 });
  });
  let expired = false;
  await page.route("**/api/drafts", async (route) => {
    if (route.request().method() !== "POST" || !expired) return route.continue();
    // 만료된 접수 번호는 서버가 모르는 번호와 같다.
    await route.continue({ postData: { ...route.request().postDataJSON(), previous_id: crypto.randomUUID() } });
  });
  const wait = async (ms: number) => {
    await page.clock.fastForward(ms);
    await page.mouse.move(100 + Math.random() * 50, 100);
  };
  const next = page.getByRole("button", { name: "다음: 개인정보 확인" });
  const edit = page.getByRole("button", { name: "사실관계 고치기" });

  await login(page, "worker");
  await page.getByRole("tab", { name: "서면 초안" }).click();
  await page.getByRole("button", { name: "새 초안 쓰기" }).click();
  await page.getByLabel("사실관계", { exact: true }).fill("임대인이 보증금을 두 배로 올려 달라고 했다. 증액 한도를 알고 싶다.");
  await next.click();
  await edit.click();
  await wait(240_000);
  expired = true;
  await next.click();
  await expect(edit).toBeVisible();
  await wait(60_000);
  expired = false;
  await edit.click(); // 이번에는 이어진다
  await next.click();
  await expect(edit).toBeVisible();
  await wait(30_000);
  await page.getByRole("button", { name: "다음: 당사자 확인" }).click();
  await page.getByRole("button", { name: "초안 작성 시작" }).click();
  await page.getByRole("button", { name: "← 초안 목록" }).click();
  await expect.poll(() => sent.reduce((a, b) => a + b, 0)).toBeGreaterThanOrEqual(90);
  expect(sent.reduce((a, b) => a + b, 0)).toBeLessThan(120);
});
