import { COIN_UNIT, formatMoney, formatDateTime, parseCoinAmount, toCoin, toRawAmount, type CoinUnitsPerCoin } from "@xa/shared"
export const amountToXaCoin = formatMoney
export const amountToCoinNumber = toCoin
export const xaCoinToAmount = toRawAmount
export { formatDateTime }
export function parseWithdrawRuleAmount(value: number | string, units: CoinUnitsPerCoin) {
  const text = String(value).trim()
  const validZero = units === COIN_UNIT ? /^0(?:\.0)?$/ : /^0(?:\.0{1,2})?$/
  const amount = parseCoinAmount(text, units)
  const limit = 2147483647 * (units / COIN_UNIT)
  return (amount > 0 || validZero.test(text)) && amount <= limit ? amount : undefined
}
export const numberText = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value)
    ? value.toLocaleString("zh-CN")
    : "—"
export const identity = (value: any) =>
  value?.nickname ||
  value?.username ||
  value?.name ||
  (value?.id ? `#${value.id}` : "—")
export const providerNames = (order: any) =>
  (order.providers || order.order_providers || [])
    .map(
      (person: any) =>
        person.nickname ||
        person.provider_name ||
        person.provider_nickname ||
        person.provider?.nickname ||
        person.provider?.username
    )
    .filter(Boolean)
    .join(" / ") ||
  order.provider_name ||
  order.provider_nickname ||
  "待安排"
