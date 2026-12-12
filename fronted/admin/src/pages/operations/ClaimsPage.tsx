import { useState } from "react"
import { useSearchParams } from "react-router"
import { request } from "@/api/request"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  Feedback,
  Field,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  Status,
  useList,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { DataValue } from "@/components/page-data-state"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  CheckCircle2,
  Clock3,
  Gift,
  ListFilter,
  PackageCheck,
} from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { enumLabel } from "@/lib/labels"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "@/pages/Catalog"
import { ClaimActionDialog, ClaimDetailDialog } from "./ClaimsDialogs"
import { rewardKinds } from "./operation-specs"

export function ClaimsPage() {
  const auth = useAdminAuth()
  const [params] = useSearchParams()
  const [query, setQuery] = useState<Row>({
    status: params.get("status") || "",
    kind: "",
    search: params.get("search") || "",
    needs_tag_review: params.get("needs_tag_review") || "",
  })
  const list = useList("club-claims", query)
  const [id, setId] = useState<number | null>(null)
  const current = useLoad(
    async () =>
      id ? (await request<Row>({ url: `/club-claims/${id}/` })).data : null,
    [id]
  )
  const [action, setAction] = useState<string | null>(null)
  const [note, setNote] = useState("")
  const [reviewed, setReviewed] = useState(false)
  const [blocked, setBlocked] = useState(false)
  useLiveReload(list.reload)
  const review = useSourceReviewState("/admin/club-claims/")
  const operationsLocked = current.loading || !!current.error || review.locked
  const claim = current.data
  const clearClaimsFilters = () =>
    setQuery({
      status: "",
      kind: "",
      search: "",
      needs_tag_review: "",
      source: "",
      account_type: "",
      tag_ready_for_review: "",
    })

  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="claims"
    >
      <div className="admin-source-page space-y-4" data-resource="club-claims">
        <SourcePageHeader
          tag="权益与履约"
          title="权益交付"
          description="核对领取人、权益规格和最新交付资料，再更新状态或审核标签。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
        </SourcePageHeader>
        <section className="grid grid-cols-4 gap-3" aria-label="交付队列摘要">
          {[
            {
              label: "本页待处理",
              count: list.rows.filter((row) => row.status === "PENDING").length,
              status: "PENDING",
              icon: Clock3,
            },
            {
              label: "本页交付中",
              count: list.rows.filter((row) => row.status === "FULFILLING")
                .length,
              status: "FULFILLING",
              icon: PackageCheck,
            },
            {
              label: "本页已完成",
              count: list.rows.filter((row) => row.status === "COMPLETED")
                .length,
              status: "COMPLETED",
              icon: CheckCircle2,
            },
            {
              label: "符合条件",
              count: list.total,
              status: "",
              icon: ListFilter,
            },
          ].map((item) => (
            <div key={item.label} className="rounded-xl border bg-card p-4">
              <div className="flex items-start justify-between gap-3">
                <div>
                  <p className="text-xs font-medium text-muted-foreground">
                    {item.label}
                  </p>
                  <p className="mt-2 text-2xl font-semibold tabular-nums">
                    <DataValue>{item.count}</DataValue>
                  </p>
                </div>
                <span className="grid size-9 place-items-center rounded-lg bg-primary/10 text-primary">
                  <item.icon className="size-4" />
                </span>
              </div>
            </div>
          ))}
        </section>
        <ReadOnlyNotice
          canEdit={auth.hasPerm("engagement:fulfill")}
          subject="权益交付"
        />
        <Feedback message={list.error} retry={list.reload} />
        <SourceDirectoryCard
          snapshotAvailable={!!list.data}
          retry={list.reload}
          title="交付队列"
          icon={PackageCheck}
          minWidth={1060}
          description={`本页 ${list.rows.length} 条`}
          loading={list.loading}
          rows={list.rows}
          error={list.error}
          filters={
            <AdminFilters
              activeCount={
                [
                  query.source,
                  query.account_type,
                  query.needs_tag_review,
                  query.tag_ready_for_review,
                ].filter(Boolean).length
              }
              primary={
                <>
                  <Field
                    field={{ key: "claim-search", label: "权益 / 账号 / 标签" }}
                    value={query.search}
                    onChange={(value) =>
                      setQuery((old) => ({ ...old, search: value }))
                    }
                  />
                  <Field
                    field={{
                      key: "claim-status",
                      label: "状态",
                      type: "select",
                      options: [
                        ["PENDING", "待处理"],
                        ["FULFILLING", "交付中"],
                        ["COMPLETED", "已完成"],
                        ["CANCELLED", "已取消"],
                      ],
                    }}
                    value={query.status}
                    onChange={(value) =>
                      setQuery((old) => ({ ...old, status: value }))
                    }
                  />
                  <Field
                    field={{
                      key: "claim-kind",
                      label: "权益类型",
                      type: "select",
                      options: rewardKinds,
                    }}
                    value={query.kind}
                    onChange={(value) =>
                      setQuery((old) => ({ ...old, kind: value }))
                    }
                  />
                </>
              }
              actions={
                <Button
                  type="button"
                  variant="ghost"
                  onClick={clearClaimsFilters}
                >
                  清除筛选
                </Button>
              }
            >
              <label className="flex h-9 items-center gap-2 text-xs">
                <input
                  type="checkbox"
                  checked={query.needs_tag_review === "1"}
                  onChange={(event) =>
                    setQuery((old) => ({
                      ...old,
                      needs_tag_review: event.target.checked ? "1" : "",
                    }))
                  }
                />
                待审核标签
              </label>
              <Field
                field={{
                  key: "claim-source",
                  label: "权益来源",
                  type: "select",
                  options: [
                    ["GIFT", "赠礼权益"],
                    ["VIP", "会员权益"],
                    ["REDEMPTION", "积分兑换"],
                    ["LOTTERY", "转盘奖品"],
                  ],
                }}
                value={query.source}
                onChange={(value) =>
                  setQuery((old) => ({ ...old, source: value }))
                }
              />
              <Field
                field={{
                  key: "claim-account-type",
                  label: "会员类型",
                  type: "select",
                  options: [
                    ["BOSS", "老板"],
                    ["PROVIDER", "陪玩"],
                  ],
                }}
                value={query.account_type}
                onChange={(value) =>
                  setQuery((old) => ({ ...old, account_type: value }))
                }
              />
              <label className="flex min-h-9 items-center gap-2 text-xs">
                <input
                  type="checkbox"
                  checked={query.tag_ready_for_review === "1"}
                  onChange={(event) =>
                    setQuery((old) => ({
                      ...old,
                      tag_ready_for_review: event.target.checked ? "1" : "",
                    }))
                  }
                />
                TAG 资料已提交待审核
              </label>
            </AdminFilters>
          }
          empty="没有匹配的交付记录"
          clearFilters={clearClaimsFilters}
          columns={[
            {
              key: "name_snapshot",
              label: "权益 / 记录",
              render: (row) => (
                <div className="flex items-start gap-3">
                  <span className="grid size-10 shrink-0 place-items-center rounded-xl border bg-primary/5 text-primary">
                    <Gift className="size-5" />
                  </span>
                  <div>
                    <p className="text-sm font-semibold">{row.name_snapshot}</p>
                    <p className="mt-1 text-[11px] text-muted-foreground">
                      交付 #{row.id}
                      {row.source_order ? ` · 订单 #${row.source_order}` : ""}
                    </p>
                  </div>
                </div>
              ),
            },
            {
              key: "account_name",
              label: "申请人",
              render: (row) => (
                <div>
                  <p className="text-sm font-medium">
                    {row.account_name || `账号 #${row.account}`}
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    {enumLabel(row.account_type)} · #{row.account}
                  </p>
                </div>
              ),
            },
            {
              key: "source",
              label: "来源 / 类型",
              render: (row) => (
                <div className="space-y-1">
                  <Badge variant="outline">{enumLabel(row.source)}</Badge>
                  <p className="text-[11px] text-muted-foreground">
                    {enumLabel(row.kind_snapshot)}
                  </p>
                </div>
              ),
            },
            {
              key: "status",
              label: "交付状态",
              align: "center",
              render: (row) => (
                <div className="space-y-1">
                  <Status value={row.status} label={row.status_label} />
                  {row.tag_revision_required && (
                    <p className="text-[11px] text-warning">TAG 待修改</p>
                  )}
                  {row.tag_revision_submitted && (
                    <p className="text-[11px] text-primary">新资料待审核</p>
                  )}
                  {row.points_returned && (
                    <p className="text-[11px] text-success">积分已退回</p>
                  )}
                </div>
              ),
            },
            {
              key: "details",
              label: "资料摘要（已脱敏）",
              render: (row) => (
                <div className="max-w-52 space-y-1 text-xs text-muted-foreground">
                  {row.details?.tag ? (
                    <p className="break-words">TAG · {row.details.tag}</p>
                  ) : row.details?.game_uid ? (
                    <p>已填写游戏 UID</p>
                  ) : row.details?.recipient ||
                    row.details?.phone ||
                    row.details?.address ? (
                    <p>已填写收件资料</p>
                  ) : (
                    <p>尚未提交交付资料</p>
                  )}
                  {row.delivery_note && <p>有后台交付备注</p>}
                </div>
              ),
            },
            {
              key: "created_at",
              label: "创建时间",
              className: "whitespace-nowrap",
              render: (row) => formatDateTime(row.created_at),
            },
            {
              key: "actions",
              label: "操作",
              align: "right",
              render: (row) => (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={list.loading || !!list.error}
                  onClick={() => setId(row.id)}
                >
                  核对处理
                </Button>
              ),
            },
          ]}
        />
        <Pagination
          snapshotAvailable={!!list.data}
          page={list.page}
          total={list.total}
          loading={list.loading}
          onChange={list.setPage}
          pageSize={list.pageSize}
          onPageSizeChange={list.setPageSize}
        />
        <ClaimDetailDialog
          id={id}
          claim={claim}
          loading={current.loading}
          error={current.error}
          operationsLocked={operationsLocked}
          canFulfill={auth.hasPerm("engagement:fulfill")}
          onClose={() => setId(null)}
          onReload={() => {
            void current.reload()
          }}
          onSelectAction={(nextAction) => {
            setAction(nextAction)
            setNote("")
            setReviewed(false)
            setBlocked(false)
          }}
        />
        {action && claim && (
          <ClaimActionDialog
            action={action}
            claim={claim}
            note={note}
            reviewed={reviewed}
            blocked={blocked}
            operationsLocked={operationsLocked}
            onNoteChange={setNote}
            onReviewedChange={setReviewed}
            onBlocked={() => setBlocked(true)}
            onClose={() => setAction(null)}
            onReloadList={() => {
              void list.reload()
            }}
            onReloadDetail={() => {
              void current.reload()
            }}
          />
        )}
      </div>
    </DataPageState>
  )
}
