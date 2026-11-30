import { COIN_UNIT, formatMoney, formatDateTime, parseCoinAmount, parseRmbFen, toCoin, toRawAmount, type CoinUnitsPerCoin } from "@xa/shared"
export const amountToXaCoin = formatMoney
export const amountToCoinNumber = toCoin
export const xaCoinToAmount = toRawAmount
export { formatDateTime }
export function parseRuleCoinAmount(value: number | string, units: CoinUnitsPerCoin) {
  const text = String(value).trim()
  const validZero = units === COIN_UNIT ? /^0(?:\.0)?$/ : /^0(?:\.0{1,2})?$/
  const amount = parseCoinAmount(text, units)
  const limit = 2147483647 * (units / COIN_UNIT)
  return (amount > 0 || validZero.test(text)) && amount <= limit ? amount : undefined
}
export function parseDepositTarget(value: string, units: CoinUnitsPerCoin) {
  const fen = parseRmbFen(value.trim())
  return fen > 0 && fen <= 2147483647 ? fen * (units / COIN_UNIT) : undefined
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
