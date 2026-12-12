// 商品、玩法与营销目录域入口页：各子域模块已按职责拆至 ./catalog/，此处仅保留薄壳导出以维持既有路由与跨页调用契约。
export type { ResourceField, ResourceSpec } from "./catalog/catalog-shared"
export {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "./catalog/SourcePrimitives"
export { ResourcePage } from "./catalog/ResourcePage"
export { ResourceEditor } from "./catalog/ResourceEditor"
export { resourceSpecs } from "./catalog/resource-specs"
export { ServicesPage } from "./catalog/ServicesPage"
export { PromotionsPage } from "./catalog/PromotionsPage"
export { CouponsPage } from "./catalog/CouponsPage"
export { BannersPage } from "./catalog/BannersPage"
