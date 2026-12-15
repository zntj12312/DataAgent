import { client } from "@/client/client.gen"

export type DatasetColumn = { name: string; dtype: string }
export type Page<T> = {
  data: T[]
  total: number
  offset: number
  limit: number
}
export type AnalysisType =
  | "summary"
  | "anomaly_detection"
  | "group"
  | "trend"
  | "filter"
  | "combined"
export type TaskStatus = "pending" | "running" | "succeeded" | "failed"
export type Task = {
  id: string
  title: string
  instruction: string
  analysis_type: AnalysisType
  status: TaskStatus
  error_message: string | null
  created_at: string
}
export type ArtifactName =
  | "report.md"
  | "result.json"
  | "groups.png"
  | "trend.png"
export type Result = {
  summary: string
  result_data: {
    row_count: number
    column_count: number
    anomaly_count: number | null
    columns: Array<
      DatasetColumn & { missing_count: number; nonfinite_count: number }
    >
    warnings: string[]
    limitations: string[]
    artifacts?: { name: ArtifactName }[] | null
  }
}

const statusMessage: Record<number, string> = {
  401: "登录已失效，请重新登录。",
  403: "当前账户没有访问权限。",
  404: "资源不存在或不可访问。",
  409: "资源状态已变化，请刷新后重试。",
  412: "版本已变化，请刷新后重试。",
  413: "CSV 文件超过上传大小限制。",
  415: "请选择 CSV 文件。",
  422: "请检查文件内容或分析参数。",
  428: "缺少当前版本标识，请刷新页面。",
  429: "当前操作过多，请稍后重试。",
  503: "服务暂时不可用，请稍后重试。",
}

export class DataAgentError extends Error {
  constructor(
    readonly status: number,
    detail?: string,
  ) {
    const message = statusMessage[status] ?? "请求失败，请稍后重试。"
    super(
      detail && [409, 412, 422, 428].includes(status) ? `${message} ${detail}` : message,
    )
  }
}

function readDetail(body: unknown): string | undefined {
  if (!body || typeof body !== "object" || !("detail" in body)) return
  if (typeof body.detail === "string") return body.detail
  if (Array.isArray(body.detail) && typeof body.detail[0]?.msg === "string") {
    return body.detail[0].msg
  }
}

export class DataAgentApi {
  constructor(private readonly token: string) {}

  isCurrentSession() {
    return localStorage.getItem("access_token") === this.token
  }

  async request(path: string, init: RequestInit = {}) {
    if (!this.isCurrentSession()) throw new DataAgentError(401)
    const headers = new Headers(init.headers)
    headers.set("Authorization", `Bearer ${this.token}`)
    const baseURL = String(client.getConfig().baseURL ?? "").replace(/\/$/, "")
    const response = await fetch(`${baseURL}/api/v1${path}`, {
      ...init,
      headers,
      redirect: "error",
    })
    if (!response.ok) {
      if (response.status === 401 && this.isCurrentSession()) {
        localStorage.removeItem("access_token")
        window.location.assign("/login")
      }
      const body: unknown = await response.json().catch(() => null)
      throw new DataAgentError(response.status, readDetail(body))
    }
    return response
  }

  async json<T>(path: string, init?: RequestInit): Promise<T> {
    return (await this.request(path, init)).json()
  }
}

export function errorText(error: unknown) {
  return error instanceof DataAgentError
    ? error.message
    : "无法连接服务，请稍后重试。"
}
