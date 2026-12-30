import { rectangleBounds } from '@/lib/annotationGeometry'
import { useState, useEffect, useCallback, useRef } from 'react'
import { useParams, Link, useLocation } from 'react-router-dom'
import { Topbar } from '@/components/layout/Topbar'
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Progress } from '@/components/ui/progress'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from '@/components/ui/dialog'
import {
  getAssignment,
  getAssignmentItems,
  getAssignmentItemAnnotation,
  fetchAssignmentImageBlobUrl,
  cancelAssignment,
  pauseAssignment,
  resumeAssignment,
  approveAssignmentCompletion,
  acceptSubmittedAssignmentItems,
  denyAssignmentCompletion,
  decideItemReview,
  dispatchRejectedToAnnotator,
  Assignment,
  AssignmentItem,
  AssignmentItemAnnotationPayload,
} from '@/api/annotation'
import { ArrowLeftIcon, BanIcon, CheckCircle2Icon, ChevronDownIcon, ChevronLeftIcon, ChevronRightIcon, ChevronUpIcon, EyeIcon, ImageIcon, Maximize2Icon, Minimize2Icon, PauseIcon, PlayIcon, RotateCcwIcon, SendIcon, Trash2Icon, XCircleIcon, ZoomInIcon, ZoomOutIcon } from 'lucide-react'

const CLASS_PALETTE = [
  '#3B82F6', // blue
  '#10B981', // emerald
  '#F59E0B', // amber
  '#EF4444', // red
  '#8B5CF6', // violet
  '#EC4899', // pink
  '#06B6D4', // cyan
  '#F97316', // orange
  '#84CC16', // lime
  '#6366F1', // indigo
  '#14B8A6', // teal
  '#E11D48', // rose
]

function buildClassColorMap(shapes: Array<{ label?: string }>): Record<string, string> {
  const map: Record<string, string> = {}
  const uniqueLabels = Array.from(
    new Set(shapes.map((s) => (s.label || 'object').trim().toLowerCase()))
  ).sort()
  uniqueLabels.forEach((lbl, idx) => {
    map[lbl] = CLASS_PALETTE[idx % CLASS_PALETTE.length]
  })
  return map
}

export function AssignmentDetailPage() {
  const { assignmentId } = useParams<{ assignmentId: string }>()
  const location = useLocation()
  const backTo = (location.state as { from?: string } | null)?.from || '/annotation/assignments'
  const id = Number(assignmentId)

  const [assignment, setAssignment] = useState<Assignment | null>(null)
  const [items, setItems] = useState<AssignmentItem[]>([])
  const [loading, setLoading] = useState(true)
  const [actionBusy, setActionBusy] = useState(false)
  const [showJson, setShowJson] = useState(false)
  const [isFullScreen, setIsFullScreen] = useState(false)
  const [zoomScale, setZoomScale] = useState(1)
  const [panOffset, setPanOffset] = useState<{ x: number; y: number }>({ x: 0, y: 0 })
  const [isPanning, setIsPanning] = useState(false)
  const panStartRef = useRef<{ x: number; y: number; origX: number; origY: number } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [inspectPayload, setInspectPayload] = useState<AssignmentItemAnnotationPayload | null>(null)
  const [inspectImageUrl, setInspectImageUrl] = useState<string | null>(null)
  const [inspectLoading, setInspectLoading] = useState(false)
  const [inspectError, setInspectError] = useState<string | null>(null)
  const [imgNaturalSize, setImgNaturalSize] = useState<{ w: number; h: number }>({ w: 640, h: 480 })
  const [activeBucket, setActiveBucket] = useState<'pending' | 'accepted' | 'rejected' | 'sent_back' | 'dumped'>('pending')

  const openInspector = async (item: AssignmentItem) => {
    setInspectLoading(true)
    setInspectError(null)
    setInspectPayload(null)
    setZoomScale(1)
    setPanOffset({ x: 0, y: 0 })
    if (inspectImageUrl) {
      URL.revokeObjectURL(inspectImageUrl)
      setInspectImageUrl(null)
    }
    try {
      let imgErr: string | null = null
      const [annData, blobUrl] = await Promise.all([
        getAssignmentItemAnnotation(id, item.id),
        fetchAssignmentImageBlobUrl(id, item.file_id).catch((e: unknown) => {
          imgErr = e instanceof Error ? e.message : 'Image preview unavailable'
          return null
        }),
      ])
      setInspectPayload(annData)
      setInspectImageUrl(blobUrl)
      if (!blobUrl && imgErr) {
        setInspectError(imgErr)
      }
      if (annData.annotation_json?.imageWidth && annData.annotation_json?.imageHeight) {
        setImgNaturalSize({
          w: annData.annotation_json.imageWidth,
          h: annData.annotation_json.imageHeight,
        })
      }
    } catch (err: unknown) {
      setInspectError(err instanceof Error ? err.message : 'Failed to load annotation')
    } finally {
      setInspectLoading(false)
    }
  }

  const closeInspector = () => {
    if (inspectImageUrl) {
      URL.revokeObjectURL(inspectImageUrl)
    }
    setInspectImageUrl(null)
    setInspectPayload(null)
    setInspectError(null)
    setIsFullScreen(false)
    setZoomScale(1)
    setPanOffset({ x: 0, y: 0 })
  }

  const refreshEpoch = useRef(0)
  const loadData = useCallback(async () => {
    if (!id) return
    const epoch = ++refreshEpoch.current
    try {
      setLoading(true)
      const [data, itemRows] = await Promise.all([
        getAssignment(id),
        getAssignmentItems(id),
      ])
      if (epoch !== refreshEpoch.current) return
      setAssignment(data)
      setItems(itemRows.length > 0 ? itemRows : (data.items || []))
      setError(null)
    } catch (err: unknown) {
      if (epoch !== refreshEpoch.current) return
      setError('Could not refresh assignment. Displayed data may be stale. ' + (err instanceof Error ? err.message : 'Please retry.'))
    } finally {
      if (epoch === refreshEpoch.current) setLoading(false)
    }
  }, [id])

  useEffect(() => {
    void loadData()
    const refresh = () => { void loadData() }
    window.addEventListener('focus', refresh)
    return () => { window.removeEventListener('focus', refresh); refreshEpoch.current++ }
  }, [loadData])

  const runAction = async (fn: () => Promise<unknown>, confirmMsg?: string) => {
    if (confirmMsg && !confirm(confirmMsg)) return
    setActionBusy(true)
    try {
      await fn()
      await loadData()
    } catch (err: unknown) {
      alert(err instanceof Error ? err.message : 'Action failed')
    } finally {
      setActionBusy(false)
    }
  }

  const keyHandlerRef = useRef<(e: KeyboardEvent) => void>(() => {})

  useEffect(() => {
    const listener = (e: KeyboardEvent) => keyHandlerRef.current(e)
    window.addEventListener('keydown', listener)
    return () => window.removeEventListener('keydown', listener)
  }, [])

  if (loading && !assignment) {
    return <div className="p-8 text-center text-muted-foreground">Loading assignment details...</div>
  }

  const doneStates = new Set(['SUBMITTED', 'UPLOAD_PENDING', 'VERIFIED_COMPLETE', 'COMPLETED', 'BACKGROUND_DECLARED', 'RE_SUBMITTED'])
  const pendingReviewStates = new Set(['SUBMITTED', 'UPLOAD_PENDING', 'BACKGROUND_DECLARED', 'FAILED', 'RE_SUBMITTED'])
  const acceptedStates = new Set(['VERIFIED_COMPLETE', 'COMPLETED'])
  const isSentBackItem = (i: AssignmentItem) =>
    (i.item_state || i.status || '').toUpperCase() === 'ANNOTATING' && Boolean((i.error || '').trim())
  const annotatorLabel =
    assignment?.assignee_username || (assignment?.annotator_id ? `Annotator #${assignment.annotator_id}` : 'Annotator')
  const completedItems = items.filter((i) => doneStates.has((i.item_state || i.status || '').toUpperCase())).length
  const acceptedItems = items.filter((i) => acceptedStates.has((i.item_state || '').toUpperCase())).length
  const dumpedItems = items.filter((i) => (i.item_state || '').toUpperCase() === 'DUMPED').length
  const rejectedItems = items.filter((i) => (i.item_state || '').toUpperCase() === 'REJECTED').length
  const sentBackItems = items.filter(isSentBackItem).length
  const pendingReviewItems = items.filter((i) =>
    ['SUBMITTED', 'UPLOAD_PENDING', 'BACKGROUND_DECLARED', 'RE_SUBMITTED'].includes((i.item_state || '').toUpperCase())
  ).length
  const visibleItems = items.filter((i) => {
    const st = (i.item_state || i.status || 'PENDING').toUpperCase()
    if (activeBucket === 'accepted') return acceptedStates.has(st)
    if (activeBucket === 'rejected') return st === 'REJECTED'
    if (activeBucket === 'sent_back') return isSentBackItem(i)
    if (activeBucket === 'dumped') return st === 'DUMPED'
    return pendingReviewStates.has(st)
  })
  const targetCount = assignment?.progress?.assigned_current_count ?? (assignment?.target_file_count || assignment?.allocated_count || assignment?.requested_count || items.length)
  const lifetimeProgress = assignment?.progress
  const progressPercent = targetCount > 0 ? Math.min(100, Math.round(((lifetimeProgress?.submitted_ever_current_count ?? completedItems) / targetCount) * 100)) : 0
  const inspectIndex = inspectPayload ? visibleItems.findIndex((it) => it.id === inspectPayload.item_id) : -1

  const advanceAfterDecision = async (currentItemId: number) => {
    const idx = visibleItems.findIndex((it) => it.id === currentItemId)
    const remaining = visibleItems.filter((it) => it.id !== currentItemId)
    if (remaining.length === 0) {
      closeInspector()
      return
    }
    const nextItem = remaining[Math.min(Math.max(0, idx), remaining.length - 1)]
    await openInspector(nextItem)
  }

  const handleInspectAccept = async () => {
    if (!inspectPayload || actionBusy) return
    const curId = inspectPayload.item_id
    await runAction(() => decideItemReview(curId, 'ACCEPT'))
    await advanceAfterDecision(curId)
  }

  const handleInspectReject = async () => {
    if (!inspectPayload || actionBusy) return
    const curId = inspectPayload.item_id
    const comment = prompt('Enter mandatory rejection reason & correction instructions for the annotator:')
    if (comment === null) return
    if (!comment.trim()) {
      alert('Rejection comment is mandatory.')
      return
    }
    await runAction(() => decideItemReview(curId, 'REJECT', comment.trim()))
    await advanceAfterDecision(curId)
  }

  const handleInspectDump = async () => {
    if (!inspectPayload || actionBusy) return
    const curId = inspectPayload.item_id
    await runAction(() => decideItemReview(curId, 'DUMP'))
    await advanceAfterDecision(curId)
  }

  const handleInspectPrev = () => {
    if (actionBusy || inspectIndex <= 0) return
    void openInspector(visibleItems[inspectIndex - 1])
  }

  const handleInspectNext = () => {
    if (actionBusy || inspectIndex < 0 || inspectIndex >= visibleItems.length - 1) return
    void openInspector(visibleItems[inspectIndex + 1])
  }

  keyHandlerRef.current = (e: KeyboardEvent) => {
    if (!inspectPayload && !inspectLoading && !inspectError) return
    if (e.ctrlKey || e.metaKey || e.altKey) return
    const target = e.target as HTMLElement | null
    if (
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable)
    ) {
      return
    }

    const key = e.key.toLowerCase()
    if (key === 'f') {
      e.preventDefault()
      setIsFullScreen((v) => !v)
    } else if (key === 'a') {
      e.preventDefault()
      void handleInspectAccept()
    } else if (key === 's') {
      e.preventDefault()
      void handleInspectReject()
    } else if (key === 'd') {
      e.preventDefault()
      void handleInspectDump()
    } else if (e.key === 'ArrowLeft' || key === 'p') {
      e.preventDefault()
      handleInspectPrev()
    } else if (e.key === 'ArrowRight' || key === 'n') {
      e.preventDefault()
      handleInspectNext()
    } else if (e.key === '+' || e.key === '=') {
      e.preventDefault()
      setZoomScale((z) => Math.min(8, Number((z + 0.5).toFixed(2))))
    } else if (e.key === '-' || e.key === '_') {
      e.preventDefault()
      setZoomScale((z) => {
        const next = Math.max(1, Number((z - 0.5).toFixed(2)))
        if (next === 1) setPanOffset({ x: 0, y: 0 })
        return next
      })
    } else if (e.key === '0') {
      e.preventDefault()
      setZoomScale(1)
      setPanOffset({ x: 0, y: 0 })
    }
  }

  return (
    <>
      <Topbar
        title={assignment ? `Assignment: ${assignment.name || `#${assignment.id}`}` : 'Assignment Detail'}
        right={
          <div className="flex items-center gap-2">
            <Button asChild variant="outline" size="sm">
              <Link to={backTo}>
                <ArrowLeftIcon className="mr-1.5 size-3.5" /> Back
              </Link>
            </Button>
            {(assignment?.status === 'COMPLETION_REQUESTED' || assignment?.status === 'SUBMITTED_FOR_REVIEW') && (
              <>
                <Button
                  size="sm"
                  onClick={() => runAction(() => approveAssignmentCompletion(id))}
                  disabled={actionBusy}
                >
                  <CheckCircle2Icon className="mr-1.5 size-3.5" /> Approve Completion
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={async () => {
                    const reason = prompt('Enter mandatory rejection reason & instructions:')
                    if (reason === null) return
                    if (!reason.trim()) {
                      alert('Rejection comment is mandatory.')
                      return
                    }
                    await runAction(() => denyAssignmentCompletion(id, reason.trim()))
                    setActiveBucket('rejected')
                  }}
                  disabled={actionBusy}
                >
                  <XCircleIcon className="mr-1.5 size-3.5" /> Reject
                </Button>
              </>
            )}
            {assignment && ['READY', 'IN_PROGRESS', 'ASSIGNED'].includes(assignment.status) && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => runAction(() => pauseAssignment(id))}
                disabled={actionBusy}
              >
                <PauseIcon className="mr-1.5 size-3.5" /> Pause
              </Button>
            )}
            {assignment?.task_type?.toUpperCase() === 'OCR' && (
              <Button asChild size="sm">
                <Link to={`/annotation/assignments/${id}/ocr`}>
                  Open OCR Workspace
                </Link>
              </Button>
            )}
            {assignment?.status === 'PAUSED' && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => runAction(() => resumeAssignment(id))}
                disabled={actionBusy}
              >
                <PlayIcon className="mr-1.5 size-3.5" /> Resume
              </Button>
            )}
            {assignment?.status !== 'CANCELLED' && assignment?.status !== 'COMPLETED' && (
              <Button
                variant="destructive"
                size="sm"
                onClick={() => runAction(() => cancelAssignment(id), 'Are you sure you want to cancel this assignment? Unsubmitted claims will be released back to the dataset.')}
                disabled={actionBusy}
              >
                <BanIcon className="mr-1.5 size-3.5" /> Cancel Assignment
              </Button>
            )}
          </div>
        }
      />

      <div className="flex flex-col gap-6 page-gutter">
        {error && (
          <div className="rounded-md bg-destructive/15 p-4 text-sm text-destructive">{error}</div>
        )}

        {assignment && (
          <div className="grid grid-cols-1 gap-6 md:grid-cols-3">
            <Card className="md:col-span-2">
              <CardHeader>
                <CardTitle className="text-xl">{assignment.name || `Assignment #${assignment.id}`}</CardTitle>
                <CardDescription>
                  Dataset ID #{assignment.dataset_id} • Assigned to{' '}
                  <span className="font-semibold text-foreground">
                    {assignment.assignee_username || `User #${assignment.assignee_id ?? assignment.annotator_id}`}
                  </span>
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="flex items-center justify-between text-sm">
                  <span>{lifetimeProgress ? "Submitted at least once (current assignment)" : "Current review progress"}</span>
                  <span className="font-semibold">
                    {lifetimeProgress?.submitted_ever_current_count ?? completedItems} / {targetCount} files ({progressPercent}%)
                  </span>
                </div>
                <Progress value={progressPercent} />
                {lifetimeProgress && (
                  <div className="space-y-2 text-sm" aria-live="polite">
                    <p>{lifetimeProgress.original_remaining_count} original images remaining · {lifetimeProgress.rework_remaining_count} corrections required</p>
                    <p>{lifetimeProgress.lifetime_submitted_count} images submitted at least once in assignment history</p>
                    {lifetimeProgress.history_coverage === 'partial' && <p role="status">Submission history is incomplete for {lifetimeProgress.history_unknown_count} images. They are not automatically reassigned.</p>}
                    {lifetimeProgress.status_inconsistent && <p role="alert">Assignment status conflicts with its image states. Ask a manager to review it before continuing.</p>}
                  </div>
                )}
                <div className="grid grid-cols-4 gap-2 pt-2 text-center text-xs">
                  <div className="rounded border p-2">
                    <div className="text-muted-foreground">Assigned</div>
                    <div className="text-base font-semibold">{targetCount}</div>
                  </div>
                  <div className="rounded border p-2">
                    <div className="text-muted-foreground">Accepted</div>
                    <div className="text-base font-semibold text-emerald-600">{acceptedItems}</div>
                  </div>
                  <div className="rounded border p-2">
                    <div className="text-muted-foreground">Rejected</div>
                    <div className="text-base font-semibold text-destructive">{rejectedItems}</div>
                  </div>
                  <div className="rounded border p-2">
                    <div className="text-muted-foreground">Pending Review</div>
                    <div className="text-base font-semibold text-amber-600">{pendingReviewItems}</div>
                  </div>
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">Metadata</CardTitle>
              </CardHeader>
              <CardContent className="space-y-2 text-sm">
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Status:</span>
                  <Badge variant="outline">{assignment.status}</Badge>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Ownership Gen:</span>
                  <span className="font-mono">{assignment.ownership_generation}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Created:</span>
                  <span>{new Date(assignment.created_at).toLocaleDateString()}</span>
                </div>
              </CardContent>
            </Card>
          </div>
        )}

        <Card>
          <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 space-y-0 pb-3">
            <CardTitle className="text-lg">
              {activeBucket === 'pending'
                ? `Pending Review (${visibleItems.length})`
                : activeBucket === 'accepted'
                ? `Accepted (${acceptedItems})`
                : activeBucket === 'sent_back'
                ? `Sent back to ${annotatorLabel} (${sentBackItems})`
                : activeBucket === 'dumped'
                ? `Dumped (${dumpedItems})`
                : `Rejected (${rejectedItems})`}
            </CardTitle>
            <div className="flex min-w-0 max-w-full flex-wrap items-center gap-1.5">
              <Button
                size="sm"
                variant={activeBucket === 'pending' ? 'default' : 'outline'}
                onClick={() => setActiveBucket('pending')}
              >
                Pending ({items.filter((i) => pendingReviewStates.has((i.item_state || i.status || 'PENDING').toUpperCase())).length})
              </Button>
              <Button
                size="sm"
                variant={activeBucket === 'accepted' ? 'default' : 'outline'}
                onClick={() => setActiveBucket('accepted')}
              >
                Accepted ({acceptedItems})
              </Button>
              <Button
                size="sm"
                variant={activeBucket === 'rejected' ? 'default' : 'outline'}
                onClick={() => setActiveBucket('rejected')}
              >
                Rejected ({rejectedItems})
              </Button>
              <Button
                size="sm"
                variant={activeBucket === 'sent_back' ? 'default' : 'outline'}
                onClick={() => setActiveBucket('sent_back')}
              >
                Sent back to {annotatorLabel} ({sentBackItems})
              </Button>
              <Button
                size="sm"
                variant={activeBucket === 'dumped' ? 'default' : 'outline'}
                onClick={() => setActiveBucket('dumped')}
              >
                <Trash2Icon className="mr-1 size-3.5" /> Dumped ({dumpedItems})
              </Button>
              {activeBucket === 'pending' && visibleItems.length > 0 && (
                <>
                  <Button
                    size="sm"
                    className="bg-emerald-600 hover:bg-emerald-700 text-white"
                    disabled={actionBusy}
                    onClick={async () => {
                      if (
                        !confirm(
                          `Accept all ${visibleItems.length} pending-review item(s)? Unsubmitted items will remain assigned to ${annotatorLabel}.`,
                        )
                      ) {
                        return
                      }
                      await runAction(() => acceptSubmittedAssignmentItems(id))
                      setActiveBucket('accepted')
                    }}
                  >
                    <CheckCircle2Icon className="mr-1.5 size-3.5" /> Accept All ({visibleItems.length})
                  </Button>
                  <Button
                    size="sm"
                    variant="destructive"
                    disabled={actionBusy}
                    onClick={async () => {
                      const reason = prompt('Enter mandatory rejection reason & instructions:')
                      if (reason === null) return
                      if (!reason.trim()) {
                        alert('Rejection comment is mandatory.')
                        return
                      }
                      await runAction(() => denyAssignmentCompletion(id, reason.trim()))
                      setActiveBucket('rejected')
                    }}
                  >
                    <XCircleIcon className="mr-1.5 size-3.5" /> Reject All
                  </Button>
                </>
              )}
              {activeBucket === 'rejected' && rejectedItems > 0 && (
                <Button
                  size="sm"
                  variant="destructive"
                  disabled={actionBusy}
                  onClick={async () => {
                    try {
                      setActionBusy(true)
                      const res = await dispatchRejectedToAnnotator(id)
                      await loadData()
                      setActiveBucket('sent_back')
                      alert(`Sent ${res.dispatched_count} rejected image(s) back to ${annotatorLabel} for correction!`)
                    } catch (err: unknown) {
                      alert(err instanceof Error ? err.message : 'Failed to send rejected images back')
                    } finally {
                      setActionBusy(false)
                    }
                  }}
                >
                  <SendIcon className="mr-1.5 size-3.5" /> Send Back to Annotator ({rejectedItems})
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent>
            {visibleItems.length === 0 ? (
              <div className="py-8 text-center text-muted-foreground">
                {activeBucket === 'pending'
                  ? 'All submitted images in this batch have been reviewed. Check the Accepted or Rejected tabs.'
                  : activeBucket === 'accepted'
                  ? 'No accepted images in this batch yet.'
                  : activeBucket === 'sent_back'
                  ? `No images currently sent back to ${annotatorLabel}.`
                  : activeBucket === 'dumped'
                  ? 'No dumped images in this batch.'
                  : 'No rejected images in this batch.'}
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>File ID</TableHead>
                    <TableHead>Path</TableHead>
                    <TableHead>Status</TableHead>
                    <TableHead>Review Note</TableHead>
                    <TableHead className="text-right">Review Actions</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {visibleItems.map((item) => {
                    const state = (item.item_state || item.status || 'PENDING').toUpperCase()
                    const canReview = ['SUBMITTED', 'UPLOAD_PENDING', 'BACKGROUND_DECLARED', 'RE_SUBMITTED', 'VERIFIED_COMPLETE', 'COMPLETED'].includes(state)
                    const sentBack = isSentBackItem(item)
                    return (
                    <TableRow key={item.id}>
                      <TableCell className="font-mono text-xs">{item.file_id}</TableCell>
                      <TableCell className="font-mono text-xs">
                        <button
                          type="button"
                          onClick={() => openInspector(item)}
                          className="flex items-center gap-2 text-primary hover:underline text-left"
                        >
                          <ImageIcon className="size-3.5 text-primary-text shrink-0" />
                          {item.file_path || item.normalized_path || `File #${item.file_id}`}
                        </button>
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={
                            ['VERIFIED_COMPLETE', 'COMPLETED'].includes(state)
                              ? 'default'
                              : state === 'REJECTED'
                              ? 'destructive'
                              : canReview
                              ? 'secondary'
                              : 'outline'
                          }
                          className={
                            state === 'RE_SUBMITTED'
                              ? 'bg-amber-500/15 text-amber-700 border-amber-500/40'
                              : sentBack
                              ? 'bg-blue-500/15 text-blue-700 border-blue-500/40'
                              : undefined
                          }
                        >
                          {state === 'RE_SUBMITTED'
                            ? 'Re-Submitted'
                            : sentBack
                            ? `Sent back to ${annotatorLabel}`
                            : state}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground max-w-xs truncate">
                        {item.error || '—'}
                      </TableCell>
                      <TableCell className="text-right space-x-1.5 whitespace-nowrap">
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => openInspector(item)}
                        >
                          <EyeIcon className="mr-1 size-3.5" /> Inspect
                        </Button>
                      </TableCell>
                    </TableRow>
                    )
                  })}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Visual Annotation & JSON Inspector Modal */}
      <Dialog open={Boolean(inspectPayload || inspectLoading || inspectError)} onOpenChange={(open) => !open && closeInspector()}>
        <DialogContent
          className={
            isFullScreen
              ? '!max-w-[98vw] !w-[98vw] !h-[96dvh] flex flex-col overflow-hidden'
              : 'max-w-6xl'
          }
        >
          <DialogHeader>
            <div className="flex items-start justify-between gap-2 pr-8">
              <div className="min-w-0">
                <DialogTitle className="text-base font-semibold truncate">
                  {inspectPayload?.file_path || 'Annotation Inspector'}
                </DialogTitle>
                <DialogDescription className="text-xs flex items-center gap-3 mt-1">
                  <span>Item #{inspectPayload?.item_id}</span>
                  <span>Status: <strong>{inspectPayload?.item_state}</strong></span>
                  <span>Shapes: <strong>{inspectPayload?.annotation_json?.shapes?.length ?? 0}</strong></span>
                </DialogDescription>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <div className="flex items-center rounded-md border bg-background">
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-8 px-2"
                    onClick={() =>
                      setZoomScale((z) => {
                        const next = Math.max(1, Number((z - 0.5).toFixed(2)))
                        if (next === 1) setPanOffset({ x: 0, y: 0 })
                        return next
                      })
                    }
                    disabled={zoomScale <= 1}
                    title="Zoom Out (-)"
                  >
                    <ZoomOutIcon className="size-3.5" />
                  </Button>
                  <button
                    type="button"
                    onClick={() => {
                      setZoomScale(1)
                      setPanOffset({ x: 0, y: 0 })
                    }}
                    title="Reset Zoom (0)"
                    className="px-2 text-xs font-mono text-muted-foreground hover:text-foreground min-w-[3.2rem] text-center"
                  >
                    {Math.round(zoomScale * 100)}%
                  </button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-8 px-2"
                    onClick={() => setZoomScale((z) => Math.min(8, Number((z + 0.5).toFixed(2))))}
                    disabled={zoomScale >= 8}
                    title="Zoom In (+)"
                  >
                    <ZoomInIcon className="size-3.5" />
                  </Button>
                  {zoomScale > 1 && (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      className="h-8 px-2 border-l"
                      onClick={() => {
                        setZoomScale(1)
                        setPanOffset({ x: 0, y: 0 })
                      }}
                      title="Reset Zoom & Pan (0)"
                    >
                      <RotateCcwIcon className="size-3.5" />
                    </Button>
                  )}
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setIsFullScreen((v) => !v)}
                  title="Toggle Full Screen (F)"
                  className="shrink-0"
                >
                  {isFullScreen ? (
                    <>
                      <Minimize2Icon className="mr-1.5 size-3.5" /> Exit Full Screen <kbd className="ml-1.5 px-1 py-0.5 text-[10px] rounded bg-muted">F</kbd>
                    </>
                  ) : (
                    <>
                      <Maximize2Icon className="mr-1.5 size-3.5" /> Full Screen <kbd className="ml-1.5 px-1 py-0.5 text-[10px] rounded bg-muted">F</kbd>
                    </>
                  )}
                </Button>
              </div>
            </div>
          </DialogHeader>

          {inspectLoading ? (
            <div className="py-12 text-center text-sm text-muted-foreground">Loading image and JSON annotation...</div>
          ) : inspectError ? (
            <div className="rounded-md bg-destructive/15 p-4 text-sm text-destructive">{inspectError}</div>
          ) : inspectPayload && (
            <div className={isFullScreen ? 'flex-1 min-h-0 flex flex-col justify-between gap-3 pt-1 overflow-auto' : 'space-y-3 pt-2'}>
              {/* Annotated Image with SVG Boxes/Polygons Overlay */}
              <div className={isFullScreen ? 'flex-1 min-h-0 flex flex-col gap-2' : 'space-y-2'}>
                <div className="flex items-center justify-between text-xs text-muted-foreground">
                  <span className="font-semibold">Annotated Image Preview</span>
                  <span className="hidden sm:inline text-[11px]">
                    Shortcuts: <kbd className="px-1 py-0.5 rounded bg-muted">A</kbd> Accept · <kbd className="px-1 py-0.5 rounded bg-muted">S</kbd> Reject · <kbd className="px-1 py-0.5 rounded bg-muted">D</kbd> Dump · <kbd className="px-1 py-0.5 rounded bg-muted">←</kbd>/<kbd className="px-1 py-0.5 rounded bg-muted">P</kbd> Prev · <kbd className="px-1 py-0.5 rounded bg-muted">→</kbd>/<kbd className="px-1 py-0.5 rounded bg-muted">N</kbd> Next · <kbd className="px-1 py-0.5 rounded bg-muted">+</kbd>/<kbd className="px-1 py-0.5 rounded bg-muted">-</kbd>/<kbd className="px-1 py-0.5 rounded bg-muted">0</kbd> or Wheel Zoom · <kbd className="px-1 py-0.5 rounded bg-muted">F</kbd> Full Screen
                  </span>
                </div>
                <div
                  className={`relative w-full rounded-md border bg-black/5 overflow-hidden flex items-center justify-center select-none ${
                    isFullScreen ? 'flex-1 min-h-0 bg-black/90' : ''
                  } ${zoomScale > 1 ? (isPanning ? 'cursor-grabbing' : 'cursor-grab') : ''}`}
                  onWheel={(e) => {
                    e.preventDefault()
                    const delta = e.deltaY < 0 ? 0.35 : -0.35
                    setZoomScale((z) => {
                      const next = Math.min(8, Math.max(1, Number((z + delta).toFixed(2))))
                      if (next === 1) setPanOffset({ x: 0, y: 0 })
                      return next
                    })
                  }}
                  onMouseDown={(e) => {
                    if (zoomScale <= 1 || e.button !== 0) return
                    e.preventDefault()
                    setIsPanning(true)
                    panStartRef.current = {
                      x: e.clientX,
                      y: e.clientY,
                      origX: panOffset.x,
                      origY: panOffset.y,
                    }
                  }}
                  onMouseMove={(e) => {
                    if (!isPanning || !panStartRef.current) return
                    setPanOffset({
                      x: panStartRef.current.origX + (e.clientX - panStartRef.current.x),
                      y: panStartRef.current.origY + (e.clientY - panStartRef.current.y),
                    })
                  }}
                  onMouseUp={() => {
                    setIsPanning(false)
                    panStartRef.current = null
                  }}
                  onMouseLeave={() => {
                    setIsPanning(false)
                    panStartRef.current = null
                  }}
                  onDoubleClick={() => {
                    if (zoomScale > 1) {
                      setZoomScale(1)
                      setPanOffset({ x: 0, y: 0 })
                    } else {
                      setZoomScale(2.5)
                    }
                  }}
                >
                  {inspectImageUrl ? (
                    <div
                      className="relative inline-block max-w-full"
                      style={{
                        transform: `translate(${panOffset.x}px, ${panOffset.y}px) scale(${zoomScale})`,
                        transformOrigin: 'center center',
                        transition: isPanning ? 'none' : 'transform 100ms ease-out',
                      }}
                    >
                      <img
                        src={inspectImageUrl}
                        alt={inspectPayload.file_path}
                        draggable={false}
                        className={`block max-w-full w-auto h-auto ${isFullScreen ? 'max-h-[74dvh]' : 'max-h-[65dvh]'}`}
                        onLoad={(e) => {
                          const im = e.currentTarget
                          if (im.naturalWidth && im.naturalHeight) {
                            setImgNaturalSize({ w: im.naturalWidth, h: im.naturalHeight })
                          }
                        }}
                      />
                      <svg
                        viewBox={`0 0 ${inspectPayload.annotation_json?.imageWidth || imgNaturalSize.w} ${inspectPayload.annotation_json?.imageHeight || imgNaturalSize.h}`}
                        preserveAspectRatio="none"
                        className="absolute inset-0 w-full h-full pointer-events-none"
                      >
                        {(() => {
                          const shapes = inspectPayload.annotation_json?.shapes || []
                          const colorMap = buildClassColorMap(shapes)
                          return shapes.map((shp, idx) => {
                            const pts = shp.points || []
                            const st = (shp.shape_type || '').toLowerCase()
                            const clsKey = (shp.label || 'object').trim().toLowerCase()
                            const color = colorMap[clsKey] || CLASS_PALETTE[0]
                            const fill = `${color}33`
                            const labelText = shp.description?.trim()
                              ? shp.description.trim()
                              : shp.score !== undefined
                                ? `${shp.label || 'object'} (${Number(shp.score).toFixed(2)})`
                                : (shp.label || 'object')
                            if (st === 'rectangle') {
                              const bounds = rectangleBounds(pts)
                              if (!bounds) return null
                              const { x, y, width, height } = bounds
                              return (
                                <g key={idx}>
                                  <rect
                                    x={x}
                                    y={y}
                                    width={width}
                                    height={height}
                                    fill={fill}
                                    stroke={color}
                                    strokeWidth="2.5"
                                    vectorEffect="non-scaling-stroke"
                                  />
                                  <rect x={x} y={Math.max(0, y - 20)} width={Math.max(60, labelText.length * 7)} height={20} fill={color} />
                                  <text x={x + 4} y={Math.max(14, y - 5)} fill="#ffffff" fontSize="13" fontWeight="bold">
                                    {labelText}
                                  </text>
                                </g>
                              )
                            }
                            if (pts.length >= 3) {
                              const polyPts = pts.map((p) => `${p[0]},${p[1]}`).join(' ')
                              const x0 = pts[0][0]
                              const y0 = pts[0][1]
                              return (
                                <g key={idx}>
                                  <polygon
                                    points={polyPts}
                                    fill={fill}
                                    stroke={color}
                                    strokeWidth="2.5"
                                    vectorEffect="non-scaling-stroke"
                                  />
                                  <rect x={x0} y={Math.max(0, y0 - 20)} width={Math.max(60, labelText.length * 7)} height={20} fill={color} />
                                  <text x={x0 + 4} y={Math.max(14, y0 - 5)} fill="#ffffff" fontSize="13" fontWeight="bold">
                                    {labelText}
                                  </text>
                                </g>
                              )
                            }
                            return null
                          })
                        })()}
                      </svg>
                    </div>
                  ) : (
                    <div className="py-12 text-xs text-muted-foreground">Image preview unavailable</div>
                  )}
                </div>

                {/* OCR Text Output Banner (shown only for OCR / text-recognition items) */}
                {(() => {
                  const ann = inspectPayload.annotation_json
                  const isOcr =
                    (ann?.task_type || '').toUpperCase() === 'OCR' ||
                    Boolean(ann?.description?.trim() || ann?.text?.trim())
                  if (!isOcr) return null
                  const ocrText = (ann?.description || ann?.text || ann?.label || '').trim()
                  return (
                    <div className="rounded-md border border-blue-500/30 bg-blue-500/5 px-3.5 py-2.5 flex flex-col gap-1">
                      <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                        <span className="font-semibold uppercase tracking-wide text-blue-600 dark:text-blue-400">
                          OCR Output
                        </span>
                        <div className="flex items-center gap-2">
                          {ann?.engine && <Badge variant="outline" className="text-[10px] py-0">{ann.engine}</Badge>}
                          {ann?.confidence !== undefined && ann?.confidence !== null && (
                            <Badge variant="secondary" className="text-[10px] py-0">
                              {(Number(ann.confidence) * 100).toFixed(1)}%
                            </Badge>
                          )}
                        </div>
                      </div>
                      <div className="text-base font-mono font-semibold text-foreground whitespace-pre-wrap select-all">
                        {ocrText || 'No text detected'}
                      </div>
                    </div>
                  )
                })()}

                {/* Approve / Reject & Prev / Next Controls inside Inspector */}
                <div className="flex flex-wrap items-center justify-between gap-2 pt-2">
                  <div className="flex items-center gap-2">
                    <Button
                      size="sm"
                      className="bg-emerald-600 hover:bg-emerald-700 text-white"
                      onClick={handleInspectAccept}
                      disabled={actionBusy}
                      title="Accept Annotation (A)"
                    >
                      <CheckCircle2Icon className="mr-1.5 size-4" /> Accept Annotation <kbd className="ml-1.5 px-1 py-0.5 text-[10px] rounded bg-emerald-700/80">A</kbd>
                    </Button>
                    <Button
                      size="sm"
                      variant="destructive"
                      onClick={handleInspectReject}
                      disabled={actionBusy}
                      title="Reject & Reassign (S)"
                    >
                      <XCircleIcon className="mr-1.5 size-4" /> Reject & Reassign <kbd className="ml-1.5 px-1 py-0.5 text-[10px] rounded bg-black/20">S</kbd>
                    </Button>
                    <Button
                      size="sm"
                      className="bg-amber-600 hover:bg-amber-700 text-white"
                      onClick={handleInspectDump}
                      disabled={actionBusy}
                      title="Dump (D)"
                    >
                      <Trash2Icon className="mr-1.5 size-4" /> Dump <kbd className="ml-1.5 px-1 py-0.5 text-[10px] rounded bg-amber-700/80">D</kbd>
                    </Button>
                  </div>

                  <div className="flex items-center gap-1.5">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={actionBusy || inspectIndex <= 0}
                      onClick={handleInspectPrev}
                      title="Previous Image (← or P)"
                    >
                      <ChevronLeftIcon className="mr-1 size-4" /> Prev <kbd className="ml-1 px-1 py-0.5 text-[10px] rounded bg-muted">←</kbd>
                    </Button>
                    {inspectIndex >= 0 && (
                      <span className="text-xs font-mono text-muted-foreground px-1">
                        {inspectIndex + 1} / {visibleItems.length}
                      </span>
                    )}
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={actionBusy || inspectIndex < 0 || inspectIndex >= visibleItems.length - 1}
                      onClick={handleInspectNext}
                      title="Next Image (→ or N)"
                    >
                      Next <kbd className="ml-1 px-1 py-0.5 text-[10px] rounded bg-muted">→</kbd> <ChevronRightIcon className="ml-1 size-4" />
                    </Button>
                  </div>
                </div>
              </div>

              {/* Collapsible Raw JSON Annotation Dropdown */}
              <div className="border rounded-md">
                <button
                  type="button"
                  onClick={() => setShowJson((v) => !v)}
                  className="w-full flex items-center justify-between px-3 py-2 text-xs font-semibold text-muted-foreground hover:bg-muted/40 transition-colors"
                >
                  <span>Annotation JSON ({inspectPayload.annotation_json?.shapes?.length ?? 0} shapes)</span>
                  {showJson ? <ChevronUpIcon className="size-4" /> : <ChevronDownIcon className="size-4" />}
                </button>
                {showJson && (
                  <pre className="max-h-[45vh] overflow-auto border-t bg-muted/40 p-3 text-[11px] font-mono leading-relaxed">
                    {inspectPayload.annotation_json
                      ? JSON.stringify(inspectPayload.annotation_json, null, 2)
                      : 'No JSON annotation found for this image.'}
                  </pre>
                )}
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  )
}
