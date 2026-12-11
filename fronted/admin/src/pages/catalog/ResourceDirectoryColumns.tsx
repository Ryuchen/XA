import CatalogImage from "@/components/CatalogImage"
import { Badge } from "@/components/ui/badge"
import {
  Award,
  FileText,
  Gamepad2,
  Gift,
  Layers3,
  Megaphone,
  Percent,
  Sparkles,
  type LucideIcon,
} from "@/components/ui/icons"
import { Status, type Column, type Row } from "@/components/business"
import type { ResourceSpec } from "./catalog-shared"
import {
  buildAnnouncementColumns,
  buildBroadcastRuleColumns,
  buildClubContentColumns,
  buildClubRewardColumns,
  directoryIdentity,
} from "./EngagementDirectoryColumns"

export const directoryPresentation: Record<
  string,
  {
    title: string
    tag: string
    description: string
    tableTitle: string
    icon: LucideIcon
    width: number
  }
> = {
  gameplays: {
    title: "玩法配置",
    tag: "目录与规则",
    description: "组织玩法入口、主题封面与通用履约说明。",
    tableTitle: "玩法目录",
    icon: Layers3,
    width: 1000,
  },
  "escort-levels": {
    title: "陪玩等级",
    tag: "等级与档位",
    description: "核对陪玩等级、等级抽成与接单档位。",
    tableTitle: "等级配置",
    icon: Award,
    width: 900,
  },
  announcements: {
    title: "公告管理",
    tag: "官方公告",
    description: "维护公告正文、置顶与公开状态。",
    tableTitle: "公告列表",
    icon: Megaphone,
    width: 1040,
  },
  "club-content": {
    title: "运营内容管理",
    tag: "首页、活动与规则内容",
    description: "维护活动海报、会员权益与业务规范，核对上架时间和公开状态。",
    tableTitle: "内容目录",
    icon: FileText,
    width: 1080,
  },
  "club-rewards": {
    title: "积分好礼",
    tag: "积分兑换与权益",
    description: "核对好礼、兑换积分、库存与商城展示。",
    tableTitle: "好礼目录",
    icon: Gift,
    width: 1040,
  },
  "broadcast-rules": {
    title: "播报规则",
    tag: "动态与隐私",
    description: "配置播报事件、内容模板、展示时长与昵称保护。",
    tableTitle: "自动播报规则",
    icon: Megaphone,
    width: 1040,
  },
}

export function resourceDirectoryColumns(
  spec: ResourceSpec,
  canEdit: boolean,
  locked: boolean,
  reload: () => void
): Column[] {
  const optionLabel = (key: string, value: unknown) =>
    spec.fields
      .find((field) => field.key === key)
      ?.options?.find(([id]) => id === value)?.[1] || String(value || "—")
  const state = (row: Row) => (
    <Status
      value={row.is_archived ? "ARCHIVED" : row.is_active}
      label={row.is_archived ? "已归档" : row.is_active ? "已启用" : "已停用"}
      readState={row.is_archived || typeof row.is_active === "boolean" ? undefined : "unread"}
      tone={row.is_active && !row.is_archived ? "success" : "muted"}
    />
  )
  if (spec.resource === "gameplays")
    return [
      {
        key: "name",
        label: "玩法与封面",
        render: (row) => (
          <div className="flex items-center gap-3">
            <div
              className="admin-source-gameplay-cover relative grid h-16 w-24 shrink-0 place-items-center overflow-hidden rounded-xl text-white shadow-sm"
              data-theme={row.theme}
            >
              {row.cover_url ? (
                <CatalogImage
                  src={row.cover_url}
                  alt=""
                  className="h-full w-full object-cover"
                />
              ) : (
                <>
                  <Gamepad2 className="absolute -top-3 -right-2 size-16 text-white/15" />
                  <Gamepad2 className="relative size-8" />
                </>
              )}
            </div>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-sm font-semibold">{row.name}</h2>
                {row.cover_url && <Badge variant="outline">自定义封面</Badge>}
              </div>
              <p className="mt-1 max-w-64 text-xs text-muted-foreground">
                {row.subtitle || "暂无介绍"}
              </p>
              <p className="mt-1 text-[10px] text-muted-foreground">
                ID {row.id} · {row.code}
              </p>
            </div>
          </div>
        ),
      },
      {
        key: "kind",
        label: "类型",
        render: (row) => (
          <div>
            <Badge
              variant="outline"
              className={
                row.kind === "ROULETTE"
                  ? "border-violet-500/30 bg-violet-500/10 text-violet-700 dark:text-violet-300"
                  : ""
              }
            >
              {row.kind === "ROULETTE" ? (
                <Sparkles className="size-3" />
              ) : (
                <Gamepad2 className="size-3" />
              )}
              {row.kind === "ROULETTE" ? "转盘单" : "普通玩法"}
            </Badge>
            {row.kind === "ROULETTE" && (
              <p className="mt-2 text-[11px] text-muted-foreground">
                商品内配置奖池
              </p>
            )}
          </div>
        ),
      },
      {
        key: "service_count",
        label: "关联商品",
        align: "right",
        render: (row) => (
          <div>
            <p className="text-sm font-semibold tabular-nums">
              {row.service_count}
            </p>
            <p className="mt-1 text-[11px] text-muted-foreground">
              {row.service_count ? "个服务商品" : "尚未关联"}
            </p>
          </div>
        ),
      },
      { key: "sort_order", label: "排序", align: "right" },
      {
        key: "is_active",
        label: "状态",
        align: "center",
        render: (row) => (
          <div>
            {state(row)}
            <p className="mt-2 text-[11px] text-muted-foreground">
              {row.is_archived
                ? "历史快照保留"
                : row.is_active
                  ? "允许新订单"
                  : "阻止新下单"}
            </p>
          </div>
        ),
      },
    ]
  if (spec.resource === "escort-levels")
    return [
      {
        key: "name",
        label: "陪玩等级",
        render: (row) =>
          directoryIdentity(
            row,
            Award,
            row.remark && (
              <p className="mt-1 max-w-xl text-xs leading-5 text-muted-foreground">
                {row.remark}
              </p>
            )
          ),
      },
      {
        key: "commission_rate",
        label: "等级抽成",
        align: "right",
        render: (row) => (
          <div>
            <div className="flex items-center justify-end gap-2">
              <Percent className="size-4 text-primary" />
              <strong className="text-lg font-semibold tabular-nums">
                {row.commission_rate}%
              </strong>
            </div>
            <p className="mt-1 text-[11px] text-muted-foreground">
              部分业务使用
            </p>
          </div>
        ),
      },
      { key: "sort_order", label: "排序", align: "right" },
      {
        key: "is_active",
        label: "状态",
        align: "center",
        render: (row) => (
          <div>
            {state(row)}
            {row.is_active === false && (
              <p className="mt-1 text-[11px] text-muted-foreground">
                不用于新申请
              </p>
            )}
          </div>
        ),
      },
    ]
  if (spec.resource === "announcements")
    return buildAnnouncementColumns(spec, canEdit, locked, reload)
  if (spec.resource === "club-content")
    return buildClubContentColumns(spec, canEdit, locked, reload, optionLabel)
  if (spec.resource === "club-rewards")
    return buildClubRewardColumns(optionLabel)
  if (spec.resource === "broadcast-rules")
    return buildBroadcastRuleColumns(spec, canEdit, locked, reload, optionLabel)
  return spec.columns
}
