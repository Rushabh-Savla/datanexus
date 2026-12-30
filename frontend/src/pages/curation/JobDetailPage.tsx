import { useState, useEffect, useCallback } from 'react'
import { Link, useParams, useLocation, useSearchParams } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { Topbar } from '@/components/layout/Topbar'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { ConnectionStatusBadge } from '@/components/layout/ConnectionStatusBadge'
import { JobSummaryCard } from '@/components/jobs/JobSummaryCard'
import { JobSourceTaskTable } from '@/components/jobs/JobSourceTaskTable'
import { JobPhaseBanner } from '@/components/jobs/JobPhaseBanner'
import { JobControlBar } from '@/components/jobs/JobControlBar'
import { JobEventLog } from '@/components/jobs/JobEventLog'
import { DeleteJobDialog } from '@/components/jobs/DeleteJobDialog'
import { EditJobDialog } from '@/components/jobs/EditJobDialog'
import { useJob } from '@/hooks/useJob'
import { useJobProgress } from '@/hooks/useJobProgress'
import { useJobProgressSocket } from '@/hooks/useJobProgressSocket'
import { getJobActions } from '@/lib/transitions'
import { JOB_TERMINAL_STATUSES } from '@/api/types'
import {
  getHandoffStatus,
  sendJobToAnnotation,
  getJobAnnotationSummary,
  createJobAnnotationBatches,
  listUsers,
  HandoffStatus,
  JobAnnotationSummary,
  UserRecord,
} from '@/api/annotation'
import { SendIcon, CheckCircleIcon, UserPlusIcon, ArrowUpRightIcon, Loader2Icon } from 'lucide-react'

export function JobDetailPage() {
  const { jobId } = useParams<{ jobId: string }>()
  const location = useLocation()
  const [searchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const { data: job, isLoading, error } = useJob(jobId)
  const { status: connectionStatus, events, filtering } = useJobProgressSocket(jobId)
  const [handoff, setHandoff] = useState<HandoffStatus | null>(null)
  const [handoffLoading, setHandoffLoading] = useState(false)
  const [summary, setSummary] = useState<JobAnnotationSummary | null>(null)
  const [assignOpen, setAssignOpen] = useState(false)
  const [annotators, setAnnotators] = useState<UserRecord[]>([])
  const [selectedAnnotatorId, setSelectedAnnotatorId] = useState<string>('')
  const [batchSize, setBatchSize] = useState<string>('100')
  const [totalCount, setTotalCount] = useState<string>('100')
  const [creatingBatches, setCreatingBatches] = useState(false)

  const locationState = location.state as { fromProjectId?: string } | null
  const backProjectId = locationState?.fromProjectId || searchParams.get('projectId') || job?.project_id

  const refreshAnnotationState = useCallback(async () => {
    if (!jobId) return
    try {
      const [h, s] = await Promise.all([
        getHandoffStatus(jobId).catch(() => null),
        getJobAnnotationSummary(jobId).catch(() => null),
      ])
      if (h) setHandoff(h)
      if (s) {
        setSummary(s)
        if (s.eligible_job_images > 0) {
          setBatchSize((prev) => {
            const n = Number(prev)
            if (!n || n > s.eligible_job_images) return String(Math.min(100, s.eligible_job_images))
            return prev
          })
          setTotalCount((prev) => {
            const n = Number(prev)
            if (!n || n > s.eligible_job_images) return String(Math.min(100, s.eligible_job_images))
            return prev
          })
        }
      }
    } catch {
      // ignore non-fatal load issues
    }
  }, [jobId])

  useEffect(() => {
    void refreshAnnotationState()
  }, [refreshAnnotationState, job?.status])

  useEffect(() => {
    listUsers()
      .then((all) => {
        const activeAnnotators = all.filter((u) => u.is_active && u.role === 'ANNOTATOR')
        setAnnotators(activeAnnotators)
        if (activeAnnotators.length > 0) {
          setSelectedAnnotatorId((prev) => prev || String(activeAnnotators[0].id))
        }
      })
      .catch(() => {})
  }, [])

  useEffect(() => {
    if (!jobId || handoff?.preparation_status !== 'QUEUED') return
    const timer = window.setInterval(() => {
      void refreshAnnotationState()
    }, 5000)
    return () => window.clearInterval(timer)
  }, [jobId, handoff?.preparation_status, refreshAnnotationState])

  const handleSendToAnnotation = async () => {
    if (!jobId) return
    setHandoffLoading(true)
    try {
      const res = await sendJobToAnnotation(jobId)
      toast.success(res.message || 'Job sent for annotation validation.')
      await refreshAnnotationState()
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : 'Failed to send job for annotation')
    } finally {
      setHandoffLoading(false)
    }
  }

  const handleCreateBatches = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!jobId || !selectedAnnotatorId) {
      toast.error('Please select an annotator')
      return
    }
    const bSize = Math.max(1, parseInt(batchSize, 10) || 0)
    const tCount = Math.max(1, parseInt(totalCount, 10) || bSize)
    if (!bSize) {
      toast.error('Enter a valid batch size')
      return
    }

    setCreatingBatches(true)
    try {
      const res = await createJobAnnotationBatches(jobId, {
        annotator_id: Number(selectedAnnotatorId),
        batch_size: bSize,
        total_count: tCount,
      })
      toast.success(res.message)
      await refreshAnnotationState()
      setAssignOpen(false)
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : 'Failed to create batches')
    } finally {
      setCreatingBatches(false)
    }
  }

  // Progress polling is a fallback: disabled while the socket is genuinely
  // connected, re-enabled at a 3s interval whenever it isn't (connecting,
  // reconnecting, or given up in favor of pure polling).
  useJobProgress(jobId, connectionStatus === 'connected' ? false : 3_000)

  const parsedBatchSize = Math.max(1, parseInt(batchSize, 10) || 1)
  const parsedTotal = Math.max(1, Math.min(parseInt(totalCount, 10) || parsedBatchSize, summary?.eligible_job_images || 0))
  const previewBatchCount = summary?.eligible_job_images ? Math.ceil(parsedTotal / parsedBatchSize) : 0

  return (
    <>
      <Topbar
        title="Job detail"
        left={
          <div className="flex items-center gap-1">
            {backProjectId && (
              <Button asChild variant="ghost" size="sm" className="px-2">
                <Link to={`/projects/${backProjectId}?tab=runs`}>Runs</Link>
              </Button>
            )}
            <Button asChild variant="ghost" size="sm" className="px-2">
              <Link to="/jobs">Jobs</Link>
            </Button>
          </div>
        }
        right={
          job && (
            <>
              {!JOB_TERMINAL_STATUSES.includes(job.status) && <ConnectionStatusBadge status={connectionStatus} />}
              {getJobActions(job.status).canEdit && <EditJobDialog job={job} />}
              <JobControlBar jobId={job.id} status={job.status} />
              {getJobActions(job.status).canDelete && (
                <DeleteJobDialog jobId={job.id} jobLabel={job.name || job.query} />
              )}
              <Button asChild variant="outline" size="sm" className="whitespace-nowrap">
                <Link to={`/jobs/${job.id}/assets`}>View assets</Link>
              </Button>
              {handoff?.preparation_status === 'READY' && (
                <>
                  <Button asChild variant="outline" size="sm" className="whitespace-nowrap">
                    <Link to={backProjectId ? `/projects/${backProjectId}?tab=dataset` : `/annotation/datasets/${handoff.dataset_id}`}>
                      <CheckCircleIcon className="mr-1.5 size-3.5" /> Open Dataset
                    </Link>
                  </Button>
                  <Button
                    size="sm"
                    className="whitespace-nowrap"
                    onClick={() => {
                      void refreshAnnotationState()
                      setAssignOpen(true)
                    }}
                  >
                    <UserPlusIcon className="mr-1.5 size-3.5" /> Assign to Annotator
                  </Button>
                </>
              )}
              {handoff?.preparation_status === 'QUEUED' && (
                <span className="text-xs text-muted-foreground">Preparing dataset</span>
              )}
              {(handoff?.preparation_status === 'ERROR' || (!handoff?.dataset_id && ['completed', 'completed_partial'].includes(job.status))) && (
                <Button size="sm" onClick={handleSendToAnnotation} disabled={handoffLoading}>
                  <SendIcon className="mr-1.5 size-3.5" />
                  {handoffLoading ? 'Queueing…' : handoff?.preparation_status === 'ERROR' ? 'Retry Preparation' : 'Prepare for Annotation'}
                </Button>
              )}
            </>
          )
        }
      />

      <div className="flex flex-col gap-4 page-gutter">
        {isLoading && <Skeleton className="h-40 w-full" />}

        {error && (
          <p className="rounded-md border border-line-red bg-red-lightest p-4 text-sm text-red-text">
            Failed to load job: {error instanceof Error ? error.message : 'Unknown error'}
          </p>
        )}

        {job && (
          <>
            <JobSummaryCard
              job={job}
              onJobUpdated={() => {
                queryClient.invalidateQueries({ queryKey: ['job', jobId] })
              }}
            />

            <JobPhaseBanner job={job} filtering={filtering} />

            <Card>
              <CardHeader>
                <CardTitle>Per-source breakdown</CardTitle>
              </CardHeader>
              <CardContent className="px-0">
                <JobSourceTaskTable sourceTasks={job.source_tasks} jobStatus={job.status} />
              </CardContent>
            </Card>

            <JobEventLog events={events} />
          </>
        )}
      </div>

      {/* Assign to Annotator Modal (Job-Isolated) */}
      <Dialog open={assignOpen} onOpenChange={setAssignOpen}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <UserPlusIcon className="size-5 text-primary" />
              Assign Annotation Task
            </DialogTitle>
          </DialogHeader>

          <form onSubmit={handleCreateBatches} className="space-y-4">
            <div className="rounded-md border bg-muted/30 px-3 py-2 text-xs flex items-center justify-between">
              <span className="text-muted-foreground">
                Available Unassigned Images (This Job Only):
              </span>
              <strong className="text-sm text-primary font-mono">
                {summary?.eligible_job_images ?? 0} / {summary?.prepared_job_images ?? 0}
              </strong>
            </div>

            {(summary?.eligible_job_images ?? 0) > 0 ? (
              <>
                <div className="space-y-1.5">
                  <Label>Annotator *</Label>
                  <Select value={selectedAnnotatorId} onValueChange={setSelectedAnnotatorId}>
                    <SelectTrigger>
                      <SelectValue placeholder={annotators.length ? 'Select annotator...' : 'No active annotators found'} />
                    </SelectTrigger>
                    <SelectContent>
                      {annotators.map((a) => (
                        <SelectItem key={a.id} value={String(a.id)}>
                          {a.username}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>

                <div className="grid grid-cols-2 gap-3">
                  <div className="space-y-1.5">
                    <Label htmlFor="job-modal-batch-size">Images per Batch *</Label>
                    <Input
                      id="job-modal-batch-size"
                      type="number"
                      min={1}
                      max={summary?.eligible_job_images || 5000}
                      value={batchSize}
                      onChange={(e) => setBatchSize(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between">
                      <Label htmlFor="job-modal-total">Total to Assign *</Label>
                      <button
                        type="button"
                        className="text-[11px] font-medium text-primary hover:underline"
                        onClick={() => setTotalCount(String(summary?.eligible_job_images || 0))}
                      >
                        Use All ({summary?.eligible_job_images || 0})
                      </button>
                    </div>
                    <Input
                      id="job-modal-total"
                      type="number"
                      min={1}
                      max={summary?.eligible_job_images || 5000}
                      value={totalCount}
                      onChange={(e) => setTotalCount(e.target.value)}
                    />
                  </div>
                </div>

                <p className="text-xs text-muted-foreground">
                  Creates <strong>{previewBatchCount}</strong> batch{previewBatchCount === 1 ? '' : 'es'} totaling{' '}
                  <strong>{parsedTotal}</strong> image{parsedTotal === 1 ? '' : 's'} strictly from this job.
                </p>
              </>
            ) : (
              <p className="text-xs text-muted-foreground">
                All prepared images from this job have already been assigned or completed.
              </p>
            )}

            {summary && summary.assignments.length > 0 && (
              <div className="space-y-1.5 pt-2 border-t">
                <p className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                  Existing Batches From This Job ({summary.assignments.length})
                </p>
                <div className="max-h-36 overflow-y-auto space-y-1">
                  {summary.assignments.map((a) => (
                    <div
                      key={a.id}
                      className="flex items-center justify-between rounded border px-2.5 py-1.5 text-xs"
                    >
                      <div className="flex items-center gap-2">
                        <Link
                          to={`/annotation/assignments/${a.id}`}
                          className="font-medium text-primary hover:underline inline-flex items-center gap-1"
                        >
                          Batch #{a.id} <ArrowUpRightIcon className="size-3" />
                        </Link>
                        <span className="text-muted-foreground">→ {a.annotator_username}</span>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-muted-foreground">{a.job_item_count} img</span>
                        <Badge variant="outline" className="text-[10px]">{a.status}</Badge>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setAssignOpen(false)}>
                Close
              </Button>
              {(summary?.eligible_job_images ?? 0) > 0 && (
                <Button type="submit" disabled={creatingBatches || annotators.length === 0}>
                  {creatingBatches && <Loader2Icon className="mr-1.5 size-4 animate-spin" />}
                  Assign Task
                </Button>
              )}
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </>
  )
}
