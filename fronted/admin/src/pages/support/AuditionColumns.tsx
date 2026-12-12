import {
  CalendarClock,
  FileText,
  Gamepad2,
  Headset,
  UserRound,
  UsersRound,
} from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Status, type Column, type Row } from "@/components/business"
import { formatDateTime } from "@/lib/format"

function bindingCell(row: Row, role: "boss" | "provider") {
  const current = row[`${role}_binding`]
  const Icon = role === "boss" ? UserRound : UsersRound
  return (
    <div>
      <div className="flex items-center gap-2">
        <Icon className="size-4 shrink-0 text-primary" />
        <strong className="text-xs font-medium">
          {current?.name || row[`${role}_user_name`] || (current === undefined ? <Status readState="unread" /> : "未绑定")}
        </strong>
      </div>
      {current?.name && (
        <p className="mt-1 text-[11px] text-muted-foreground">
          {[current.account_no, current.username].filter(Boolean).join(" · ")}
        </p>
      )}
      {current?.kind === "legacy" && (
        <p className="mt-1 text-[11px] text-warning">历史绑定，需核对账号</p>
      )}
      {current?.kind === "account" && current.available === false && (
        <p className="mt-1 text-[11px] text-warning">绑定账号当前不可登录</p>
      )}
      {current?.otp_required && (
        <p className="mt-1 text-[11px] text-muted-foreground">
          需账号和验证器登录
        </p>
      )}
      {row[`${role}_url_placeholder`] && (
        <p className="mt-1 text-[11px] text-warning">入口域名待配置</p>
      )}
    </div>
  )
}

export function buildSignupColumns({
  hasPerm,
  onAction,
}: {
  hasPerm: (perm: string) => boolean
  onAction: (operation: { kind: string; row: Row }) => void
}): Column[] {
  return [
    {
      key: "link_title",
      label: "活动 / 报名编号",
      render: (row) => (
        <div className="flex items-start gap-3">
          <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-primary/10 text-primary">
            <FileText className="size-4" />
          </span>
          <div>
            <p className="text-sm font-medium">
              {row.link_title || "—"}
            </p>
            <p className="mt-1 text-[10px] text-muted-foreground">
              报名 #{row.id} · 活动 #{row.link}
            </p>
          </div>
        </div>
      ),
    },
    {
      key: "applicant_name",
      label: "报名人 / 账号",
      render: (row) => (
        <div>
          <p className="flex items-center gap-2 font-medium">
            <UserRound className="size-4 shrink-0 text-primary" />
            {row.applicant_name || "—"}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {[row.applicant_no, row.applicant_username]
              .filter(Boolean)
              .join(" · ") || "—"}
          </p>
        </div>
      ),
    },
    {
      key: "game",
      label: "游戏 / 联系方式",
      render: (row) => (
        <div>
          <p className="flex items-center gap-2 text-xs">
            <Gamepad2 className="size-4 shrink-0 text-primary" />
            {row.game || "—"}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            联系 {row.contact || "—"}
          </p>
          {row.remark && (
            <p className="mt-2 text-xs leading-5 text-muted-foreground">
              {row.remark}
            </p>
          )}
        </div>
      ),
    },
    {
      key: "status",
      label: "审核 / 提交时间",
      align: "center",
      render: (row) => (
        <div>
          <Status
            value={row.status}
            label={row.status_display}
            tone={
              row.status === "APPROVED"
                ? "success"
                : row.status === "REJECTED"
                  ? "destructive"
                  : "primary"
            }
          />
          <p className="mt-2 flex items-center justify-center gap-2 text-[11px] whitespace-nowrap text-muted-foreground">
            <CalendarClock className="size-3.5 shrink-0" />
            {formatDateTime(row.created_at)}
          </p>
          {row.audit_remark && (
            <p className="mt-2 text-xs leading-5 text-muted-foreground">
              {row.audit_remark}
            </p>
          )}
        </div>
      ),
    },
    {
      key: "actions",
      label: "操作",
      render: (row) => (
        <div className="flex justify-end gap-2">
          <Button
            actionTone="read"
            size="sm"
            variant="outline"
            onClick={() => onAction({ kind: "detail", row })}
          >
            详情
          </Button>
          {row.status === "PENDING" &&
            hasPerm("audition:signup_audit") && (
              <>
                <Button
                  actionTone="approve"
                  size="sm"
                  variant="default"
                  onClick={() =>
                    onAction({ kind: "approve", row })
                  }
                >
                  通过
                </Button>
                <Button
                  actionTone="reject"
                  size="sm"
                  variant="ghost"
                  className="text-destructive hover:text-destructive"
                  onClick={() =>
                    onAction({ kind: "reject", row })
                  }
                >
                  驳回
                </Button>
              </>
            )}
        </div>
      ),
    },
  ]
}

export function buildLinkColumns({
  hasPerm,
  onEdit,
  onAction,
}: {
  hasPerm: (perm: string) => boolean
  onEdit: (row: Row) => void
  onAction: (operation: { kind: string; row: Row }) => void
}): Column[] {
  return [
    {
      key: "title",
      label: "试音活动",
      render: (row) => (
        <div className="flex items-start gap-3">
          <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-primary/10 text-primary">
            <Headset className="size-5" />
          </span>
          <div>
            <p className="text-sm font-medium">{row.title}</p>
            <p className="mt-1 text-[10px] text-muted-foreground">
              活动 #{row.id} · {formatDateTime(row.created_at)}
            </p>
            {row.remark && (
              <p className="mt-1 text-xs leading-5 text-muted-foreground">
                {row.remark}
              </p>
            )}
          </div>
        </div>
      ),
    },
    {
      key: "boss_binding",
      label: "老板入口",
      render: (row) => bindingCell(row, "boss"),
    },
    {
      key: "provider_binding",
      label: "陪玩入口",
      render: (row) => bindingCell(row, "provider"),
    },
    {
      key: "entry_status",
      label: "状态 / 有效期",
      align: "center",
      render: (row) => (
        <div>
          <Status
            value={row.entry_status ?? row.is_active}
            tone={
              row.entry_status === "ACTIVE"
                ? "success"
                : row.entry_status === "EXPIRED"
                  ? "warning"
                  : "muted"
            }
            label={
              row.entry_status
                ? ({ ACTIVE: "启用", EXPIRED: "已过期", DISABLED: "停用" } as Record<string, string>)[row.entry_status]
                : row.is_active == null
                  ? undefined
                  : row.is_active
                    ? "启用"
                    : "停用"
            }
          />
          <p className="mt-2 flex items-center justify-center gap-2 text-[11px] whitespace-nowrap text-muted-foreground">
            <CalendarClock className="size-3.5 shrink-0" />
            {row.expire_at
              ? formatDateTime(row.expire_at)
              : row.expire_at === null ? "长期有效" : "—"}
          </p>
        </div>
      ),
    },
    {
      key: "actions",
      label: "操作",
      render: (row) => (
        <div className="flex flex-wrap justify-end gap-2">
          {hasPerm("audition:edit") && (
            <>
              <Button
                actionTone="edit"
                size="sm"
                variant="outline"
                onClick={() => onEdit(row)}
              >
                编辑
              </Button>
            </>
          )}
          {hasPerm("audition:bind_boss") && (
            <>
              <Button
                actionTone="edit"
                size="sm"
                variant="ghost"
                onClick={() =>
                  onAction({ kind: "bind-boss", row })
                }
              >
                绑定老板
              </Button>
            </>
          )}
          {hasPerm("audition:bind_provider") && (
            <>
              <Button
                actionTone="edit"
                size="sm"
                variant="ghost"
                onClick={() =>
                  onAction({ kind: "bind-provider", row })
                }
              >
                绑定陪玩
              </Button>
            </>
          )}
          <Button
            actionTone="read"
            size="sm"
            variant="ghost"
            onClick={() => onAction({ kind: "links", row })}
          >
            查看入口
          </Button>
          {hasPerm("audition:delete") && (
            <Button
              actionTone="reject"
              size="sm"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              onClick={() =>
                onAction({ kind: "delete", row })
              }
            >
              删除
            </Button>
          )}
        </div>
      ),
    },
  ]
}
