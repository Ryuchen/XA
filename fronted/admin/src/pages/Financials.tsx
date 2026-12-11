// 财务与资金台账域入口页：各子域模块已按职责拆至 ./financials/，此处仅保留薄壳导出以维持既有路由与调用契约。
export { FinancialHeader, FinancialStats, FinancialSection } from "./financials/FinancialShared"
export { ReportsPage } from "./financials/ReportsPage"
export { WithdrawalsPage } from "./financials/WithdrawalsPage"
export { WithdrawConfig } from "./financials/WithdrawConfig"
export { WalletsPage } from "./financials/WalletsPage"
export { RecordsPage } from "./financials/RecordsPage"
