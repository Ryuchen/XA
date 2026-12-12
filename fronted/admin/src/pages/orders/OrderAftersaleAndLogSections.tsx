import { Link } from "react-router"
import AddonFirstProposal from "@/components/AddonFirstProposal"
import { Status, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { formatDateTime } from "@/lib/format"
import { enumLabel } from "@/lib/labels"
import { AfterSaleWalletActions } from "@/pages/AfterSaleWalletActions"
import { NegotiationExecutionEntry } from "@/pages/NegotiationExecution"
import { NegotiationProposalEntry } from "@/pages/NegotiationProposal"
import { RecordSection as FormSection } from "../OrderRecordVisual"

export function OrderAftersaleAndLogSections({
  row,
  authRevision,
  hasPerm,
  onOperation,
}: {
  row: Row
  authRevision: number
  hasPerm: (perm: string) => boolean
  onOperation: (kind: string, row: Row) => void
}) {
  return (
    <>
      <FormSection title="售后记录" note="处理完成只结束售后，不会自动退款">
        {hasPerm("support:edit") &&
          (row.can_open_completed_negotiation === true ||
            (row.status === "IN_SERVICE" &&
              (row.payment_status === "PAID" ||
                (row.negotiation_continuation_supported === true &&
                  ["PARTIALLY_REFUNDED", "REFUNDED"].includes(
                    row.payment_status,
                  ))))) &&
          !row.is_gift_snapshot &&
          !(row.aftersales || []).some(
            (ticket: Row) => ticket.status === "OPEN",
          ) && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => onOperation("negotiation-case", row)}
            >
              登记协商售后
            </Button>
          )}
        <div className="admin-order-aftersales">
          {(row.aftersales || []).map((ticket: Row) => (
            <article key={ticket.id}>
              <div>
                <h4>售后 #{ticket.id}</h4>
                <Status value={ticket.status} />
              </div>
              <p className="text-xs text-muted-foreground">
                申请于 {formatDateTime(ticket.created_at)}
              </p>
              <p className="text-xs text-muted-foreground">
                售后范围：
                {ticket.affected_provider_account_ids?.length
                  ? (ticket.affected_provider_names || []).join("、") ||
                    "陪玩信息待核对"
                  : "整单"}
              </p>
              <div className="admin-order-aftersale-reason">
                <p>申请说明</p>
                <strong>{ticket.reason || "未填写说明"}</strong>
                {ticket.resolution && (
                  <p className="mt-3 border-t pt-3">
                    处理说明：{ticket.resolution}
                  </p>
                )}
              </div>
              <div className="mt-4 flex flex-wrap gap-2">
                <AfterSaleWalletActions
                  key={`${authRevision}:${ticket.id}`}
                  order={row}
                  ticket={ticket}
                  canHold={hasPerm("aftersale:withdraw_hold")}
                  canAdjust={hasPerm("aftersale:income_adjustment")}
                />
                {ticket.status === "OPEN" ? (
                  <>
                    {ticket.addon_payment == null &&
                      hasPerm("support:edit") &&
                      (row.status === "IN_SERVICE" ||
                        (row.status === "COMPLETED" &&
                          (!!ticket.completed_followup_supported ||
                            (!!ticket.created_at &&
                              !!row.completed_at &&
                              Date.parse(ticket.created_at) <=
                                Date.parse(row.completed_at))))) &&
                      !!ticket.affected_provider_account_ids?.length && (
                        <NegotiationProposalEntry
                          ticket={ticket}
                          open={() =>
                            onOperation("negotiation-proposal", {
                              ...row,
                              ticket,
                            })
                          }
                        />
                      )}
                    {ticket.addon_payment == null &&
                      hasPerm("order:refund") &&
                      !ticket.affected_provider_account_ids?.length && (
                        <Button
                          size="sm"
                          variant="destructive"
                          onClick={() =>
                            onOperation("refund", {
                              ...row,
                              ticketId: ticket.id,
                            })
                          }
                        >
                          退款并结案
                        </Button>
                      )}
                    {hasPerm("order:settle") && (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() =>
                          onOperation("resolve", {
                            ...row,
                            ticketId: ticket.id,
                          })
                        }
                      >
                        处理完成
                      </Button>
                    )}
                  </>
                ) : (
                  hasPerm("salary:edit") && (
                    <Button size="sm" variant="outline" asChild>
                      <Link
                        to={`/salary-activities?kind=AFTERSALE&source_id=${ticket.id}`}
                      >
                        核实售后计次
                      </Link>
                    </Button>
                  )
                )}
                {ticket.addon_payment != null &&
                  (hasPerm("order:view") || hasPerm("order:refund")) && (
                    <AddonFirstProposal
                      key={`${authRevision}:${row.id}:${ticket.id}:${ticket.client_request_id}`}
                      orderId={row.id}
                      ticket={ticket}
                    />
                  )}
                {ticket.addon_payment == null &&
                  !!ticket.affected_provider_account_ids?.length &&
                  hasPerm("order:refund") && (
                    <NegotiationExecutionEntry
                      ticket={ticket}
                      open={(proposal) =>
                        onOperation("negotiation-execution", {
                          ...row,
                          ticket,
                          proposal,
                        })
                      }
                    />
                  )}
              </div>
            </article>
          ))}
        </div>
        {!(row.aftersales || []).length && (
          <p className="text-sm text-muted-foreground">暂无售后记录。</p>
        )}
      </FormSection>
      <FormSection title="状态流水" note="订单操作与状态变化记录">
        <ol className="admin-record-timeline">
          {(row.logs || []).map((log: Row, index: number) => (
            <li key={log.id || index}>
              <div>
                <strong>
                  {log.action_display || log.action || "状态更新"}
                </strong>
                <p>
                  {[
                    log.from_status ? enumLabel(log.from_status) : "",
                    log.to_status ? `→ ${enumLabel(log.to_status)}` : "",
                    log.operator_name,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
                {log.reason && <p>{log.reason}</p>}
              </div>
              <time>{formatDateTime(log.created_at)}</time>
            </li>
          ))}
        </ol>
        {!(row.logs || []).length && (
          <p className="text-sm text-muted-foreground">暂无状态流水。</p>
        )}
      </FormSection>
    </>
  )
}
