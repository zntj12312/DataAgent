import { useMutation, useQuery } from "@tanstack/react-query"
import { useCallback, useState } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { DataAgentApi } from "./api"
import { helpClass, JsonDetails, selectClass, useWorkflowPost, workflowField, WorkflowError, WorkflowPanel } from "./WorkflowCommon"
import { ReportReview } from "./DeliveryPanel"
import { WorkflowJobPanel } from "./WorkflowJob"
import {
  activeJob, type Receipt, type Report, type ReportArtifact, type Source,
  tagged, type Template, type TemplateSection, type TemplateSpec, type TemplateSummary, uploadSource,
} from "./workflowApi"

export type TemplateSelection = { id: string; version?: number; jobId?: string }
type Scoped = { api: DataAgentApi; scope: readonly string[] }

function listLines(value: string) {
  return value.split("\n").map((line) => line.trim()).filter(Boolean)
}
function listCells(value: string) {
  return value.split(/[,，]/).map((item) => item.trim()).filter(Boolean)
}
function editable(spec: TemplateSpec): TemplateSpec {
  const { report_sections, metrics, metric_definitions, dimensions, comparison_methods, chart_requirements, writing_style, unresolved_rules } = spec
  return { report_sections, metrics, metric_definitions, dimensions, comparison_methods, chart_requirements, writing_style, unresolved_rules }
}

function TemplateEditor({ api, template, etag, onVersion, refresh }: {
  api: DataAgentApi
  template: Template & { spec: TemplateSpec }
  etag: string | null
  onVersion: (version: number) => void
  refresh: () => void
}) {
  const [draft, setDraft] = useState(() => editable(template.spec))
  const [unresolved, setUnresolved] = useState(template.spec.unresolved_rules.join("\n"))
  const [metricId, setMetricId] = useState("")
  const [validation, setValidation] = useState<string>()
  const active = template.active_template_version === template.template_version
  const save = useWorkflowPost<Template>(api, (value) => onVersion(value.template_version))
  const confirm = useWorkflowPost<Template>(api, refresh)
  const changed = JSON.stringify(draft) !== JSON.stringify(editable(template.spec)) ||
    unresolved !== template.spec.unresolved_rules.join("\n")
  const waiting = save.isPending || confirm.isPending
  function editSection(index: number, values: Partial<TemplateSection>) {
    setDraft((current) => ({ ...current, report_sections: current.report_sections.map((section, i) => i === index ? { ...section, ...values } : section) }))
  }
  function addSection() {
    const ids = new Set(draft.report_sections.map((section) => section.id))
    let suffix = draft.report_sections.length + 1
    while (ids.has(`section_${suffix}`)) suffix += 1
    setDraft((current) => ({
      ...current, report_sections: [...current.report_sections, {
        id: `section_${suffix}`, title: "", level: 1, required: true, metric_ids: [],
        chart_required: false, headers: [], column_widths: [],
      }],
    }))
  }
  function editRule(id: string, content: { [key: string]: unknown }) {
    const current = draft.metric_definitions[id]
    setDraft((value) => ({
      ...value,
      metric_definitions: {
        ...value.metric_definitions,
        [id]: { ...(current && typeof current === "object" ? current : {}), ...content },
      },
    }))
  }
  function submit() {
    if (!etag || !active || waiting) return
    const idPattern = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/
    const ids = draft.report_sections.map((section) => section.id)
    const unresolvedRules = listLines(unresolved)
    if (new Set(ids).size !== ids.length || ids.some((id) => !idPattern.test(id)) ||
      draft.report_sections.some((section) => !section.title.trim()) || !draft.writing_style.trim() ||
      unresolvedRules.some((rule) => rule.length > 160)) {
      setValidation("请检查章节 ID、标题、写作风格和待解决规则。章节 ID 需唯一，待解决规则每条最多 160 字。")
      return
    }
    setValidation(undefined)
    save.mutate({
      path: `/report-templates/${template.template_id}/versions`,
      etag,
      idempotent: false,
      body: { ...draft, unresolved_rules: unresolvedRules },
    })
  }
  return (
    <div className="space-y-3">
      <p className={helpClass} data-testid="workflow-template-status" data-status={template.confirmation_status}
        data-version={template.template_version}>
        版本 {template.template_version} · {template.confirmation_status === "confirmed" ? "已确认" : "待确认"}
        {template.template_type === "historical_report" && ` · 历史资料中识别到 ${template.historical_fact_count} 条事实`}
      </p>
      <fieldset disabled={!active || waiting || Boolean(template.spec.source_review)} className="space-y-3">
        <legend className="sr-only">模板字段与章节</legend>
        {draft.report_sections.map((section, index) => <fieldset className="space-y-2 rounded-lg border bg-muted/20 p-3" key={index}>
          <legend className="sr-only">章节 {index + 1}</legend>
          <div className="grid gap-2 sm:grid-cols-[1fr_1.6fr_0.65fr]">
            <label className={workflowField}>章节 ID
              <Input maxLength={64} value={section.id} onChange={(event) => editSection(index, { id: event.currentTarget.value })} />
            </label>
            <label className={workflowField}>章节标题
              <Input maxLength={160} value={section.title} data-testid={`workflow-template-section-title-${index}`}
                onChange={(event) => editSection(index, { title: event.currentTarget.value })} />
            </label>
            <label className={workflowField}>层级
              <select className={selectClass} value={section.level} onChange={(event) => editSection(index, { level: Number(event.currentTarget.value) })}>
                {[1, 2, 3].map((level) => <option key={level}>{level}</option>)}
              </select>
            </label>
          </div>
          <label className={workflowField}>章节指标（可多选）
            <select className={selectClass} multiple size={Math.min(3, Math.max(1, draft.metrics.length))} value={section.metric_ids}
              onChange={(event) => editSection(index, { metric_ids: Array.from(event.currentTarget.selectedOptions, (option) => option.value) })}>
              {draft.metrics.map((id) => <option key={id}>{id}</option>)}
            </select>
          </label>
          {section.headers.length > 0 && <p className={helpClass}>表头 {section.headers.join(" · ")}</p>}
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <label className="flex items-center gap-2">
              <input type="checkbox" className="accent-primary" checked={section.required}
                onChange={(event) => editSection(index, { required: event.currentTarget.checked })} />必需章节
            </label>
            <label className="flex items-center gap-2">
              <input type="checkbox" className="accent-primary" checked={section.chart_required}
                onChange={(event) => editSection(index, { chart_required: event.currentTarget.checked })} />需要图表
            </label>
            <Button type="button" variant="ghost" size="sm" disabled={draft.report_sections.length <= 1} onClick={() =>
              setDraft((value) => ({ ...value, report_sections: value.report_sections.filter((_, i) => index !== i) }))}>移除章节</Button>
          </div>
        </fieldset>)}
        <Button type="button" size="sm" variant="outline" disabled={draft.report_sections.length >= 36} onClick={addSection}>添加章节</Button>
        <details className="space-y-2 rounded-lg border p-3">
          <summary className="cursor-pointer text-sm font-medium">指标定义与报告要求</summary>
          {draft.metrics.map((id) => {
            const rule = draft.metric_definitions[id] as Record<string, unknown> | undefined
            return (
              <div key={id} className="grid items-end gap-2 rounded border p-2 sm:grid-cols-4">
                <label className={workflowField}>{id} 方法
                  <Input value={String(rule?.method ?? "")} maxLength={64}
                    onChange={(event) => editRule(id, { method: event.currentTarget.value.trim() })} />
                </label>
                <label className={workflowField}>字段 ID
                  <Input value={String(rule?.field ?? "")} maxLength={64}
                    onChange={(event) => editRule(id, { field: event.currentTarget.value.trim() || null })} />
                </label>
                <label className={workflowField}>单位
                  <Input value={String(rule?.unit ?? "")} maxLength={160}
                    onChange={(event) => editRule(id, { unit: event.currentTarget.value.trim() || null })} />
                </label>
                <Button type="button" variant="ghost" size="sm" onClick={() => setDraft((value) => {
                  const definitions = { ...value.metric_definitions }
                  delete definitions[id]
                  return { ...value, metric_definitions: definitions, metrics: value.metrics.filter((existing) => existing !== id),
                    report_sections: value.report_sections.map((section) => ({ ...section, metric_ids: section.metric_ids.filter((current) => current !== id) })),
                  }
                })}>移除定义</Button>
                {(rule?.other_field || rule?.time_grain || rule?.parameters) ? <div className="sm:col-span-4">
                  <JsonDetails title="原模板中的扩展指标条件" value={{ other_field: rule?.other_field, time_grain: rule?.time_grain, parameters: rule?.parameters }} />
                </div> : null}
              </div>
            )
          })}
          <div className="flex flex-wrap items-end gap-2">
            <label className={workflowField}>新指标 ID
              <Input maxLength={64} value={metricId} onChange={(event) => setMetricId(event.currentTarget.value)} />
            </label>
            <Button type="button" size="sm" variant="outline"
              disabled={draft.metrics.includes(metricId) || !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(metricId)}
              onClick={() => {
                setDraft((value) => ({
                  ...value, metrics: [...value.metrics, metricId],
                  metric_definitions: { ...value.metric_definitions, [metricId]: { method: "count" } },
                }))
                setMetricId("")
              }}>添加指标定义</Button>
          </div>
          <label className={workflowField}>维度（逗号分隔）
            <Input defaultValue={draft.dimensions.join(", ")}
              onChange={(event) => setDraft((value) => ({ ...value, dimensions: listCells(event.currentTarget.value) }))} />
          </label>
          <label className={workflowField}>比较方式（逗号分隔）
            <Input defaultValue={draft.comparison_methods.join(", ")}
              onChange={(event) => setDraft((value) => ({ ...value, comparison_methods: listCells(event.currentTarget.value) }))} />
          </label>
          <label className={workflowField}>图表要求（逗号分隔）
            <Input defaultValue={draft.chart_requirements.join(", ")}
              onChange={(event) => setDraft((value) => ({ ...value, chart_requirements: listCells(event.currentTarget.value) }))} />
          </label>
        </details>
        <label className={workflowField}>写作风格
          <Input maxLength={160} value={draft.writing_style}
            onChange={(event) => setDraft((value) => ({ ...value, writing_style: event.currentTarget.value }))} />
        </label>
        <label className={workflowField}>待解决规则（每行一条）
          <textarea className={selectClass} rows={2} data-testid="workflow-template-unresolved-rules" value={unresolved}
            onChange={(event) => setUnresolved(event.currentTarget.value)} />
        </label>
        {unresolved.trim() && <p className={helpClass}>直接确认模板前需处理全部待解决规则。选择按资料核实时，请保留这些规则。</p>}
      </fieldset>
      <JsonDetails title="学习诊断" value={template.diagnostics} />
      <WorkflowError error={validation ?? save.error ?? confirm.error ?? (!etag && "未收到模板版本标识，请刷新版本后重试。")} retry={refresh} />
      {template.spec.source_review && <p className={helpClass}>
        已确认版式。以下口径仍须结合本次资料逐项核实，证据不足会暂停交付。{template.spec.source_review.questions.join("；")}
      </p>}
      {active && !template.spec.source_review && <div className="flex flex-wrap gap-2">
        {template.confirmation_status === "draft" && draft.metrics.length > 0 && Object.keys(draft.metric_definitions).length === 0 && <div className="w-full space-y-2">
          <p className={helpClass}>不确定字段或公式时，可只确认版式，把以上指标与口径交给分析阶段核实。需要真实模型独立审查，证据不足不交付。</p>
          {changed && <p className={helpClass}>请先保存模板新版本，再确认版式。</p>}
          <Button type="button" data-testid="template-source-review" disabled={changed || waiting || !etag}
            onClick={() => {
              if (etag) save.mutate({ path: `/report-templates/${template.template_id}/versions/${template.template_version}/confirm?verify_from_sources=true`, etag, idempotent: false })
            }}>
            确认版式，按资料核实指标
          </Button>
        </div>}
        <Button type="button" variant="outline" data-testid="workflow-template-save" disabled={!changed || waiting || !etag} onClick={submit}>
          {save.isPending ? "正在保存…" : "保存模板新版本"}
        </Button>
        {template.confirmation_status !== "confirmed" &&
          <Button type="button" data-testid="workflow-template-confirm" disabled={changed || waiting || !etag || Boolean(unresolved.trim())}
            onClick={() => {
              if (etag) confirm.mutate({ path: `/report-templates/${template.template_id}/versions/${template.template_version}/confirm`, etag, idempotent: false })
            }}>
            {confirm.isPending ? "正在确认…" : "确认当前模板"}
          </Button>}
      </div>}
    </div>
  )
}

export function TemplatePanel({ api, scope, selection, onSelect }: Scoped & {
  selection?: TemplateSelection
  onSelect: (value: TemplateSelection) => void
}) {
  const [file, setFile] = useState<File>()
  const [name, setName] = useState("")
  const [type, setType] = useState<TemplateSummary["template_type"]>("blank_template")
  const [registered, setRegistered] = useState<Source>()
  const [filesKey, setFilesKey] = useState(0)
  const list = useQuery({
    queryKey: [...scope, "templates"],
    queryFn: ({ signal }) => api.json<{ data: TemplateSummary[] }>("/report-templates?limit=50", { signal }),
  })
  const active = list.data?.data.find((template) => template.template_id === selection?.id)
  const version = selection?.version ?? active?.active_template_version
  const current = useQuery({
    queryKey: [...scope, "template", selection?.id, version],
    queryFn: ({ signal }) => tagged<Template>(api, `/report-templates/${selection?.id}/versions/${version}`, { signal }),
    enabled: Boolean(selection?.id && version),
    refetchInterval: (query) => {
      const status = query.state.data?.value.confirmation_status
      return status === "pending" ? 1500 : false
    },
  })
  const { refetch: loadList } = list
  const { refetch: loadCurrent } = current
  const refresh = useCallback(() => {
    void loadList()
    if (version && selection?.id) void loadCurrent()
  }, [loadList, loadCurrent, selection?.id, version])
  const learn = useWorkflowPost<Receipt & { template_id: string }>(api, (receipt) => {
    onSelect({ id: receipt.template_id, version: 1, jobId: receipt.job_id })
    setRegistered(undefined)
    setFile(undefined)
    setName("")
    setFilesKey((key) => key + 1)
    void loadList()
  })
  const upload = useMutation({
    mutationFn: (file: File) => uploadSource(api, file),
    onSuccess: (source) => {
      setRegistered(source)
      start(source)
    },
  })
  function start(source: Source) {
    learn.mutate({
      path: "/report-templates",
      body: { source_id: source.id, display_name: name.trim() || source.file_name, template_type: type },
    })
  }
  const value = current.data?.value
  const highest = Math.max(active?.active_template_version ?? 0, value?.active_template_version ?? 0)
  return (
    <WorkflowPanel title="报告模板" id="workflow-templates">
      <form className="space-y-3" onSubmit={(event) => {
        event.preventDefault()
        if (upload.isPending || learn.isPending) return
        if (registered) start(registered)
        else if (file) upload.mutate(file)
      }}>
        <div className="grid gap-2 sm:grid-cols-3">
          <label className={workflowField}>模板文件
            <Input key={filesKey} type="file" accept=".xlsx,.docx" data-testid="workflow-template-file"
              disabled={upload.isPending || learn.isPending}
              onChange={(event) => {
                const file = event.currentTarget.files?.[0]
                setFile(file)
                setRegistered(undefined)
                if (file && !name) setName(file.name.slice(0, 160))
                upload.reset()
                learn.reset()
              }} />
          </label>
          <label className={workflowField}>模板名称
            <Input maxLength={160} data-testid="workflow-template-name" value={name} onChange={(event) => setName(event.currentTarget.value)} />
          </label>
          <label className={workflowField}>模板来源
            <select className={selectClass} data-testid="workflow-template-type" value={type}
              onChange={(event) => setType(event.currentTarget.value as TemplateSummary["template_type"])}>
              <option value="blank_template">空白模板</option>
              <option value="historical_report">历史报告</option>
            </select>
          </label>
        </div>
        <Button type="submit" size="sm" variant="outline" data-testid="workflow-learn-template"
          disabled={(!file && !registered) || upload.isPending || learn.isPending}>
          {upload.isPending || learn.isPending ? "正在登记…" : "上传并学习模板"}
        </Button>
        <WorkflowError error={upload.error ?? learn.error} />
      </form>
      <WorkflowError error={list.error} retry={() => void list.refetch()} />
      {(list.data?.data.length || selection?.id) && <div className="grid gap-2 sm:grid-cols-[1fr_8.5rem]">
        <label className={workflowField}>已登记模板
          <select className={selectClass} data-testid="workflow-template-selection" value={selection?.id ?? ""}
            onChange={(event) => { if (event.currentTarget.value) onSelect({ id: event.currentTarget.value, version:list.data?.data.find((t)=>t.template_id===event.currentTarget.value)?.active_template_version }) }}>
            <option value="" disabled>选择模板</option>
            {selection?.id && !active && <option value={selection.id}>{value?.display_name ?? "当前模板"}</option>}
            {list.data?.data.map((entry) => <option key={entry.template_id} value={entry.template_id}>
              {entry.display_name} · {entry.output_format.toUpperCase()}
            </option>)}
          </select>
        </label>
        {highest > 0 && <label className={workflowField}>模板版本
          <select className={selectClass} data-testid="workflow-template-version" value={version ?? highest}
            onChange={(event) => { if (selection?.id) onSelect({ ...selection, version: Number(event.currentTarget.value) }) }}>
            {Array.from({ length: highest }, (_, index) => highest - index).map((number) => (
              <option value={number} key={number}>v{number}{number === highest ? "（最新）" : ""}</option>
            ))}
          </select>
        </label>}
      </div>}
      {selection?.jobId && <WorkflowJobPanel key={selection.jobId} api={api} scope={scope}
        jobId={selection.jobId} onRefresh={refresh} prefix="workflow-template" />}
      <WorkflowError error={current.error} retry={refresh} />
      {value && !value.spec && <p className={helpClass} data-testid="workflow-template-status" data-status={value.confirmation_status}>
        {value.confirmation_status === "failed" ? "模板学习失败。" : "等待模板学习结果。"}
      </p>}
      {value?.spec && <TemplateEditor key={`${value.template_version_id}-${value.confirmation_status}`} api={api}
        template={{ ...value, spec: value.spec }} etag={current.data?.etag ?? null} refresh={refresh}
        onVersion={(number) => {
          if (selection?.id) onSelect({ ...selection, version: number })
          void loadList()
        }} />}
    </WorkflowPanel>
  )
}

function DownloadReport({ api, report, artifact }: {
  api: DataAgentApi
  report: Report
  artifact: ReportArtifact
}) {
  const download = useMutation({
    mutationFn: async () => {
      const reply = await api.request(`/generated-reports/${report.report_id}/artifacts/${artifact.id}`)
      const blob = await reply.blob()
      if (!api.isCurrentSession()) return
      const url = URL.createObjectURL(blob)
      const link = document.createElement("a")
      link.href = url
      link.download = `report-v${report.version}.${artifact.format}`
      document.body.append(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    },
  })
  return (
    <div>
      <Button type="button" size="sm" variant="outline" data-testid={`workflow-report-download-${artifact.format}`}
        disabled={download.isPending} onClick={() => download.mutate()}>
        下载 {artifact.format.toUpperCase()}
      </Button>
      <WorkflowError error={download.error} />
    </div>
  )
}

export function ReportsPanel({ api, scope, workflowId, busy, planVersion, dataVersion, selectedClaims, templateSelection, reportId, reportIds, onSelectReport, onCreate }: Scoped & {
  workflowId: string
  busy: boolean
  planVersion?: string
  dataVersion?: string
  selectedClaims: string[]
  templateSelection?: TemplateSelection
  reportId?: string
  reportIds: string[]
  onSelectReport: (id: string) => void
  onCreate: (receipt: Receipt & { report_id: string }) => void
}) {
  const [goal, setGoal] = useState("")
  const [revise, setRevise] = useState(false)
  const availableTemplate = useQuery({
    queryKey: [...scope, "templates"],
    queryFn: ({ signal }) => api.json<{ data: TemplateSummary[] }>("/report-templates?limit=50", { signal }),
  })
  const templateVersion = templateSelection?.version ?? availableTemplate.data?.data.find((item) => item.template_id === templateSelection?.id)?.active_template_version
  const template = useQuery({
    queryKey: [...scope, "template", templateSelection?.id, templateVersion],
    queryFn: ({ signal }) => tagged<Template>(api, `/report-templates/${templateSelection?.id}/versions/${templateVersion}`, { signal }),
    enabled: Boolean(templateSelection?.id && templateVersion),
  })
  const report = useQuery({
    queryKey: [...scope, "report", reportId],
    queryFn: ({ signal }) => api.json<Report>(`/generated-reports/${reportId}`, { signal }),
    enabled: Boolean(reportId),
    refetchInterval: (query) => activeJob(query.state.data?.status) || busy ? 1800 : false,
  })
  const create = useWorkflowPost<Receipt & { report_id: string }>(api, (receipt) => {
    setRevise(false)
    onCreate(receipt)
  })
  const current = report.data
  const confirmed = template.data?.value
  const canCreate = Boolean(planVersion && dataVersion && selectedClaims.length && confirmed?.confirmation_status === "confirmed" && !busy)
  return (
    <WorkflowPanel title="生成与下载报告" id="workflow-reports">
      {planVersion && <form className="space-y-3" onSubmit={(event) => {
        event.preventDefault()
        if (!canCreate || !confirmed || create.isPending) return
        create.mutate({
          path: "/generated-reports",
          body: {
            workflow_id: workflowId,
            data_version_id: dataVersion,
            analysis_plan_version_id: planVersion,
            template_version_id: confirmed.template_version_id,
            claim_ids: selectedClaims,
            report_goal: goal.trim() || undefined,
            previous_report_id: revise ? reportId : null,
          },
        })
      }}>
        <p className={helpClass}>
          已选择 {selectedClaims.length} 条分析结论。{confirmed?.confirmation_status === "confirmed"
            ? `使用模板「${confirmed.display_name}」v${confirmed.template_version} · ${confirmed.output_format.toUpperCase()}`
            : "请先选择并确认模板。"}
        </p>
        <label className={workflowField}>报告目标（选填）
          <textarea className={selectClass} rows={2} maxLength={2000} value={goal}
            data-testid="workflow-report-goal" onChange={(event) => setGoal(event.currentTarget.value)} />
        </label>
        {current?.status === "published" && <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="accent-primary" checked={revise}
            onChange={(event) => setRevise(event.currentTarget.checked)} />基于当前报告生成修订版
        </label>}
        <Button type="submit" data-testid="workflow-report-generate" disabled={!canCreate || create.isPending}>
          {create.isPending ? "正在提交…" : "生成报告"}
        </Button>
        <WorkflowError error={create.error} />
      </form>}
      {!planVersion && !current && !reportId && <p className={helpClass}>完成分析并选择通过复核的结论后可生成报告。</p>}
      {reportIds.length > 1 && <label className={workflowField}>已生成报告
        <select data-testid="delivery-history" className={selectClass} value={reportId ?? ""} onChange={(event) => onSelectReport(event.currentTarget.value)}>
          {reportIds.map((id) => <option key={id} value={id}>{id}</option>)}
        </select>
      </label>}
      {reportId && report.isPending && <p className={helpClass} role="status">正在读取报告…</p>}
      <WorkflowError error={report.error} retry={() => void report.refetch()} />
      {current && <div className="space-y-3 rounded-lg border p-3" data-testid="workflow-report-status" data-status={current.status}>
        <p className="text-sm font-medium">报告 v{current.version} · {current.status === "published" ? "已发布" : current.status === "failed" ? "失败" : "生成中"}</p>
        {current.review?.issues?.map((item,i)=><p key={i} className="text-sm">{item.reason} {item.advice}</p>)}
        {current.review?.reason && <p className={helpClass}>{current.review.reason}</p>}
        {current.failure_code && <WorkflowError error={`报告生成失败。诊断码 ${current.failure_code}`} />}
        {current.status === "published" && <>
          <div className="flex flex-wrap gap-2">
            {current.manifest?.artifacts?.map((artifact) => <DownloadReport key={artifact.id} api={api} report={current} artifact={artifact} />)}
          </div>
          <ReportReview key={current.report_id} api={api} report={current} reload={()=>void report.refetch()} onCreate={onCreate} latest={reportIds[0]===current.report_id && !busy}/>
          <JsonDetails title="报告校验" value={current.manifest?.verification} />
        </>}
      </div>}
    </WorkflowPanel>
  )
}
