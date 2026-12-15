import { readFileSync } from "node:fs"
import { chromium } from "playwright"
import { expect } from "@playwright/test"

const setup = JSON.parse(readFileSync(0, "utf8"))
const browser = await chromium.launch({
  executablePath: setup.browser,
  headless: true,
})
try {
  const contexts = await Promise.all(
    [1, 2].map(async () => {
      const context = await browser.newContext({ baseURL: setup.base })
      await context.addInitScript((token) => {
        localStorage.setItem("access_token", token)
      }, setup.token)
      return context
    }),
  )
  const tabs = await Promise.all(contexts.map((context) => context.newPage()))
  const events = tabs.map(() => [])
  const eventPath = new URL(
    "/api/v1/tasks/" + setup.task + "/events",
    setup.base,
  ).href
  for (const [index, page] of tabs.entries()) {
    page.on("request", (request) => {
      if (request.url() === eventPath) {
        events[index].push(request.headers()["last-event-id"] ?? null)
      }
    })
  }
  await Promise.all(
    tabs.map(async (page) => {
      const ready = page.waitForResponse(
        (response) => response.url() === eventPath && response.ok(),
      )
      await page.goto("/")
      await ready
    }),
  )
  process.stdout.write("R4_BROWSER_READY\n")
  const panel = (page) => page.getByRole("log", { name: "运行进度" })
  const skill = (page) => panel(page).getByText("已加载分析能力 · 加载分析能力", { exact: true })
  await expect(skill(tabs[0])).toBeVisible({ timeout: 60_000 })
  await tabs[0].reload()
  await expect
    .poll(() => events[0].some((value) => value?.startsWith("r4:")))
    .toBe(true)
  for (const page of tabs) {
    const terminal = panel(page).getByText("分析完成", { exact: true })
    await expect(terminal).toBeVisible({ timeout: 80_000 })
    await expect(terminal).toHaveCount(1)
    await expect(skill(page)).toHaveCount(1)
    await expect(panel(page).getByText("结果文件已验证", { exact: true })).toBeVisible()
    await expect(page.getByRole("heading", { name: "报告预览" })).toBeVisible()
  }
  process.stdout.write(JSON.stringify({ cursors: events, outcome: "succeeded" }) + "\n")
} finally {
  await browser.close()
}
