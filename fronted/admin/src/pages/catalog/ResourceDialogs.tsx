import { toast } from "sonner"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { Feedback, MutationDialog, type Row } from "@/components/business"
import { request } from "@/api/request"
import type { ResourceSpec } from "./catalog-shared"

export function ResourceRestoreDialog({
  spec,
  restore,
  locked,
  onClose,
  onReload,
}: {
  spec: ResourceSpec
  restore: Row
  locked: boolean
  onClose: () => void
  onReload: () => void
}) {
  return (
    <MutationDialog
      title="恢复玩法"
      description={`恢复「${restore.name}」后，请核对启用状态与所属商品后再上架。历史订单快照保持原样。`}
      onClose={onClose}
      readOnly={locked}
      submitText="确认恢复"
      onSubmit={async () => {
        await request({
          url: `/${spec.resource}/${restore.id}/restore/`,
          method: "POST",
        })
        toast.success("已恢复，请核对启用状态")
        void onReload()
      }}
    />
  )
}

export function ResourceDeleteDialog({
  spec,
  remove,
  locked,
  canDelete,
  impact,
  impactLoading,
  impactError,
  onClose,
  onRetryImpact,
  onReload,
}: {
  spec: ResourceSpec
  remove: Row
  locked: boolean
  canDelete: boolean
  impact: Row | null
  impactLoading: number | null
  impactError: string
  onClose: () => void
  onRetryImpact: () => void
  onReload: () => void
}) {
  return (
    <MutationDialog
      title={`${spec.archived ? "归档" : "删除"}${spec.title}`}
      submitVariant="destructive"
      readOnly={locked || !canDelete}
      description={`确认${spec.archived ? "归档" : "删除"}「${remove.name || remove.title || `#${remove.id}`}」？${spec.archived ? "关联商品将隐藏，历史订单保留，可以在已归档列表恢复。" : "请先核对关联使用情况。"}`}
      onClose={onClose}
      disabled={!!impactError || impactLoading !== null}
      onSubmit={async () => {
        await request({
          url: `/${spec.resource}/${remove.id}/`,
          method: "DELETE",
        })
        toast.success(spec.archived ? "已归档" : "已删除")
        void onReload()
      }}
    >
      {impactLoading !== null && (
        <AdminPageSkeleton page="level-impact" />
      )}
      <Feedback
        message={impactError}
        retry={onRetryImpact}
      />
      {impact && (
        <div className="space-y-4">
          <div className="grid grid-cols-3 gap-3">
            {[
              [impact.providers, "陪玩档案"],
              [impact.services, "服务商品"],
              [impact.registrations, "注册申请"],
            ].map(([count, label]) => (
              <div
                key={label}
                className="rounded-lg border bg-muted/20 p-3 text-center"
              >
                <p className="text-xl font-semibold tabular-nums">
                  {count}
                </p>
                <p className="mt-1 text-xs text-muted-foreground">
                  {label}
                </p>
              </div>
            ))}
          </div>
          <p className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm leading-6">
            删除后将清空这些关联的等级字段。商品最低等级清空后，未设置分范围资格的商品将不再按该等级限制接单；历史订单保留原快照。
          </p>
        </div>
      )}
    </MutationDialog>
  )
}
