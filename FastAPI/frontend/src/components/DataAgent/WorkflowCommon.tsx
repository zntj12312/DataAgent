import { useMutation } from "@tanstack/react-query"
import { type ReactNode, useRef } from "react"
import { Button } from "@/components/ui/button"
import { type DataAgentApi, DataAgentError, errorText } from "./api"
import { post } from "./workflowApi"

export const workflowPanel =
  "min-w-0 space-y-4 rounded-xl border bg-card px-4 py-5 shadow-sm sm:px-5"
export const workflowField = "grid min-w-0 gap-1.5 text-sm font-medium"
export const selectClass = "min-h-9 w-full min-w-0 rounded-md border border-input bg-card px-2.5 py-1.5 text-sm focus-visible:outline-ring"
export const helpClass = "text-xs leading-relaxed text-muted-foreground"

export function workflowError(error: unknown) {
  if (typeof error === "string") return error
  if (error instanceof DataAgentError) {
    const details: Record<number, string> = {
      413: "文件超过上传大小限制。",
      415: "文件类型不受支持，或文件内容与扩展名不符。",
    }
    if (details[error.status]) return details[error.status]
  }
  return errorText(error)
}

export function WorkflowError({ error, retry }: { error: unknown; retry?: () => void }) {
  if (!error) return null
  return (
    <div role="alert" className="rounded-md border border-destructive/35 px-3 py-2 text-sm text-destructive">
      {workflowError(error)}
      {retry && <Button type="button" variant="ghost" size="sm" onClick={retry}>重试</Button>}
    </div>
  )
}

export function WorkflowPanel({ title, description, children, id }: {
  title: string
  description?: string
  children?: ReactNode
  id?: string
}) {
  return (
    <section aria-label={title} className={workflowPanel} data-testid={id}>
      <div className="space-y-1">
        <h2 className="text-base font-semibold">{title}</h2>
        {description && <p className={helpClass}>{description}</p>}
      </div>
      {children}
    </section>
  )
}

export function JsonDetails({ title, value }: { title: string; value: unknown }) {
  if (value == null) return null
  return (
    <details className="rounded-md border px-3 py-2 text-sm">
      <summary className="cursor-pointer font-medium">{title}</summary>
      <pre className="mt-2 max-h-72 overflow-auto rounded bg-muted/50 p-2 whitespace-pre-wrap wrap-anywhere text-xs">{JSON.stringify(value, null, 2)}</pre>
    </details>
  )
}

export function displayValue(value: unknown) {
  return value == null
    ? "—"
    : typeof value === "object" ? JSON.stringify(value) : String(value)
}

export function useWorkflowPost<T>(
  api: DataAgentApi,
  onSuccess: (data: T) => void,
) {
  const attempted = useRef<{ fingerprint: string; key: string } | null>(null)
  return useMutation({
    mutationFn: ({ path, body, etag, idempotent = true }: {
      path: string
      body?: unknown
      etag?: string
      idempotent?: boolean
    }) => {
      const fingerprint = JSON.stringify([path, body, etag])
      if (attempted.current?.fingerprint !== fingerprint) {
        attempted.current = { fingerprint, key: crypto.randomUUID() }
      }
      return api.json<T>(
        path,
        post(body, { key: idempotent ? attempted.current.key : undefined, etag }),
      )
    },
    onSuccess: (data) => {
      attempted.current = null
      onSuccess(data)
    },
  })
}
