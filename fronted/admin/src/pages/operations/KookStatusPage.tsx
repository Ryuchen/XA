import { request } from "@/api/request"
import {
  DataPageState,
  RefreshButton,
  Status,
  useLoad,
  type Row,
} from "@/components/business"
import { DataValue } from "@/components/page-data-state"
import {
  Clock3,
  Headphones,
  Link2,
  ListFilter,
  Settings2,
  UserCheck,
} from "@/components/ui/icons"
import { formatDateTime } from "@/lib/format"
import { SourcePageHeader } from "@/pages/Catalog"

export function KookStatusPage() {
  const result = useLoad(
    async () => (await request<Row>({ url: "/kook-points-status/" })).data
  )
  const data = result.data
  const enabled = typeof data?.enabled === "boolean" ? data.enabled : null
  const connected = typeof data?.connected === "boolean" ? data.connected : null
  const missing =
    !data && result.loading
      ? "loading"
      : !data && result.error
        ? "error"
        : "unread"
  const states = [
    {
      label: "启用状态",
      icon: Settings2,
      value: (
        <Status
          value={enabled}
          readState={enabled === null ? missing : undefined}
        />
      ),
      note: "本店 KOOK 积分接入开关",
    },
    {
      label: "连接状态",
      icon: Link2,
      value: (
        <Status
          value={connected ? "CONNECTED" : "DISCONNECTED"}
          tone={connected ? "success" : enabled ? "warning" : "muted"}
          readState={connected === null ? missing : undefined}
        />
      ),
      note: "以服务端最近心跳校验为准",
    },
    {
      label: "最近运行记录",
      icon: Clock3,
      value:
        data?.status === undefined ? (
          <Status readState={missing} />
        ) : (
          <span>{data.status || "暂无运行记录"}</span>
        ),
      note: "最近上报内容，当前连接见左侧",
    },
  ]
  const metrics = [
    {
      label: "语音频道",
      value: data?.channel_count ?? "—",
      unit: "个",
      icon: Headphones,
    },
    {
      label: "绑定会员",
      value: data?.binding_count ?? "—",
      unit: "人",
      icon: UserCheck,
    },
    {
      label: "绑定陪玩",
      value: data?.provider_count ?? "—",
      unit: "人",
      icon: Headphones,
    },
    {
      label: "最近心跳",
      value: data?.heartbeat_at
        ? formatDateTime(data.heartbeat_at)
        : data?.heartbeat_at === null
          ? "暂无心跳"
          : "—",
      unit: "",
      icon: Clock3,
    },
  ]

  return (
    <DataPageState
      loading={result.loading}
      hasSnapshot={!!data}
      error={result.error}
      retry={result.reload}
      skeleton="kook-status"
    >
      <div className="space-y-4">
        <SourcePageHeader title="KOOK 积分状态">
          <RefreshButton loading={result.loading} reload={result.reload} />
        </SourcePageHeader>
        <section
          className="admin-kook-overview"
          aria-labelledby="kook-overview-title"
          aria-busy={result.loading}
        >
          <header className="admin-kook-heading">
            <h2 id="kook-overview-title">
              <Link2 className="size-4 text-primary" aria-hidden="true" />
              接入运行概况
            </h2>
            <span>本店接入与采集快照</span>
          </header>
          <dl className="admin-kook-states">
            {states.map((item) => (
              <div key={item.label}>
                <dt>
                  <item.icon className="size-4" aria-hidden="true" />
                  {item.label}
                </dt>
                <dd>{item.value}</dd>
                <p>{item.note}</p>
              </div>
            ))}
          </dl>
          <dl className="admin-kook-metrics">
            {metrics.map((item) => (
              <div key={item.label}>
                <dt>
                  <item.icon className="size-4" aria-hidden="true" />
                  {item.label}
                </dt>
                <dd>
                  <DataValue>{item.value}</DataValue>
                  {item.unit && <small>{item.unit}</small>}
                </dd>
              </div>
            ))}
          </dl>
        </section>
        <section
          className="admin-kook-rules"
          aria-labelledby="kook-rules-title"
        >
          <h2 id="kook-rules-title">
            <ListFilter className="size-4 text-primary" aria-hidden="true" />
            计分规则
          </h2>
          <p>
            <DataValue>{data?.rules || "—"}</DataValue>
          </p>
        </section>
      </div>
    </DataPageState>
  )
}
