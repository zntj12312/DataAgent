import { useQuery, useQueryClient } from "@tanstack/react-query"
import { Activity } from "lucide-react"
import { useCallback, useEffect, useMemo, useState } from "react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"
import {
  type AnalysisType,
  DataAgentApi,
  errorText,
  type Page,
  type Task,
  type TaskStatus,
} from "./api"
import { useTaskProgress } from "./progress"
import { TaskResult } from "./TaskResult"
import { WorkflowWorkbench } from "./WorkflowWorkbench"

const analysisLabels: Record<AnalysisType, string> = {
  summary: "数据概览",
  anomaly_detection: "异常检测",
  group: "分组汇总",
  trend: "时间趋势",
  filter: "条件筛选",
  combined: "组合分析",
}

const statusLabels: Record<TaskStatus, string> = {
  pending: "待启动",
  running: "运行中",
  succeeded: "已完成",
  failed: "失败",
}
const statusStyle: Record<TaskStatus, string> = {
  pending: "text-muted-foreground",
  running: "border-sky-500/40 text-sky-800 dark:text-sky-300",
  succeeded: "border-emerald-500/40 text-emerald-800 dark:text-emerald-300",
  failed: "border-destructive/40 text-destructive",
}
const panelClass =
  "min-w-0 space-y-4 rounded-xl border bg-card px-4 py-5 shadow-sm sm:px-5"
const sectionTitle = "flex items-center gap-2 text-base font-semibold"
const PAGE_SIZE = 20

function formatTime(value?: string) {
  if (!value) return ""
  const date = new Date(value)
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
}

function StatusBadge({ status }: { status: TaskStatus }) {
  return (
    <Badge variant="outline" className={statusStyle[status]}>
      {statusLabels[status]}
    </Badge>
  )
}

function Pager({
  page,
  onPage,
}: {
  page: Page<unknown>
  onPage: (offset: number) => void
}) {
  if (page.total <= page.limit) return null
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
      <span>
        共 {page.total} 条 · 第 {Math.floor(page.offset / page.limit) + 1} 页
      </span>
      <div className="flex gap-1">
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!page.offset}
          onClick={() => onPage(Math.max(0, page.offset - page.limit))}
        >
          上一页
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={page.offset + page.limit >= page.total}
          onClick={() => onPage(page.offset + page.limit)}
        >
          下一页
        </Button>
      </div>
    </div>
  )
}

function LoadError({ error, retry }: { error: unknown; retry: () => void }) {
  return (
    <p role="alert" className="text-sm text-destructive">
      {errorText(error)}{" "}
      <Button type="button" variant="ghost" size="sm" onClick={retry}>
        重试
      </Button>
    </p>
  )
}

function TaskDetails({
  api,
  scope,
  task,
  refresh,
  onPollingChange,
}: {
  api: DataAgentApi
  scope: readonly string[]
  task: Task
  refresh: () => void
  onPollingChange: (id: string | undefined) => void
}) {
  const progress = useTaskProgress(
    api,
    task.id,
    task.status !== "pending",
    refresh,
  )
  useEffect(() => {
    const poll = progress.mode === "polling" || progress.mode === "ended"
    onPollingChange(poll ? task.id : undefined)
  }, [onPollingChange, progress.mode, task.id])

  return (
    <section className={panelClass} aria-label="任务详情">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 space-y-1">
          <h2 className="wrap-anywhere text-lg font-semibold">{task.title}</h2>
          <p className="text-xs text-muted-foreground">
            {analysisLabels[task.analysis_type]}
          </p>
        </div>
        <StatusBadge status={task.status} />
      </div>
      <p className="whitespace-pre-wrap wrap-anywhere text-sm text-muted-foreground">
        {task.instruction}
      </p>
      {task.status === "failed" && (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 px-3 py-2 text-sm text-destructive"
        >
          {task.error_message || "分析未能完成。"}
        </p>
      )}
      {task.status !== "pending" && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className={sectionTitle}>
              <Activity className="size-4 text-primary" aria-hidden="true" />
              运行进度
            </h3>
            {task.status === "running" && progress.mode !== "ended" && (
              <span className="text-xs text-muted-foreground">
                {progress.mode === "connecting"
                  ? "正在连接"
                  : progress.mode === "live"
                    ? "实时更新"
                    : "定时刷新任务状态"}
              </span>
            )}
          </div>
          {progress.hasGap && (
            <p className="text-xs text-muted-foreground">
              部分进度记录曾无法读取，当前状态以任务详情为准。
            </p>
          )}
          <div
            role="log"
            aria-label="运行进度"
            className="max-h-60 overflow-y-auto rounded-lg border bg-muted/25 px-3 py-2 text-sm"
          >
            {progress.entries.length > 0 ? (
              <ol className="divide-y">
                {[...progress.entries]
                  .reverse()
                  .map(({ key, label, at, duration }) => (
                    <li
                      key={key}
                      className="flex flex-wrap justify-between gap-x-3 gap-y-1 py-1.5"
                    >
                      <span>{label}</span>
                      <span className="text-xs tabular-nums text-muted-foreground">
                        {formatTime(at)}{" "}
                        {duration === undefined ? "" : `· ${duration} ms`}
                      </span>
                    </li>
                  ))}
              </ol>
            ) : (
              <p className="text-xs text-muted-foreground">暂无进度记录</p>
            )}
          </div>
          {progress.traceId && (
            <p className="wrap-anywhere text-xs text-muted-foreground">
              追踪编号 <code>{progress.traceId}</code>
            </p>
          )}
        </div>
      )}
      {task.status === "succeeded" && (
        <TaskResult
          api={api}
          taskId={task.id}
          queryKey={[...scope, "tasks", "detail", task.id]}
        />
      )}
    </section>
  )
}

function LegacyHistory({ userId, api }: { userId: string; api: DataAgentApi }) {
  const scope = useMemo(() => ["dataagent", userId] as const, [userId])
  const client = useQueryClient()
  const [taskId, setTaskId] = useState<string>()
  const [taskOffset, setTaskOffset] = useState(0)
  const [pollingTaskId, setPollingTaskId] = useState<string>()

  const tasks = useQuery({
    queryKey: [...scope, "tasks", "list", taskOffset],
    queryFn: ({ signal }) =>
      api.json<Page<Task>>(`/tasks?offset=${taskOffset}&limit=${PAGE_SIZE}`, {
        signal,
      }),
    refetchInterval: (query) =>
      query.state.data?.data.some(({ status }) => status === "running")
        ? 4000
        : false,
  })
  const selectedTaskId = taskId ?? tasks.data?.data[0]?.id
  const detailKey = [...scope, "tasks", "detail", selectedTaskId]
  const detail = useQuery({
    queryKey: detailKey,
    queryFn: ({ signal }) =>
      api.json<Task>(`/tasks/${selectedTaskId}`, { signal }),
    enabled: Boolean(selectedTaskId),
    placeholderData: tasks.data?.data.find(({ id }) => id === selectedTaskId),
    refetchInterval: (query) =>
      pollingTaskId === selectedTaskId && query.state.data?.status === "running"
        ? 2500
        : false,
  })
  const refresh = useCallback(() => {
    void client.invalidateQueries({
      queryKey: [...scope, "tasks", "detail", selectedTaskId],
      exact: true,
    })
    void client.invalidateQueries({ queryKey: [...scope, "tasks", "list"] })
  }, [client, scope, selectedTaskId])

  return (
    <div className="grid min-w-0 items-start gap-5 lg:grid-cols-[minmax(0,0.8fr)_minmax(0,1.2fr)]">
      <section className={panelClass} aria-label="任务列表">
        <h2 className={sectionTitle}>
          <Activity aria-hidden="true" className="size-4 text-primary" />
          任务列表
        </h2>
        {tasks.isPending && (
          <p role="status" className="text-sm text-muted-foreground">
            正在读取任务…
          </p>
        )}
        {tasks.isError && (
          <LoadError
            error={tasks.error}
            retry={() => void tasks.refetch()}
          />
        )}
        {tasks.data && !tasks.data.data.length && (
          <p className="text-sm text-muted-foreground">暂无分析任务</p>
        )}
        <ul className="max-h-80 space-y-1.5 overflow-y-auto">
          {tasks.data?.data.map((task) => {
            const current = detail.data?.id === task.id ? detail.data : task
            return (
              <li key={task.id}>
                <button
                  type="button"
                  aria-pressed={selectedTaskId === task.id}
                  onClick={() => setTaskId(task.id)}
                  className={cn(
                    "flex w-full items-start justify-between gap-2 rounded-lg border px-3 py-2 text-left outline-none hover:bg-muted/60 focus-visible:ring-2 focus-visible:ring-ring",
                    selectedTaskId === task.id &&
                      "border-primary/50 bg-primary/10",
                  )}
                >
                  <span className="min-w-0">
                    <span className="block wrap-anywhere text-sm font-medium">
                      {task.title}
                    </span>
                    <span className="block text-xs text-muted-foreground">
                      {analysisLabels[task.analysis_type]} ·{" "}
                      {formatTime(task.created_at)}
                    </span>
                  </span>
                  <StatusBadge status={current.status} />
                </button>
              </li>
            )
          })}
        </ul>
        {tasks.data && (
          <Pager
            page={tasks.data}
            onPage={(offset) => {
              setTaskId(undefined)
              setTaskOffset(offset)
            }}
          />
        )}
      </section>
      <div className="grid min-w-0 gap-5">
        {selectedTaskId && detail.isPending && (
          <p role="status" className="text-sm text-muted-foreground">
            正在读取任务详情…
          </p>
        )}
        {detail.isError && (
          <LoadError
            error={detail.error}
            retry={() => void detail.refetch()}
          />
        )}
        {detail.data && (
          <TaskDetails
            key={detail.data.id}
            api={api}
            scope={scope}
            task={detail.data}
            refresh={refresh}
            onPollingChange={setPollingTaskId}
          />
        )}
      </div>
    </div>
  )
}

export function Workbench({ userId, token }: { userId: string; token: string }) {
  const api = useMemo(() => new DataAgentApi(token), [token])
  const [mode, setMode] = useState<"workflow" | "history">("workflow")
  const build = import.meta.env.VITE_DATAAGENT_BUILD || "local"

  return (
    <div lang="zh-CN" className="min-w-0 space-y-5">
      <header className="space-y-1 border-b pb-5">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">数据分析工作台</h1>
          <small className="break-all text-xs text-muted-foreground" data-testid="ui-build">v1.2 · 构建 {build}</small>
        </div>
        <p className="text-sm text-muted-foreground">从来源资料提取和确认数据，清洗后分析，再用模板交付报告。</p>
      </header>
      <nav className="inline-flex flex-wrap gap-1 rounded-lg border bg-muted/40 p-1" aria-label="工作台功能">
        <Button type="button" size="sm" variant={mode === "workflow" ? "secondary" : "ghost"}
          aria-pressed={mode === "workflow"} data-testid="workflow-tab" onClick={() => setMode("workflow")}>资料工作流</Button>
        <Button type="button" size="sm" variant={mode === "history" ? "secondary" : "ghost"}
          aria-pressed={mode === "history"} data-testid="legacy-history-tab" onClick={() => setMode("history")}>历史任务</Button>
      </nav>
      {mode === "workflow" ? <WorkflowWorkbench api={api} userId={userId} /> : <LegacyHistory api={api} userId={userId} />}
    </div>
  )
}
