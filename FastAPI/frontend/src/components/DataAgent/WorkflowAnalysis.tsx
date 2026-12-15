import { useQuery } from "@tanstack/react-query"
import { useState } from "react"
import { Button } from "@/components/ui/button"
import type { DataAgentApi } from "./api"
import { displayValue, helpClass, JsonDetails, selectClass, useWorkflowPost, workflowField, WorkflowError, WorkflowPanel } from "./WorkflowCommon"
import {
  type AnalysisPlan, type ClaimPage, type DataVersion,
  locationText, queryPath, type Receipt,
} from "./workflowApi"

export function AnalysisPanel({ api, workflowId, data, facts, busy, onJob, onRemoveFact }: {
  api: DataAgentApi
  workflowId: string
  data: DataVersion
  facts: string[]
  busy: boolean
  onJob: (receipt: Receipt) => void
  onRemoveFact: (id: string) => void
}) {
  const [goal, setGoal] = useState("")
  const [chart, setChart] = useState(false)
  const run = useWorkflowPost<Receipt>(api, onJob)
  const analysisGoal = goal.trim()
  const canSubmit = Boolean(analysisGoal) && !busy && !run.isPending

  return (
    <WorkflowPanel title="提交分析" id="workflow-analysis">
      <form className="space-y-3" onSubmit={(event) => {
        event.preventDefault()
        if (!canSubmit) return
        run.mutate({
          path: "/workflows",
          body: {
            kind: "analysis",
            workflow_id: workflowId,
            source_data_version_id: data.data_version_id,
            analysis_goal: analysisGoal,
            expected_outputs: chart ? ["table", "chart"] : undefined,
            fact_refs: facts.length ? facts : undefined,
          },
        })
      }}>
        <label className={workflowField}>分析目标
          <textarea className={selectClass} rows={4} required maxLength={2000}
            data-testid="workflow-analysis-goal"
            placeholder="例如，按月比较各地区销售额，说明哪些变化值得关注。"
            value={goal} onChange={(event) => setGoal(event.currentTarget.value)} />
        </label>
        {facts.length > 0 && <div className="space-y-1">
          <p className="text-sm font-medium">引用来源（{facts.length}/64）</p>
          {facts.map((id) => <div className="flex flex-wrap items-center gap-2 text-xs" key={id}>
            <code className="wrap-anywhere">{id}</code>
            <Button type="button" variant="ghost" size="sm" aria-label={"移除来源 " + id}
              onClick={() => onRemoveFact(id)}>移除</Button>
          </div>)}
        </div>}
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="accent-primary" data-testid="workflow-analysis-chart"
            checked={chart} onChange={(event) => setChart(event.currentTarget.checked)} />
          同时生成图表
        </label>
        <WorkflowError error={run.error} />
        <Button type="submit" data-testid="workflow-start-analysis" disabled={!canSubmit}>
          {run.isPending ? "正在提交…" : "开始分析"}
        </Button>
      </form>
    </WorkflowPanel>
  )
}

export function ClaimsPanel({ api, scope, workflowId, planId, versionId, selected, onSelect }: {
  api: DataAgentApi
  scope: readonly string[]
  workflowId: string
  planId: string
  versionId: string
  selected: string[]
  onSelect: (id: string, selected: boolean) => void
}) {
  const [cursors, setCursors] = useState<(string | null)[]>([null])
  const [page, setPage] = useState(0)
  const plan = useQuery({
    queryKey: [...scope, "analysis-plan", workflowId, planId, versionId],
    queryFn: ({ signal }) => api.json<AnalysisPlan>(
      queryPath(`/workflows/${workflowId}/analysis-plans/${planId}`, { version_id: versionId }), { signal }),
  })
  const claims = useQuery({
    queryKey: [...scope, "claims", workflowId, versionId, cursors[page]],
    queryFn: ({ signal }) => api.json<ClaimPage>(
      queryPath(`/workflows/${workflowId}/claims`, { plan_version_id: versionId, cursor: cursors[page] }), { signal }),
  })
  return (
    <WorkflowPanel title="分析计划与结论" id="workflow-claims">
      {(plan.isPending || claims.isPending) && <p role="status" className={helpClass}>正在读取计划与分析结果…</p>}
      <WorkflowError error={plan.error} retry={() => void plan.refetch()} />
      <WorkflowError error={claims.error} retry={() => void claims.refetch()} />
      {plan.data && <JsonDetails title={`分析计划 v${plan.data.version.number}`} value={plan.data.version.definition} />}
      {claims.data?.claims.length === 0 && <p className={helpClass}>此计划没有已登记的结论。</p>}
      <ul className="space-y-2">
        {claims.data?.claims.map((claim) => (
          <li key={claim.claim_id} className="space-y-2 rounded-lg border p-3 text-sm"
            data-testid={`workflow-claim-${claim.claim_id}`} data-available={claim.available}>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="font-medium wrap-anywhere">{claim.claim_text || claim.metric_id || claim.claim_type}</h3>
              <span className={claim.available ? "text-primary" : "text-destructive"}>
                {claim.available ? "已提交" : "不可用于报告"}
              </span>
            </div>
            <p className="wrap-anywhere">{displayValue(claim.value)} {claim.unit}</p>
            {claim.latest_verification?.evidence_locations?.map(({document_id, location}, i) => (
              <p key={i} className={helpClass}>来源 {document_id} · {locationText(location)}</p>
            ))}
            <div className="flex flex-wrap items-center gap-2">
              {claim.available && <label className="flex items-center gap-2">
                <input type="checkbox" className="accent-primary" data-testid={`workflow-claim-select-${claim.claim_id}`}
                  checked={selected.includes(claim.claim_id)}
                  onChange={(event) => onSelect(claim.claim_id, event.currentTarget.checked)} />加入报告
              </label>}
            </div>
          </li>
        ))}
      </ul>
      {(page > 0 || claims.data?.next_cursor) && <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" disabled={page === 0} onClick={() => setPage(page - 1)}>上一页结论</Button>
        <Button type="button" variant="outline" size="sm" disabled={!claims.data?.next_cursor} onClick={() => {
          const cursor = claims.data?.next_cursor
          if (!cursor) return
          if (page + 1 === cursors.length) setCursors([...cursors, cursor])
          setPage(page + 1)
        }}>下一页结论</Button>
      </div>}
    </WorkflowPanel>
  )
}
