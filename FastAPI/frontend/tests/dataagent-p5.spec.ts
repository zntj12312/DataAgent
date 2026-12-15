import { createHash, randomUUID } from "node:crypto"
import { readFile, writeFile } from "node:fs/promises"
import { join } from "node:path"
import { expect, type Page, type Response, test } from "@playwright/test"

type Receipt = { workflow_id: string; job_id: string; status_url: string }
type State = Receipt & { status: string; failure_code?: string; generation: number }
type Sources = {
  sources: { document_id: string; file_name: string; status: string }[]
  records: { field_values: { conflict_group_id: string | null; normalized_value: string;
    review_status: string; source_location: { page?: number; sheet?: string; kind: string } }[] }[]
}
type Report = {
  status: string
  manifest: {
    artifacts: { id: string; format: string; sha256: string; size_bytes: number }[]
    claims: { claim_id: string; verification_id: string }[]
    verification: { checked_rows: number; checked_sections: number; checked_charts: number }
  }
}
const baseApi = process.env.P5_BROWSER_API!
const inputs = process.env.P5_BROWSER_FIXTURES!
const evidence = process.env.P5_BROWSER_EVIDENCE!

async function login(page: Page, name: string) {
  const email = `p5-${randomUUID()}@example.com`
  const password = randomUUID()
  await page.goto("/signup")
  await page.getByTestId("full-name-input").fill(name)
  await page.getByTestId("email-input").fill(email)
  await page.getByTestId("password-input").fill(password)
  await page.getByTestId("confirm-password-input").fill(password)
  await page.getByRole("button", { name: "Sign Up" }).click()
  await expect(page).toHaveURL(/\/login$/)
  await page.getByTestId("email-input").fill(email)
  await page.getByTestId("password-input").fill(password)
  await page.getByRole("button", { name: "Log In" }).click()
  await expect(page).toHaveURL("/")
  await page.getByTestId("workflow-tab").click()
  const layout=page.getByTestId("delivery-layout")
  if(await layout.getAttribute("aria-pressed")!=="true") await layout.click()
}

async function browserGet<T>(page: Page, path: string) {
  return page.evaluate(async ({ url }) => {
    const token = localStorage.getItem("access_token")
    const response = await fetch(url, {
      cache: "no-store", headers: { Authorization: `Bearer ${token}` },
    })
    return { status: response.status, data: await response.json() }
  }, { url: baseApi + (path.startsWith("/api/v1") ? path : "/api/v1" + path) }) as
    Promise<{ status: number; data: T }>
}

function responseFor(page: Page, method: string, path: RegExp): Promise<Response> {
  return page.waitForResponse((response) =>
    response.request().method() === method && path.test(new URL(response.url()).pathname), { timeout: 25_000 })
}

async function clickFor<T>(page: Page, id: string, path: RegExp, status: number) {
  const pending = responseFor(page, "POST", path)
  await page.getByTestId(id).click()
  const response = await pending
  expect(response.status(), await response.text()).toBe(status)
  return await response.json() as T
}

async function waitJob(page: Page, receipt: Receipt, expected = "succeeded"): Promise<State> {
  let last: State | undefined
  await expect.poll(async () => {
    last = (await browserGet<State>(page, receipt.status_url)).data
    if (last.status === "failed" && expected !== "failed") {
      throw new Error(`Workflow job failed at ${receipt.status_url}: ${last.failure_code}`)
    }
    return last.status
  }, { timeout: 95_000, intervals: [350, 700, 1000] }).toBe(expected)
  return last!
}

async function startIntake(page: Page, files: string[], options: { fast?: boolean; identity?: boolean } = {}) {
  await page.getByTestId("workflow-source-files").setInputFiles(files.map((entry) => join(inputs, entry)))
  await page.getByTestId("workflow-upload-sources").click()
  for (const filename of files) {
    await expect(page.getByRole("checkbox", { name: filename })).toBeChecked()
  }
  await page.getByTestId("workflow-goal").fill("Build the reviewed dataset from Location and Sales.")
  for (const [index, [key, name, type]] of [
    ["region", "Location", "text"], ["amount", "Sales", "decimal"],
  ].entries()) {
    await page.getByTestId("workflow-add-field").click()
    await page.getByTestId(`workflow-field-id-${index}`).fill(key)
    await page.getByTestId(`workflow-field-name-${index}`).fill(name)
    await page.getByTestId(`workflow-field-type-${index}`).selectOption(type)
    await page.getByTestId(`workflow-field-definition-${index}`).fill(name)
    await page.getByTestId(`workflow-field-description-${index}`).fill(name)
    if (index === 0 && options.identity) await page.getByTestId("workflow-field-identity-0").check()
  }
  if (options.fast) await page.getByTestId("workflow-csv-fast-path").check()
  return clickFor<Receipt>(page, "workflow-start-extraction", /\/workflows$/, 202)
}

async function review(page: Page, receipt: Receipt) {
  await waitJob(page, receipt)
  const job = (await browserGet<{ extraction_id: string }>(page, `/workflows/${receipt.workflow_id}`)).data
  const response = await browserGet<Sources>(page, `/extractions/${job.extraction_id}/records`)
  expect(response.status).toBe(200)
  await expect(page.getByTestId("workflow-confirm-extraction")).toBeVisible()
  return { extraction: job.extraction_id, ...response.data }
}

async function publishData(page: Page) {
  const receipt = await clickFor<Receipt>(page, "workflow-confirm-extraction", /\/extractions\/.+\/confirm$/, 202)
  await waitJob(page, receipt)
  const wf = (await browserGet<{ data_version_id: string }>(page, `/workflows/${receipt.workflow_id}`)).data
  const data = await browserGet<{ data_version_id: string; dataset_id: string; row_count: number }>(page, `/data-versions/${wf.data_version_id}`)
  expect(data.status).toBe(200)
  await expect(page.getByTestId("workflow-data-version")).toBeVisible()
  return data.data
}

async function runAnalysis(page: Page, workflow: string, value: number) {
  await page.getByTestId("workflow-analysis-goal").fill("Sum the sales amounts of all reviewed records.")
  await expect(page.getByTestId("workflow-metric-method-0")).toHaveCount(0)
  const accepted = await clickFor<Receipt>(page, "workflow-start-analysis", /\/workflows$/, 202)
  await waitJob(page, accepted)
  const wf = (await browserGet<{ analysis_plan_version_id: string }>(page, `/workflows/${workflow}`)).data
  const claims = (await browserGet<{ claims: { claim_id: string; value: string; available: boolean; source_dataset_version: string;
    latest_verification: { verification_id: string } }[] }>(page,
    `/workflows/${workflow}/claims?plan_version_id=${wf.analysis_plan_version_id}`)).data.claims
  expect(claims).toHaveLength(1)
  const [claim] = claims
  expect(Number(claim.value)).toBe(value)
  expect(claim.available).toBe(true)
  await expect(page.getByTestId(`workflow-claim-${claim.claim_id}`)).toBeVisible()
  return { ...claim, plan: wf.analysis_plan_version_id, job: accepted.job_id }
}

async function createTemplate(page: Page, filename: string, history = false) {
  await page.getByTestId("workflow-template-file").setInputFiles(join(inputs, filename))
  await page.getByTestId("workflow-template-name").fill(history ? "Historical template" : "Clean layout")
  await page.getByTestId("workflow-template-type").selectOption(history ? "historical_report" : "blank_template")
  const template = await clickFor<Receipt & { template_id: string }>(page, "workflow-learn-template", /\/report-templates$/, 202)
  await waitJob(page, template)
  const response = await browserGet<{ historical_fact_count: number; spec: { unresolved_rules: string[] } }>(
    page, `/report-templates/${template.template_id}/versions/1`)
  expect(response.status).toBe(200)
  expect(response.data.historical_fact_count > 0).toBe(history)
  expect(response.data.spec.unresolved_rules).toHaveLength(0)
  await clickFor(page, "workflow-template-confirm", /\/report-templates\/.+\/versions\/1\/confirm$/, 200)
  return template.template_id
}

async function publishReport(page: Page, format: string, caseName: string, verificationId: string) {
  const selection = page.locator('[data-testid^="workflow-claim-select-"]')
  await expect(selection).toHaveCount(1)
  await selection.check()
  const received = await clickFor<Receipt & { report_id: string }>(page, "workflow-report-generate", /\/generated-reports$/, 202)
  await waitJob(page, received)
  const { data: report } = await browserGet<Report>(page, `/generated-reports/${received.report_id}`)
  expect(report.status).toBe("published")
  expect(report.manifest.claims.map((item) => item.verification_id)).toEqual([verificationId])
  const [artifact] = report.manifest.artifacts
  expect(artifact.format).toBe(format)
  const waiting = page.waitForEvent("download")
  await page.getByTestId(`workflow-report-download-${format}`).click()
  const download = await waiting
  expect(await download.failure()).toBeNull()
  const target = join(evidence, `${caseName}.${format}`)
  await download.saveAs(target)
  const bytes = await readFile(target)
  expect(bytes.subarray(0, 2).toString()).toBe("PK")
  expect(createHash("sha256").update(bytes).digest("hex")).toBe(artifact.sha256)
  expect(bytes.length).toBe(artifact.size_bytes)
  return { id: received.report_id, artifact, verification: report.manifest.verification }
}

function output(name: string, result: object) {
  return writeFile(join(evidence, `scenario-${name}.json`), JSON.stringify(result, null, 2))
}

test("A fast CSV, reload, SSE reconnect and owner-protected download", async ({ page, browser }) => {
  await login(page, "CSV owner")
  await expect(page.getByTestId("ui-build")).toHaveText(/v1\.2 · 构建 [a-f0-9]{7,40}/)
  await expect(page.getByTestId("workflow-tab")).toHaveAttribute("aria-pressed", "true")
  await page.getByTestId("workflow-source-files").setInputFiles({
    name: "unsupported.txt", mimeType: "text/plain", buffer: Buffer.from("synthetic"),
  })
  await page.getByTestId("workflow-upload-sources").click()
  await expect(page.getByRole("alert").filter({ hasText: /类型/ })).toBeVisible()
  const stream = page.waitForResponse((response) =>
    /\/workflow-jobs\/[^/]+\/events$/.test(response.url()) && response.ok() &&
    (response.headers()["content-type"] ?? "").includes("text/event-stream"))
  const reopened: { path: string; cursor: string | null }[] = []
  page.on("request", (request) => {
    if (request.method() === "GET" && /\/workflow-jobs\/[^/]+\/events$/.test(request.url())) {
      reopened.push({ path: new URL(request.url()).pathname, cursor: request.headers()["last-event-id"] ?? null })
    }
  })
  const intake = await startIntake(page, ["quick.csv"], { fast: true })
  await stream
  await expect(page.getByTestId("workflow-progress")).toBeVisible()
  const replayCursor = () => page.evaluate((id) => {
    const key = Object.keys(sessionStorage).find((item) => item.startsWith("dataagent:workflow-progress:") && item.endsWith(id))
    return key ? JSON.parse(sessionStorage.getItem(key) ?? "{}").cursor as string | undefined : undefined
  }, intake.job_id)
  await expect.poll(replayCursor).toMatch(/^r4:/)
  await page.context().setOffline(true)
  await page.waitForTimeout(850)
  await page.context().setOffline(false)
  await review(page, intake)
  const savedCursor = await replayCursor()
  expect(savedCursor).toMatch(/^r4:/)
  const previousRequests = reopened.length
  await page.reload()
  await expect(page.getByTestId("workflow-confirm-extraction")).toBeVisible({ timeout: 12_000 })
  await expect.poll(() => reopened.slice(previousRequests).some((entry) =>
    entry.path.includes(intake.job_id) && entry.cursor === savedCursor)).toBe(true)
  await page.evaluate((id) => {
    const key = Object.keys(sessionStorage).find((item) => item.startsWith("dataagent:workflow-progress:") && item.endsWith(id))!
    const replay = JSON.parse(sessionStorage.getItem(key) ?? "{}")
    replay.cursor = `r4:${id.replace(/-/g, "")}:${"0".repeat(32)}:1-0`
    sessionStorage.setItem(key, JSON.stringify(replay))
  }, intake.job_id)
  await page.reload()
  await expect(page.getByText("部分进度无法重放，当前状态以任务记录为准。", { exact: true })).toBeVisible()
  await expect(page.getByTestId("workflow-job-status")).toHaveAttribute("data-status", "succeeded")
  const data = await publishData(page)
  expect(data.row_count).toBe(2)
  const claim = await runAnalysis(page, intake.workflow_id, 46.9)
  const template = await createTemplate(page, "blank.docx")
  const report = await publishReport(page, "docx", "A", claim.latest_verification.verification_id)
  await page.reload()
  await expect(page.getByTestId("workflow-report-download-docx")).toBeVisible({ timeout: 14_000 })

  const stranger = await browser.newContext({ baseURL: process.env.P5_BROWSER_BASE })
  const third = await stranger.newPage()
  await login(third, "Second owner")
  const reviewData = (await browserGet<{ extraction_id: string }>(page, `/workflows/${intake.workflow_id}`)).data
  const source = (await browserGet<Sources>(page, `/extractions/${reviewData.extraction_id}/records`)).data.sources[0]
  const paths = [
    `/datasets/${data.dataset_id}`, `/source-documents/${source.document_id}`, `/workflows/${intake.workflow_id}`,
    `/data-versions/${data.data_version_id}`, `/workflows/${intake.workflow_id}/claims`,
    `/report-templates/${template}/versions/1`, `/generated-reports/${report.id}`,
  ]
  const checks: Record<string, number> = {}
  for (const path of paths) {
    const denied = await browserGet(third, path)
    expect(denied.status).toBe(404)
    checks[path.split("/")[1]] = denied.status
  }
  const fileDenied = await third.evaluate(async (url) => {
    const response = await fetch(url, { headers: { Authorization: `Bearer ${localStorage.getItem("access_token")}` } })
    return response.status
  }, `${baseApi}/api/v1/generated-reports/${report.id}/artifacts/${report.artifact.id}`)
  expect(fileDenied).toBe(404)
  await stranger.close()
  await page.getByTestId("workflow-report-download-docx").scrollIntoViewIfNeeded()
  await page.screenshot({ path: join(evidence, "workbench-A.png") })
  await output("A", { intake, data, claim, report, checks, fileDenied, sseRequests: reopened, sseGapSnapshot: true, chromium: browser.version() })
})

test("B multi-sheet Excel, reviewed schema, report", async ({ page }) => {
  await login(page, "Excel owner")
  const intake = await startIntake(page, ["sheets.xlsx"])
  const extraction = await review(page, intake)
  const sheets = [...new Set(extraction.records.flatMap((record) => record.field_values.map((value) => value.source_location.sheet)))].sort()
  expect(sheets).toEqual(["North", "South"])
  await expect(page.locator('[data-testid^="workflow-source-location-"]').first()).toBeVisible()
  const data = await publishData(page)
  expect(data.row_count).toBe(2)
  const claim = await runAnalysis(page, intake.workflow_id, 30)
  await createTemplate(page, "blank.docx")
  const report = await publishReport(page, "docx", "B", claim.latest_verification.verification_id)
  await output("B", { sheets, sourceFields: extraction.records.flatMap((row) => row.field_values).length, data, claim, report })
})

test("C PDF and Excel, additional scan requires explicit exclusion", async ({ page }) => {
  await login(page, "Mixed sources owner")
  const intake = await startIntake(page, ["sales.pdf", "mixed.xlsx", "scan.pdf"])
  const extraction = await review(page, intake)
  const sources = Object.fromEntries(extraction.sources.map((item) => [item.file_name, item.status]))
  expect(sources).toMatchObject({ "sales.pdf": "ok", "mixed.xlsx": "ok", "scan.pdf": "needs_ocr" })
  const kinds = [...new Set(extraction.records.flatMap((row) => row.field_values.map((item) => item.source_location.kind)))].sort()
  expect(kinds).toEqual(["pdf", "xlsx"])
  await expect(page.getByText("needs_ocr", { exact: false }).first()).toBeVisible()
  await expect(page.getByTestId("workflow-confirm-extraction")).toBeDisabled()
  await page.getByTestId("workflow-accept-failed-sources").check()
  const data = await publishData(page)
  expect(data.row_count).toBe(2)
  const claim = await runAnalysis(page, intake.workflow_id, 36.35)
  await createTemplate(page, "blank.docx")
  const report = await publishReport(page, "docx", "C", claim.latest_verification.verification_id)
  await output("C", { sources, kinds, data, claim, report })
})

test("D conflicting sources require selection, then clean and analyze a child DataVersion", async ({ page }) => {
  await login(page, "Conflict owner")
  const intake = await startIntake(page, ["conflict-left.csv", "conflict-right.csv"], { identity: true })
  const extraction = await review(page, intake)
  const competing = extraction.records.flatMap((row) => row.field_values)
    .filter((value) => value.conflict_group_id !== null)
  expect(competing.map((item) => item.normalized_value).sort()).toEqual(["12", "13"])
  await expect(page.getByTestId("workflow-confirm-extraction")).toBeDisabled()
  await page.reload()
  await expect(page.getByTestId("workflow-selection")).toHaveValue(intake.workflow_id)
  await expect(page.getByTestId("workflow-confirm-extraction")).toBeDisabled()
  const select = page.getByTestId(`workflow-conflict-${competing[0].conflict_group_id}`)
  const options = await select.locator("option").allTextContents()
  const index = options.findIndex((item) => item.includes("13"))
  expect(index).toBeGreaterThan(0)
  await select.selectOption({ index })
  const data = await publishData(page)
  expect(data.row_count).toBe(2)
  await page.getByTestId("workflow-clean-op").selectOption("normalize")
  await page.getByTestId("workflow-clean-field").selectOption("region")
  await page.getByTestId("workflow-clean-mode").selectOption("lower")
  const preview = await clickFor<Receipt>(page, "workflow-clean-preview", /\/cleaning-plans\/.+\/preview$/, 202)
  await waitJob(page, preview)
  await expect(page.getByTestId("workflow-clean-preview-result")).toHaveAttribute("data-passed", "true")
  const approve = page.getByTestId("workflow-clean-approve")
  if (await approve.isVisible()) await approve.check()
  const clean = await clickFor<Receipt>(page, "workflow-clean-confirm", /\/cleaning-plans\/.+\/confirm$/, 202)
  await waitJob(page, clean)
  const claim = await runAnalysis(page, intake.workflow_id, 33)
  expect(claim.source_dataset_version).not.toBe(data.data_version_id)
  const child = (await browserGet<{ parent_data_version_id: string }>(page, `/data-versions/${claim.source_dataset_version}`)).data
  expect(child.parent_data_version_id).toBe(data.data_version_id)
  await output("D", { conflictCandidates: competing.length, initialData: data, child, preview, clean, claim })
})

test("E historical and blank templates publish traceable reports", async ({ page }) => {
  await login(page, "Template owner")
  const intake = await startIntake(page, ["quick.csv"], { fast: true })
  await review(page, intake)
  const data = await publishData(page)
  const claim = await runAnalysis(page, intake.workflow_id, 46.9)
  const history = await createTemplate(page, "historical.xlsx", true)
  const xlsx = await publishReport(page, "xlsx", "E-historical", claim.latest_verification.verification_id)
  await page.reload()
  await expect(page.getByTestId(`workflow-claim-${claim.claim_id}`)).toBeVisible({ timeout: 18_000 })
  const blank = await createTemplate(page, "blank.docx")
  const docx = await publishReport(page, "docx", "E-blank", claim.latest_verification.verification_id)
  expect(xlsx.id).not.toBe(docx.id)
  await output("E", { data, claim, history, blank, xlsx, docx })
})

test("Retail integrated source discovery", async ({ page }) => {
  test.skip(process.env.P5_RETAIL_BROWSER !== "1", "Dedicated offline eight-source stack only")
  test.setTimeout(340_000)
  await login(page, "Retail reviewer")
  let streams = 0
  page.on("response", (r) => {
    if (r.ok() && /\/workflow-jobs\/[^/]+\/events$/.test(r.url()) &&
      r.headers()["content-type"]?.includes("text/event-stream")) streams++
  })
  const files = ["finance_policy.docx", "inventory_daily.xlsx", "management_revision.pdf",
    "marketing_review.pdf", "product_catalog.xlsx", "sales_transactions.csv",
    "store_campaign_data.xlsx", "store_operations.docx"]
  await page.getByTestId("delivery-layout").click()
  await page.getByTestId("delivery-files").setInputFiles(files.map((name) => join(inputs, "inputs", name)))
  await page.getByTestId("delivery-goal").fill("统计首张表的记录数。")
  await page.getByTestId("delivery-mode").selectOption("task")
  const intake = await clickFor<Receipt>(page,"delivery-start",/\/workflows$/,202)
  await expect(page.getByTestId("workflow-selection")).toHaveValue(intake.workflow_id)
  await expect(page.getByTestId("workflow-progress")).toBeVisible()
  await page.reload()
  await expect(page.getByTestId("workflow-status")).toHaveAttribute("data-phase","analysis_done",{timeout:160_000})
  await expect(page.getByTestId("workflow-status")).toHaveAttribute("data-status","succeeded")
  await expect(page.getByTestId("workflow-confirm-extraction")).toHaveCount(0)
  const wf=(await browserGet<{data_version_id:string;extraction_id:string}>(page, "/workflows/"+intake.workflow_id)).data
  const data=(await browserGet<{row_count:number;quality:{profile:string;primary:string;validation:string;tables:{view:string;rows:number}[];sources:Record<string,string>;section_count:number}}>(page,"/data-versions/"+wf.data_version_id)).data
  const quality=data.quality
  expect(quality.profile).toBe("source-bundle-v2")
  expect(quality.validation).toBe("source_integrity")
  expect(Object.keys(quality.sources)).toHaveLength(files.length)
  expect(quality.tables).toHaveLength(8)
  expect(quality.tables.find(t=>t.view===quality.primary)?.rows).toBe(data.row_count)
  expect(quality.section_count).toBe(12)
  expect(quality).not.toHaveProperty("relations")
  expect(quality).not.toHaveProperty("source_statements")
  await page.getByTestId("delivery-layout").click()
  const panel = page.getByTestId("workflow-source-review")
  await expect(panel).toContainText("8 张表")
  await expect(panel).toContainText("12 段原文")
  await panel.screenshot({path: join(evidence, "review.png")})
  expect(streams).toBeGreaterThan(0)
  await output("source-discovery", {streams, wf, data})
})

test("F guided submission survives refresh, review, revision and adoption",async ({page})=>{
  await login(page,"Delivery owner")
  await page.getByTestId("delivery-layout").click()
  await page.getByTestId("delivery-template-open").click()
  await createTemplate(page,"blank.docx")
  await expect(page.getByTestId("delivery-template")).toContainText("已确认模板")
  await page.getByTestId("delivery-files").setInputFiles({name:"transactions.csv",mimeType:"text/csv",buffer:Buffer.from("store,net\nNorth,125.12\nSouth,78.51\n")})
  await page.getByTestId("delivery-goal").fill("请按模板生成 total 报告")
  const started=await clickFor<Receipt>(page,"delivery-start",/\/workflows$/,202)
  await expect(page.getByTestId("workflow-selection")).toHaveValue(started.workflow_id)
  await page.reload()
  await expect(page.getByTestId("delivery-preview")).toBeVisible({timeout:120000})
  const {data:wf}=await browserGet<{delivery:{report_id:string;purpose:string}}>(page,"/workflows/"+started.workflow_id)
  expect(wf.delivery.purpose).toBe("report")
  const original=wf.delivery.report_id
  const first=(await browserGet<Report>(page,"/generated-reports/"+original)).data
  const waiting=page.waitForEvent("download")
  await page.getByTestId("workflow-report-download-docx").click()
  const file=await waiting
  const target=join(evidence,"guided.docx")
  await file.saveAs(target)
  expect(createHash("sha256").update(await readFile(target)).digest("hex")).toBe(first.manifest.artifacts[0].sha256)
  await page.getByTestId("delivery-note").fill("请把 total 的说明精简为一句")
  const revised=await clickFor<Receipt & {report_id:string}>(page,"delivery-revise",/\/generated-reports$/,202)
  await waitJob(page,revised)
  await expect(page.getByTestId("delivery-accept")).toBeEnabled({timeout:20000})
  await clickFor(page,"delivery-accept",/\/accept$/,200)
  await expect(page.getByTestId("delivery-preview")).toContainText("已采纳")
  await page.getByTestId("delivery-history").selectOption(original)
  await expect(page.getByTestId("workflow-report-status")).toContainText("v1")
  expect((await browserGet<Report>(page,"/generated-reports/"+original)).data.manifest.artifacts[0].sha256).toBe(first.manifest.artifacts[0].sha256)
  await output("F",{started,original,revised,sha256:first.manifest.artifacts[0].sha256})
})

test("G ambiguous service request survives reload and can be narrowed without another upload", async ({page})=>{
  await login(page,"Factory operator")
  await page.getByTestId("delivery-layout").click()
  await page.getByTestId("delivery-files").setInputFiles({name:"ops.csv",mimeType:"text/csv",buffer:Buffer.from("生产线,停机分钟\nA,17\nB,30\nC,11\n")})
  await page.getByTestId("delivery-goal").fill("分析一下")
  const intake=await clickFor<Receipt>(page,"delivery-start",/\/workflows$/,202)
  await expect(page.getByText(/请明确你想了解的问题/)).toBeVisible({timeout:45000})
  await page.reload()
  await expect(page.getByTestId("delivery-files")).toHaveCount(0)
  await page.getByTestId("delivery-mode").selectOption("task")
  await page.getByTestId("delivery-goal").fill("三条生产线停机时间合计多少分钟？")
  const corrected=await clickFor<Receipt>(page,"delivery-start",/\/workflows$/,202)
  expect(corrected.workflow_id).toBe(intake.workflow_id)
  expect(corrected.job_id).not.toBe(intake.job_id)
  await expect(page.getByTestId("delivery-answer")).toContainText("58",{timeout:90000})
  await expect(page.getByTestId("delivery-preview")).toHaveCount(0)
  await output("G",{intake,corrected})
})

test("H missing template pauses, then a historical workbook guides a different sales file",async ({page})=>{
  await login(page,"Region operator")
  await page.getByTestId("delivery-layout").click()
  await page.getByTestId("delivery-files").setInputFiles({name:"regions.csv",mimeType:"text/csv",buffer:Buffer.from("Sales,Location\n80,East\n30,West\n50,Central\n")})
  await page.getByTestId("delivery-goal").fill("Please generate a report on total sales.")
  const started=await clickFor<Receipt>(page,"delivery-start",/\/workflows$/,202)
  await expect(page.getByText(/这份需求需要完整报告/)).toBeVisible({timeout:45000})
  await expect(page.getByTestId("delivery-start")).toBeDisabled()
  await page.getByTestId("delivery-template-open").click()
  await createTemplate(page,"historical.xlsx",true)
  await expect(page.getByTestId("delivery-template")).toContainText("已确认模板")
  const full=await clickFor<Receipt>(page,"delivery-start",/\/workflows$/,202)
  expect(full.workflow_id).toBe(started.workflow_id)
  await expect(page.getByTestId("delivery-preview")).toContainText("160",{timeout:120000})
  await expect(page.getByTestId("workflow-report-download-xlsx")).toBeVisible()
  await output("H",{started,full})
})
