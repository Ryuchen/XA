import CatalogImage from "@/components/CatalogImage"
import CatalogRichContent from "@/components/CatalogRichContent"
import { Badge } from "@/components/ui/badge"
import { EyeOff, Gamepad2, Gift, Images } from "@/components/ui/icons"
import { Status, textValue, type Row } from "@/components/business"
import { formatDateTime } from "@/lib/format"
import type { ResourceSpec } from "./catalog-shared"

export function ResourcePreview({ spec, form }: { spec: ResourceSpec; form: Row }) {
  const label = (key: string) =>
    spec.fields
      .find((field) => field.key === key)
      ?.options?.find(([value]) => String(value) === String(form[key]))?.[1] ||
    textValue(form[key])
  if (spec.resource === "gameplays")
    return (
      <aside className="space-y-3 self-start">
        <p className="text-xs font-medium text-muted-foreground">
          老板端入口预览
        </p>
        <div className="overflow-hidden rounded-xl border bg-card shadow-sm">
          <div
            className="admin-source-gameplay-cover relative flex aspect-[5/3] items-end overflow-hidden p-4 text-white"
            data-theme={form.theme}
          >
            {form.cover_url && (
              <CatalogImage
                src={form.cover_url}
                alt="玩法封面"
                className="absolute inset-0 size-full object-cover"
              />
            )}
            <div className="absolute inset-0 bg-gradient-to-t from-black/60 to-transparent" />
            <Gamepad2 className="absolute top-4 right-4 size-12 text-white/25" />
            <div className="relative">
              <p className="text-lg font-semibold">{form.name || "玩法名称"}</p>
              <p className="mt-1 text-xs text-white/80">
                {form.subtitle || "暂无副标题"}
              </p>
            </div>
          </div>
          <div className="space-y-3 p-4">
            <div className="flex flex-wrap gap-2">
              <Badge variant="outline">{label("kind")}</Badge>
              <Status
                value={form.is_active}
                label={form.is_active ? "启用" : "停用"}
              />
            </div>
            <p className="text-xs leading-5 text-muted-foreground">
              关联 {form.service_count ?? 0} 个商品 · 排序{" "}
              {form.sort_order ?? "—"}
            </p>
          </div>
        </div>
      </aside>
    )
  const reward = spec.resource === "club-rewards"
  const rule = spec.resource === "broadcast-rules"
  const content = spec.resource === "club-content"
  const hot = content && form.kind === "HOT"
  const soldOut =
    form.stock !== null &&
    form.stock !== "" &&
    form.stock !== undefined &&
    Number(form.stock) <= 0
  const hidden =
    reward && (!form.is_active || !form.in_shop || form.audience === "PROVIDER")
  return (
    <aside className="min-w-0 space-y-3 self-start xl:sticky xl:top-0">
      <p className="text-xs font-medium text-muted-foreground">
        {rule
          ? "播报模板预览"
          : reward
            ? "老板端积分商城预览"
            : "老板端展示预览"}
      </p>
      <div className="overflow-hidden rounded-xl border bg-card shadow-sm">
        <header className="bg-[#10285b] p-4 text-white">
          <div className="flex items-center justify-between gap-3">
            <p className="text-[11px] text-blue-100/75">
              {reward
                ? "兑换消耗"
                : rule
                  ? "俱乐部动态"
                  : content
                    ? label("kind")
                    : "官方公告"}
            </p>
            {!reward && (
              <Status value={rule ? form.enabled : form.is_active} />
            )}
          </div>
          {reward ? (
            <p className="mt-3 text-2xl font-semibold tabular-nums">
              {Number(form.point_cost || 0).toLocaleString()}{" "}
              <span className="text-xs font-normal text-blue-100/70">积分</span>
            </p>
          ) : (
            <h3 className="mt-3 text-lg leading-7 font-semibold break-words">
              {form.title || form.name || spec.title}
            </h3>
          )}
          {spec.resource === "announcements" && (
            <p className="mt-3 text-[11px] text-blue-100/70">
              {form.is_pinned ? "置顶公告 · " : ""}
              {form.created_at ? formatDateTime(form.created_at) : "尚未发布"}
            </p>
          )}
        </header>
        {reward ? (
          hidden ? (
            <div className="flex min-h-64 flex-col items-center justify-center gap-3 p-5 text-center">
              <EyeOff className="size-8 text-muted-foreground" />
              <p className="text-sm font-medium">当前不在老板端商城展示</p>
              <p className="text-xs text-muted-foreground">
                {!form.is_active
                  ? "好礼已停用"
                  : !form.in_shop
                    ? "未在商城展示"
                    : "仅面向陪玩"}
              </p>
            </div>
          ) : (
            <div className="p-4">
              <div className="overflow-hidden rounded-xl border">
                <div className="flex h-32 items-center justify-center bg-primary/5">
                  {form.image_url ? (
                    <CatalogImage
                      src={form.image_url}
                      alt="当前好礼图片"
                      className="size-full object-cover"
                    />
                  ) : (
                    <Gift className="size-12 text-primary/50" />
                  )}
                </div>
                <div className="p-3">
                  <Badge variant="secondary">{label("kind")}</Badge>
                  <h3 className="mt-2 min-h-10 text-sm leading-5 font-semibold">
                    {form.name || "好礼名称"}
                  </h3>
                  <p className="mt-2 text-lg font-semibold text-primary tabular-nums">
                    {Number(form.point_cost || 0).toLocaleString()}{" "}
                    <span className="text-[11px] font-normal">积分</span>
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    {form.stock == null || form.stock === ""
                      ? "不限库存"
                      : `剩余 ${form.stock} 份`}
                  </p>
                  <div
                    className={`mt-3 flex h-8 items-center justify-center rounded-md text-sm font-medium ${soldOut ? "bg-muted text-muted-foreground" : "bg-primary text-primary-foreground"}`}
                  >
                    {soldOut ? "已兑完" : "兑换"}
                  </div>
                </div>
              </div>
              <p className="mt-3 text-xs leading-5 break-words whitespace-pre-wrap text-muted-foreground">
                {form.description || "暂无交付说明"}
              </p>
            </div>
          )
        ) : (
          <>
            {content && (
              <div
                className={
                  hot
                    ? "flex min-h-52 items-center justify-center bg-slate-950 p-3"
                    : "bg-muted/20 p-3"
                }
              >
                {form.image_url ? (
                  <CatalogImage
                    src={form.image_url}
                    alt="当前内容图片"
                    className={
                      hot
                        ? "max-h-80 w-full object-contain"
                        : "max-h-52 w-full rounded-lg object-cover"
                    }
                  />
                ) : (
                  <div className="flex min-h-40 flex-col items-center justify-center gap-3 text-muted-foreground">
                    <Images className="size-8" />
                    <span className="text-xs">尚未设置图片</span>
                  </div>
                )}
              </div>
            )}
            {!hot && (
              <div className="p-4">
                {rule ? (
                  <p className="text-sm leading-7 break-words whitespace-pre-wrap">
                    {form.template || "尚未填写播报模板"}
                  </p>
                ) : (
                  <CatalogRichContent
                    className="rich-document max-h-64 overflow-y-auto text-sm leading-7 break-words"
                    html={form.content || "暂无正文"}
                  />
                )}
              </div>
            )}
            {(content || rule) && (
              <div className="space-y-1 border-t p-4 text-xs leading-5 text-muted-foreground">
                {rule ? (
                  <>
                    <p>
                      展示 {form.visible_hours ?? 0} 小时 · 排序{" "}
                      {form.sort_order ?? 0}
                    </p>
                    <p>{form.mask_nickname ? "昵称已保护" : "完整显示昵称"}</p>
                  </>
                ) : (
                  <>
                    <p>
                      上架：
                      {form.starts_at
                        ? formatDateTime(form.starts_at)
                        : "立即上架"}
                    </p>
                    <p>
                      结束：
                      {form.ends_at ? formatDateTime(form.ends_at) : "长期展示"}
                    </p>
                  </>
                )}
              </div>
            )}
          </>
        )}
      </div>
    </aside>
  )
}
