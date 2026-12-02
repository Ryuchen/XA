import { DataTable, PageHeader, Pagination, useList, useLiveReload, type Column } from "@/components/business"
import { formatDateTime } from "@/lib/format"

const columns: Column[] = [
  { key: "account_id", label: "老板账号 ID" },
  { key: "account_no", label: "老板编号" },
  { key: "nickname", label: "昵称" },
  { key: "followed_at", label: "关注时间", render: row => formatDateTime(row.followed_at) },
]

const accessEvents = ["permissions_update", "account_update"]

export default function StoreFollowersPage() {
  const list = useList("store-followers")
  useLiveReload(list.reload, true, accessEvents)
  // Only render the verified page. A failed access check must hide its prior rows.
  const hasSnapshot = !list.loading && !list.error && list.data?.page === list.page
    && list.data.page_size === list.pageSize && Array.isArray(list.data.list)
  const retry = () => {
    if (list.page > 1) list.setPage(1)
    else void list.reload()
  }

  return (
    <>
      <PageHeader title="本店关注名单" description="按关注时间倒序排列，取关或退店后移出名单。" />
      <DataTable
        title="关注记录"
        rowKey="account_id"
        rows={hasSnapshot ? list.rows : []}
        columns={columns}
        loading={list.loading}
        error={list.error}
        retry={retry}
        snapshotAvailable={hasSnapshot}
        empty="暂无关注本店的老板"
        emptyDescription=""
      />
      <Pagination
        page={list.page}
        pageSize={list.pageSize}
        total={list.total}
        loading={list.loading}
        onChange={list.setPage}
        onPageSizeChange={list.setPageSize}
        snapshotAvailable={hasSnapshot}
      />
    </>
  )
}
