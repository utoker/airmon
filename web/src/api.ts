export type Reading = {
  captured_at: string
  pm1: number | null
  pm25: number | null
  pm4: number | null
  pm10: number | null
  co2_ppm: number | null
  co2_warming: 0 | 1
  temp_c: number | null
  rh_pct: number | null
  // Present on aggregate tiers (1m, 1h); absent on raw (5s).
  pm25_min?: number | null
  pm25_max?: number | null
  co2_max?: number | null
  n?: number
}

export type Resolution = '5s' | '1m' | '1h'

export type ReadingsResponse = {
  resolution: Resolution
  bucket_seconds: number
  count: number
  readings: Reading[]
}

// What fetchReadings adds to the server's answer.
export type FetchedReadings = ReadingsResponse & {
  // True when the cloud replica answered and not the Pi. The replica says so
  // in a response header (SOURCE_HEADER in server/app/main.py); the body is
  // the same from both. It happens at the replica's own address, and at the
  // main address while the Pi can't be reached.
  fromReplica: boolean
}

export async function fetchReadings(
  sinceIso: string,
  untilIso?: string,
): Promise<FetchedReadings> {
  const url = new URL('/api/readings', window.location.origin)
  url.searchParams.set('since', sinceIso)
  if (untilIso) url.searchParams.set('until', untilIso)
  const res = await fetch(url)
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  const body = await res.json() as ReadingsResponse
  return { ...body, fromReplica: res.headers.get('x-airmon-source') === 'replica' }
}
