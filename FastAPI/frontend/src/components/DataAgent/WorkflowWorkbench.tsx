import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useCallback, useEffect, useMemo, useState } from "react"
import { Button } from "@/components/ui/button"
import { Answer, DeliveryPanel } from "./DeliveryPanel"
import { type DataAgentApi } from "./api"
import { AnalysisPanel, ClaimsPanel } from "./WorkflowAnalysis"
import { helpClass, JsonDetails, selectClass, workflowField, WorkflowError, WorkflowPanel } from "./WorkflowCommon"
import { CleaningPanel } from "./WorkflowData"
import { WorkflowJobPanel } from "./WorkflowJob"
import { ReportsPanel, TemplatePanel, type TemplateSelection } from "./WorkflowReport"
import { type ExtractionDraft, ExtractionReview, SourcesPanel } from "./WorkflowSources"
import { activeJob, type AnalysisPlan, type CleaningPlan, type DataVersion, queryPath, type Receipt, type Workflow } from "./workflowApi"

type WorkflowEntry = {
  id: string
  jobId?: string
  cleaningPlanId?: string
  dataChoice?: "original"
  factRefs?: { version: string; ids: string[] }
  claims?: { version: string; ids: string[] }
  reportId?: string
  reportIds?: string[]
}
type Workspace = {
  selected?: string
  entries: WorkflowEntry[]
  sourceIds: string[]
  template?: TemplateSelection
}

const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const empty: Workspace = { entries: [], sourceIds: [] }

function loadWorkspace(key: string): Workspace {
  try {
    const raw: Workspace = JSON.parse(localStorage.getItem(key) ?? "null")
    if (raw && Array.isArray(raw.entries) && Array.isArray(raw.sourceIds)) {
      const safeId = (value: unknown): value is string => typeof value === "string" && uuid.test(value)
      const ids = (value: unknown, limit?: number) => Array.isArray(value) ? value.filter(safeId).slice(0, limit) : []
      return {
        selected: safeId(raw.selected) ? raw.selected : undefined,
        sourceIds: ids(raw.sourceIds),
        template: raw.template && safeId(raw.template.id) ? {
          id: raw.template.id,
          version: Number.isSafeInteger(raw.template.version) && Number(raw.template.version) > 0 ? raw.template.version : undefined,
          jobId: safeId(raw.template.jobId) ? raw.template.jobId : undefined,
        } : undefined,
        entries: raw.entries.filter((entry) => entry && safeId(entry.id)).slice(0, 20).map((entry) => ({
          id: entry.id,
          jobId: safeId(entry.jobId) ? entry.jobId : undefined,
          cleaningPlanId: safeId(entry.cleaningPlanId) ? entry.cleaningPlanId : undefined,
          dataChoice: entry.dataChoice === "original" ? "original" : undefined,
          factRefs: safeId(entry.factRefs?.version) ? { version: entry.factRefs.version, ids: ids(entry.factRefs.ids, 64) } : undefined,
          claims: safeId(entry.claims?.version) ? { version: entry.claims.version, ids: ids(entry.claims.ids) } : undefined,
          reportId: safeId(entry.reportId) ? entry.reportId : undefined,
          reportIds: ids(entry.reportIds, 20),
        })),
      }
    }
  } catch {
    // The workbench can still run in browsers without persistent storage.
  }
  return empty
}

function patchEntry(state: Workspace, id: string, changes: Partial<WorkflowEntry>): Workspace {
  const existing = state.entries.find((entry) => entry.id === id)
  const entries = state.entries.map((entry) => entry.id === id ? { ...entry, ...changes } : entry)
  return { ...state, entries: existing ? entries : [{ ...changes, id }, ...entries].slice(0, 20) }
}

function updateIds(items: string[], id: string, selected: boolean, limit?: number) {
  return selected ? [...new Set([...items, id])].slice(0, limit) : items.filter((item) => item !== id)
}

const workflowStatus: Record<string, string> = {
  queued: "等待执行", running: "执行中", needs_review: "等待审阅",
  succeeded: "已完成当前阶段", failed: "当前阶段失败",
  cancel_requested: "正在取消", cancelled: "已取消",
}

export function WorkflowWorkbench({ api, userId }: { api: DataAgentApi; userId: string }) {
  const client = useQueryClient()
  const scope = useMemo(() => ["dataagent-workflow", userId] as const, [userId])
  const key = `dataagent:workflow-workspace:${userId}`
  const [state, setState] = useState(() => loadWorkspace(key))
  const [draft, setDraft] = useState<ExtractionDraft>()
  const [sourceKey, setSourceKey] = useState(0)
  const [advanced,setAdvanced] = useState(()=>sessionStorage.getItem(key+":advanced")==="1")
  const entry = state.entries.find((item) => item.id === state.selected)
  const workflowId = entry?.id
  const detail = useQuery({
    queryKey: [...scope, "detail", workflowId],
    queryFn: ({ signal }) => api.json<Workflow>(`/workflows/${workflowId}`, { signal }),
    enabled: Boolean(workflowId),
    refetchInterval: (query) => activeJob(query.state.data?.status) ? 1800 : false,
  })
  const workflow = detail.data
  const jobId = workflow?.delivery ? workflow.job_id : entry?.jobId ?? workflow?.job_id
  const automaticReport = workflow?.delivery?.report_id
  const currentReport = entry?.reportId ?? automaticReport
  const reports = [...new Set([...(entry?.reportIds??[]),...(automaticReport?[automaticReport]:[])])]
  const { data: job } = useQuery({
    queryKey: [...scope, "job", jobId],
    queryFn: ({ signal }) => api.json<{ status: string }>(`/workflow-jobs/${jobId}`, { signal }),
    enabled: Boolean(jobId),
  })
  const busy = Boolean(jobId) && (!job || activeJob(job.status) || activeJob(workflow?.status))
  const planId = entry?.cleaningPlanId
  const cleaning = useQuery({
    queryKey: [...scope, "cleaning", planId],
    queryFn: ({ signal }) => api.json<CleaningPlan>(`/cleaning-plans/${planId}`, { signal }),
    enabled: Boolean(planId),
  })
  const originalId = workflow?.data_version_id
  const cleanedId = cleaning.data?.input_data_version_id === originalId ? cleaning.data?.published_data_version_id : null
  const analysisInputId = entry?.dataChoice === "original" ? originalId : cleanedId ?? originalId
  const data = useQuery({
    queryKey: [...scope, "data", analysisInputId],
    queryFn: ({ signal }) => api.json<DataVersion>(`/data-versions/${analysisInputId}`, { signal }),
    enabled: Boolean(analysisInputId),
  })
  const original = useQuery({
    queryKey: [...scope, "data", originalId],
    queryFn: ({ signal }) => api.json<DataVersion>(`/data-versions/${originalId}`, { signal }),
    enabled: Boolean(originalId),
  })
  const versionId = workflow?.analysis_plan_version_id
  const analysisPlanId = workflow?.analysis_plan_id
  const reportSource = useQuery({
    queryKey: [...scope, "analysis-plan", workflowId, analysisPlanId, versionId],
    queryFn: ({ signal }) => api.json<AnalysisPlan>(queryPath(`/workflows/${workflowId}/analysis-plans/${analysisPlanId}`, { version_id: versionId }), { signal }),
    enabled: Boolean(workflowId && analysisPlanId && versionId),
  })
  const factIds = entry?.factRefs && entry.factRefs.version === workflow?.extraction_version_id ? entry.factRefs.ids : []
  const selectedClaims = entry?.claims && entry.claims.version === versionId ? entry.claims.ids : []

  useEffect(() => {
    try {
      localStorage.setItem(key, JSON.stringify(state))
    } catch {
      // Keep in-memory selections when storage is disabled.
    }
  }, [key, state])

  const refresh = useCallback(() => {
    void client.invalidateQueries({ queryKey: [...scope, "detail", workflowId], exact: true })
    if (planId) void client.invalidateQueries({ queryKey: [...scope, "cleaning", planId], exact: true })
    void client.invalidateQueries({ queryKey: [...scope, "extraction"] })
    if (entry?.reportId) void client.invalidateQueries({ queryKey: [...scope, "report", entry.reportId], exact: true })
  }, [client, scope, workflowId, planId, entry?.reportId])

  function selectWorkflow(id?: string) {
    setState((current) => ({ ...current, selected: id }))
    setDraft(undefined)
  }
  function rememberJob(receipt: Receipt, changes: Partial<WorkflowEntry> = {}) {
    setState((current) => ({
      ...patchEntry(current, receipt.workflow_id, { ...changes, jobId: receipt.job_id }),
      selected: receipt.workflow_id,
    }))
    void client.invalidateQueries({ queryKey: [...scope, "detail", receipt.workflow_id], exact: true })
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end gap-2">
        <Button type="button" data-testid="delivery-layout" variant="outline" size="sm" aria-pressed={advanced} onClick={()=>{
          setAdvanced(!advanced)
          sessionStorage.setItem(key+":advanced",advanced?"0":"1")
        }}>{advanced?"返回简洁模式":"高级审阅"}</Button>
        {state.entries.length > 0 && <label className={workflowField}>在此浏览器打开的工作流
          <select className={selectClass} value={workflowId ?? ""} data-testid="workflow-selection"
            onChange={(event) => selectWorkflow(event.currentTarget.value || undefined)}>
            <option value="">新建工作流</option>
            {state.entries.map(({ id }) => <option key={id} value={id}>{id}</option>)}
          </select>
        </label>}
        {workflowId && <Button type="button" size="sm" variant="outline" onClick={() => selectWorkflow()}>切换到新工作流</Button>}
      </div>
      <div className="grid min-w-0 gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.05fr)]">
        <div className="min-w-0 space-y-4">
          {!advanced && (!workflowId || workflow) ? (
            <DeliveryPanel key={workflowId+":"+workflow?.revision} api={api} scope={scope} template={state.template} workflow={workflow} onStart={(receipt)=>rememberJob(receipt,{reportId:undefined,claims:undefined,cleaningPlanId:undefined})}/>
          ) : null}
          {advanced && <SourcesPanel key={sourceKey} api={api} scope={scope} initialIds={state.sourceIds} draft={draft} busy={busy}
            onSelect={(ids) => setState((current) => ({ ...current, sourceIds: ids }))}
            onStart={(receipt) => {
              rememberJob(receipt, { cleaningPlanId: undefined, factRefs: undefined, claims: undefined, dataChoice: undefined })
              setDraft(undefined)
              setSourceKey((key) => key + 1)
            }}
            onCancelEdit={() => { setDraft(undefined); setSourceKey((key) => key + 1) }} />}
          <details key={advanced?"advanced":"simple"} open={advanced} className="space-y-3 rounded-lg border p-3">
          <summary className="cursor-pointer text-sm font-medium" data-testid="delivery-template-open">报告模板 · 上传、选择与确认</summary>
          <TemplatePanel api={api} scope={scope} selection={state.template}
            onSelect={(template) => setState((current) => ({ ...current, template }))} />
          </details>
        </div>
        <div className="min-w-0 space-y-4">
          {workflowId ? (
            <>
              <WorkflowPanel title="工作流状态" id="workflow-detail">
                <p className={`wrap-anywhere ${helpClass}`}>工作流 <code>{workflowId}</code></p>
                {detail.isPending && <p className={helpClass} role="status">正在读取工作流…</p>}
                <WorkflowError error={detail.error} retry={refresh} />
                {workflow && <p className="text-sm" data-testid="workflow-status" data-status={workflow.status} data-phase={workflow.phase}>
                  {workflowStatus[workflow.status] ?? workflow.status} · 修订 {workflow.revision}
                </p>}
                {workflow?.analysis_question && (
                <div role="status" className="whitespace-pre-wrap wrap-anywhere rounded border p-3 text-sm" data-testid="analysis-question">
                  <strong>需要你确认业务口径</strong>
                  <p>{workflow.analysis_question}</p>
                  <p className={helpClass}>{workflow.delivery ? "请在左侧需求中补充说明后重新提交。" : "请在分析需求中补充说明后重新提交。"}</p>
                </div>
              )}
              {workflow?.analysis_pending && (
                  <div className="space-y-1 text-sm wrap-anywhere" role="status" data-testid="analysis-pending">
                    <p>{workflow.analysis_pending.reason === "no_progress" ? "分析连续未取得进展" : "本次分析已达到执行资源上限"}，请核对范围后重新提交。系统不会自动重试。</p>
                    <p>{workflow.analysis_pending.plan_id ? "已提交指标 " + (workflow.analysis_pending.submitted_count ?? workflow.analysis_pending.verified_count ?? 0) + " 项" : "尚未形成完整分析计划"}，待补充来源 {workflow.analysis_pending.missing_facts.length} 项。</p>
                    {workflow.analysis_pending.missing_metrics.length > 0 && (
                      <p>待提交指标（{workflow.analysis_pending.missing_metrics.length}）按计划顺序列出，{workflow.analysis_pending.missing_metrics.join("、")}</p>
                    )}
                  </div>
                )}
                {jobId && <WorkflowJobPanel key={jobId} api={api} scope={scope} jobId={jobId} onRefresh={refresh} />}
              </WorkflowPanel>
              {workflow?.delivery?.purpose==="task" && workflow.status==="succeeded" && versionId && !advanced && <Answer api={api} scope={scope} workflow={workflow}/>}
              {(advanced || (workflow?.phase==="review" && workflow.status==="needs_review")) && workflow?.extraction_id && workflow.extraction_version_id && (
                <ExtractionReview key={workflow.extraction_version_id} api={api} scope={scope}
                  workflowId={workflowId} extractionId={workflow.extraction_id} versionId={workflow.extraction_version_id}
                  busy={busy} onJob={rememberJob}
                  factIds={factIds}
                  onFact={(id, checked) => setState((current) => patchEntry(current, workflowId, {
                    factRefs: { version: workflow.extraction_version_id ?? "", ids: updateIds(factIds, id, checked, 64) },
                  }))}
                  onEdit={(edit) => { setAdvanced(true); setDraft(edit); setSourceKey((key) => key + 1); window.scrollTo({ top: 0, behavior: "smooth" }) }} />
              )}
              {advanced && originalId && (
                <WorkflowPanel title="已发布的数据版本" id="workflow-data-version">
                  {data.isPending && <p className={helpClass} role="status">正在读取数据版本…</p>}
                  <WorkflowError error={data.error} retry={() => void data.refetch()} />
                  {cleanedId && <label className={workflowField}>用于分析的数据版本
                    <select className={selectClass} data-testid="workflow-data-version-selection" value={analysisInputId ?? ""}
                      onChange={(event) => {
                        const dataChoice = event.currentTarget.value === originalId ? "original" : undefined
                        setState((current) => patchEntry(current, workflowId, { dataChoice }))
                      }}>
                      <option value={cleanedId}>清洗后的版本</option>
                      <option value={originalId}>初次发布的版本</option>
                    </select>
                  </label>}
                  {data.data && <>
                    <p className="text-sm"><strong>{data.data.row_count.toLocaleString("zh-CN")}</strong> 条记录 · {data.data.schema.fields.length} 个字段</p>
                    <p className={`wrap-anywhere ${helpClass}`} data-testid="workflow-current-data-version">{data.data.data_version_id}</p>
                    <JsonDetails title="数据质量" value={data.data.quality} />
                  </>}
                </WorkflowPanel>
              )}
              {advanced && original.data && <CleaningPanel key={`cleaning:${original.data.data_version_id}`} api={api} scope={scope} data={original.data}
                planId={planId} busy={busy} onJob={rememberJob}
                onPlan={(plan) => setState((current) => patchEntry(current, workflowId, { cleaningPlanId: plan.plan_id }))} />}
              {advanced && data.data && <AnalysisPanel key={`analysis:${data.data.data_version_id}`} api={api} workflowId={workflowId} data={data.data}
                facts={factIds} busy={busy}
                onRemoveFact={(id) => setState((current) => patchEntry(current, workflowId, {
                  factRefs: { version: workflow?.extraction_version_id ?? "", ids: updateIds(factIds, id, false, 64) },
                }))}
                onJob={(receipt) => rememberJob(receipt, { claims: undefined })} />}
              {advanced && analysisPlanId && versionId && (
                <ClaimsPanel key={versionId} api={api} scope={scope} workflowId={workflowId} planId={analysisPlanId} versionId={versionId}
                  selected={selectedClaims}
                  onSelect={(id, checked) => setState((current) => patchEntry(current, workflowId, {
                    claims: { version: versionId, ids: updateIds(selectedClaims, id, checked) },
                  }))} />
              )}
              {(currentReport || advanced) && <ReportsPanel key={workflowId} api={api} scope={scope} workflowId={workflowId} busy={busy}
                planVersion={advanced ? versionId : undefined} dataVersion={reportSource.data?.source_data_version_id} selectedClaims={selectedClaims}
                templateSelection={state.template} reportId={currentReport} reportIds={reports}
                onSelectReport={(reportId) => setState((current) => patchEntry(current, workflowId, { reportId }))}
                onCreate={(receipt) => rememberJob(receipt, {
                  reportId: receipt.report_id,
                  reportIds: [...new Set([receipt.report_id, ...reports])].slice(0, 20),
                })} />}
            </>
          ) : (
            <WorkflowPanel title="进度与结果" description="提交后由后台接续执行。你可以关闭页面，稍后回来查看进度和报告。"/>
          )}
        </div>
      </div>
    </div>
  )
}
