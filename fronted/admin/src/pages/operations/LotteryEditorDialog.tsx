import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import {
  Field,
  FormSection,
  MutationDialog,
  OptionPicker,
  type FormField,
  type Row,
} from "@/components/business"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { ArrowDown, ArrowUp, ShieldCheck, Trash2, Trophy } from "@/components/ui/icons"
import { Switch } from "@/components/ui/switch"
import { LotteryDraftPreview } from "./LotteryDraftPreview"

export function LotteryEditorDialog({
  row,
  locked,
  onClose,
  onSaved,
}: {
  row: Row
  locked: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({
    ...row,
    prizes: (row.prizes || []).map((prize: Row) => ({ ...prize })),
  })
  const [initialDraft] = useState(() => JSON.stringify(form))
  const [optionReady, setOptionReady] = useState<Record<number, boolean>>({})
  const total = form.prizes.reduce(
    (sum: number, prize: Row) => sum + Number(prize.probability || 0),
    0
  )

  return (
    <MutationDialog
      dirty={JSON.stringify(form) !== initialDraft}
      confirmDiscard
      readOnly={locked}
      disabled={Object.values(optionReady).some((ready) => !ready)}
      contentClassName="sm:max-w-[1240px]"
      title={row.id ? "配置转盘奖池" : "创建转盘活动"}
      description={
        row.id
          ? `当前版本 ${row.version}。已有中奖记录的奖项不能删除，可将概率设为 0。`
          : "新活动先以暂停状态保存，再配置奖池。"
      }
      onClose={onClose}
      onSubmit={async () => {
        if (!form.name.trim()) throw new Error("请填写活动名称。")
        if (row.id && (form.prizes.length < 2 || form.prizes.length > 20))
          throw new Error("奖项须为 2 至 20 个。")
        const data = {
          name: form.name,
          point_cost: form.point_cost,
          enabled: row.id ? form.enabled : false,
          starts_at: form.starts_at || null,
          ends_at: form.ends_at || null,
          daily_limit: form.daily_limit,
          rules: form.rules,
          ...(row.id
            ? {
                version: row.version,
                prizes: form.prizes.map((prize: Row, index: number) => ({
                  reward: prize.reward,
                  probability: prize.probability,
                  sort_order: index,
                })),
              }
            : {}),
        }
        await request({
          url: row.id ? `/lotteries/${row.id}/configure/` : "/lotteries/",
          method: "POST",
          data,
        })
        toast.success("转盘配置已保存")
        onSaved()
      }}
    >
      <div className="admin-source-editor grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_318px]">
        <div className="space-y-5">
          <FormSection title="活动规则">
            <div className="grid grid-cols-2 gap-4">
              {(
                [
                  { key: "name", label: "活动名称", required: true },
                  {
                    key: "point_cost",
                    label: "单次消耗积分",
                    type: "number",
                    min: 0,
                  },
                  {
                    key: "daily_limit",
                    label: "每人每天限次（0 为不限）",
                    type: "number",
                    min: 0,
                  },
                  {
                    key: "enabled",
                    label: "启用活动",
                    type: "boolean",
                    disabled: !row.id,
                  },
                  {
                    key: "starts_at",
                    label: "开始时间",
                    type: "datetime-local",
                  },
                  { key: "ends_at", label: "结束时间", type: "datetime-local" },
                  {
                    key: "rules",
                    label: "活动规则",
                    type: "textarea",
                    full: true,
                  },
                ] satisfies FormField[]
              ).map((field) =>
                field.type === "boolean" ? (
                  <label
                    key={field.key}
                    className="flex min-h-14 items-center justify-between gap-3 rounded-lg border px-4 py-3"
                  >
                    <span className="text-sm font-medium">{field.label}</span>
                    <Switch
                      name={field.label}
                      aria-label={field.label}
                      checked={Boolean(form[field.key])}
                      disabled={field.disabled}
                      onCheckedChange={(value) =>
                        setForm((old) => ({ ...old, [field.key]: value }))
                      }
                    />
                  </label>
                ) : (
                  <Field
                    key={field.key}
                    field={field}
                    value={form[field.key]}
                    onChange={(value) =>
                      setForm((old) => ({ ...old, [field.key]: value }))
                    }
                  />
                )
              )}
            </div>
          </FormSection>
          {row.id && (
            <section className="space-y-4 rounded-xl border p-4">
              <div className="flex items-center justify-between gap-3">
                <h3 className="text-base font-medium">奖项配置</h3>
                <Badge
                  variant="outline"
                  className={total === 10000 ? "text-success" : "text-warning"}
                >
                  概率合计 {(total / 100).toFixed(2)}%
                </Badge>
              </div>
              <div className="admin-lottery-prize-head grid grid-cols-[34px_minmax(180px,1fr)_116px_94px_104px] gap-3 border-y bg-muted/30 px-3 py-2 text-xs font-medium text-muted-foreground">
                <span>#</span>
                <span>好礼</span>
                <span className="text-right">概率（万分比）</span>
                <span className="text-right">概率</span>
                <span className="text-right">操作</span>
              </div>
              {form.prizes.map((prize: Row, index: number) => (
                <div
                  key={index}
                  className="admin-lottery-prize-row grid grid-cols-[34px_minmax(180px,1fr)_116px_94px_104px] items-end gap-3 rounded-lg border px-3 py-3"
                >
                  <span className="pb-2 text-xs font-medium text-muted-foreground">
                    {index + 1}
                  </span>
                  <OptionPicker
                    onAvailabilityChange={(ready) =>
                      setOptionReady((old) =>
                        old[index] === ready ? old : { ...old, [index]: ready }
                      )
                    }
                    resource="lottery-rewards"
                    endpoint="/club-rewards/"
                    label={`奖项 ${index + 1}`}
                    value={prize.reward}
                    onChange={(value) =>
                      setForm((old) => ({
                        ...old,
                        prizes: old.prizes.map((entry: Row, i: number) =>
                          i === index ? { ...entry, reward: value } : entry
                        ),
                      }))
                    }
                  />
                  <Field
                    field={{
                      key: `probability-${index}`,
                      label: "概率（万分比）",
                      type: "number",
                      min: 0,
                      max: 10000,
                      step: 1,
                    }}
                    value={prize.probability}
                    onChange={(value) =>
                      setForm((old) => ({
                        ...old,
                        prizes: old.prizes.map((entry: Row, i: number) =>
                          i === index ? { ...entry, probability: value } : entry
                        ),
                      }))
                    }
                  />
                  <p className="pb-2 text-right text-sm font-medium tabular-nums">
                    {(Number(prize.probability || 0) / 100).toFixed(2)}%
                  </p>
                  <div className="flex justify-end gap-1">
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="size-8"
                      aria-label={`上移奖项 ${index + 1}`}
                      disabled={index === 0}
                      onClick={() =>
                        setForm((old) => {
                          const prizes = [...old.prizes]
                          ;[prizes[index - 1], prizes[index]] = [
                            prizes[index],
                            prizes[index - 1],
                          ]
                          return { ...old, prizes }
                        })
                      }
                    >
                      <ArrowUp className="size-3.5" />
                    </Button>
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="size-8"
                      aria-label={`下移奖项 ${index + 1}`}
                      disabled={index === form.prizes.length - 1}
                      onClick={() =>
                        setForm((old) => {
                          const prizes = [...old.prizes]
                          ;[prizes[index + 1], prizes[index]] = [
                            prizes[index],
                            prizes[index + 1],
                          ]
                          return { ...old, prizes }
                        })
                      }
                    >
                      <ArrowDown className="size-3.5" />
                    </Button>
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="size-8 text-muted-foreground hover:text-destructive"
                      aria-label={`移除奖项 ${index + 1}`}
                      onClick={() => {
                        setOptionReady({})
                        setForm((old) => ({
                          ...old,
                          prizes: old.prizes.filter(
                            (_: unknown, i: number) => i !== index
                          ),
                        }))
                      }}
                    >
                      <Trash2 className="size-3.5" />
                    </Button>
                  </div>
                </div>
              ))}
              {total !== 10000 && (
                <p
                  className="rounded-lg border border-warning/25 bg-warning/5 p-3 text-xs leading-5 text-warning"
                  role="status"
                >
                  当前奖池概率合计为 {(total / 100).toFixed(2)}%，启用前须核对为
                  100%。
                </p>
              )}
              <Button
                type="button"
                variant="outline"
                className="w-full border-dashed"
                disabled={form.prizes.length >= 20}
                onClick={() =>
                  setForm((old) => ({
                    ...old,
                    prizes: [...old.prizes, { reward: null, probability: 0 }],
                  }))
                }
              >
                添加奖项
              </Button>
            </section>
          )}
          {row.id && (
            <div className="grid gap-3 md:grid-cols-2">
              <section className="rounded-xl border p-4">
                <h3 className="flex items-center gap-2 text-sm font-semibold">
                  <Trophy className="size-4 text-warning" />
                  {row.pity?.limit ? `${row.pity.limit} 抽保底` : "体验单保底"}
                </h3>
                <p className="mt-3 text-xs font-medium">
                  {row.pity?.enabled
                    ? row.pity.target_name || row.pity.target_reward_code
                    : "保底目标未配置"}
                </p>
              </section>
              <section className="rounded-xl border p-4">
                <h3 className="flex items-center gap-2 text-sm font-semibold">
                  <ShieldCheck className="size-4 text-primary" />
                  十连保障
                </h3>
                <p className="mt-3 text-xs font-medium">
                  {row.ten_guarantee?.count ?? "—"} 抽 · 至少{" "}
                  {row.ten_guarantee?.min_non_points ?? "—"} 项非积分奖品
                </p>
                {row.ten_guarantee?.unavailable_reason && (
                  <p className="mt-2 text-[11px] leading-5 text-warning">
                    {row.ten_guarantee.unavailable_reason}
                  </p>
                )}
              </section>
            </div>
          )}
        </div>
        <LotteryDraftPreview form={form} source={row} />
      </div>
    </MutationDialog>
  )
}
