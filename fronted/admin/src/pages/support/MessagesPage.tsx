import { useState } from "react"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  Pagination,
  RefreshButton,
  Status,
  useList,
  useLiveReload,
  type Row,
} from "@/components/business"
import ManualPushCenter from "@/components/ManualPushCenter"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { SupportHeader } from "./SupportHeader"

export function MessagesPage() {
  const auth = useAdminAuth()
  const [query, setQuery] = useState<Row>({ type: "" })
  const list = useList("messages", query)
  const [detail, setDetail] = useState<Row | null>(null)
  useLiveReload(list.reload)
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="messages"
    >
      {
        <div className="space-y-4">
          <SupportHeader
            title="站内消息"
            description="核对通知记录、群发批次与逐人处理结果；站内创建不等于外部渠道送达。"
          >
            <RefreshButton loading={list.loading} reload={list.reload} />
          </SupportHeader>
          <Feedback message={list.error} retry={list.reload} />
          <DataTable snapshotAvailable={!!list.data}
            toolbar={
              <AdminFilters primary={
                <Field
                  field={{
                    key: "message-type",
                    label: "消息类型",
                    type: "select",
                    options: [
                      ["SYSTEM", "系统通知"],
                      ["ORDER", "订单消息"],
                      ["SUPPORT", "客服消息"],
                      ["PROMOTION", "活动通知"],
                    ],
                  }}
                  value={query.type}
                  onChange={(value) => setQuery((old) => ({ ...old, type: value }))}
                />
              } />
            }
            rows={list.rows}
            error={list.error}
            retry={list.reload}
            loading={list.loading}
            columns={[
              {
                key: "title",
                label: "标题",
                render: (row) => (
                  <button
                    className="text-primary hover:underline"
                    onClick={() => setDetail(row)}
                  >
                    {row.title}
                  </button>
                ),
              },
              {
                key: "recipient_name",
                label: "接收人",
                render: (row) => (
                  <>
                    <p>{row.recipient_name}</p>
                    <p className="text-xs text-muted-foreground">
                      {row.recipient_no} · {row.recipient_username}
                    </p>
                  </>
                ),
              },
              { key: "type_display", label: "类型" },
              { key: "preview", label: "摘要" },
              {
                key: "is_read",
                label: "阅读状态",
                render: (row) => <Status value={row.is_read == null ? undefined : row.is_read ? "READ" : "UNREAD_MESSAGE"} label={row.is_read == null ? undefined : row.is_read ? "已读" : "未读"} tone={row.is_read ? "muted" : "primary"} />,
              },
              {
                key: "created_at",
                label: "发送时间",
                render: (row) => formatDateTime(row.created_at),
              },
            ]}
          />
          <Pagination snapshotAvailable={!!list.data}
            page={list.page}
            total={list.total}
            loading={list.loading}
            onChange={list.setPage}
            pageSize={list.pageSize}
            onPageSizeChange={list.setPageSize}
          />
          <Dialog
            open={!!detail}
            onOpenChange={(value) => {
              if (!value) setDetail(null)
            }}
          >
            <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-2xl">
              <DialogHeader>
                <DialogTitle>{detail?.title}</DialogTitle>
                <DialogDescription>
                  {detail?.recipient_name} ·{" "}
                  {formatDateTime(detail?.created_at)}
                </DialogDescription>
              </DialogHeader>
              <p className="text-sm leading-6">{detail?.preview}</p>
              {detail?.detail && (
                <p className="text-sm leading-7 whitespace-pre-wrap">
                  {detail.detail}
                </p>
              )}
            </DialogContent>
          </Dialog>
          <ManualPushCenter canPush={auth.hasPerm("message:push")} onMessagesChanged={list.reload} />
        </div>
      }
    </DataPageState>
  )
}
