import { useQuery, useMutation } from "@tanstack/react-query"
import { useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { DataAgentApi } from "./api"
import {
  helpClass,
  selectClass,
  workflowField,
  WorkflowError,
  WorkflowPanel,
  useWorkflowPost,
} from "./WorkflowCommon"
import {
  type DeliveryMode,
  type Workflow,
  type Receipt,
  type Template,
  type Report,
  type ClaimPage,
  post,
  tagged,
  uploadSource,
} from "./workflowApi"
import type { TemplateSelection } from "./WorkflowReport"

type Shared = { api: DataAgentApi; scope: readonly string[] }
const choices = { auto: "自动判断", task: "只回答问题", report: "按模板生成报告" }
const reasons: Record<string, string> = {
  clarify: "请明确你想了解的问题，或选择按模板生成报告。",
  template_required: "这份需求需要完整报告。请先选择已确认的模板，再继续。",
  intent_unavailable: "未能可靠判断范围。请选择交付方式，无需重新上传。",
  analysis_blocked: "已保留数据版本。请在高级审阅中核对数据和分析范围。",
  report_blocked: "已保留分析结果。请在高级审阅中核对模板要求和分析结果。",
}

export function DeliveryPanel({
  api,
  scope,
  template,
  workflow,
  onStart,
}: Shared & {
  template?: TemplateSelection
  workflow?: Workflow
  onStart: (value: Receipt) => void
}) {
  const current = workflow?.delivery
  const [mode, setMode] = useState<DeliveryMode>(current?.stop === "template_required" ? "report" : "auto")
  const [goal, setGoal] = useState(current?.goal ?? "")
  const [files, setFiles] = useState<File[]>([])
  const [edit, setEdit] = useState(false)
  const pending =
    current && (workflow?.analysis_question || ["clarify", "template_required", "intent_unavailable"].includes(current.stop ?? ""))
  const canCorrect = Boolean(current && (pending || edit))
  const previous = useRef<{ files: File[]; ids: string[]; key?: string; body?: string }>({
    files: [],
    ids: [],
  })
  const version = useQuery({
    queryKey: [...scope, "template", template?.id, template?.version],
    queryFn: ({ signal }) =>
      tagged<Template>(api, `/report-templates/${template?.id}/versions/${template?.version}`, { signal }),
    enabled: Boolean(template?.version && template.id),
  }).data?.value
  const confirmed = version?.confirmation_status === "confirmed" ? version : undefined
  const start = useMutation({
    mutationFn: async () => {
      if (previous.current.files !== files) previous.current = { files, ids: [] }
      const batch = previous.current
      for (const file of files.slice(batch.ids.length)) {
        batch.ids.push((await uploadSource(api, file)).id)
      }
      const ids = canCorrect && current ? current.document_ids : batch.ids
      const data = {
        delivery_mode: mode,
        goal: goal.trim(),
        template_version_id: mode === "task" ? undefined : confirmed?.template_version_id,
        document_ids:
          ids.length <= 24
            ? ids
            : Array.from({ length: Math.ceil(ids.length / 24) }, (_, n) => ids.slice(n * 24, n * 24 + 24)),
        workflow_id: canCorrect ? workflow?.workflow_id : undefined,
        delivery_revision: canCorrect ? workflow?.revision : undefined,
      }
      const body = JSON.stringify(data)
      if (batch.body !== body) {
        batch.body = body
        batch.key = crypto.randomUUID()
      }
      return api.json<Receipt>("/workflows", post(data, { key: batch.key }))
    },
    onSuccess: onStart,
    retry: false,
  })
  if (workflow && !canCorrect)
    return (
      <WorkflowPanel title="本次需求" id="delivery-summary">
        <p className="whitespace-pre-wrap wrap-anywhere text-sm">
          {current?.goal ?? "此任务使用高级审阅模式。"}
        </p>
        {current && (
          <p className={helpClass}>
            {current.mode === "user" ? "手动选择" : current.mode === "offline" ? "离线演示" : "自动判断"} ·{" "}
            {current.purpose === "task"
              ? "单项分析"
              : current.purpose === "report"
                ? "完整报告"
                : "确认范围中"}
          </p>
        )}
        {current?.stop && (
          <p role="alert" className="text-sm">
            {reasons[current.stop]}
          </p>
        )}
        {current?.basis && current.mode !== "user" && current.basis !== current.goal && (
          <p className={helpClass}>判断依据 · {current.basis}</p>
        )}
        {current && !["queued", "running", "cancel_requested"].includes(workflow.status) && (
          <Button variant="outline" size="sm" onClick={() => setEdit(true)}>
            更正分析范围
          </Button>
        )}
      </WorkflowPanel>
    )
  return (
    <WorkflowPanel title={canCorrect ? "确认交付范围" : "发起分析"} id="delivery-panel">
      {current?.stop && (
        <p role="status" className="text-sm">
          {reasons[current.stop]}
        </p>
      )}
      {canCorrect ? (
        <p className={helpClass}>
          继续使用已登记的 {current?.document_ids.length} 份资料。请在原需求中补充说明，提交后将创建新版本。
        </p>
      ) : (
        <label className={workflowField}>
          业务资料
          <Input
            type="file"
            multiple
            accept=".csv,.xlsx,.docx,.pdf"
            data-testid="delivery-files"
            disabled={start.isPending}
            onChange={(e) => setFiles(Array.from(e.currentTarget.files ?? []))}
          />
          <span className={helpClass}>可多选 CSV、Excel、Word 和文字 PDF。模板在下方单独上传。</span>
          {files.length > 0 && (
            <span className="wrap-anywhere text-xs">{files.map((f) => f.name).join(" · ")}</span>
          )}
        </label>
      )}
      <label className={workflowField}>
        希望了解什么？
        <textarea
          data-testid="delivery-goal"
          maxLength={2000}
          disabled={start.isPending}
          className={selectClass}
          rows={4}
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          placeholder="例如，按模板生成四月经营报告，说明各门店实收变化及需要关注的问题。"
        />
      </label>
      <label className={workflowField}>
        交付方式
        <select
          data-testid="delivery-mode"
          className={selectClass}
          value={mode}
          onChange={(e) => setMode(e.target.value as DeliveryMode)}
          disabled={start.isPending}
        >
          {Object.entries(choices).map(([k, v]) => (
            <option value={k} key={k}>
              {v}
            </option>
          ))}
        </select>
      </label>
      <p className={helpClass} data-testid="delivery-template">
        {mode === "task"
          ? "仅按本次问题分析，不使用报告模板。"
          : confirmed
            ? "已确认模板 · " + confirmed.display_name
            : "生成完整报告前需在下方确认模板。"}
      </p>
      <p className={helpClass}>
        文件解析完成后，Agent 会根据需求查阅原文和表格，在分析方案中说明口径与关联。关键条件无法确定时，会请你补充说明。
      </p>
      <WorkflowError error={start.error} />
      <Button
        data-testid="delivery-start"
        disabled={
          start.isPending ||
          (!files.length && !canCorrect) ||
          !goal.trim() ||
          (mode === "report" && !confirmed)
        }
        onClick={() => start.mutate()}
      >
        {start.isPending ? "正在提交…" : canCorrect ? "确认并继续" : "提交分析"}
      </Button>
      {edit && (
        <Button variant="ghost" onClick={() => setEdit(false)}>
          取消
        </Button>
      )}
    </WorkflowPanel>
  )
}

export function Answer({ api, scope, workflow }: Shared & { workflow: Workflow }) {
  const result = useQuery({
    queryKey: [...scope, "answer", workflow.workflow_id, workflow.analysis_plan_version_id],
    queryFn: async ({ signal }) => {
      const items = []
      let cursor: string | null | undefined
      do {
        const page: ClaimPage = await api.json<ClaimPage>(
          `/workflows/${workflow.workflow_id}/claims?plan_version_id=${workflow.analysis_plan_version_id}` +
            (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""),
          { signal },
        )
        items.push(
          ...page.claims.filter(
            (i) =>
              i.available &&
              i.analysis_plan_version_id === workflow.analysis_plan_version_id,
          ),
        )
        cursor = page.next_cursor
      } while (cursor)
      return items
    },
  })
  return (
    <WorkflowPanel title="分析结果" id="delivery-answer">
      <WorkflowError error={result.error} />
      {result.data?.map((c) => (
        <div key={c.claim_id} className="rounded-md bg-muted/50 p-3 text-sm">
          <p className="font-medium">{c.claim_text || c.metric_id}</p>
          <pre className="mt-1 whitespace-pre-wrap wrap-anywhere text-sm">
            {typeof c.value === "object" ? JSON.stringify(c.value, null, 2) : String(c.value)} {c.unit}
          </pre>
        </div>
      ))}
    </WorkflowPanel>
  )
}

export function ReportReview({
  api,
  report,
  reload,
  onCreate,
  latest,
}: {
  api: DataAgentApi
  report: Report
  reload: () => void
  onCreate: (value: Receipt & { report_id: string }) => void
  latest: boolean
}) {
  const [note, setNote] = useState("")
  const accept = useWorkflowPost(api, reload)
  const revise = useWorkflowPost<Receipt & { report_id: string }>(api, onCreate)
  const file = report.manifest?.artifacts?.[0]
  const claims = report.manifest?.claims?.map((c) => c.claim_id)
  const accepted = report.delivery_state === "accepted"
  if (!file || !claims?.length) return null
  return (
    <div className="space-y-3" data-testid="delivery-preview">
      <p className="text-sm font-medium">{accepted ? "已采纳" : "正文预览"}</p>
      {report.manifest?.verification?.layout?.map((section, i) => (
        <div className="space-y-2 text-sm leading-7" key={i}>
          {section.paragraphs?.map((t, n) => (
            <p key={n} className="wrap-anywhere">
              {t}
            </p>
          ))}
        </div>
      ))}
      {latest && !accepted && (
        <Button
          size="sm"
          data-testid="delivery-accept"
          disabled={accept.isPending || revise.isPending}
          onClick={() =>
            accept.mutate({
              path: `/generated-reports/${report.report_id}/accept`,
              body: { version: report.version, sha256: file.sha256 },
              idempotent: false,
            })
          }
        >
          采纳本版
        </Button>
      )}
      {latest && (
        <label className={workflowField}>
          修订意见
          <textarea
            data-testid="delivery-note"
            className={selectClass}
            maxLength={1600}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="说明需要补充或调整的内容，原版会保留。"
          />
          <Button
            size="sm"
            variant="outline"
            data-testid="delivery-revise"
            disabled={!note.trim() || revise.isPending || accept.isPending}
            onClick={() =>
              revise.mutate({
                path: "/generated-reports",
                body: {
                  workflow_id: report.workflow_id,
                  data_version_id: report.data_version_id,
                  analysis_plan_version_id: report.analysis_plan_version_id,
                  template_version_id: report.template_version_id,
                  claim_ids: claims,
                  previous_report_id: report.report_id,
                  revision_note: note.trim(),
                },
              })
            }
          >
            生成修订版
          </Button>
        </label>
      )}
      <WorkflowError error={accept.error ?? revise.error} />
    </div>
  )
}
