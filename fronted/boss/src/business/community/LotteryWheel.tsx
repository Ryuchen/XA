import type { Row } from "../ui"

export function LotteryWheel({
  prizes,
  rotation,
}: {
  prizes: Row[]
  rotation: number
}) {
  if (!prizes.length) return null
  const point = (degrees: number) => {
    const angle = (degrees * Math.PI) / 180
    return `${120 + 114 * Math.cos(angle)},${120 + 114 * Math.sin(angle)}`
  }
  return (
    <div className="boss-lottery-wheel" aria-hidden="true">
      <span className="boss-lottery-pointer" />
      <svg viewBox="0 0 240 240" focusable="false">
        <g
          className="boss-lottery-rotor"
          style={{ transform: `rotate(${rotation}deg)` }}
        >
          {prizes.map((prize, index) => {
            const step = 360 / prizes.length,
              start = -90 + index * step - step / 2,
              end = start + step,
              className = `boss-lottery-sector${index % 2 ? " alternate" : ""}${prize.rarity === "SSR" ? " rare" : ""}`
            return (
              <g key={prize.id}>
                {prizes.length === 1 ? (
                  <circle cx="120" cy="120" r="114" className={className} />
                ) : (
                  <path
                    d={`M120,120 L${point(start)} A114,114 0 ${step > 180 ? 1 : 0},1 ${point(end)} Z`}
                    className={className}
                  />
                )}
                <text
                  x="120"
                  y="45"
                  textAnchor="middle"
                  transform={`rotate(${index * step},120,120)`}
                >
                  {String(prize.name || "").slice(0, 7)}
                </text>
              </g>
            )
          })}
        </g>
        <circle cx="120" cy="120" r="30" className="boss-lottery-center" />
        <text x="120" y="124" textAnchor="middle" className="boss-lottery-mark">
          抽奖
        </text>
      </svg>
    </div>
  )
}
