import { useMutation, useQuery } from "@tanstack/react-query"
import { useCallback, useEffect } from "react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import type { DataAgentApi } from "./api"
import { useTaskProgress } from "./progress"
import { helpClass, WorkflowError } from "./WorkflowCommon"
import { activeJob, type Job } from "./workflowApi"

const labels: Record<string, string> = {
  queued: "等待执行", running: "执行中", cancel_requested: "正在取消",
  succeeded: "已完成", failed: "失败", cancelled: "已取消",
}
const phases: Record<string, string> = {
  extract: "提取资料", publish: "发布数据", clean_preview: "预览清洗",
  clean_execute: "执行清洗", analysis: "分析与复核", report_template: "学习模板", report: "生成报告",
}

export function WorkflowJobPanel({ api, scope, jobId, onRefresh, prefix = "workflow" }: {
  api: DataAgentApi
  scope: readonly string[]
  jobId: string
  onRefresh: () => void
  prefix?: string
}) {
  const { data, error, refetch } = useQuery({
    queryKey: [...scope, "job", jobId],
    queryFn: ({ signal }) => api.json<Job>(`/workflow-jobs/${jobId}`, { signal }),
    refetchInterval: (query) => activeJob(query.state.data?.status) ? 1800 : false,
  })
  const refresh = useCallback(() => { void refetch(); onRefresh() }, [refetch, onRefresh])
  const progress = useTaskProgress(api, jobId, true, refresh, scope[1])
  const cancellation = useMutation({
    mutationFn: () => api.json<Job>(`/workflow-jobs/${jobId}/cancel`, { method: "POST" }),
    onSuccess: refresh,
  })
  useEffect(() => {
    if (data && !activeJob(data.status)) onRefresh()
  }, [data, onRefresh])

  return (
    <section className="space-y-2 rounded-lg border bg-muted/25 p-3" aria-label={prefix === "workflow" ? "工作流任务进度" : "模板任务进度"}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className="font-medium" data-testid={`${prefix}-job-phase`} data-phase={data?.phase}>
            {data?.phase ? phases[data.phase] ?? data.phase : "正在读取任务"}
          </span>
          {data && <Badge variant="outline" data-testid={`${prefix}-job-status`} data-status={data.status}>
            {labels[data.status] ?? data.status}
          </Badge>}
        </div>
        {(data?.status === "queued" || data?.status === "running") && (
          <Button type="button" size="sm" variant="outline" disabled={cancellation.isPending}
            data-testid={`${prefix}-job-cancel`} onClick={() => cancellation.mutate()}>
            {cancellation.isPending ? "正在提交取消…" : "取消任务"}
          </Button>
        )}
        {(!data || activeJob(data.status)) && (
          <span className={helpClass}>{progress.mode === "live" ? "实时更新" : progress.mode === "connecting" ? "正在连接" : "正在定时读取任务"}</span>
        )}
      </div>
      <p className={`wrap-anywhere ${helpClass}`}>任务 <code>{jobId}</code></p>
      <WorkflowError error={error} retry={() => void refetch()} />
      <WorkflowError error={cancellation.error} />
      {data?.failure_code && <WorkflowError error={`任务未能完成。诊断码 ${data.failure_code}`} />}
      {progress.hasGap && <p className={helpClass}>部分进度无法重放，当前状态以任务记录为准。</p>}
      <div role="log" aria-label="工作流事件" data-testid={`${prefix}-progress`} className="max-h-36 overflow-auto text-xs text-muted-foreground">
        {progress.entries.length > 0 && (
          <ol className="divide-y">
            {progress.entries.slice().reverse().map((entry) => <li key={entry.key} className="flex flex-wrap justify-between gap-2 py-1">
              <span>{entry.label}</span>
              {entry.at && <time dateTime={entry.at}>{new Date(entry.at).toLocaleTimeString("zh-CN")}</time>}
            </li>)}
          </ol>
        )}
      </div>
    </section>
  )
}
