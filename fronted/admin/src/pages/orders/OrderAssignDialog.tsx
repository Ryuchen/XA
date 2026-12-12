import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import { MutationDialog, OptionPicker, type Row } from "@/components/business"

export function AssignDialog({
  order,
  onClose,
  onSaved,
}: {
  order: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [selected, setSelected] = useState<number[]>([])
  const required = Number(
    order.required_team_size ||
      order.required_provider_count ||
      (order.escort_mode === "DOUBLE" ? 2 : 1),
  )
  return (
    <MutationDialog
      title="指派陪玩"
      contentClassName="admin-order-assign-dialog sm:max-w-xl"
      description={`${order.entity_no || order.order_no} · ${order.service_name_snapshot} · 需 ${required} 名陪玩。提交时将重新核验订单状态与陪玩资格。`}
      onClose={onClose}
      submitText="确认指派"
      disabled={selected.length !== required}
      onSubmit={async () => {
        const latest = (await request<Row>({ url: `/orders/${order.id}/` })).data
        if (!latest.dispatch_assignment_allowed) {
          throw new Error("订单已变化，请刷新后核对。")
        }
        await request({
          url: `/orders/${order.id}/assign/`,
          method: "POST",
          data:
            required > 1
              ? { provider_ids: selected }
              : { provider_id: selected[0] },
        })
        toast.success("已指派")
        onSaved()
      }}
    >
      <OptionPicker
        resource="escorts"
        label="选择符合资格的陪玩"
        keyField="user"
        multiple
        value={selected}
        query={{
          service_id: order.service_item || order.service,
          provider_gender: order.provider_gender,
        }}
        onChange={(value) => setSelected(value)}
      />
      <p className="text-sm text-muted-foreground">
        已选择 {selected.length} / {required} 名
      </p>
    </MutationDialog>
  )
}
