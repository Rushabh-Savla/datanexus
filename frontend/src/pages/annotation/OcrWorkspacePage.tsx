import { useState, useEffect, useCallback } from 'react'
import { useParams, Link } from 'react-router-dom'
import { toast } from 'sonner'
import {
  ArrowLeftIcon,
  CheckCircle2Icon,
  ChevronLeftIcon,
  ChevronRightIcon,
  AlertTriangleIcon,
  SparklesIcon,
  HistoryIcon,
  Loader2Icon,
  PencilIcon,
  EyeOffIcon,
} from 'lucide-react'

import { Topbar } from '@/components/layout/Topbar'
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Progress } from '@/components/ui/progress'
import {
  getOcrAssignmentItems,
  submitOcrAnnotation,
  fetchAuthBlobUrl,
  OcrAssignmentItem,
} from '@/api/ocr'

export function OcrWorkspacePage() {
  const { assignmentId } = useParams<{ assignmentId: string }>()
  const id = Number(assignmentId)

  const [items, setItems] = useState<OcrAssignmentItem[]>([])
  const [selectedIdx, setSelectedIdx] = useState(0)
  const [loading, setLoading] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [transcription, setTranscription] = useState('')
  const [note, setNote] = useState('')

  const [origImgUrl, setOrigImgUrl] = useState<string | null>(null)
  const [cropImgUrl, setCropImgUrl] = useState<string | null>(null)
  const [imgLoading, setImgLoading] = useState(false)

  const loadItems = useCallback(async () => {
    if (!id) return
    try {
      setLoading(true)
      const data = await getOcrAssignmentItems(id)
      setItems(data)
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : 'Failed to load OCR assignment items')
    } finally {
      setLoading(false)
    }
  }, [id])

  useEffect(() => {
    loadItems()
  }, [loadItems])

  const currentItem = items[selectedIdx] || null

  useEffect(() => {
    if (!currentItem) return
    setTranscription(currentItem.effective_transcription || '')
    setNote('')

    let cancelled = false
    let prevOrig: string | null = null
    let prevCrop: string | null = null

    const loadImages = async () => {
      setImgLoading(true)
      try {
        const [oUrl, cUrl] = await Promise.all([
          fetchAuthBlobUrl(currentItem.original_image_url).catch(() => null),
          currentItem.crop_image_url
            ? fetchAuthBlobUrl(currentItem.crop_image_url).catch(() => null)
            : Promise.resolve(null),
        ])
        if (cancelled) {
          if (oUrl) URL.revokeObjectURL(oUrl)
          if (cUrl) URL.revokeObjectURL(cUrl)
          return
        }
        prevOrig = oUrl
        prevCrop = cUrl
        setOrigImgUrl(oUrl)
        setCropImgUrl(cUrl)
      } finally {
        if (!cancelled) setImgLoading(false)
      }
    }

    loadImages()
    return () => {
      cancelled = true
      if (prevOrig) URL.revokeObjectURL(prevOrig)
      if (prevCrop) URL.revokeObjectURL(prevCrop)
    }
  }, [currentItem?.file_id, currentItem?.crop_image_url, currentItem?.original_image_url])

  const handleSubmit = async (action: 'confirm' | 'correct' | 'unreadable') => {
    if (!currentItem) return
    if (action !== 'unreadable' && !transcription.trim()) {
      toast.error('Please enter a transcription or mark the image as unreadable.')
      return
    }
    try {
      setSubmitting(true)
      const res = await submitOcrAnnotation(id, currentItem.file_id, {
        action,
        transcription: action === 'unreadable' ? '' : transcription.trim(),
        comment: note.trim() || undefined,
      })
      toast.success(
        action === 'unreadable'
          ? 'Marked as unreadable and submitted for review.'
          : res.is_manually_corrected
            ? 'Corrected transcription saved and submitted.'
            : 'OCR transcription confirmed and submitted.',
      )
      const updated = await getOcrAssignmentItems(id)
      setItems(updated)
      const nextPending = updated.findIndex(
        (it, idx) =>
          idx > selectedIdx &&
          ['PENDING', 'LEASED', 'IN_PROGRESS', 'ANNOTATING', 'REJECTED'].includes(it.item_state),
      )
      if (nextPending !== -1) {
        setSelectedIdx(nextPending)
      } else if (selectedIdx + 1 < updated.length) {
        setSelectedIdx(selectedIdx + 1)
      }
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : 'Failed to submit OCR annotation')
    } finally {
      setSubmitting(false)
    }
  }

  const completedCount = items.filter((i) =>
    ['SUBMITTED', 'RE_SUBMITTED', 'COMPLETED', 'VERIFIED_COMPLETE', 'UPLOAD_PENDING'].includes(i.item_state),
  ).length
  const progressPct = items.length > 0 ? Math.round((completedCount / items.length) * 100) : 0
  const isFinalized = currentItem
    ? ['COMPLETED', 'VERIFIED_COMPLETE', 'DUMPED'].includes(currentItem.item_state)
    : false
  const isEdited =
    currentItem !== null &&
    transcription.trim() !== (currentItem.raw_prediction || '').trim()

  return (
    <>
      <Topbar
        title={`OCR Text Annotation Workspace — Batch #${id}`}
        right={
          <Button asChild variant="outline" size="sm">
            <Link to={`/annotation/assignments/${id}`}>
              <ArrowLeftIcon className="mr-1.5 size-3.5" /> Back to Assignment
            </Link>
          </Button>
        }
      />

      <div className="flex flex-col gap-4 page-gutter">
        <Card>
          <CardContent className="pt-4 pb-4 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
            <div className="space-y-1">
              <div className="text-sm font-medium">
                Batch Progress: {completedCount} / {items.length} submitted ({progressPct}%)
              </div>
              <Progress value={progressPct} className="h-2 w-64" />
            </div>
            <div className="flex items-center gap-2">
              <Button
                variant="outline"
                size="sm"
                disabled={selectedIdx <= 0}
                onClick={() => setSelectedIdx((i) => Math.max(0, i - 1))}
              >
                <ChevronLeftIcon className="size-4 mr-1" /> Previous
              </Button>
              <span className="text-xs text-muted-foreground px-2">
                {items.length > 0 ? `${selectedIdx + 1} of ${items.length}` : '0 of 0'}
              </span>
              <Button
                variant="outline"
                size="sm"
                disabled={selectedIdx >= items.length - 1}
                onClick={() => setSelectedIdx((i) => Math.min(items.length - 1, i + 1))}
              >
                Next <ChevronRightIcon className="size-4 ml-1" />
              </Button>
            </div>
          </CardContent>
        </Card>

        {loading ? (
          <div className="py-16 flex items-center justify-center text-muted-foreground gap-2">
            <Loader2Icon className="size-5 animate-spin" /> Loading OCR workspace...
          </div>
        ) : !currentItem ? (
          <Card>
            <CardContent className="py-12 text-center text-muted-foreground">
              No images found in this OCR assignment.
            </CardContent>
          </Card>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
            {/* Image Queue Sidebar */}
            <Card className="lg:col-span-3 max-h-[700px] overflow-y-auto">
              <CardHeader className="pb-2">
                <CardTitle className="text-sm">Assigned Images</CardTitle>
              </CardHeader>
              <CardContent className="space-y-1.5">
                {items.map((it, idx) => (
                  <button
                    key={it.file_id}
                    type="button"
                    onClick={() => setSelectedIdx(idx)}
                    className={`w-full text-left px-2.5 py-2 rounded-lg border text-xs transition-colors flex items-center justify-between gap-2 ${
                      idx === selectedIdx
                        ? 'border-primary bg-primary/10 font-medium'
                        : 'border-border hover:bg-muted/50'
                    }`}
                  >
                    <span className="truncate">#{it.ordinal} {it.filename}</span>
                    <Badge
                      variant={
                        it.item_state === 'REJECTED'
                          ? 'destructive'
                          : ['VERIFIED_COMPLETE', 'COMPLETED'].includes(it.item_state)
                            ? 'default'
                            : 'outline'
                      }
                      className="text-[10px] shrink-0"
                    >
                      {it.item_state}
                    </Badge>
                  </button>
                ))}
              </CardContent>
            </Card>

            {/* Main Image & Crop Viewer */}
            <Card className="lg:col-span-5">
              <CardHeader className="pb-2">
                <div className="flex items-center justify-between">
                  <CardTitle className="text-sm truncate">{currentItem.filename}</CardTitle>
                  <Badge variant="outline" className="text-[10px]">
                    {currentItem.ocr_status}
                  </Badge>
                </div>
                <CardDescription className="text-xs">
                  Original image and extracted text-region crop (text-only annotation contract).
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                {imgLoading ? (
                  <div className="h-64 flex items-center justify-center text-muted-foreground">
                    <Loader2Icon className="size-5 animate-spin" />
                  </div>
                ) : (
                  <>
                    <div className="rounded-lg border bg-black/5 overflow-hidden flex items-center justify-center min-h-[240px] max-h-[380px]">
                      {origImgUrl ? (
                        <img
                          src={origImgUrl}
                          alt={currentItem.filename}
                          className="max-h-[360px] object-contain"
                        />
                      ) : (
                        <span className="text-xs text-muted-foreground">Original image unavailable</span>
                      )}
                    </div>
                    {cropImgUrl && (
                      <div className="space-y-1.5">
                        <Label className="text-xs text-muted-foreground">Extracted OCR Input Crop</Label>
                        <div className="rounded-lg border bg-black/5 p-2 flex items-center justify-center max-h-[160px]">
                          <img
                            src={cropImgUrl}
                            alt="OCR text region crop"
                            className="max-h-[140px] object-contain"
                          />
                        </div>
                      </div>
                    )}
                  </>
                )}
              </CardContent>
            </Card>

            {/* Transcription Editor & Review Controls */}
            <Card className="lg:col-span-4">
              <CardHeader className="pb-2">
                <CardTitle className="text-sm flex items-center gap-1.5">
                  <SparklesIcon className="size-4 text-primary" /> Text Transcription
                </CardTitle>
                <CardDescription className="text-xs">
                  Review PaddleOCR output and confirm or correct the final text label.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                {currentItem.item_state === 'REJECTED' && currentItem.review_comment && (
                  <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive space-y-1">
                    <div className="font-semibold flex items-center gap-1.5">
                      <AlertTriangleIcon className="size-3.5" /> Rejected by Reviewer
                    </div>
                    <p>{currentItem.review_comment}</p>
                  </div>
                )}

                <div className="rounded-lg border bg-muted/40 p-3 space-y-1.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-muted-foreground font-medium">
                      PaddleOCR Prediction ({currentItem.engine_name})
                    </span>
                    {currentItem.confidence !== null && currentItem.confidence !== undefined && (
                      <Badge variant="secondary" className="text-[10px]">
                        {(currentItem.confidence * 100).toFixed(1)}% conf
                      </Badge>
                    )}
                  </div>
                  <div className="font-mono text-sm font-semibold text-foreground break-all">
                    {currentItem.raw_prediction || (
                      <span className="text-muted-foreground italic">No text detected</span>
                    )}
                  </div>
                  {currentItem.ocr_error && (
                    <p className="text-[11px] text-destructive">{currentItem.ocr_error}</p>
                  )}
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="ocr-transcription" className="text-xs font-medium">
                    Final Text Label
                  </Label>
                  <Input
                    id="ocr-transcription"
                    value={transcription}
                    onChange={(e) => setTranscription(e.target.value)}
                    placeholder="Enter recognized text (e.g. MH02AB1234)"
                    disabled={isFinalized || submitting}
                    className="font-mono text-base"
                  />
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="ocr-note" className="text-xs font-medium">
                    Annotator Note (Optional)
                  </Label>
                  <Input
                    id="ocr-note"
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                    placeholder="Optional note for reviewer"
                    disabled={isFinalized || submitting}
                  />
                </div>

                {!isFinalized ? (
                  <div className="flex flex-col gap-2 pt-1">
                    {isEdited ? (
                      <Button
                        onClick={() => handleSubmit('correct')}
                        disabled={submitting || !transcription.trim()}
                      >
                        <PencilIcon className="size-4 mr-1.5" /> Save &amp; Submit Correction
                      </Button>
                    ) : (
                      <Button
                        onClick={() => handleSubmit('confirm')}
                        disabled={submitting || !transcription.trim()}
                      >
                        <CheckCircle2Icon className="size-4 mr-1.5" /> Confirm &amp; Submit Transcription
                      </Button>
                    )}
                    <Button
                      variant="outline"
                      onClick={() => handleSubmit('unreadable')}
                      disabled={submitting}
                      className="text-amber-600 border-amber-500/40 hover:bg-amber-500/10"
                    >
                      <EyeOffIcon className="size-4 mr-1.5" /> Mark Unreadable / Needs Attention
                    </Button>
                  </div>
                ) : (
                  <div className="rounded-lg border bg-muted/30 p-3 text-xs text-muted-foreground">
                    This item is finalized ({currentItem.item_state}).
                  </div>
                )}

                {currentItem.history && currentItem.history.length > 0 && (
                  <div className="pt-3 border-t space-y-2">
                    <div className="text-xs font-medium flex items-center gap-1.5 text-muted-foreground">
                      <HistoryIcon className="size-3.5" /> Audit History
                    </div>
                    <div className="space-y-1.5 max-h-40 overflow-y-auto text-[11px]">
                      {currentItem.history.map((h, i) => (
                        <div key={i} className="p-2 rounded border bg-card">
                          <div className="flex justify-between font-medium">
                            <span>{h.action}</span>
                            <span className="text-muted-foreground">{h.actor_username || h.actor || 'System'}</span>
                          </div>
                          {h.new_text !== undefined && (
                            <div className="font-mono text-foreground mt-0.5">{h.new_text || '(empty)'}</div>
                          )}
                          {h.comment && (
                            <div className="text-muted-foreground mt-0.5">{h.comment}</div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>
          </div>
        )}
      </div>
    </>
  )
}
