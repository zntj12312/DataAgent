import { useMutation, useQuery } from "@tanstack/react-query"
import { type FormEvent, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { DataAgentApi } from "./api"
import {
  helpClass,
  JsonDetails,
  selectClass,
  useWorkflowPost,
  workflowError,
  workflowField,
  WorkflowError,
  WorkflowPanel,
} from "./WorkflowCommon"
import {
  type Candidate,
  type ExtractionPage,
  type Field,
  fieldIdPattern,
  fieldTypes,
  locationText,
  queryPath,
  type Receipt,
  type Source,
  tagged,
  uploadSource,
} from "./workflowApi"

type FieldDraft = Omit<Field, "aliases" | "unit"> & {
  key: number
  unit: string
  aliases: string
  identity: boolean
}
export type ExtractionDraft = {
  workflowId: string
  documentIds: string[]
  fields: Field[]
}
type Scoped = { api: DataAgentApi; scope: readonly string[] }

export function SourcesPanel({
  api,
  scope,
  initialIds,
  draft,
  busy,
  onSelect,
  onStart,
  onCancelEdit,
}: Scoped & {
  initialIds: string[]
  draft?: ExtractionDraft
  busy: boolean
  onSelect: (ids: string[]) => void
  onStart: (receipt: Receipt) => void
  onCancelEdit: () => void
}) {
  const input = useRef<HTMLInputElement>(null)
  const [files, setFiles] = useState<File[]>([])
  const [known, setKnown] = useState<Source[]>([])
  const [selected, setSelected] = useState(draft?.documentIds ?? initialIds)
  const [goal, setGoal] = useState("")
  const nextKey = useRef(draft?.fields.length ?? 0)
  const [fields, setFields] = useState<FieldDraft[]>(() =>
    draft?.fields.map((field, key) => ({
      ...field,
      key,
      aliases: field.aliases.join(", "),
      unit: field.unit ?? "",
      identity: false,
    })) ?? [],
  )
  const [fastPath, setFastPath] = useState(false)
  const [validation, setValidation] = useState<string>()
  const [offset, setOffset] = useState(0)
  const sources = useQuery({
    queryKey: [...scope, "sources", offset],
    queryFn: ({ signal }) => api.json<Source[]>("/source-documents?limit=100" + (offset ? "&offset=" + offset : ""), { signal }),
  })
  const byId = new Map([...(sources.data ?? []), ...known].map((source) => [source.id, source]))
  const list = [...byId.values()]
  const selectedCsv = selected.length === 1 && list.some((source) =>
    source.id === selected[0] && source.document_type === "csv",
  )
  function select(ids: string[]) {
    setSelected(ids)
    onSelect(ids)
    setValidation(undefined)
  }
  const upload = useMutation({
    mutationFn: async (batch: File[]) => {
      const registered: Source[] = []
      const failures: string[] = []
      for (const file of batch) {
        try {
          registered.push(await uploadSource(api, file))
        } catch (error) {
          failures.push(`${file.name}：${workflowError(error)}`)
        }
      }
      return { registered, failures }
    },
    onSuccess: ({ registered }) => {
      setKnown((items) => [...items, ...registered])
      select([...new Set([...selected, ...registered.map(({ id }) => id)])])
      setFiles([])
      if (input.current) input.current.value = ""
      void sources.refetch()
    },
  })
  const start = useWorkflowPost<Receipt>(api, onStart)

  function addField() {
    const key = nextKey.current++
    setFields((items) => [...items, {
      key,
      field_id: "",
      display_name: "",
      data_type: "text",
      description: "",
      semantic_definition: "",
      aliases: "",
      unit: "",
      required: true,
      identity: false,
    }])
  }
  function editField(index: number, value: Partial<FieldDraft>) {
    setFields((items) => items.map((field, position) => position === index ? { ...field, ...value } : field))
    setValidation(undefined)
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (start.isPending || upload.isPending) return
    const schema = fields.map(({ key: _key, identity: _identity, aliases, unit, ...field }) => ({
      ...field,
      field_id: field.field_id.trim(),
      display_name: field.display_name.trim(),
      description: field.description.trim(),
      semantic_definition: field.semantic_definition.trim(),
      aliases: [...new Set(aliases.split(/[,，\n]/).map((item) => item.trim()).filter(Boolean))],
      unit: unit.trim() || null,
    }))
    const ids = schema.map((field) => field.field_id)
    const names = schema.map((field) => field.display_name)
    const identity = fields.filter((field) => field.identity).map((field) => field.field_id.trim())
    if (!goal.trim() || selected.length === 0) {
      setValidation("请选择来源文件并填写提取目标。")
      return
    }
    if (schema.some((field) => !fieldIdPattern.test(field.field_id) ||
      !field.display_name || field.display_name.includes("\u0000") ||
      !field.semantic_definition || field.aliases.length > 32 ||
      field.aliases.some((alias) => alias.length > 255))) {
      setValidation("请检查字段 ID、显示名称、业务定义和别名。字段 ID 须以英文字母开头，别名最多 32 个。")
      return
    }
    if (new Set(ids).size !== ids.length || new Set(names).size !== names.length || identity.length > 16) {
      setValidation("字段 ID 和显示名称需各自唯一，最多选择 16 个记录标识字段。")
      return
    }
    setValidation(undefined)
    start.mutate({
      path: "/workflows",
      body: {
        workflow_id: draft?.workflowId,
        goal: goal.trim(),
        document_ids: selected.length <= 24 ? selected : Array.from(
          { length: Math.ceil(selected.length / 24) }, (_, page) => selected.slice(page * 24, (page + 1) * 24),
        ),
        target_schema: schema.length ? { fields: schema } : null,
        identity_fields: identity,
        csv_fast_path: selectedCsv && schema.length && fastPath ? true : undefined,
      },
    })
  }

  return (
    <WorkflowPanel title={draft ? "调整字段并重新提取" : "登记来源与提取字段"} id="workflow-sources">
      <div className="space-y-2">
        <label className={workflowField}>
          来源文件
          <Input ref={input} type="file" multiple accept=".csv,.xlsx,.docx,.pdf,.png,.jpg,.jpeg"
            data-testid="workflow-source-files"
            onChange={(event) => {
              setFiles(Array.from(event.currentTarget.files ?? []))
              upload.reset()
            }}
            disabled={upload.isPending} />
        </label>
        <p className={helpClass}>支持 CSV、XLSX、DOCX、PDF、PNG 和 JPEG，多份资料每 24 份自动分批处理，总大小仍受限制。</p>
        <Button type="button" size="sm" variant="outline" data-testid="workflow-upload-sources"
          disabled={!files.length || upload.isPending}
          onClick={() => upload.mutate(files)}>
          {upload.isPending ? "正在上传…" : "上传来源文件"}
        </Button>
        {upload.data?.failures.map((failure) => <WorkflowError key={failure} error={failure} />)}
      </div>
      <form className="space-y-4" onSubmit={submit}>
        {sources.isError && <WorkflowError
          error={sources.error instanceof Error && "status" in sources.error && sources.error.status === 404
            ? "当前服务未开放资料工作流。"
            : sources.error}
          retry={() => void sources.refetch()}
        />}
        {sources.isPending && <p className={helpClass} role="status">正在读取来源文件…</p>}
        {selected.some((id) => !byId.has(id)) && !sources.isPending && (
          <p className={helpClass}>已选择的资料中有部分未显示。可加载更早的资料查看，或
            <button type="button" className="underline" onClick={() => select([])}>清空选择</button>。
          </p>
        )}
        {list.length > 0 && (
          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">本次使用的资料（{selected.length} 份）</legend>
            <div className="max-h-52 divide-y overflow-auto rounded-md border">
              {list.map((source) => (
                <label key={source.id} className="flex items-start gap-2 px-3 py-2 text-sm">
                  <input type="checkbox" className="mt-1 accent-primary"
                    data-testid={`workflow-source-${source.id}`} checked={selected.includes(source.id)}
                    disabled={upload.isPending}
                    onChange={(event) => select(event.currentTarget.checked
                      ? [...selected, source.id]
                      : selected.filter((id) => id !== source.id))} />
                  <span className="min-w-0 wrap-anywhere">{source.file_name}
                    <small className="ml-2 text-muted-foreground">{source.document_type.toUpperCase()} · {Math.max(1, Math.ceil(source.size_bytes / 1024))} KB</small>
                  </span>
                </label>
              ))}
            </div>
            {sources.data?.length === 100 && offset < 10000 && (
              <Button type="button" variant="outline" disabled={sources.isFetching} onClick={() => {
                setKnown(list)
                setOffset((value) => value + 100)
              }}>加载更早的资料</Button>
            )}
          </fieldset>
        )}
        <label className={workflowField}>
          提取目标
          <textarea className={selectClass} rows={2} maxLength={2000} data-testid="workflow-goal"
            value={goal} onChange={(event) => setGoal(event.currentTarget.value)}
            placeholder="例如，按月份和地区提取实际销售额，合并同一月份和地区的记录。" />
        </label>
        <fieldset className="space-y-3">
          <legend className="text-sm font-medium">目标字段</legend>
          {!fields.length && <p className={helpClass}>留空时，系统会保存原表和文档原文，供分析时按需读取。指定字段后，将按你的要求提取并请你核实。</p>}
          {fields.map((field, index) => (
            <div key={field.key} className="space-y-2 rounded-lg border bg-muted/20 p-3">
              <div className="grid gap-2 sm:grid-cols-3">
                <label className={workflowField}>字段 ID
                  <Input data-testid={`workflow-field-id-${index}`} value={field.field_id} maxLength={64}
                    onChange={(event) => editField(index, { field_id: event.currentTarget.value })} />
                </label>
                <label className={workflowField}>显示名称
                  <Input data-testid={`workflow-field-name-${index}`} value={field.display_name} maxLength={255}
                    onChange={(event) => editField(index, { display_name: event.currentTarget.value })} />
                </label>
                <label className={workflowField}>类型
                  <select className={selectClass} data-testid={`workflow-field-type-${index}`} value={field.data_type}
                    onChange={(event) => editField(index, { data_type: event.currentTarget.value as Field["data_type"] })}>
                    {fieldTypes.map((type) => <option key={type}>{type}</option>)}
                  </select>
                </label>
              </div>
              <label className={workflowField}>业务定义
                <Input data-testid={`workflow-field-definition-${index}`} value={field.semantic_definition} maxLength={1024}
                  onChange={(event) => editField(index, { semantic_definition: event.currentTarget.value })} />
              </label>
              <div className="grid gap-2 sm:grid-cols-[1fr_1fr_9rem]">
                <label className={workflowField}>说明（选填）
                  <Input data-testid={`workflow-field-description-${index}`} value={field.description} maxLength={1024}
                    onChange={(event) => editField(index, { description: event.currentTarget.value })} />
                </label>
                <label className={workflowField}>来源列别名（逗号分隔）
                  <Input data-testid={`workflow-field-aliases-${index}`} value={field.aliases}
                    onChange={(event) => editField(index, { aliases: event.currentTarget.value })} />
                </label>
                <label className={workflowField}>单位（选填）
                  <Input data-testid={`workflow-field-unit-${index}`} value={field.unit} maxLength={32}
                    onChange={(event) => editField(index, { unit: event.currentTarget.value })} />
                </label>
              </div>
              <div className="flex flex-wrap items-center gap-3 text-sm">
                <label className="flex items-center gap-1.5">
                  <input type="checkbox" className="accent-primary" checked={field.required}
                    data-testid={`workflow-field-required-${index}`}
                    onChange={(event) => editField(index, { required: event.currentTarget.checked })} />必填
                </label>
                <label className="flex items-center gap-1.5">
                  <input type="checkbox" className="accent-primary" checked={field.identity}
                    data-testid={`workflow-field-identity-${index}`}
                    onChange={(event) => editField(index, { identity: event.currentTarget.checked })} />记录标识
                </label>
                <Button type="button" size="sm" variant="ghost" onClick={() => setFields((items) => items.filter((item) => item.key !== field.key))}>
                  移除字段
                </Button>
              </div>
            </div>
          ))}
          <Button type="button" size="sm" variant="outline" data-testid="workflow-add-field"
            disabled={fields.length >= 128} onClick={addField}>添加字段</Button>
        </fieldset>
        {selectedCsv && (
          <label className="flex items-start gap-2 text-sm">
            <input type="checkbox" className="mt-1 accent-primary" data-testid="workflow-csv-fast-path"
              checked={Boolean(fields.length && fastPath)} disabled={!fields.length}
              onChange={(event) => setFastPath(event.currentTarget.checked)} />
            <span>按 CSV 表头直接匹配字段
              <span className={`block ${helpClass}`}>指定字段及列名后使用，可跳过模型提取。</span>
            </span>
          </label>
        )}
        <WorkflowError error={validation ?? start.error} />
        <div className="flex flex-wrap gap-2">
          <Button type="submit" data-testid="workflow-start-extraction"
            disabled={start.isPending || upload.isPending || (Boolean(draft) && busy) || !selected.length}>
            {start.isPending ? "正在提交…" : draft ? "重新提取" : "开始提取"}
          </Button>
          {draft && <Button type="button" variant="outline" onClick={onCancelEdit}>取消修改</Button>}
        </div>
      </form>
    </WorkflowPanel>
  )
}

function CandidateLine({ candidate, source }: { candidate: Candidate; source: string }) {
  const value = candidate.normalized_value ?? candidate.extracted_value
  return (
    <div className="min-w-0 space-y-1">
      <div className="wrap-anywhere">
        <span className="font-medium">{value ?? "缺失"}</span>{candidate.unit && ` ${candidate.unit}`}
        {candidate.review_status === "needs_review" && <span className="ml-2 text-xs text-amber-700 dark:text-amber-300">需复核</span>}
      </div>
      <div className="wrap-anywhere text-xs text-muted-foreground" data-testid={`workflow-source-location-${candidate.id}`}>
        {source} · {locationText(candidate.source_location)}
      </div>
      {candidate.evidence_text && <details className={helpClass}>
        <summary className="cursor-pointer">来源摘录</summary>
        <p className="mt-1 max-h-32 overflow-auto whitespace-pre-wrap wrap-anywhere">{candidate.evidence_text}</p>
      </details>}
    </div>
  )
}

export function ExtractionReview({
  api,
  scope,
  workflowId,
  extractionId,
  versionId,
  busy,
  onJob,
  onEdit,
  factIds,
  onFact,
}: Scoped & {
  workflowId: string
  extractionId: string
  versionId: string
  busy: boolean
  onJob: (receipt: Receipt) => void
  onEdit: (draft: ExtractionDraft) => void
  factIds: string[]
  onFact: (id: string, selected: boolean) => void
}) {
  type Record = ExtractionPage["records"][number]
  const [cursors, setCursors] = useState<(string | null)[]>([null])
  const [pageIndex, setPageIndex] = useState(0)
  const [recordPages, setRecordPages] = useState<{ records: Record[]; complete: boolean }[]>([])
  const [resolutions, setResolutions] = useState<{ [group: string]: string }>({})
  const [excluded, setExcluded] = useState<string[]>([])
  const [acceptFailed, setAcceptFailed] = useState(false)
  const page = useQuery({
    queryKey: [...scope, "extraction", extractionId, versionId, cursors[pageIndex]],
    queryFn: ({ signal }) => tagged<ExtractionPage>(api,
      queryPath(`/extractions/${extractionId}/records`, { version_id: versionId, cursor: cursors[pageIndex] }), { signal }),
    refetchInterval: busy ? 2500 : false,
  })
  const confirm = useWorkflowPost<Receipt>(api, (receipt) => {
    onJob(receipt)
    void page.refetch()
  })
  const value = page.data?.value
  const review = value?.review
  const sourceNames = new Map(value?.sources.map((source) => [source.document_id, source.file_name]))
  const fieldNames = new Map(value?.schema?.fields.map((field) => [field.field_id, field.display_name]))
  const fetched = [...recordPages]
  if (value) fetched[pageIndex] = { records: value.records, complete: !value.next_cursor }
  const reviewedAll = fetched.some((item) => item.complete)
  const retained = fetched.flatMap((item) => item.records).filter((record) => !excluded.includes(record.logical_record_id))
  const retainedGroups = new Set(retained.flatMap((record) =>
    record.field_values.flatMap((item) => item.conflict_group_id ? [item.conflict_group_id] : []),
  ))
  const unresolved = [...retainedGroups].filter((id) => !resolutions[id]).length
  const ready = value?.status === "ready"
  const failed = value?.sources.some((source) => source.status !== "ok")
  const etag = page.data?.etag

  function goTo(index: number, next?: string) {
    setRecordPages(fetched)
    if (next && index === cursors.length) setCursors((current) => [...current, next])
    setPageIndex(index)
  }
  return (
    <WorkflowPanel title="审阅提取记录" id="workflow-extraction-review">
      {page.isPending && <p className={helpClass} role="status">正在读取提取记录…</p>}
      <WorkflowError error={page.error} retry={() => void page.refetch()} />
      {value && (
        <>
          <ul className="space-y-1">
            {value.sources.map((source) => (
              <li key={source.document_id} className="wrap-anywhere text-sm">
                {source.file_name} <span className={helpClass}>· {source.status === "ok" ? "已解析" : source.status ?? "等待解析"}</span>
                {source.warnings?.length > 0 && <p className={helpClass}>{source.warnings.join(" · ")}</p>}
              </li>
            ))}
          </ul>
          {review && <div data-testid="workflow-source-review" className="space-y-3 text-sm wrap-anywhere">
            {review.blockers.length > 0 && <p role="alert" className="text-destructive">暂不能发布。{review.blockers.join("、")}</p>}
            {review.profile === "archive" ? <JsonDetails title="历史确认记录" value={review.archive} /> : <>
              {review.profile === "source-bundle-v2" ? <>
                <p className="font-medium">{review.tables?.length ?? 0} 张表 · {review.section_count ?? 0} 段原文</p>
                <p className={helpClass}>各表独立保存。分析时按需选择统计对象、口径和关联条件。</p>
              </> : <>
              <p className="font-medium">主表 {review.primary} · {review.row_count.toLocaleString("zh-CN")} 行 · {review.relations?.length ?? 0} 项关联 · {review.source_statements?.length ?? 0} 条来源证据</p>
              <p className={helpClass}>{review.mode === "offline" ? "离线演示仅展示原文和候选键，未进行模型语义判断。" : "请核实 Agent 对资料的理解。"}各表保留原始行，未自动合并或删除数据。</p>
              </>}
              {review.tables?.map(t => <details key={t.view}>
                <summary className="cursor-pointer">{t.view} · {t.document_id ? sourceNames.get(t.document_id) : "原文段落"} {t.location.sheet} · {t.rows} 行</summary>
                <p>{t.grain}</p>
                {Object.entries(t.fields).map(([key, label]) => <span className="mr-3 inline-block text-muted-foreground" key={key}>{key} · {label || "无表头"}</span>)}
              </details>)}
              <div className="space-y-2">
                {review.relations?.map((link,i) => <div key={i} className="rounded border px-3 py-2">
                  <strong>{link.left_on.join(" + ")} → {link.right_on.join(" + ")} · {link.cardinality}</strong>
                  <p>{link.reason}</p>
                  <p className={helpClass}>匹配行号示例（左表 → 右表） {link.examples.map(([a,b]) => a + " → " + b).join("、")}</p>
                  <p className={helpClass}>{link.mode === "exact" ? "原值匹配" : "按 Agent 提出的条件匹配，请核实依据"} · {link.matched_pairs} 对 · 左表覆盖 {(link.coverage*100).toFixed(1)}% · 左右表未匹配 {link.orphan_left} / {link.orphan_right} 行 · 单行最多匹配 {link.fanout} 行</p>
                </div>)}
              </div>
              {review.profile !== "source-bundle-v2" && <details><summary className="cursor-pointer">业务规则与原文</summary>
                {review.source_statements?.map((item,i) => <div key={item.id + i} className="border-b py-2">
                  <strong>{{active:"拟生效",historical:"历史",rejected:"已驳回",uncertain:"待确认",evidence:"原文"}[item.approval]} · {item.meaning}</strong>
                  <p className={helpClass}>{sourceNames.get(item.document_id)} · {locationText(item.location)}</p>
                  <p className="whitespace-pre-wrap">{item.quote}</p>
                </div>)}
              </details>}
              {value.status !== "confirmed" && <Button type="button" size="sm" variant="outline" disabled={busy || confirm.isPending}
                onClick={() => onEdit({workflowId, documentIds:value.sources.map(s=>s.document_id), fields:[]})}>调整资料或要求并重新提取</Button>}
            </>}
          </div>}
          {!review && value.schema?.fields && (
            <div className="flex flex-wrap items-center gap-2">
              {value.schema.fields.map((field) => <span className="rounded bg-muted px-2 py-1 text-xs" key={field.field_id}>{field.display_name} · {field.data_type}</span>)}
              <Button type="button" size="sm" variant="ghost" disabled={busy || confirm.isPending}
                data-testid="workflow-edit-extraction-schema"
                onClick={() => onEdit({ workflowId, documentIds: value.sources.map((source) => source.document_id), fields: value.schema.fields })}>
                编辑字段并重新提取
              </Button>
            </div>
          )}
          {!review && !value.records.length && <p className={helpClass}>此版本暂无提取记录。</p>}
          <ol className="space-y-2">
            {value.records.map((record) => {
              const byField = new Map<string, Candidate[]>()
              for (const candidate of record.field_values) {
                const candidates = byField.get(candidate.field_id) ?? []
                byField.set(candidate.field_id, [...candidates, candidate])
              }
              const discard = excluded.includes(record.logical_record_id)
              return (
                <li key={record.logical_record_id} className="space-y-2 rounded-lg border p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                    <h3 className="font-medium">记录 {record.record_order}</h3>
                    {ready && <label className="flex items-center gap-2"><input type="checkbox" className="accent-primary"
                      checked={!discard} onChange={(event) => {
                        const keep = event.currentTarget.checked
                        setExcluded((current) => keep ? current.filter((id) => id !== record.logical_record_id) : [...current, record.logical_record_id])
                      }} />保留本条记录</label>}
                  </div>
                  <dl className="grid gap-2 sm:grid-cols-2">
                    {[...byField].map(([fieldId, candidates]) => {
                      const group = candidates.find((candidate) => candidate.conflict_group_id)?.conflict_group_id
                      return (
                        <div key={fieldId} className="min-w-0 space-y-1.5 rounded bg-muted/35 px-2.5 py-2 text-sm">
                          <dt className="wrap-anywhere text-xs font-medium text-muted-foreground">{fieldNames.get(fieldId) ?? fieldId}</dt>
                          <dd className="space-y-2 divide-y">
                            {candidates.map((candidate) => (
                              <div key={candidate.id} className="space-y-1 py-1">
                                <CandidateLine candidate={candidate} source={sourceNames.get(candidate.document_id) ?? candidate.document_id} />
                                {value.status === "confirmed" && (
                                  <label className="flex items-center gap-2 text-xs">
                                    <input type="checkbox" className="accent-primary" data-testid={`workflow-fact-${candidate.id}`}
                                      checked={factIds.includes(candidate.id)}
                                      disabled={factIds.length >= 64 && !factIds.includes(candidate.id)}
                                      onChange={(event) => onFact(candidate.id, event.currentTarget.checked)} />引用为来源证据
                                  </label>
                                )}
                              </div>
                            ))}
                          </dd>
                          {group && ready && !discard && (
                            <label className={workflowField}>冲突：选择保留值
                              <select className={selectClass} data-testid={`workflow-conflict-${group}`}
                                value={resolutions[group] ?? ""}
                                onChange={(event) => {
                                  const id = event.currentTarget.value
                                  setResolutions((current) => ({ ...current, [group]: id }))
                                }}>
                                <option value="">请选择有来源依据的值</option>
                                {candidates.filter((candidate) => candidate.conflict_group_id === group).map((candidate) => (
                                  <option key={candidate.id} value={candidate.id}>
                                    {candidate.normalized_value ?? candidate.extracted_value ?? "缺失"} · {sourceNames.get(candidate.document_id)}
                                  </option>
                                ))}
                              </select>
                            </label>
                          )}
                        </div>
                      )
                    })}
                  </dl>
                </li>
              )
            })}
          </ol>
          {(pageIndex > 0 || value.next_cursor) &&
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <Button type="button" variant="outline" size="sm" disabled={!pageIndex} onClick={() => goTo(pageIndex - 1)}>上一页</Button>
              <span>第 {pageIndex + 1} 页</span>
              <Button type="button" variant="outline" size="sm" disabled={!value.next_cursor}
                onClick={() => goTo(pageIndex + 1, value.next_cursor ?? undefined)}>下一页</Button>
            </div>}
          {confirm.isError && <WorkflowError error={confirm.error} retry={() => void page.refetch()} />}
          {ready && review?.profile !== "source-bundle-v2" && (
            <div className="space-y-2">
              {!review && failed && <label className="flex items-start gap-2 text-sm">
                <input type="checkbox" className="mt-1 accent-primary" checked={acceptFailed}
                  data-testid="workflow-accept-failed-sources" onChange={(event) => setAcceptFailed(event.currentTarget.checked)} />
                确认跳过解析失败的资料，仅发布其余来源。
              </label>}
              {!etag && <WorkflowError error="未收到提取版本标识，请刷新记录后再确认。" />}
              {unresolved > 0 && <p className={helpClass}>已查看的记录中还有 {unresolved} 组冲突待选择。</p>}
              {excluded.length > 0 && !reviewedAll && <p className={helpClass}>排除记录前，请浏览完所有页以确认保留范围。</p>}
              <Button type="button" data-testid="workflow-confirm-extraction"
                disabled={busy || !etag || Boolean(failed && !acceptFailed) || unresolved > 0 || confirm.isPending ||
                  (review ? Boolean(review.blockers.length || !value.review_sha256 || !review.row_count) : !retained.length) || (excluded.length > 0 && !reviewedAll)}
                onClick={() => {
                  if (!etag) return
                  confirm.mutate({
                    path: `/extractions/${extractionId}/confirm`,
                    etag,
                    body: {
                      version_id: versionId,
                      review_sha256: value.review_sha256,
                      accepted_record_ids: excluded.length ? retained.map((record) => record.logical_record_id) : null,
                      accept_failed_sources: acceptFailed,
                      resolutions: Object.fromEntries(Object.entries(resolutions).filter(([group, id]) => id && retainedGroups.has(group))),
                    },
                  })
                }}>
                {confirm.isPending ? "正在提交…" : "确认提取并发布数据"}
              </Button>
            </div>
          )}
          {value.status === "confirmed" && <p className={helpClass}>{review?.profile === "source-bundle-v2" ? "原始资料已通过完整性检查。" : "此提取版本已确认。"}</p>}
        </>
      )}
    </WorkflowPanel>
  )
}
