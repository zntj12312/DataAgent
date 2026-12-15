import { useQuery } from "@tanstack/react-query"
import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { DataAgentApi } from "./api"
import { helpClass, JsonDetails, selectClass, useWorkflowPost, workflowField, WorkflowError, WorkflowPanel } from "./WorkflowCommon"
import { activeJob, type CleaningPlan, type DataVersion, type Field, fieldIdPattern, isNumeric, type Receipt } from "./workflowApi"

export function FieldSelect({ fields, value, onChange, id, empty = "请选择字段" }: {
  fields: Field[]
  value: string
  onChange: (id: string) => void
  id?: string
  empty?: string
}) {
  return (
    <select className={selectClass} value={value} onChange={(event) => onChange(event.currentTarget.value)} data-testid={id}>
      <option value="">{empty}</option>
      {fields.map((field) => <option key={field.field_id} value={field.field_id}>{field.display_name} ({field.field_id})</option>)}
    </select>
  )
}

const operationLabels = {
  normalize: "规范化字段",
  convert_type: "转换类型",
  deduplicate: "删除重复记录",
  handle_missing: "处理缺失值",
  mark_outliers: "标记异常值",
  merge_sources: "按记录标识合并",
}
type Operation = keyof typeof operationLabels
type OperationDraft = { key: number; op: Operation; field: string; mode: string; value: string; keys: string[] }
const operationModes: Record<Operation, string[]> = {
  normalize: ["strip", "lower", "upper", "casefold", "iso_date"],
  convert_type: ["text", "integer", "decimal", "date", "month", "boolean", "datetime", "time"],
  deduplicate: ["first", "last"],
  handle_missing: ["fill", "drop"],
  mark_outliers: [],
  merge_sources: [],
}
const modeLabels: Record<string, string> = {
  strip: "去除首尾空白",
  lower: "转小写",
  upper: "转大写",
  casefold: "统一大小写",
  iso_date: "转 ISO 日期",
  first: "保留首条",
  last: "保留末条",
  fill: "填充值",
  drop: "删除含缺失的记录",
}
function defaultOp(key: number, op: Operation = "normalize"): OperationDraft {
  return { key, op, field: "", mode: operationModes[op][0] ?? "", value: "", keys: [] }
}

function requestOperation(item: OperationDraft) {
  switch (item.op) {
    case "normalize":
      return { op: item.op, field: item.field, mode: item.mode }
    case "convert_type":
      return { op: item.op, field: item.field, to: item.mode }
    case "deduplicate":
      return { op: item.op, keys: item.keys, keep: item.mode }
    case "merge_sources":
      return { op: item.op, keys: item.keys }
    case "handle_missing":
      return { op: item.op, field: item.field, strategy: item.mode, value: item.mode === "fill" ? item.value : null }
    case "mark_outliers":
      return { op: item.op, field: item.field, target: item.value.trim() }
  }
}

export function CleaningPanel({ api, scope, data, planId, busy, onPlan, onJob }: {
  api: DataAgentApi
  scope: readonly string[]
  data: DataVersion
  planId?: string
  busy: boolean
  onPlan: (plan: CleaningPlan) => void
  onJob: (receipt: Receipt) => void
}) {
  const [operations, setOperations] = useState([defaultOp(0)])
  const [nextKey, setNextKey] = useState(1)
  const [reason, setReason] = useState("")
  const [approval, setApproval] = useState(false)
  const [localError, setLocalError] = useState<string>()
  const plan = useQuery({
    queryKey: [...scope, "cleaning", planId],
    queryFn: ({ signal }) => api.json<CleaningPlan>(`/cleaning-plans/${planId}`, { signal }),
    enabled: Boolean(planId),
    refetchInterval: (query) => busy ||
      activeJob(query.state.data?.preview_job?.status) ||
      activeJob(query.state.data?.execute_job?.status) ? 1500 : false,
  })
  const preview = useWorkflowPost<Receipt>(api, (receipt) => {
    onJob(receipt)
    void plan.refetch()
  })
  function startPreview(version: CleaningPlan) {
    preview.mutate({
      path: `/cleaning-plans/${version.plan_id}/preview`,
      body: { plan_version_id: version.plan_version_id },
    })
  }
  const create = useWorkflowPost<CleaningPlan>(api, (version) => {
    setApproval(false)
    onPlan(version)
    startPreview(version)
  })
  const execute = useWorkflowPost<Receipt>(api, (receipt) => {
    onJob(receipt)
    void plan.refetch()
  })
  const active = plan.data
  const running = busy || Boolean(activeJob(active?.preview_job?.status) || activeJob(active?.execute_job?.status))
  const working = create.isPending || preview.isPending || execute.isPending || running

  function updateOp(index: number, values: Partial<OperationDraft>) {
    setOperations((items) => items.map((item, position) => position === index ? { ...item, ...values } : item))
    setLocalError(undefined)
  }
  function submit() {
    if (working) return
    if (operations.some((item) => {
      if (item.op === "deduplicate" || item.op === "merge_sources") return !item.keys.length
      return !item.field ||
        (item.op === "handle_missing" && item.mode === "fill" && !item.value) ||
        (item.op === "mark_outliers" && !fieldIdPattern.test(item.value.trim()))
    })) {
      setLocalError("请为每个清洗操作选择字段，并填写所需的值。")
      return
    }
    setLocalError(undefined)
    create.mutate({
      path: `/data-versions/${data.data_version_id}/cleaning-plans`,
      body: {
        plan_id: active?.input_data_version_id === data.data_version_id ? active.plan_id : undefined,
        reason: reason.trim(),
        operations: operations.map(requestOperation),
      },
    })
  }

  return (
    <WorkflowPanel title="清洗数据" id="workflow-cleaning">
      <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); submit() }}>
        {operations.map((item, index) => {
          const suffix = index ? `-${index}` : ""
          const keyed = item.op === "deduplicate" || item.op === "merge_sources"
          const opFields = data.schema.fields.filter((field) => {
            if (item.op === "mark_outliers") return isNumeric(field.data_type)
            if (item.op === "normalize") return ["text", "string", ...(item.mode === "iso_date" ? ["date"] : [])].includes(field.data_type)
            return true
          })
          return (
            <fieldset key={item.key} className="grid items-end gap-2 rounded-lg border bg-muted/20 p-3 sm:grid-cols-3">
              <legend className="sr-only">操作 {index + 1}</legend>
              <label className={workflowField}>操作
                <select className={selectClass} data-testid={`workflow-clean-op${suffix}`} value={item.op}
                  onChange={(event) => updateOp(index, defaultOp(item.key, event.currentTarget.value as Operation))}>
                  {Object.entries(operationLabels).map(([op, label]) => <option key={op} value={op}>{label}</option>)}
                </select>
              </label>
              {keyed ? (
                <label className={workflowField}>键字段（最多选 16 个）
                  <select className={selectClass} multiple value={item.keys} data-testid={`workflow-clean-keys${suffix}`}
                    onChange={(event) => updateOp(index, { keys: Array.from(event.currentTarget.selectedOptions, (option) => option.value) })}>
                    {data.schema.fields.map((field) => <option disabled={item.keys.length >= 16 && !item.keys.includes(field.field_id)} key={field.field_id} value={field.field_id}>{field.display_name}</option>)}
                  </select>
                </label>
              ) : (
                <label className={workflowField}>来源字段
                  <FieldSelect fields={opFields} value={item.field} onChange={(field) => updateOp(index, { field })} id={`workflow-clean-field${suffix}`} />
                </label>
              )}
              {operationModes[item.op].length > 0 && (
                <label className={workflowField}>处理方式
                  <select className={selectClass} data-testid={`workflow-clean-mode${suffix}`} value={item.mode}
                    onChange={(event) => updateOp(index, { mode: event.currentTarget.value })}>
                    {operationModes[item.op].map((mode) => <option key={mode} value={mode}>{modeLabels[mode] ?? mode}</option>)}
                  </select>
                </label>
              )}
              {((item.op === "handle_missing" && item.mode === "fill") || item.op === "mark_outliers") && (
                <label className={workflowField}>{item.op === "mark_outliers" ? "输出字段 ID" : "填充值"}
                  <Input value={item.value} maxLength={item.op === "mark_outliers" ? 64 : 4096}
                    data-testid={`workflow-clean-value${suffix}`}
                    onChange={(event) => updateOp(index, { value: event.currentTarget.value })} />
                </label>
              )}
              {operations.length > 1 && (
                <Button type="button" size="sm" variant="ghost" className="justify-self-start"
                  onClick={() => setOperations((items) => items.filter((op) => op.key !== item.key))}>移除操作</Button>
              )}
            </fieldset>
          )
        })}
        <Button type="button" variant="outline" size="sm" disabled={operations.length >= 32}
          onClick={() => { setOperations((items) => [...items, defaultOp(nextKey)]); setNextKey(nextKey + 1) }}>添加清洗操作</Button>
        <label className={workflowField}>清洗原因（选填）
          <Input value={reason} maxLength={1024} data-testid="workflow-clean-reason" onChange={(event) => setReason(event.currentTarget.value)} />
        </label>
        <WorkflowError error={localError ?? create.error ?? preview.error} />
        {!active?.published_data_version_id && (
          <Button type="submit" variant="outline" data-testid="workflow-clean-preview" disabled={working}>
            {create.isPending || preview.isPending ? "正在提交…" : "生成并预览清洗计划"}
          </Button>
        )}
      </form>
      <WorkflowError error={plan.error} retry={() => void plan.refetch()} />
      {active && (
        <div className="space-y-3 rounded-lg border p-3" data-testid="workflow-clean-plan">
          <p className="text-sm font-medium">计划 v{active.plan_version} · {active.risk_level === "high" ? "高风险" : "低风险"}</p>
          <JsonDetails title="已提交操作" value={active.operations} />
          {active.preview_job?.status === "failed" && <WorkflowError error="清洗预览失败。可以修改计划后重新预览。" />}
          {!active.preview_job && <Button type="button" size="sm" variant="outline" disabled={working}
            onClick={() => startPreview(active)}>重新提交预览</Button>}
          {active.preview && (
            <div className="space-y-2" data-testid="workflow-clean-preview-result" data-passed={String(active.preview.passed)}>
              <p className="text-sm font-medium">
                {active.preview.passed ? "预览通过独立校验" : "预览未通过独立校验，暂无法发布"}
              </p>
              <JsonDetails title="影响范围" value={active.preview.summary} />
              <JsonDetails title="原数据与预览比较" value={active.preview.comparison} />
              <JsonDetails title="质量校验" value={active.preview.quality} />
              {active.preview.passed && active.preview_fingerprint && !active.execute_job && (
                <>
                  {active.risk_level === "high" && <label className="flex items-start gap-2 text-sm">
                    <input type="checkbox" className="mt-1 accent-primary" data-testid="workflow-clean-approve"
                      checked={approval} onChange={(event) => setApproval(event.currentTarget.checked)} />确认执行高风险清洗操作
                  </label>}
                  <Button type="button" data-testid="workflow-clean-confirm"
                    disabled={working || (active.risk_level === "high" && !approval)}
                    onClick={() => execute.mutate({
                      path: `/cleaning-plans/${active.plan_id}/confirm`,
                      body: {
                        plan_version_id: active.plan_version_id,
                        input_data_version_id: active.input_data_version_id,
                        preview_fingerprint: active.preview_fingerprint,
                        approve_high_risk: approval,
                      },
                    })}>
                    {execute.isPending ? "正在提交…" : "确认并发布清洗结果"}
                  </Button>
                </>
              )}
              {active.execute_job?.status === "failed" && <WorkflowError error="清洗结果发布失败。可以调整计划后重试。" />}
              {active.published_data_version_id && <p className={helpClass}>已发布清洗后的数据版本。</p>}
              <WorkflowError error={execute.error} />
            </div>
          )}
        </div>
      )}
    </WorkflowPanel>
  )
}
