import { useState, type ReactNode } from "react"
import { usePageDataState } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import {
  Feedback,
  Field,
  FormSection,
  MutationDialog,
  type FormField,
  type Row,
} from "@/components/business"
import { useSourceReviewState } from "@/pages/Catalog"

export interface MutationInlineProps {
  title: string
  fields: FormField[]
  form: Row
  onChange: (form: Row) => void
  onSubmit: () => Promise<void>
  children?: ReactNode
  disabled?: boolean
  sections?: Array<{ title: string; keys: string[] }>
  renderFields?: (locked: boolean) => ReactNode
  unframed?: boolean
  submitDisabled?: boolean
  onReset?: () => void
  validate?: () => string
  confirmation?: ReactNode
  reviewPrefix?: string
}

export function MutationInline({
  title,
  fields,
  form,
  onChange,
  onSubmit,
  children,
  disabled,
  sections,
  renderFields,
  unframed = false,
  submitDisabled = false,
  onReset,
  validate,
  confirmation,
  reviewPrefix,
}: MutationInlineProps) {
  const pageState = usePageDataState()
  const review = useSourceReviewState(
    reviewPrefix || "/admin/no-inline-mutation/"
  )
  const locked = Boolean(disabled) || review.locked
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [confirming, setConfirming] = useState(false)
  const [resetting, setResetting] = useState(false)

  return (
    <section
      className={
        unframed
          ? "space-y-4"
          : "space-y-5 rounded-xl border bg-card p-6 text-sm leading-5 shadow-sm"
      }
    >
      <fieldset
        disabled={busy || locked}
        className="admin-source-editor min-w-0 space-y-5"
      >
        {renderFields
          ? renderFields(busy || locked)
          : (
              sections || [
                { title: "配置内容", keys: fields.map((field) => field.key) },
              ]
            ).map((group) => (
              <FormSection key={group.title} title={group.title}>
                <div className="grid grid-cols-2 gap-4">
                  {fields
                    .filter((field) => group.keys.includes(field.key))
                    .map((field) => (
                      <Field
                        key={field.key}
                        field={field}
                        disabled={busy || locked}
                        value={form[field.key]}
                        onChange={(value) =>
                          onChange({ ...form, [field.key]: value })
                        }
                      />
                    ))}
                </div>
              </FormSection>
            ))}
        {children}
      </fieldset>
      <Feedback message={error} />
      <div
        className={
          unframed
            ? "flex flex-wrap items-center justify-between gap-3 rounded-xl border bg-card p-4 shadow-sm"
            : "flex items-center justify-end gap-2"
        }
      >
        {unframed && (
          <p className="text-sm font-medium">
            {pageState && !pageState.hasSnapshot
              ? pageState.loading
                ? "配置读取中"
                : "配置未读取"
              : busy
                ? "正在保存配置"
                : submitDisabled
                  ? "配置已与读取快照一致"
                  : "有未保存的修改"}
          </p>
        )}
        <div className="flex gap-2">
          {onReset && (
            <Button
              variant="outline"
              disabled={busy || locked || submitDisabled}
              onClick={() => setResetting(true)}
            >
              重置
            </Button>
          )}
          <Button
            disabled={busy || locked || submitDisabled}
            onClick={() => {
              const message = validate?.() || ""
              setError(message)
              if (!message) setConfirming(true)
            }}
          >
            {title}
          </Button>
        </div>
      </div>
      {resetting && onReset && (
        <MutationDialog
          title="重置未保存的修改？"
          description="当前字段将恢复为最近一次成功读取的配置快照，不会修改已保存配置。"
          submitText="确认重置"
          submitVariant="destructive"
          onClose={() => setResetting(false)}
          onSubmit={async () => onReset()}
        />
      )}
      {confirming && (
        <MutationDialog
          title={title}
          description="核对当前修改后确认保存。"
          onClose={() => setConfirming(false)}
          readOnly={locked}
          onSubmit={async () => {
            setBusy(true)
            setError("")
            try {
              await onSubmit()
            } catch (cause: unknown) {
              const message = cause instanceof Error ? cause.message : String((cause as { message?: string })?.message ?? "")
              setError(message)
              throw cause
            } finally {
              setBusy(false)
            }
          }}
        >
          {confirmation}
        </MutationDialog>
      )}
    </section>
  )
}
