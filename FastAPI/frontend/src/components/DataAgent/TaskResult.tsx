import { useMutation, useQuery } from "@tanstack/react-query"
import { Download } from "lucide-react"
import { useEffect, useState } from "react"
import { Button } from "@/components/ui/button"
import {
  type ArtifactName,
  type DataAgentApi,
  errorText,
  type Result,
} from "./api"
import { ReportMarkdown } from "./ReportMarkdown"

const chartLabels = { "groups.png": "分组图", "trend.png": "趋势图" }
type Chart = keyof typeof chartLabels
const artifactNames: ArtifactName[] = [
  "report.md",
  "result.json",
  "groups.png",
  "trend.png",
]

function artifactPath(taskId: string, name: ArtifactName) {
  return name === "report.md"
    ? `/tasks/${taskId}/report`
    : `/tasks/${taskId}/artifacts/${name}`
}

function FileDownload({
  api,
  taskId,
  name,
}: {
  api: DataAgentApi
  taskId: string
  name: ArtifactName
}) {
  const download = useMutation({
    mutationFn: async () => {
      const response = await api.request(artifactPath(taskId, name))
      const file = await response.blob()
      if (!api.isCurrentSession()) return
      const url = URL.createObjectURL(file)
      const link = document.createElement("a")
      link.href = url
      link.download = name
      document.body.append(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    },
  })
  return (
    <div>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={download.isPending}
        onClick={() => download.mutate()}
      >
        <Download aria-hidden="true" /> 下载 {name}
      </Button>
      {download.isError && (
        <p role="alert" className="mt-1 text-sm text-destructive">
          {errorText(download.error)}
        </p>
      )}
    </div>
  )
}

function InlineChart({
  api,
  taskId,
  name,
  queryKey,
}: {
  api: DataAgentApi
  taskId: string
  name: Chart
  queryKey: readonly string[]
}) {
  const chart = useQuery({
    queryKey: [...queryKey, name],
    queryFn: async ({ signal }) => {
      const response = await api.request(artifactPath(taskId, name), { signal })
      if (response.headers.get("Content-Type")?.split(";")[0] !== "image/png") {
        throw new Error("Unexpected chart content type")
      }
      return response.blob()
    },
  })
  const [previewUrl, setPreviewUrl] = useState("")
  useEffect(() => {
    if (!chart.data) return
    const url = URL.createObjectURL(chart.data)
    setPreviewUrl(url)
    return () => URL.revokeObjectURL(url)
  }, [chart.data])

  if (chart.isPending)
    return (
      <p className="text-sm text-muted-foreground">
        正在加载{chartLabels[name]}…
      </p>
    )
  if (chart.isError)
    return (
      <p role="alert" className="text-sm text-destructive">
        {chartLabels[name]}加载失败。{" "}
        <Button variant="ghost" size="sm" onClick={() => void chart.refetch()}>
          重试
        </Button>
      </p>
    )
  return (
    previewUrl && (
      <figure className="overflow-hidden rounded-lg border">
        <img
          src={previewUrl}
          alt={chartLabels[name]}
          className="h-auto max-h-[480px] w-full bg-white object-contain"
        />
        <figcaption className="border-t px-3 py-2 text-sm text-muted-foreground">
          {chartLabels[name]}
        </figcaption>
      </figure>
    )
  )
}

export function TaskResult({
  api,
  taskId,
  queryKey,
}: {
  api: DataAgentApi
  taskId: string
  queryKey: readonly string[]
}) {
  const result = useQuery({
    queryKey: [...queryKey, "result"],
    queryFn: ({ signal }) =>
      api.json<Result>(`/tasks/${taskId}/result`, { signal }),
  })
  const report = useQuery({
    queryKey: [...queryKey, "report"],
    queryFn: async ({ signal }) =>
      (await api.request(artifactPath(taskId, "report.md"), { signal })).text(),
  })
  const data = result.data?.result_data
  const available = artifactNames.filter(
    (name) =>
      name === "report.md" ||
      data?.artifacts?.some((file) => file.name === name),
  )
  const charts = available.filter(
    (name): name is Chart => name === "groups.png" || name === "trend.png",
  )

  return (
    <section aria-label="分析结果" className="space-y-4 border-t pt-5">
      <h3 className="text-base font-semibold">分析结果</h3>
      {result.isPending && (
        <p role="status" className="text-sm text-muted-foreground">
          正在加载分析结果…
        </p>
      )}
      {result.isError && (
        <p role="alert" className="text-sm text-destructive">
          读取结果失败。{errorText(result.error)}{" "}
          <Button
            variant="ghost"
            size="sm"
            onClick={() => void result.refetch()}
          >
            重试
          </Button>
        </p>
      )}
      {data && (
        <>
          <p className="whitespace-pre-wrap break-words text-sm">
            {result.data?.summary}
          </p>
          <dl className="flex flex-wrap gap-3 text-sm">
            {[
              ["记录数", data.row_count],
              ["字段数", data.column_count],
              ["异常值", data.anomaly_count],
            ].map(
              ([label, value]) =>
                value !== null && (
                  <div
                    key={label}
                    className="min-w-20 rounded-lg border px-3 py-2"
                  >
                    <dt className="text-xs text-muted-foreground">{label}</dt>
                    <dd className="font-semibold tabular-nums">
                      {value.toLocaleString("zh-CN")}
                    </dd>
                  </div>
                ),
            )}
          </dl>
          {[...data.warnings, ...data.limitations].length > 0 && (
            <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
              {[...data.warnings, ...data.limitations].map((note, index) => (
                <li key={`${index}-${note}`}>{note}</li>
              ))}
            </ul>
          )}
        </>
      )}
      <div className="flex flex-wrap gap-2">
        {available.map((name) => (
          <FileDownload key={name} api={api} taskId={taskId} name={name} />
        ))}
      </div>
      {charts.map((name) => (
        <InlineChart
          key={name}
          api={api}
          taskId={taskId}
          name={name}
          queryKey={queryKey}
        />
      ))}
      <div className="space-y-2">
        <h4 className="text-sm font-medium">报告预览</h4>
        {report.isPending && (
          <p className="text-sm text-muted-foreground">
            正在加载 Markdown 报告…
          </p>
        )}
        {report.isError && (
          <p role="alert" className="text-sm text-destructive">
            读取报告失败。{errorText(report.error)}{" "}
            <Button
              variant="ghost"
              size="sm"
              onClick={() => void report.refetch()}
            >
              重试
            </Button>
          </p>
        )}
        {report.data && <ReportMarkdown markdown={report.data} />}
      </div>
    </section>
  )
}
