import { expect, test } from "@playwright/test";

test("查询成功并展示结果", async ({ page }) => {
  await page.route("**/api/query", async (route) => {
    await route.fulfill({
      contentType: "text/event-stream",
      body: 'data: {"type":"progress","step":"执行SQL","status":"running"}\n\ndata: {"type":"result","data":[{"region":"华东","gmv":1200}]}\n\n',
    });
  });
  await page.goto("/");
  await page.getByPlaceholder("问一个电商数据问题...").fill("查询华东销售额");
  await page.getByRole("button", { name: "发送" }).click();

  await expect(page.getByRole("cell", { name: "华东" })).toBeVisible();
  await expect(page.getByText("1 行", { exact: true })).toBeVisible();
});

test("依赖故障显示稳定错误", async ({ page }) => {
  await page.route("**/api/query", async (route) => {
    await route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ code: "dependency_unavailable", message: "服务暂不可用" }),
    });
  });
  await page.goto("/");
  await page.getByPlaceholder("问一个电商数据问题...").fill("查询");
  await page.getByRole("button", { name: "发送" }).click();

  await expect(page.getByText("无法连接问数接口。")).toBeVisible();
  await expect(page.getByText("服务暂不可用")).toBeVisible();
});

test("用户可以取消慢查询", async ({ page }) => {
  await page.addInitScript(() => {
    window.fetch = ((_input: RequestInfo | URL, init?: RequestInit) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () =>
          reject(new DOMException("Aborted", "AbortError")),
        );
      })) as typeof window.fetch;
  });
  await page.goto("/");
  await page.getByPlaceholder("问一个电商数据问题...").fill("慢查询");
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByRole("button", { name: "停止" }).click();

  await expect(page.getByText("已停止本次查询。")).toBeVisible();
});
