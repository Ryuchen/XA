import { useState } from "react"
import { toast } from "sonner"
import { Images, Plus, Search } from "@/components/ui/icons"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { bannerLinkTypes } from "./catalog-shared"
import { AdminFilters } from "@/components/AdminFilters"
import CatalogImage from "@/components/CatalogImage"
import {
  DataPageState,
  Feedback,
  Field,
  MutationDialog,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  Status,
  useList,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import { enumLabel } from "@/lib/labels"
import { ResourceToggle } from "./CatalogFormControls"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "./SourcePrimitives"
import { BannerEditor } from "./BannerEditor"

const emptyFilters = { keyword: "", link_type: "", is_active: "" }

export function BannersPage() {
  const [draft, setDraft] = useState(emptyFilters)
  const [query, setQuery] = useState(emptyFilters)
  const list = useList("banners", query)
  const auth = useAdminAuth()
  const review = useSourceReviewState("/admin/banners/")
  const locked = list.loading || !!list.error || review.locked
  const [editing, setEditing] = useState<Row | null>(null)
  const [remove, setRemove] = useState<Row | null>(null)
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="banners"
    >
      <div className="admin-source-page space-y-4" data-resource="banners">
        <SourcePageHeader
          title="首页 Banner"
          tag="首页运营"
          description="配置首页轮播、跳转目标与展示顺序。"
          metrics={[
            { label: "符合条件", value: list.total },
            {
              label: "本页启用",
              value: list.rows.filter((row) => row.is_active).length,
            },
          ]}
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          {auth.hasPerm("banner:edit") && (
            <Button
              variant="secondary"
              disabled={locked}
              onClick={() =>
                setEditing({
                  title: "",
                  link_type: "NONE",
                  link_value: "",
                  sort_order: 0,
                  is_active: true,
                })
              }
            >
              <Plus className="size-4" />
              新增 Banner
            </Button>
          )}
        </SourcePageHeader>
        <ReadOnlyNotice
          canEdit={auth.hasPerm("banner:edit")}
          canDelete={auth.hasPerm("banner:delete")}
          subject="轮播"
        />
        <Feedback message={list.error} retry={list.reload} />
        <SourceDirectoryCard snapshotAvailable={!!list.data} retry={list.reload}
          title="Banner 列表"
          icon={Images}
          description={`本页 ${list.rows.length} 项 · 图片标准 750 × 320`}
          minWidth={1040}
          filters={
            <form onSubmit={event => {
              event.preventDefault()
              setQuery({ ...draft, keyword: draft.keyword.trim() })
            }}>
              <AdminFilters
                title="轮播筛选"
                primary={<>
                  <Field
                    field={{ key: "banner-keyword", label: "标题 / 跳转目标" }}
                    value={draft.keyword}
                    onChange={keyword => setDraft({ ...draft, keyword })}
                  />
                  <Field
                    field={{
                      key: "banner-target-type", label: "跳转类型", type: "select",
                      options: [["", "全部类型"], ...bannerLinkTypes],
                    }}
                    value={draft.link_type}
                    onChange={link_type => setDraft({ ...draft, link_type })}
                  />
                  <Field
                    field={{
                      key: "banner-status", label: "启用状态", type: "select",
                      options: [["", "全部状态"], ["true", "启用"], ["false", "停用"]],
                    }}
                    value={draft.is_active}
                    onChange={is_active => setDraft({ ...draft, is_active })}
                  />
                </>}
                actions={<>
                  <Button type="submit"><Search className="size-4" />查询</Button>
                  <Button type="button" variant="ghost" onClick={() => {
                    setDraft(emptyFilters)
                    setQuery(emptyFilters)
                  }}>清除筛选</Button>
                </>}
              />
            </form>
          }
          rows={list.rows}
          loading={list.loading}
          error={list.error}
          locked={review.locked}
          empty="没有匹配的 Banner"
          columns={[
            {
              key: "image_url",
              label: "Banner 与封面",
              render: (row) => (
                <div className="flex items-center gap-3">
                  {row.image_url ? (
                    <CatalogImage
                      src={row.image_url}
                      alt={row.title || "轮播图"}
                      className="h-[54px] w-[126px] shrink-0 rounded-lg border object-cover shadow-sm"
                    />
                  ) : (
                    <span className="grid h-[54px] w-[126px] shrink-0 place-items-center rounded-lg border bg-muted">
                      <Images className="size-6 text-muted-foreground" />
                    </span>
                  )}
                  <div>
                    <p className="text-sm font-semibold">
                      {row.title || `Banner #${row.id}`}
                    </p>
                    <p className="mt-1 text-[11px] text-muted-foreground">
                      ID {row.id}
                    </p>
                  </div>
                </div>
              ),
            },
            {
              key: "link_type",
              label: "跳转目标",
              render: (row) => (
                <div>
                  <Badge variant="outline">{enumLabel(row.link_type)}</Badge>
                  <p className="mt-1 max-w-52 text-xs break-all text-muted-foreground">
                    {row.link_value || "不跳转"}
                  </p>
                </div>
              ),
            },
            {
              key: "link_available",
              label: "目标可用性",
              align: "center",
              render: (row) =>
                row.link_type === "NONE" ? (
                  <span className="text-xs text-muted-foreground">
                    无需目标
                  </span>
                ) : (
                  <Status
                    readState={typeof row.link_available === "boolean" ? undefined : "unread"}
                    value={
                      row.link_available === false ? "PENDING" : "AVAILABLE"
                    }
                    label={
                      row.link_available === false ? "目标需核对" : "目标可用"
                    }
                  />
                ),
            },
            { key: "sort_order", label: "排序", align: "right" },
            {
              key: "is_active",
              label: "状态",
              align: "center",
              render: (row) => (
                <ResourceToggle
                  resource="banners"
                  row={row}
                  field="is_active"
                  canEdit={auth.hasPerm("banner:edit")}
                  locked={locked}
                  onSaved={list.reload}
                />
              ),
            },
            {
              key: "actions",
              label: "操作",
              align: "right",
              render: (row) => (
                <div className="flex justify-end gap-1">
                  {auth.hasPerm("banner:edit") && (
                    <Button
                      actionTone="edit"
                      size="sm"
                      variant="outline"
                      disabled={locked}
                      onClick={() => setEditing(row)}
                    >
                      编辑
                    </Button>
                  )}
                  {auth.hasPerm("banner:delete") && (
                    <Button
                      actionTone="reject"
                      size="sm"
                      variant="ghost"
                      className="text-destructive hover:bg-destructive/10 hover:text-destructive"
                      disabled={locked}
                      onClick={() => setRemove(row)}
                    >
                      删除
                    </Button>
                  )}
                </div>
              ),
            },
          ]}
          footer={
            <Pagination snapshotAvailable={!!list.data}
              page={list.page}
              total={list.total}
              loading={list.loading}
              onChange={list.setPage}
              pageSize={list.pageSize}
              onPageSizeChange={list.setPageSize}
            />
          }
        />
        {editing && (
          <BannerEditor
            row={editing}
            locked={locked}
            onClose={() => setEditing(null)}
            onSaved={list.reload}
          />
        )}
        {remove && (
          <MutationDialog
            title="删除 Banner"
            submitVariant="destructive"
            readOnly={locked}
            description={`确认删除「${remove.title || `Banner #${remove.id}`}」？删除后老板端不再展示。`}
            onClose={() => setRemove(null)}
            onSubmit={async () => {
              await request({ url: `/banners/${remove.id}/`, method: "DELETE" })
              toast.success("已删除轮播")
              void list.reload()
            }}
          />
        )}
      </div>
    </DataPageState>
  )
}
