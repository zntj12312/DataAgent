import { useEffect, useState } from "react"
import { type DataAgentApi, DataAgentError } from "./api"

const stageLabels = new Map(
  Object.entries({
    task_queued: "等待分析",
    task_started: "开始分析",
    skill_loaded: "已加载分析能力",
    schema_checked: "字段检查完成",
    model_started: "开始模型调用",
    model_completed: "模型调用完成",
    tool_started: "开始执行工具",
    tool_completed: "工具执行完成",
    results_generated: "已生成分析文件",
    sandbox_acquired: "沙箱已就绪",
    sandbox_released: "沙箱已释放",
    sandbox_acquire_failed: "沙箱启动失败",
    artifacts_validated: "结果文件已验证",
    persisting: "正在保存结果",
    task_succeeded: "分析完成",
    task_failed: "分析失败",
    task_cancelled: "任务已取消",
  }),
)

const toolLabels = new Map(
  Object.entries({
    read_dataagent_skill: "加载分析能力",
    csv_schema: "字段检查",
    csv_describe: "数据概览",
    csv_iqr: "异常检测",
    csv_filter: "条件筛选",
    csv_group: "分组汇总",
    csv_trend: "时间趋势",
    present_files: "交付分析文件",
  }),
)

function labelFor(labels: Map<string, string>, key: unknown) {
  return typeof key === "string" ? labels.get(key) : undefined
}

type Progress = { key: string; label: string; at?: string; duration?: number }
type StreamMode = "connecting" | "live" | "polling" | "ended"
type EventInfo = {
  id: string | undefined
  event: string
  payload: Record<string, unknown>
}

type Replay = { cursor?: string; entries: Progress[]; hasGap: boolean }

export function validProgressCursor(taskId: string, id: string) {
  const task = taskId.replace(/-/g, "").toLowerCase()
  const legacy = id.startsWith(`${task}:`) && /^\d{1,7}$/.test(id.slice(33))
  const prefix = `r4:${task}:`
  return (
    legacy ||
    (id.startsWith(prefix) &&
      /^[0-9a-f]{32}:\d{1,19}-\d{1,19}$/.test(id.slice(prefix.length)))
  )
}

function loadReplay(key: string, taskId: string): Replay {
  try {
    const raw = JSON.parse(sessionStorage.getItem(key) ?? "null")
    if (raw && Array.isArray(raw.entries) && raw.entries.length <= 120) {
      return {
        cursor:
          typeof raw.cursor === "string" &&
          validProgressCursor(taskId, raw.cursor)
            ? raw.cursor
            : undefined,
        entries: raw.entries.filter(
          (entry: Progress) =>
            entry &&
            typeof entry.key === "string" &&
            typeof entry.label === "string",
        ),
        hasGap: raw.hasGap === true,
      }
    }
  } catch {
    // The live feed also works in browsers where session storage is unavailable.
  }
  return { entries: [], hasGap: false }
}

function parseFrame(frame: string): EventInfo | undefined {
  let id: string | undefined
  let event = ""
  const data: string[] = []
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith("event:")) event = line.slice(6).trimStart()
    if (line.startsWith("id:")) id = line.slice(3).trimStart()
    if (line.startsWith("data:")) data.push(line.slice(5).trimStart())
  }
  if (!["progress", "snapshot", "gap"].includes(event) || !data.length) return
  try {
    const payload: unknown = JSON.parse(data.join("\n"))
    if (payload && typeof payload === "object" && !Array.isArray(payload)) {
      return { event, id, payload: payload as Record<string, unknown> }
    }
  } catch {
    // Ignore malformed frames. A later snapshot or the status query can recover.
  }
}

async function readFrames(
  response: Response,
  onChunk: () => void,
  onFrame: (event: EventInfo) => boolean,
) {
  if (
    !response.headers.get("Content-Type")?.includes("text/event-stream") ||
    !response.body
  ) {
    throw new Error("Event stream unavailable")
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ""
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) return false
      onChunk()
      buffer += value
      const frames = buffer.split(/\r?\n\r?\n/)
      buffer = frames.pop() ?? ""
      if (buffer.length > 128 * 1024)
        throw new Error("Event frame is too large")
      for (const frame of frames) {
        const event = parseFrame(frame)
        if (event && onFrame(event)) return true
      }
    }
  } finally {
    void reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}

export function useTaskProgress(
  api: DataAgentApi,
  taskId: string,
  enabled: boolean,
  onSettled: () => void,
  workflowOwner?: string,
) {
  const storageKey = workflowOwner
    ? `dataagent:workflow-progress:${workflowOwner}:${taskId}`
    : `dataagent:progress:${taskId}`
  const [mode, setMode] = useState<StreamMode>("connecting")
  const [entries, setEntries] = useState<Progress[]>(() => workflowOwner ? loadReplay(storageKey, taskId).entries : [])
  const [hasGap, setHasGap] = useState(() => workflowOwner ? loadReplay(storageKey, taskId).hasGap : false)
  const [traceId, setTraceId] = useState<string>()

  useEffect(() => {
    if (!enabled) return
    const replay = loadReplay(storageKey, taskId)
    const seen = new Set(replay.entries.map(({ key }) => key))
    let hydrated = false
    const remember = () => {
      try {
        sessionStorage.setItem(storageKey, JSON.stringify(replay))
      } catch {
        // Keep replay for this connection if browser storage is full or disabled.
      }
    }
    let disposed = false
    let retryTimer: number | undefined
    let idleTimer: number | undefined
    let activeRequest: AbortController | undefined
    let reconnectDelay = 1500
    let settled = false

    const connect = async () => {
      const controller = new AbortController()
      activeRequest = controller
      const resetIdleTimer = () => {
        window.clearTimeout(idleTimer)
        idleTimer = window.setTimeout(() => controller.abort(), 15_000)
      }
      resetIdleTimer()
      try {
        const headers = new Headers({ Accept: "text/event-stream" })
        if (replay.cursor) headers.set("Last-Event-ID", replay.cursor)
        const response = await api.request(`/${workflowOwner ? "workflow-jobs" : "tasks"}/${taskId}/events`, {
          headers,
          signal: controller.signal,
        })
        const ended = await readFrames(
          response,
          resetIdleTimer,
          ({ event, id, payload }) => {
            if (disposed) return true
            if (!hydrated) {
              hydrated = true
              setEntries(replay.entries)
              setHasGap(replay.hasGap)
            }
            const {
              status,
              stage,
              at,
              tool,
              state,
              duration_ms,
              trace_id,
              event_key,
            } = payload
            if (event === "gap" && id === "") {
              replay.cursor = undefined
            }
            reconnectDelay = 1500
            setMode("live")
            if (trace_id === taskId) setTraceId(taskId)
            if (event === "gap") {
              replay.hasGap = true
              setHasGap(true)
              remember()
            }
            if (event === "progress") {
              const label =
                stage === "tool_completed" &&
                ["failed", "error", "denied"].includes(String(state))
                  ? "工具执行失败"
                  : workflowOwner && stage === "task_started"
                    ? "开始执行"
                    : workflowOwner && stage === "task_succeeded"
                      ? "工作流阶段完成"
                      : workflowOwner && stage === "task_failed"
                        ? "工作流阶段失败"
                        : labelFor(stageLabels, stage)
              const toolLabel = labelFor(toolLabels, tool)
              if (label) {
                const entry = {
                  key:
                    typeof event_key === "string"
                      ? event_key
                      : (id ?? `${stage}-${at}-${toolLabel}`),
                  label: toolLabel ? `${label} · ${toolLabel}` : label,
                  at: typeof at === "string" ? at : undefined,
                  duration:
                    typeof duration_ms === "number" ? duration_ms : undefined,
                }
                if (!seen.has(entry.key)) {
                  seen.add(entry.key)
                  replay.entries = [...replay.entries, entry].slice(-120)
                  setEntries(replay.entries)
                }
              }
              if (id && validProgressCursor(taskId, id)) replay.cursor = id
              if (label || id) remember()
            }
            if (!settled && (status === "succeeded" || status === "failed" || status === "cancelled")) {
              settled = true
              onSettled()
            }
            return stage === "task_succeeded" || stage === "task_failed" || stage === "task_cancelled"
          },
        )
        if (ended || settled) {
          if (!disposed) setMode("ended")
          return
        }
      } catch (error) {
        if (
          error instanceof DataAgentError &&
          [401, 403, 404, 405].includes(error.status)
        ) {
          if (!disposed) setMode("polling")
          return
        }
      } finally {
        window.clearTimeout(idleTimer)
      }
      if (disposed) return
      setMode("polling")
      retryTimer = window.setTimeout(() => void connect(), reconnectDelay)
      reconnectDelay = Math.min(reconnectDelay * 2, 12_000)
    }

    void connect()
    return () => {
      disposed = true
      activeRequest?.abort()
      window.clearTimeout(retryTimer)
      window.clearTimeout(idleTimer)
    }
  }, [api, taskId, enabled, onSettled, storageKey, workflowOwner])

  return { mode, entries, hasGap, traceId }
}
