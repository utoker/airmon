import { useEffect, useMemo, useState, type ReactNode } from 'react'
import {
  LineChart, Line, XAxis, YAxis, Tooltip,
  CartesianGrid, ResponsiveContainer, Legend,
} from 'recharts'
import { fetchReadings, type Reading, type Resolution } from './api'

const RANGES = [
  { label: 'Last hour', hours: 1 },
  { label: 'Last 6h',   hours: 6 },
  { label: 'Last 24h',  hours: 24 },
  { label: 'Last 7d',   hours: 24 * 7 },
] as const

const RESOLUTION_LABEL: Record<Resolution, string> = {
  '5s': '5-second samples',
  '1m': 'per-minute averages',
  '1h': 'hourly averages',
}

const REFRESH_MS = 5000

// A request's `since` is rounded down to this boundary, so every request in
// the same 5 minutes has the same URL. The cloud replica caches by URL
// (docs/cloud-replica.md), and with `since` to the millisecond no two
// requests would ever share one. The Pi answers each request live as before.
const SINCE_STEP_MS = 5 * 60_000

// The address the Pi serves. The replica's own address is a different one.
// The replica's data showing up at this address means the Pi could not be
// reached and the request was answered from the copy.
const LIVE_URL = 'https://airmon.utoker.com'

// One fetch's result, kept together with the window it asked for so the
// chart domain and the data never come from different refreshes.
type Snapshot = {
  since: number   // epoch ms
  until: number   // epoch ms; client clock when the request went out
  resolution: Resolution
  bucketSeconds: number
  readings: Reading[]
  fromReplica: boolean
}

type ChartRow = {
  t: number
  pm1: number | null, pm25: number | null, pm4: number | null, pm10: number | null
  pm25_max: number | null
  co2: number | null
  temp: number | null
  rh: number | null
}

export function App() {
  const [rangeHours, setRangeHours] = useState<number>(1)
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    let cancelled = false
    async function load({ showLoading }: { showLoading: boolean }) {
      if (showLoading) setLoading(true)
      try {
        const until = Date.now()
        const since = until - rangeHours * 3600_000
        const asked = Math.floor(since / SINCE_STEP_MS) * SINCE_STEP_MS
        const r = await fetchReadings(new Date(asked).toISOString())
        if (!cancelled) {
          setSnap({
            since, until,
            resolution: r.resolution,
            bucketSeconds: r.bucket_seconds,
            fromReplica: r.fromReplica,
            // The rounding asked for up to 5 minutes more than the window.
            readings: r.readings.filter(p => Date.parse(p.captured_at) >= since),
          })
          setError(null)
        }
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e))
      } finally {
        if (!cancelled && showLoading) setLoading(false)
      }
    }
    load({ showLoading: true })
    const id = setInterval(() => load({ showLoading: false }), REFRESH_MS)
    return () => { cancelled = true; clearInterval(id) }
  }, [rangeHours])

  const readings = snap?.readings ?? []
  const resolution = snap?.resolution ?? '5s'

  const chartData = useMemo(() => {
    if (!snap) return []
    // Readings further apart than this mean nothing was recorded in between.
    // An all-null row there makes each Line (connectNulls is off) break
    // instead of drawing straight across the outage.
    const maxGapMs = Math.max(2 * snap.bucketSeconds, 60) * 1000
    const rows: ChartRow[] = []
    for (const r of snap.readings) {
      const t = Date.parse(r.captured_at)
      const prev = rows.at(-1)
      if (prev && t - prev.t > maxGapMs) {
        rows.push({
          t: (prev.t + t) / 2,
          pm1: null, pm25: null, pm4: null, pm10: null, pm25_max: null,
          co2: null, temp: null, rh: null,
        })
      }
      rows.push({
        t,
        pm1: round2(r.pm1), pm25: round2(r.pm25), pm4: round2(r.pm4), pm10: round2(r.pm10),
        pm25_max: round2(r.pm25_max ?? null),
        co2: r.co2_ppm,
        temp: r.temp_c === null ? null : round2(cToF(r.temp_c)),
        rh: round2(r.rh_pct),
      })
    }
    return rows
  }, [snap])

  // Real time axis pinned to the requested window, so gaps and empty edges
  // take up the width they actually span.
  const xDomain = snap ? [snap.since, snap.until] : ['auto', 'auto']
  const spanHours = snap ? (snap.until - snap.since) / 3600_000 : rangeHours
  const fmtTime = (t: unknown) => formatTick(Number(t), spanHours)

  const latest = readings.at(-1)

  return (
    <div className="app">
      <header>
        <div className="title">
          <h1>airmon</h1>
          <p className="tagline">
            Live air quality in my apartment from a Raspberry Pi 4 and three
            sensors, sampled every 5 seconds.{' '}
            <a href="https://github.com/utoker/airmon" target="_blank" rel="noreferrer">
              Source on GitHub
            </a>
          </p>
        </div>
        <div className="controls">
          {RANGES.map(r => (
            <button
              key={r.hours}
              onClick={() => setRangeHours(r.hours)}
              className={rangeHours === r.hours ? 'active' : ''}
            >{r.label}</button>
          ))}
          <span className="status" style={{opacity: loading ? 0.5 : 1}}>
            {readings.length
              ? `${readings.length} pts · ${RESOLUTION_LABEL[resolution]}`
              : loading ? 'loading…' : 'no data'}
            {error && <span className="error"> · {error}</span>}
          </span>
        </div>
      </header>

      {snap?.fromReplica && (
        <ReplicaNotice
          failover={window.location.origin === LIVE_URL}
          newest={latest ? Date.parse(latest.captured_at) : null}
          bucketSeconds={snap.bucketSeconds}
          now={snap.until}
        />
      )}

      {latest && (
        <section className="latest">
          <Metric label="PM2.5 (µg/m³)" value={latest.pm25}
                  band={pm25Band(latest.pm25)} />
          <Metric label="CO₂ (ppm)" value={latest.co2_ppm}
                  band={latest.co2_warming ? null : co2Band(latest.co2_ppm)}
                  warn={latest.co2_warming ? 'warming up' : undefined} />
          <Metric label="Temp (°F)" value={latest.temp_c === null ? null : cToF(latest.temp_c)} />
          <Metric label="Humidity (%)" value={latest.rh_pct} />
        </section>
      )}

      <ChartCard title="Particulate matter (µg/m³)">
        <ResponsiveContainer width="100%" height={280}>
          <LineChart data={chartData}>
            <CartesianGrid strokeDasharray="3 3" />
            <XAxis dataKey="t" type="number" scale="time" domain={xDomain}
                   tickFormatter={fmtTime} minTickGap={40} />
            <YAxis />
            <Tooltip labelFormatter={fmtTime} />
            <Legend />
            <Line dataKey="pm1"  name="PM1"   dot={false} stroke="#8884d8" isAnimationActive={false} />
            <Line dataKey="pm25" name="PM2.5" dot={false} stroke="#82ca9d" isAnimationActive={false} />
            <Line dataKey="pm4"  name="PM4"   dot={false} stroke="#ffc658" isAnimationActive={false} />
            <Line dataKey="pm10" name="PM10"  dot={false} stroke="#ff7f7f" isAnimationActive={false} />
            {resolution !== '5s' && (
              <Line dataKey="pm25_max" name="PM2.5 max" dot={false}
                    stroke="#82ca9d" strokeDasharray="4 2" strokeOpacity={0.5}
                    isAnimationActive={false} />
            )}
          </LineChart>
        </ResponsiveContainer>
      </ChartCard>

      <ChartCard title="CO₂ (ppm)">
        <ResponsiveContainer width="100%" height={220}>
          <LineChart data={chartData}>
            <CartesianGrid strokeDasharray="3 3" />
            <XAxis dataKey="t" type="number" scale="time" domain={xDomain}
                   tickFormatter={fmtTime} minTickGap={40} />
            <YAxis domain={['auto', 'auto']} />
            <Tooltip labelFormatter={fmtTime} />
            <Line dataKey="co2" name="CO₂" dot={false} stroke="#8884d8" isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </ChartCard>

      <ChartCard title="Temperature & humidity">
        <ResponsiveContainer width="100%" height={220}>
          <LineChart data={chartData}>
            <CartesianGrid strokeDasharray="3 3" />
            <XAxis dataKey="t" type="number" scale="time" domain={xDomain}
                   tickFormatter={fmtTime} minTickGap={40} />
            <YAxis yAxisId="temp" domain={['auto','auto']} />
            <YAxis yAxisId="rh" orientation="right" domain={[0,100]} />
            <Tooltip labelFormatter={fmtTime} />
            <Legend />
            <Line yAxisId="temp" dataKey="temp" name="Temp °F" dot={false} stroke="#e97a5b" isAnimationActive={false} />
            <Line yAxisId="rh"   dataKey="rh"   name="RH %"   dot={false} stroke="#5eaadf" isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </ChartCard>

      <RangeReference />
    </div>
  )
}

// Shown whenever the data on screen came from the cloud replica, so nobody
// takes a copy that is minutes (or, in an outage, hours) old for live data.
function ReplicaNotice({failover, newest, bucketSeconds, now}: {
  failover: boolean        // the replica answered at the Pi's address
  newest: number | null    // start of the newest point, epoch ms
  bucketSeconds: number
  now: number
}) {
  return (
    <aside className="notice" role="status">
      <strong>
        {failover ? "The monitor at home can't be reached right now." : 'This is the cloud copy.'}
      </strong>{' '}
      {failover ? (
        <>
          You are seeing its cloud copy: averages per minute or hour, up to
          the last few minutes before it went quiet. Live readings come back
          here on their own.
        </>
      ) : (
        <>
          It keeps the history online when the monitor at home is offline. It
          holds averages per minute or hour and runs a few minutes behind.
          Live readings are at <a href={LIVE_URL}>airmon.utoker.com</a>.
        </>
      )}
      {newest !== null && <> Newest point: {describeNewest(newest, bucketSeconds, now)}.</>}
    </aside>
  )
}

// "3:31 PM (6 min ago)". The age is left out while the newest point is the
// current or the previous bucket: an hour bucket that started 40 minutes ago
// is not 40 minutes stale.
function describeNewest(newest: number, bucketSeconds: number, now: number): string {
  const when = new Date(newest).toLocaleString(undefined, now - newest >= 24 * 3600_000
    ? { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }
    : { hour: 'numeric', minute: '2-digit' })
  const ageMinutes = Math.floor((now - newest) / 60_000)
  if (ageMinutes * 60 < 2 * bucketSeconds) return when
  if (ageMinutes < 90) return `${when} (${ageMinutes} min ago)`
  if (ageMinutes < 48 * 60) return `${when} (${Math.round(ageMinutes / 60)} h ago)`
  return `${when} (${Math.round(ageMinutes / 1440)} days ago)`
}

type Band = { label: string, color: string }

function Metric({label, value, band, warn}: {
  label: string, value: number | null, band?: Band | null, warn?: string,
}) {
  return (
    <div className="metric">
      <div className="metric-label">{label}</div>
      <div className="metric-value">
        {value === null ? '—' : value.toFixed(1)}
      </div>
      {band && (
        <div className="metric-band" style={{background: band.color}}>
          {band.label}
        </div>
      )}
      {warn && <div className="metric-warn">{warn}</div>}
    </div>
  )
}

const cToF = (c: number) => c * 9 / 5 + 32

function round2(v: number | null): number | null {
  return v === null ? null : Math.round(v * 100) / 100
}

function formatTick(t: number, rangeHours: number): string {
  const d = new Date(t)
  if (rangeHours >= 24) {
    return d.toLocaleString(undefined, {
      month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
    })
  }
  return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
}

const BANDS = {
  good:      '#2f9e44',
  moderate:  '#94c123',
  sensitive: '#f59f00',
  unhealthy: '#e8590c',
  veryBad:   '#c92a2a',
  hazardous: '#7c1d6f',
} as const

function pm25Band(v: number | null): Band | null {
  if (v === null) return null
  if (v < 9)   return { label: 'Good',                     color: BANDS.good }
  if (v < 35)  return { label: 'Moderate',                 color: BANDS.moderate }
  if (v < 55)  return { label: 'Unhealthy for sensitive',  color: BANDS.sensitive }
  if (v < 125) return { label: 'Unhealthy',                color: BANDS.unhealthy }
  if (v < 225) return { label: 'Very unhealthy',           color: BANDS.veryBad }
  return              { label: 'Hazardous',                color: BANDS.hazardous }
}

function co2Band(v: number | null): Band | null {
  if (v === null) return null
  if (v < 800)  return { label: 'Great',  color: BANDS.good }
  if (v < 1000) return { label: 'Fine',   color: BANDS.moderate }
  if (v < 1500) return { label: 'Stuffy', color: BANDS.sensitive }
  if (v < 2000) return { label: 'Poor',   color: BANDS.unhealthy }
  return               { label: 'Bad',    color: BANDS.veryBad }
}

function ChartCard({title, children}: {title: string, children: ReactNode}) {
  return (
    <section className="card">
      <h2>{title}</h2>
      {children}
    </section>
  )
}

type Row = { label: string, range: string, note: string, color: string }

const PM25_ROWS: Row[] = [
  { label: 'Good',                    range: '0 – 9',     note: 'WHO 2021 & EPA 2024 target', color: BANDS.good },
  { label: 'Moderate',                range: '9 – 35',    note: 'acceptable',                 color: BANDS.moderate },
  { label: 'Unhealthy for sensitive', range: '35 – 55',   note: 'kids, elderly, asthma',      color: BANDS.sensitive },
  { label: 'Unhealthy',               range: '55 – 125',  note: 'everyone',                   color: BANDS.unhealthy },
  { label: 'Very unhealthy',          range: '125 – 225', note: '',                           color: BANDS.veryBad },
  { label: 'Hazardous',               range: '225+',      note: '',                           color: BANDS.hazardous },
]

const CO2_ROWS: Row[] = [
  { label: 'Great',  range: '< 800',       note: 'outdoor ~420 ppm; fresh room', color: BANDS.good },
  { label: 'Fine',   range: '800 – 1000',  note: 'ASHRAE-comfort ceiling',       color: BANDS.moderate },
  { label: 'Stuffy', range: '1000 – 1500', note: 'measurable focus drop',        color: BANDS.sensitive },
  { label: 'Poor',   range: '1500 – 2000', note: 'headache, fatigue',            color: BANDS.unhealthy },
  { label: 'Bad',    range: '2000+',       note: 'ventilate now',                color: BANDS.veryBad },
]

function RangeTable({title, unit, rows}: {title: string, unit: string, rows: Row[]}) {
  return (
    <div className="range-table">
      <h3>{title} <span className="range-unit">({unit})</span></h3>
      <table>
        <tbody>
          {rows.map(r => (
            <tr key={r.label}>
              <td><span className="chip" style={{background: r.color}} /></td>
              <td className="band-name">{r.label}</td>
              <td className="range-cell">{r.range}</td>
              <td className="note">{r.note}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function RangeReference() {
  return (
    <details className="ranges">
      <summary>About the ranges</summary>
      <div className="ranges-body">
        <div>
          <RangeTable title="PM2.5" unit="µg/m³" rows={PM25_ROWS} />
          <p className="pm10-note">
            PM10 uses similar bands; WHO 24h guideline is 45 µg/m³.
          </p>
        </div>
        <RangeTable title="CO₂" unit="ppm" rows={CO2_ROWS} />
      </div>
      <p className="disclaimer">
        Thresholds are for 24-hour averages; short spikes on this dashboard don't constitute a health event.
      </p>
      <div className="sources">
        <span>Sources:</span>
        <a href="https://www.who.int/news/item/22-09-2021-new-who-global-air-quality-guidelines-aim-to-save-millions-of-lives-from-air-pollution"
           target="_blank" rel="noreferrer">WHO 2021 guidelines</a>
        <a href="https://www.iqair.com/us/support/knowledge-base/KA-05074-US"
           target="_blank" rel="noreferrer">EPA 2024 AQI update</a>
        <a href="https://www.ashrae.org/file%20library/about/position%20documents/pd-on-indoor-carbon-dioxide-english.pdf"
           target="_blank" rel="noreferrer">ASHRAE indoor CO₂ position</a>
        <a href="https://pmc.ncbi.nlm.nih.gov/articles/PMC4892924/"
           target="_blank" rel="noreferrer">Allen 2016 — CO₂ &amp; cognition</a>
      </div>
    </details>
  )
}
