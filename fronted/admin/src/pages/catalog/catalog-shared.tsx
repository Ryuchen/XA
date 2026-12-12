import DOMPurify from "dompurify"
import type { ReactNode } from "react"
import {
  Status,
  type Column,
  type FormField,
  type Row,
} from "@/components/business"

export interface ResourceField extends FormField {
  file?: string
  richText?: boolean
  resource?: string
  multiple?: boolean
  upload?: boolean
  optionKey?: string
  optionPath?: string
}

export interface ResourceSpec {
  canCreate?: boolean
  canDelete?: boolean
  resource: string
  title: string
  description: string
  permission: string
  fields: ResourceField[]
  columns: Column[]
  defaults: Row
  money?: string[]
  moneyInStoreUnit?: boolean
  transform?: (data: Row, source: Row) => Row
  deletePermission?: string
  archived?: boolean
  extra?: ReactNode
}

export const bannerLinkTypes: Array<[string, string]> = [
  ["NONE", "无跳转"],
  ["PRODUCT", "商品详情"],
  ["ANNOUNCEMENT", "公告详情"],
  ["GAMEPLAY", "玩法服务"],
  ["CONTENT", "活动与权益"],
  ["PAGE", "业务入口"],
  ["URL", "外部链接"],
]

export const activeField: ResourceField = {
  key: "is_active",
  label: "启用",
  type: "boolean",
}

export const sortField: ResourceField = {
  key: "sort_order",
  label: "排序",
  type: "number",
  min: 0,
  step: 1,
}

export const stateColumn: Column = {
  key: "is_active",
  label: "状态",
  render: (row) => <Status value={row.is_active} />,
}

export const nameColumn: Column = {
  key: "name",
  label: "名称",
  render: (row) => (
    <div>
      <p className="font-medium">{row.name || row.title}</p>
      <p className="text-xs text-muted-foreground">
        {row.code || `#${row.id}`}
      </p>
    </div>
  ),
}

export function contentSummary(value: unknown) {
  const document = new DOMParser().parseFromString(
    DOMPurify.sanitize(String(value || "")),
    "text/html"
  )
  return (
    document.body.textContent?.replace(/\s+/g, " ").trim() ||
    (document.body.querySelector("img") ? "图片内容" : "—")
  )
}

export function contentVisibility(row: Row) {
  if (typeof row.is_active !== "boolean") return { label: "未读取", readState: "unread" as const }
  if (!row.is_active) return { label: "已停用", tone: "muted" as const }
  if (row.starts_at && Date.parse(row.starts_at) > Date.now())
    return { label: "待上架", tone: "primary" as const }
  if (row.ends_at && Date.parse(row.ends_at) <= Date.now())
    return {
      label: row.kind === "HOT" ? "活动归档" : "已到期",
      tone: "muted" as const,
    }
  return { label: "展示中", tone: "success" as const }
}
