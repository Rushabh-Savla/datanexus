import { apiFetch } from './client'

export interface OcrHistoryEntry {
  timestamp?: string
  actor?: string
  actor_id?: number
  actor_username?: string
  action?: string
  previous_text?: string | null
  new_text?: string | null
  confidence?: number | null
  comment?: string | null
}

export interface OcrAssignmentItem {
  ocr_id: string | null
  assignment_id: number
  assignment_item_id: number
  file_id: number
  ordinal: number
  filename: string
  normalized_path: string
  item_state: string
  item_error: string | null
  original_image_url: string
  crop_image_url: string | null
  raw_prediction: string | null
  final_transcription: string | null
  effective_transcription: string
  confidence: number | null
  ocr_status: string
  ocr_error: string | null
  annotation_status: string
  is_unreadable: boolean
  is_manually_corrected: boolean
  review_status: string
  review_comment: string | null
  engine_name: string
  model_version: string | null
  history: OcrHistoryEntry[]
  updated_at: string | null
}

export interface OcrSubmitPayload {
  action: 'confirm' | 'correct' | 'unreadable'
  transcription?: string
  comment?: string
}

export interface OcrSubmitResponse {
  status: string
  ocr_id: string
  assignment_item_id: number
  item_state: string
  annotation_status: string
  raw_prediction: string | null
  final_transcription: string | null
  is_unreadable: boolean
  is_manually_corrected: boolean
  submission_id: number
}

export function getOcrAssignmentItems(assignmentId: number): Promise<OcrAssignmentItem[]> {
  return apiFetch<OcrAssignmentItem[]>(`/api/v1/ocr/assignments/${assignmentId}/items`)
}

export function submitOcrAnnotation(
  assignmentId: number,
  fileId: number,
  payload: OcrSubmitPayload,
): Promise<OcrSubmitResponse> {
  return apiFetch<OcrSubmitResponse>(
    `/api/v1/ocr/assignments/${assignmentId}/items/${fileId}/submit`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  )
}

export function triggerProjectOcr(
  projectId: string,
  forceRetry = false,
): Promise<{ status: string; task_id?: string; message: string }> {
  return apiFetch(`/api/v1/ocr/projects/${projectId}/process`, {
    method: 'POST',
    body: JSON.stringify({ force_retry: forceRetry }),
  })
}

export async function fetchAuthBlobUrl(apiPath: string): Promise<string> {
  const token = localStorage.getItem('dn_token')
  const headers: Record<string, string> = {}
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  const res = await fetch(apiPath, { headers })
  if (!res.ok) {
    throw new Error(`Image fetch failed (${res.status})`)
  }
  const blob = await res.blob()
  return URL.createObjectURL(blob)
}
