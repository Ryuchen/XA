import { useState } from "react"
import { ChevronDown, Layers3 } from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Feedback, LoadingPanel, useLoad, type Row } from "@/components/business"
import { request } from "@/api/request"

export function QualificationScopeSummary() {
  const [expanded, setExpanded] = useState(false)
  const result = useLoad(
    async () => (await request<Row>({ url: "/qualification-options/" })).data
  )
  const data = result.data
  return (
    <section className="overflow-hidden rounded-xl border bg-card text-sm leading-5 shadow-sm">
      <header className="flex flex-wrap items-center justify-between gap-3 p-6">
        <div>
          <h2 className="flex items-center gap-2 text-base font-medium">
            <Layers3 className="size-4 text-primary" />
            接单档位与自动抽成
          </h2>
          <p className="mt-1 text-xs text-muted-foreground">
            同范围高档可接低档
          </p>
        </div>
        <Button
          variant="outline"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? "收起规则" : "查看规则"}
          <ChevronDown
            className={
              expanded
                ? "size-4 rotate-180 transition-transform"
                : "size-4 transition-transform"
            }
          />
        </Button>
      </header>
      {expanded && (
        <div className="border-t p-6">
          <Feedback message={result.error} retry={result.reload} />
          {result.loading && !data ? (
            <LoadingPanel />
          ) : (
            data && (
              <div className="grid gap-3 lg:grid-cols-2">
                {(data.scopes || []).map((scope: Row, index: number) => (
                  <section
                    key={index}
                    className="rounded-xl border bg-muted/20 p-4"
                  >
                    <h3 className="text-sm font-medium">
                      {(data.kinds || []).find(
                        (item: Row) => item.value === scope.provider_kind
                      )?.label || scope.provider_kind}{" "}
                      ·{" "}
                      {(data.platforms || []).find(
                        (item: Row) => item.value === scope.platform
                      )?.label || scope.platform}{" "}
                      ·{" "}
                      {(
                        {
                          CONFIDENTIAL: "机密",
                          TOP_SECRET: "绝密",
                          ANY: "不限难度",
                        } as Row
                      )[scope.security_level] || scope.security_level}
                    </h3>
                    <ul className="mt-3 flex flex-wrap gap-2">
                      {(scope.grades || []).map((grade: Row) => (
                        <li
                          key={grade.value}
                          className="flex min-w-28 items-center justify-between gap-3 rounded-lg border bg-card px-3 py-2 text-xs"
                        >
                          <span>{grade.label}</span>
                          <strong className="text-primary tabular-nums">
                            {grade.commission_rate == null
                              ? "按项目"
                              : String(grade.commission_rate) + "%"}
                          </strong>
                        </li>
                      ))}
                    </ul>
                  </section>
                ))}
              </div>
            )
          )}
        </div>
      )}
    </section>
  )
}
