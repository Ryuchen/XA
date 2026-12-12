import { useState } from "react"
import type { Row } from "@/components/business"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { ShieldCheck, Trophy } from "@/components/ui/icons"

export function LotteryDraftPreview({
  form,
  source,
}: {
  form: Row
  source: Row
}) {
  const [now] = useState(() => Date.now())
  const prizes: Row[] = form.prizes || []
  const name = (prize: Row, index: number) =>
    prize.reward === source.prizes?.[index]?.reward && prize.name
      ? prize.name
      : prize.reward
        ? `好礼 #${prize.reward}`
        : "待选奖品"
  const upcoming = form.starts_at && Date.parse(form.starts_at) > now
  const expired = form.ends_at && Date.parse(form.ends_at) <= now
  const state = !form.enabled
    ? "活动已暂停"
    : upcoming
      ? "尚未开始"
      : expired
        ? "活动已结束"
        : "活动开放中"

  return (
    <aside
      className="min-w-0 space-y-3 xl:sticky xl:top-0"
      aria-label="老板端幸运转盘预览"
    >
      <p className="text-xs font-medium text-muted-foreground">
        老板端幸运转盘预览
      </p>
      <div className="overflow-hidden rounded-xl border bg-[#f7f8fc] text-[#172033] shadow-sm dark:bg-muted/30 dark:text-foreground">
        <header className="bg-[#10285b] p-4 text-white">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] text-blue-100/75">积分好礼</span>
            <Badge className="border-white/20 bg-white/10 text-white">
              配置预览
            </Badge>
          </div>
          <h2 className="mt-3 truncate text-xl font-semibold tracking-tight">
            {form.name || "活动名称"}
          </h2>
          <div className="mt-2 flex items-center justify-between text-[11px] text-blue-100/75">
            <span>
              单抽{" "}
              <strong className="ml-1 text-base text-white">
                {form.point_cost || 0}
              </strong>{" "}
              积分
            </span>
            <span>{state}</span>
          </div>
        </header>
        <div className="p-3">
          <div className="rounded-xl border bg-white p-3 text-center dark:bg-card">
            <p className="text-left text-xs font-semibold">每一抽，都有好礼</p>
            <div className="relative mx-auto my-4 size-[184px]">
              <div className="absolute top-[-3px] left-1/2 z-20 size-0 -translate-x-1/2 border-x-[8px] border-t-[18px] border-x-transparent border-t-sky-300" />
              <div
                className="absolute inset-0 rounded-full border-4 border-[#2563eb]/50 shadow-[0_0_36px_-12px_rgba(56,189,248,0.4)]"
                style={{
                  background:
                    "conic-gradient(from -30deg,#172554 0deg 60deg,#1e3a8a 60deg 120deg,#0f172a 120deg 180deg,#1e40af 180deg 240deg,#172554 240deg 300deg,#334155 300deg 360deg)",
                }}
              >
                {prizes.slice(0, 6).map((prize, index) => (
                  <span
                    key={index}
                    className="absolute top-1/2 left-1/2 line-clamp-2 w-[70px] origin-center text-[9px] leading-3 font-medium break-words text-sky-50/85"
                    style={{
                      transform: `translate(-50%,-50%) rotate(${index * 60}deg) translateY(-60px) rotate(${-index * 60}deg)`,
                    }}
                  >
                    {name(prize, index)}
                  </span>
                ))}
              </div>
              <div className="absolute top-1/2 left-1/2 z-10 grid size-[68px] -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full border-4 border-white bg-[linear-gradient(145deg,#38bdf8,#2563eb)] text-white shadow-lg dark:border-card">
                <div>
                  <Trophy className="mx-auto size-4" />
                  <p className="mt-1 text-[9px] font-semibold">积分好礼</p>
                </div>
              </div>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled
                className="h-12 flex-col"
              >
                <span>抽 1 次</span>
                <span className="text-[9px] font-normal">
                  {form.point_cost || 0} 积分
                </span>
              </Button>
              <Button
                type="button"
                size="sm"
                disabled
                className="h-12 flex-col bg-[linear-gradient(135deg,#2563eb,#38bdf8)]"
              >
                <span>抽 10 次</span>
                <span className="text-[9px] font-normal text-white/75">
                  {Number(form.point_cost || 0) * 10} 积分
                </span>
              </Button>
            </div>
          </div>
          {source.pity?.enabled && (
            <div className="mt-3 rounded-xl border bg-white p-3 dark:bg-card">
              <div className="flex items-center justify-between gap-2 text-xs">
                <span className="font-semibold">体验单保底</span>
                <span className="font-semibold text-warning tabular-nums">
                  {source.pity.limit} 抽
                </span>
              </div>
              <p className="mt-2 text-[11px] text-muted-foreground">
                {source.pity.target_name || source.pity.target_reward_code}
              </p>
            </div>
          )}
          <div className="mt-3 rounded-xl border bg-white p-3 dark:bg-card">
            <p className="text-xs font-semibold">本期奖池 · 基础概率</p>
            <div className="mt-1 max-h-44 divide-y overflow-y-auto">
              {prizes.map((prize, index) => (
                <div
                  key={index}
                  className="flex min-h-9 items-center justify-between gap-2 py-2 text-[10px]"
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <Badge
                      variant="secondary"
                      className="w-8 shrink-0 justify-center px-1"
                    >
                      {index + 1}
                    </Badge>
                    <span className="truncate">{name(prize, index)}</span>
                  </span>
                  <span className="shrink-0 text-muted-foreground tabular-nums">
                    {(Number(prize.probability || 0) / 100).toFixed(2)}%
                  </span>
                </div>
              ))}
              {!prizes.length && (
                <p className="py-4 text-center text-xs text-muted-foreground">
                  尚未配置奖项
                </p>
              )}
            </div>
          </div>
          <div className="mt-3 rounded-lg bg-[#10285b]/[0.05] p-3 dark:bg-primary/10">
            <div className="flex gap-2">
              <ShieldCheck className="mt-1 size-3.5 shrink-0 text-primary" />
              <p className="text-[9px] leading-4 text-muted-foreground">
                {form.rules || "尚未填写参与说明"}
              </p>
            </div>
          </div>
        </div>
      </div>
    </aside>
  )
}
