import { useState } from "react"
import { toast } from "sonner"
import { request, requestId } from "@/api/request"
import { Feedback, Field, MutationDialog, type Row } from "@/components/business"
import { isUnknownNetworkOrServerError } from "./order-helpers"

export function NegotiationCaseDialog({
  order,
  onClose,
  onSaved,
}: {
  order: Row
  onClose: () => void
  onSaved: () => void
}) {
  const providers: Row[] = order.providers || []
  const active: Row[] = providers.filter((person: Row) => !person.released_at)
  const candidates = providers.length
    ? active
    : order.provider
      ? [{ provider: order.provider, provider_name: order.provider_name }]
      : []
  const valid =
    candidates.length > 0 &&
    candidates.every(
      (person) =>
        Number.isSafeInteger(Number(person.provider)) &&
        Number(person.provider) > 0,
    )
  const [selected, setSelected] = useState<number[]>([])
  const [reason, setReason] = useState("")
  const [unknown, setUnknown] = useState(false)
  const [id] = useState(() => requestId("staff-aftersale"))

  return (
    <MutationDialog
      title="登记协商售后"
      description="依据老板的咨询登记受影响陪玩与问题。此操作不代表双方同意，也不会退款；后续处理以系统提示为准。"
      onClose={onClose}
      disabled={unknown || !valid || !selected.length || reason.trim().length < 2}
      onSubmit={async () => {
        try {
          const result = await request({
            url: "/aftersales/open-negotiation/",
            method: "POST",
            data: {
              order_id: order.id,
              reason: reason.trim(),
              affected_provider_account_ids: selected,
              client_request_id: id,
            },
          })
          toast.success(result.msg || "售后申请已登记")
          onSaved()
        } catch (error: unknown) {
          if (isUnknownNetworkOrServerError(error)) setUnknown(true)
          throw error
        }
      }}
    >
      {!valid && <Feedback message="当前陪玩身份不完整，请返回订单刷新核对。" />}
      <fieldset className="space-y-2">
        <legend className="text-sm font-medium">受影响陪玩</legend>
        {candidates.map((person) => (
          <label key={person.provider} className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={selected.includes(Number(person.provider))}
              disabled={!valid}
              onChange={(event) =>
                setSelected((previous) =>
                  event.target.checked
                    ? [...previous, Number(person.provider)]
                    : previous.filter(
                        (providerId) => providerId !== Number(person.provider),
                      ),
                )
              }
            />
            {person.provider_name ||
              person.provider_name_snapshot ||
              "陪玩信息待核对"}
          </label>
        ))}
      </fieldset>
      <Field
        field={{
          key: "negotiation-reason",
          label: "老板咨询说明",
          type: "textarea",
          maxLength: 1000,
          required: true,
        }}
        value={reason}
        onChange={setReason}
      />
      {unknown && (
        <Feedback message="登记结果未确认，请关闭后刷新订单售后记录，核对后再操作。" />
      )}
    </MutationDialog>
  )
}
