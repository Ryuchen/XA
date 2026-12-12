import { Clock3, Gamepad2 } from "lucide-react"
import { date } from "@/lib/provider"
import type { Order } from "./order-types"

export function OrderGamePoster({ order }: { order: Order }) {
  const game = order.service?.game_category_name || "游戏信息待核对"
  const service =
    order.service_name_snapshot || order.service?.name || "陪玩服务"
  const identity =
    order.game_nickname || order.game_uid || "游戏身份未提供或当前不可见"
  const time = order.reservation_origin
    ? `${date(order.reservation_origin.start_time)} — ${date(order.reservation_origin.end_time)}`
    : "未提供预约时段"
  const background = game.includes("三角洲")
    ? "radial-gradient(circle at 88% 20%, rgba(56,189,248,.28), transparent 42%), linear-gradient(120deg, #082f49, #0c4a6e 58%, #155e75)"
    : game.includes("金铲铲")
      ? "radial-gradient(circle at 88% 20%, rgba(125,211,252,.28), transparent 42%), linear-gradient(120deg, #0f172a, #164e63 58%, #0369a1)"
      : "radial-gradient(circle at 88% 20%, rgba(125,211,252,.28), transparent 42%), linear-gradient(120deg, #020617, #1e3a8a 58%, #0369a1)"
  return (
    <section
      data-testid="order-game-poster"
      aria-label={`${game}${service}玩法详情海报`}
      className="relative isolate min-h-44 overflow-hidden rounded-[8px] border border-sky-300/20 p-4 text-white shadow-[0_16px_32px_-22px_rgba(2,6,23,.9)] sm:p-5"
      style={{ background }}
    >
      <div
        aria-hidden="true"
        className="pointer-events-none absolute -top-9 -right-7 -z-10 size-40 rounded-full border border-sky-200/15"
      >
        <div className="absolute inset-5 rounded-full border border-sky-200/15" />
        <Gamepad2 className="absolute bottom-9 left-9 size-16 text-sky-100/20" />
      </div>
      <div className="relative max-w-[calc(100%-3rem)] sm:max-w-[calc(100%-6rem)]">
        <h3 className="text-xl leading-7 font-semibold text-balance">
          {service}
        </h3>
        <p className="mt-2 flex items-center gap-2 text-sm font-medium text-sky-100">
          <Gamepad2 className="size-4 shrink-0" />
          {game}
        </p>
        <p className="mt-2 text-xs leading-5 break-words text-sky-100">
          {order.game_region || "区服未提供或当前不可见"} · {identity}
        </p>
        <div className="mt-4 flex flex-wrap gap-2 text-xs">
          <span className="inline-flex items-center gap-1.5 rounded-[6px] border border-white/15 bg-slate-950/20 px-2 py-1 text-sky-50">
            <Clock3 className="size-3.5 shrink-0" />
            {time}
          </span>
          <span className="rounded-[6px] border border-white/15 bg-slate-950/20 px-2 py-1 text-sky-50">
            {order.game_rounds} {order.quantity_unit || "份"}
          </span>
        </div>
      </div>
    </section>
  )
}
