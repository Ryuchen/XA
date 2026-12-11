import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import { Field, OptionPicker, type FormField, type Row } from "@/components/business"
import { SourcePageHeader } from "@/pages/Catalog"
import { MutationInline } from "./MutationInline"

export function ExternalPointsPage() {
  const [form, setForm] = useState<Row>({
    account_id: null,
    kind: "KOOK_ONLINE",
    day: new Date().toLocaleDateString("sv-SE"),
    online_seconds: 1,
    source_id: "",
  })
  const [reviewed, setReviewed] = useState(false)
  const [accountReady, setAccountReady] = useState(false)
  const fields: FormField[] = [
    {
      key: "kind",
      label: "来源类型",
      type: "select",
      options: [
        ["KOOK_ONLINE", "KOOK 在线"],
        ["KOOK_CHECKIN", "KOOK 签到"],
      ],
    },
    { key: "day", label: "业务日期", type: "date" },
    {
      key: "online_seconds",
      label: "在线秒数",
      type: "number",
      min: 1,
      max: 86400,
    },
    { key: "source_id", label: "唯一来源编号", required: true },
  ]

  return (
    <div className="space-y-4">
      <SourcePageHeader
        title="外部积分登记"
        description="登记真实来源的 KOOK 在线或签到积分，同一来源编号用于避免重复入账。"
      />
      <MutationInline
        title="登记外部积分"
        reviewPrefix="/admin/external-points/"
        disabled={!accountReady}
        submitDisabled={!reviewed || !form.account_id || !form.source_id.trim()}
        fields={fields}
        renderFields={(locked) => (
          <div className="grid grid-cols-2 gap-4">
            <div className="col-span-2">
              <OptionPicker
                resource="users"
                onAvailabilityChange={setAccountReady}
                endpoint="/users/"
                label="接收积分的老板账号"
                allLabel="请选择老板账号"
                value={form.account_id}
                disabled={locked}
                onChange={(value) => {
                  setForm((old) => ({ ...old, account_id: value }))
                  setReviewed(false)
                }}
              />
            </div>
            {fields.map((field) => (
              <Field
                key={field.key}
                field={field}
                disabled={locked}
                value={form[field.key]}
                onChange={(value) => {
                  setForm({ ...form, [field.key]: value })
                  setReviewed(false)
                }}
              />
            ))}
          </div>
        )}
        form={form}
        onChange={(value) => {
          setForm(value)
          setReviewed(false)
        }}
        onSubmit={async () => {
          if (!reviewed || !form.account_id || !form.source_id.trim())
            throw new Error("请核对接收账号、来源记录与唯一编号。")
          const result = await request<Row>({
            url: "/external-points/",
            method: "POST",
            data: form,
          })
          toast.success(`已登记 ${result.data.points} 积分`)
        }}
      >
        <label className="flex gap-2 text-sm">
          <input
            type="checkbox"
            className="size-[18px] shrink-0 accent-primary"
            checked={reviewed}
            onChange={(event) => setReviewed(event.target.checked)}
          />
          已核对外部来源、账号、日期和记录编号
        </label>
      </MutationInline>
    </div>
  )
}
