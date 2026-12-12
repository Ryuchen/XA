import { useState } from "react"
import { request } from "@/api/request"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  Pagination,
  RefreshButton,
  useList,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { useAdminAuth } from "@/lib/auth"
import {
  RecordHeading as PageHeader,
  RecordNotice,
} from "../OrderRecordVisual"
import { buildRegistrationColumns } from "./RegistrationColumns"
import { RegistrationConfirmDialog } from "./RegistrationConfirmDialog"
import { RegistrationDetailDialog } from "./RegistrationDetailDialog"
import {
  resolveRegistrationReview,
  type RegistrationReviewDraft,
} from "./people-helpers"

export function RegistrationsPage() {
  const [query, setQuery] = useState<Row>({ status: "PENDING", search: "" })
  const [searchDraft, setSearchDraft] = useState("")
  const list = useList("provider-registrations", query)
  const [id, setId] = useState<number | null>(null)
  const current = useLoad(
    async () =>
      id
        ? (await request<Row>({ url: `/provider-registrations/${id}/` })).data
        : null,
    [id],
  )
  const [action, setAction] = useState<"approve" | "reject" | null>(null)
  const [reviewDraft, setReviewDraft] =
    useState<RegistrationReviewDraft | null>(null)
  const review = resolveRegistrationReview(reviewDraft, id, current.data)
  // 与 useState 的 setter 用法保持一致：既接受新对象，也接受基于当前草稿的更新函数。
  function setReview(update: Row | ((old: Row) => Row)) {
    setReviewDraft({
      id,
      data: typeof update === "function" ? update(review) : update,
    })
  }
  const auth = useAdminAuth()
  const canAudit = auth.hasPerm("registration:audit")
  useLiveReload(list.reload)
  const columns = buildRegistrationColumns({
    canAudit,
    onSelect: setId,
  })
  const resetFilters = () => {
    setSearchDraft("")
    setQuery({ status: "PENDING", search: "" })
  }
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="registrations"
    >
      <div className="admin-registrations-page space-y-4">
        <PageHeader
          tone="feature"
          tag="注册审核"
          metrics={[
            {
              label: query.status === "PENDING" ? "等待审核" : "符合筛选",
              value: list.total,
            },
            {
              label: "本页现金待核验",
              value: list.rows.filter(
                (row) => row.status === "PENDING" && row.deposit_mode === "CASH",
              ).length,
            },
            {
              label: "本页待补充资料",
              value: list.rows.filter((row) => row.status === "REJECTED")
                .length,
            },
          ]}
          title="注册审核"
          description="核对实名材料与押金，审核通过后开通业务账号。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
        </PageHeader>
        <RecordNotice title="私密材料仅限授权审核">
          请核对证件正反面、姓名与号码；现金押金还须核实实际到账，不能仅凭图片通过。
        </RecordNotice>
        <Feedback message={list.error} retry={list.reload} />
        <DataTable
          snapshotAvailable={!!list.data}
          toolbar={
            <form
              onSubmit={(event) => {
                event.preventDefault()
                setQuery((old) => ({ ...old, search: searchDraft.trim() }))
              }}
            >
              <AdminFilters
                primary={
                  <>
                    <Field
                      field={{
                        key: "registration-search",
                        label: "账号 / 姓名 / 手机号",
                      }}
                      value={searchDraft}
                      onChange={setSearchDraft}
                    />
                    <Field
                      field={{
                        key: "registration-status",
                        label: "审核状态",
                        type: "select",
                        options: [
                          ["PENDING", "待审核"],
                          ["APPROVED", "已通过"],
                          ["REJECTED", "已退回"],
                        ],
                      }}
                      value={query.status}
                      onChange={(value) =>
                        setQuery((old) => ({ ...old, status: value }))
                      }
                    />
                  </>
                }
                actions={
                  <>
                    <Button type="submit" className="h-11">
                      查询申请
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      className="h-11"
                      onClick={resetFilters}
                    >
                      重置
                    </Button>
                  </>
                }
              />
            </form>
          }
          title="注册申请列表"
          description={`本页 ${list.rows.length} 人`}
          empty="没有匹配的申请"
          emptyDescription="调整关键词或切换审核状态后再查看。"
          emptyAction={
            <Button variant="outline" onClick={resetFilters}>
              返回待审核
            </Button>
          }
          minWidth={1120}
          rows={list.rows}
          error={list.error}
          retry={list.reload}
          loading={list.loading}
          columns={columns}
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
        <RegistrationDetailDialog
          id={id}
          data={current.data}
          loading={current.loading}
          error={current.error}
          reload={current.reload}
          canAudit={canAudit}
          review={review}
          setReview={setReview}
          onClose={() => {
            setAction(null)
            setId(null)
          }}
          onApprove={() => setAction("approve")}
          onReject={() => setAction("reject")}
        />
        {action && current.data && (
          <RegistrationConfirmDialog
            action={action}
            id={id}
            data={current.data}
            loading={current.loading}
            error={current.error}
            review={review}
            onClose={() => setAction(null)}
            onSubmitted={() => {
              setAction(null)
              setId(null)
              void list.reload()
            }}
          />
        )}
      </div>
    </DataPageState>
  )
}
