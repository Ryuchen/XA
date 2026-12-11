// 门店运营与权益域入口页：各子域模块已按职责拆至 ./operations/，此处仅保留薄壳导出以维持既有路由与调用契约。
export { default, OperationPage } from "./operations/OperationsShell"
export { CheckinPage } from "./operations/CheckinPage"
