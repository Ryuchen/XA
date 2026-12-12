import { useState } from "react"
import { request, type PageResult } from "@/api/request"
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
  useLoad,
  type Row,
} from "@/components/business"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { CheckCircle2, Gift, Sparkles } from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "@/pages/Catalog"
import { LotteryEditorDialog } from "./LotteryEditorDialog"

function CampaignRuleCards({ campaign }: { campaign: Row }) {
  const prizes: Row[] = campaign.prizes || []
  const total = prizes.reduce(
    (sum, prize) => sum + Number(prize.probability || 0),
    0
  )
  const pity: Row = campaign.pity || {}
  const guarantee: Row = campaign.ten_guarantee || {}
  return (
    <section className="grid items-start gap-4 xl:grid-cols-[minmax(0,1.4fr)_minmax(340px,1fr)]">
      <article className="overflow-hidden rounded-xl border border-primary/20 bg-card shadow-sm">
        <header className="flex items-start justify-between gap-3 p-6 pb-4">
          <div>
            <h2 className="text-base font-semibold">
              活动快照 · {campaign.name}
            </h2>
            <p className="mt-2 text-xs text-muted-foreground">
              #{campaign.id} · 配置版本 v{campaign.version} ·{" "}
              {formatDateTime(campaign.starts_at)} 至{" "}
              {formatDateTime(campaign.ends_at)}
            </p>
          </div>
          <Gift className="size-5 shrink-0 text-primary" />
        </header>
        <div className="grid gap-4 border-t p-6 pt-4 sm:grid-cols-[minmax(0,1fr)_220px]">
          <div>
            <div className="flex items-end justify-between gap-3">
              <div>
                <p className="text-[11px] text-muted-foreground">
                  基础概率合计
                </p>
                <p className="mt-1 text-2xl font-semibold tabular-nums">
                  {(total / 100).toFixed(2)}%
                </p>
              </div>
              <p className="text-xs text-muted-foreground">
                单抽{" "}
                <strong className="text-foreground">
                  {campaign.point_cost}
                </strong>{" "}
                积分 · 十连{" "}
                <strong className="text-foreground">
                  {campaign.ten_draw_cost ?? "—"}
                </strong>{" "}
                积分
              </p>
            </div>
            <div
              className="mt-4 flex h-2.5 overflow-hidden rounded-full bg-muted"
              aria-label="基础奖池概率分布"
            >
              {prizes.map((prize, index) => (
                <span
                  key={prize.id}
                  style={{ width: `${Number(prize.probability || 0) / 100}%` }}
                  className={`h-full border-r border-background/60 last:border-0 ${["bg-chart-1", "bg-chart-2", "bg-chart-3", "bg-chart-4", "bg-chart-5"][index % 5]}`}
                />
              ))}
            </div>
            <div className="mt-3 grid gap-2 sm:grid-cols-2">
              {prizes.map((prize) => (
                <div
                  key={prize.id}
                  className="flex items-start justify-between gap-2 text-[11px]"
                >
                  <span className="min-w-0 break-words text-muted-foreground">
                    {prize.name}
                  </span>
                  <span className="shrink-0 font-medium tabular-nums">
                    {(Number(prize.probability || 0) / 100).toFixed(2)}%
                  </span>
                </div>
              ))}
            </div>
          </div>
          <div className="rounded-lg border bg-muted/20 p-4">
            <p className="flex items-center gap-2 text-xs font-semibold">
              <Gift className="size-4 text-warning" />
              体验单保底规则
            </p>
            {pity.enabled ? (
              <>
                <p className="mt-3 text-2xl font-semibold tabular-nums">
                  {pity.limit}
                  <span className="ml-1 text-xs font-normal text-muted-foreground">
                    抽
                  </span>
                </p>
                <p className="mt-2 text-xs leading-6 text-muted-foreground">
                  {pity.target_name || pity.target_reward_code}
                </p>
              </>
            ) : (
              <p className="mt-3 text-xs text-muted-foreground">
                保底奖品未配置
              </p>
            )}
          </div>
        </div>
      </article>
      <article className="rounded-xl border bg-card p-6 shadow-sm">
        <h2 className="flex items-center gap-2 text-base font-semibold">
          <CheckCircle2 className="size-4 text-primary" />
          十连保障核对
        </h2>
        <dl className="mt-4 grid grid-cols-2 gap-4 text-xs">
          <div>
            <dt className="text-muted-foreground">保障范围</dt>
            <dd className="mt-1 font-medium">
              {guarantee.count ?? "—"} 抽 · 至少{" "}
              {guarantee.min_non_points ?? "—"} 项非积分奖品
            </dd>
          </div>
          <div>
            <dt className="text-muted-foreground">当前可用</dt>
            <dd
              className={`mt-1 font-medium ${guarantee.available ? "text-success" : "text-warning"}`}
            >
              {guarantee.available ? "可用" : "暂不可用"}
            </dd>
          </div>
        </dl>
        {guarantee.unavailable_reason && (
          <p className="mt-4 rounded-lg border border-warning/30 bg-warning/10 p-3 text-xs leading-6 text-warning">
            {guarantee.unavailable_reason}
          </p>
        )}
      </article>
    </section>
  )
}

const emptyFilters = { keyword: "", enabled: "" }

export function LotteriesPage() {
  const [draft, setDraft] = useState(emptyFilters)
  const [query, setQuery] = useState(emptyFilters)
  const list = useList("lotteries", query)
  const auth = useAdminAuth()
  const metadata = useLoad(
    async () =>
      (await request<PageResult<Row>>({ url: "/club-rewards/", params: { page_size: 1 } }))
        .data
  )
  const review = useSourceReviewState("/admin/lotteries/")
  const locked =
    list.loading ||
    !!list.error ||
    metadata.loading ||
    !!metadata.error ||
    review.locked
  const [editing, setEditing] = useState<Row | null>(null)

  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="lotteries"
    >
      <div className="admin-source-page space-y-4" data-resource="lotteries">
        <SourcePageHeader
          tag="积分活动"
          title="幸运转盘"
          description="先创建暂停的活动，配置完整奖池与概率后启用。修改已有活动必须核对版本。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          {auth.hasPerm("engagement:edit") && (
            <Button
              size="sm"
              disabled={locked}
              onClick={() =>
                setEditing({
                  name: "",
                  point_cost: 0,
                  enabled: false,
                  daily_limit: 0,
                  rules: "",
                  starts_at: "",
                  ends_at: "",
                  prizes: [],
                })
              }
            >
              创建活动
            </Button>
          )}
        </SourcePageHeader>
        <ReadOnlyNotice
          canEdit={auth.hasPerm("engagement:edit")}
          subject="抽奖活动"
        />
        <Feedback message={list.error} retry={list.reload} />
        {metadata.loading && (
          <p
            role="status"
            className="rounded-lg border bg-muted/20 p-3 text-sm text-muted-foreground"
          >
            正在读取奖品字典…
          </p>
        )}
        <Feedback message={metadata.error} retry={metadata.reload} />
        {list.rows[0] && <CampaignRuleCards campaign={list.rows[0]} />}
        <SourceDirectoryCard
          snapshotAvailable={!!list.data}
          retry={list.reload}
          title="抽奖活动"
          icon={Gift}
          description={`本页 ${list.rows.length} 项 · 按活动编号核对完整奖池`}
          minWidth={1040}
          rows={list.rows}
          error={list.error}
          loading={list.loading}
          filters={
            <form onSubmit={event => {
              event.preventDefault()
              setQuery({ ...draft, keyword: draft.keyword.trim() })
            }}>
              <AdminFilters
                title="抽奖活动筛选"
                primary={<>
                  <Field
                    field={{ key: "lottery-keyword", label: "活动名称" }}
                    value={draft.keyword}
                    onChange={keyword => setDraft({ ...draft, keyword })}
                  />
                  <Field
                    field={{
                      key: "lottery-status", label: "启用状态", type: "select",
                      options: [["", "全部状态"], ["true", "已启用"], ["false", "已暂停"]],
                    }}
                    value={draft.enabled}
                    onChange={enabled => setDraft({ ...draft, enabled })}
                  />
                </>}
                actions={<>
                  <Button type="submit">查询</Button>
                  <Button type="button" variant="ghost" onClick={() => {
                    setDraft(emptyFilters)
                    setQuery(emptyFilters)
                  }}>清除筛选</Button>
                </>}
              />
            </form>
          }
          columns={[
            {
              key: "name",
              label: "活动",
              render: (row) => (
                <div className="flex items-start gap-3">
                  <span className="grid size-10 shrink-0 place-items-center rounded-xl border bg-primary/5 text-primary">
                    <Sparkles className="size-5" />
                  </span>
                  <div>
                    <p className="text-sm font-semibold">{row.name}</p>
                    <p className="mt-1 text-[11px] text-muted-foreground">
                      活动 #{row.id}
                    </p>
                  </div>
                </div>
              ),
            },
            {
              key: "enabled",
              label: "开放状态 / 时间",
              align: "center",
              render: (row) => {
                const upcoming =
                  row.starts_at && Date.parse(row.starts_at) > Date.now()
                const expired =
                  row.ends_at && Date.parse(row.ends_at) <= Date.now()
                return (
                  <div>
                    <Status
                      readState={
                        typeof row.enabled === "boolean" ? undefined : "unread"
                      }
                      tone={
                        !row.enabled || expired
                          ? "muted"
                          : upcoming
                            ? "warning"
                            : "success"
                      }
                      value={
                        !row.enabled
                          ? "DISABLED"
                          : upcoming
                            ? "WAITING"
                            : expired
                              ? "CLOSED"
                              : "AVAILABLE"
                      }
                      label={
                        !row.enabled
                          ? "已暂停"
                          : upcoming
                            ? "未开始"
                            : expired
                              ? "已结束"
                              : "开放中"
                      }
                    />
                    <p className="mt-1 text-[11px] whitespace-nowrap text-muted-foreground">
                      {row.starts_at
                        ? formatDateTime(row.starts_at)
                        : "立即开始"}
                      <br />
                      {row.ends_at ? formatDateTime(row.ends_at) : "长期开放"}
                    </p>
                  </div>
                )
              },
            },
            {
              key: "point_cost",
              label: "抽奖消耗",
              align: "right",
              render: (row) => (
                <div>
                  <p className="font-medium tabular-nums">
                    {row.point_cost} 积分 / 次
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    每日 {row.daily_limit || "不限"}
                    {row.daily_limit ? " 次" : ""}
                  </p>
                </div>
              ),
            },
            {
              key: "prizes",
              label: "奖项 / 概率",
              align: "right",
              render: (row) => {
                const total = (row.prizes || []).reduce(
                  (sum: number, prize: Row) =>
                    sum + Number(prize.probability || 0),
                  0
                )
                return (
                  <div>
                    <p className="font-medium tabular-nums">
                      {row.prizes?.length || 0} 项
                    </p>
                    <p
                      className={`mt-1 text-[11px] tabular-nums ${total === 10000 ? "text-success" : "text-warning"}`}
                    >
                      合计 {(total / 100).toFixed(2)}%
                    </p>
                  </div>
                )
              },
            },
            {
              key: "ten_guarantee",
              label: "十连与保底",
              render: (row) => (
                <div className="space-y-1 text-xs">
                  <p
                    className={
                      row.ten_guarantee?.available
                        ? "text-success"
                        : "text-warning"
                    }
                  >
                    {row.ten_guarantee?.available
                      ? "十连保障可用"
                      : "十连保障待核对"}
                  </p>
                  <p className="text-muted-foreground">
                    {row.pity?.enabled
                      ? `${row.pity.limit} 抽保底`
                      : "未启用保底"}
                  </p>
                </div>
              ),
            },
            {
              key: "version",
              label: "版本",
              align: "center",
              render: (row) => <Badge variant="outline">v{row.version}</Badge>,
            },
            {
              key: "actions",
              label: "操作",
              align: "right",
              render: (row) =>
                auth.hasPerm("engagement:edit") && (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={locked}
                    onClick={() => setEditing(row)}
                  >
                    配置奖池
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
        {editing && (
          <LotteryEditorDialog
            row={editing}
            locked={locked}
            onClose={() => setEditing(null)}
            onSaved={list.reload}
          />
        )}
      </div>
    </DataPageState>
  )
}
