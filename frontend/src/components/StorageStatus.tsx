import { useQuery } from '@tanstack/react-query'
import { apiFetch } from '@/api/client'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { Progress } from '@/components/ui/progress'

type Volume = {
  available: boolean
  ram_backed: boolean | null
  total_bytes: number | null
  used_bytes: number | null
  free_bytes: number | null
  used_percent: number | null
  status: string
  quota_bytes?: number
  high_watermark_percent?: number
  resume_watermark_percent?: number
}
type Storage = {
  checked_at: string
  downloads: Volume
  staging: Volume
  candidate_window: number
  batch_accepted_target: number
}
const bytes = (value: number | null | undefined) => {
  if (value == null) return 'Unavailable'
  const unit = value >= 1024 ** 3 ? 3 : 2
  return `${(value / 1024 ** unit).toFixed(1)} ${unit === 3 ? 'GiB' : 'MiB'}`
}

export function StorageStatus() {
  const { data, isError, isPending, isFetching, refetch } = useQuery({
    queryKey: ['storage-status'],
    queryFn: () => apiFetch<Storage>('/api/v1/curation/stats/storage'),
    refetchInterval: 15000,
    retry: false,
  })
  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle>Storage & filtering flow</CardTitle>
          <button type="button" onClick={() => refetch()} disabled={isFetching} className="text-xs text-primary disabled:opacity-50">
            {isFetching ? 'Updating…' : 'Refresh storage'}
          </button>
        </div>
        <CardDescription>
          Download ZIPs / images → SSD cache → candidate batches → RAM filtering & staging → durable storage / NAS
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4" aria-live="polite">
        {isPending && <p className="text-sm text-muted-foreground">Checking storage…</p>}
        {isError && <p className="text-sm text-destructive">Storage update failed. {data ? 'Last readings below are stale.' : 'Storage status is unavailable.'}</p>}
        {data && <>
          <div className="grid gap-4 md:grid-cols-2">
            {([
              ['Download volume', data.downloads, false],
              ['RAM staging', data.staging, true],
            ] as const).map(([title, volume, ram]) => {
              const capacity = ram && volume.ram_backed && volume.total_bytes != null
                ? Math.min(volume.total_bytes, volume.quota_bytes ?? volume.total_bytes)
                : volume.total_bytes
              const percent = ram && volume.ram_backed && capacity
                ? (volume.used_bytes ?? 0) / capacity * 100 : volume.used_percent
              return <div key={title} className="space-y-2 rounded-md border p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-sm font-medium">{title}</span>
                  <Badge variant={['critical', 'misconfigured', 'unavailable'].includes(volume.status) ? 'destructive' : 'secondary'}>
                    {volume.status}
                  </Badge>
                </div>
                {volume.available ? <>
                  <Progress value={Math.min(100, percent ?? 0)} aria-label={`${title} usage`} />
                  <p className="text-sm">{bytes(volume.used_bytes)} used / {bytes(capacity)} · {percent?.toFixed(1)}%</p>
                  <p className="text-xs text-muted-foreground">
                    {ram ? (volume.ram_backed ? `RAM-backed · pause threshold ${volume.high_watermark_percent}%, resume below ${volume.resume_watermark_percent}%` : 'Staging is disk-backed; check the RAM mount.')
                      : `${bytes(volume.free_bytes)} available · filesystem-wide usage, including other data`}
                  </p>
                </> : <p className="text-sm text-muted-foreground">Storage path unavailable</p>}
              </div>
            })}
          </div>
          <p className="text-xs text-muted-foreground">
            Default candidate window: {data.candidate_window} images · accepted batch target: {data.batch_accepted_target} images.
            {' '}Job settings may override these defaults. Accepted files leave RAM after durable local persistence or verified NAS transfer.
          </p>
          <p className="text-xs text-muted-foreground">
            {isError ? 'Last successful reading' : 'Updated'} {new Date(data.checked_at).toLocaleTimeString()} · refreshes every 15 seconds.
            {' '}Capacity readings do not confirm that a job is progressing.
          </p>
        </>}
      </CardContent>
    </Card>
  )
}
