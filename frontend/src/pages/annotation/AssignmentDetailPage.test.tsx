import { render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import * as api from '@/api/annotation'
import { AssignmentDetailPage } from './AssignmentDetailPage'

vi.mock('@/components/layout/Topbar', () => ({ Topbar: () => null }))
vi.mock('@/api/annotation', () => ({
  getAssignment: vi.fn(), getAssignmentItems: vi.fn(), getAssignmentItemAnnotation: vi.fn(),
  fetchAssignmentImageBlobUrl: vi.fn(), cancelAssignment: vi.fn(), pauseAssignment: vi.fn(),
  resumeAssignment: vi.fn(), approveAssignmentCompletion: vi.fn(), acceptSubmittedAssignmentItems: vi.fn(),
  denyAssignmentCompletion: vi.fn(), decideItemReview: vi.fn(), dispatchRejectedToAnnotator: vi.fn(),
}))

const assignment: api.Assignment = {
  id: 1, dataset_id: 1, status: 'IN_PROGRESS', target_file_count: 2000,
  ownership_generation: 1, created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  allocated_count: 2000, completed_count: 198, progress: {
    assigned_current_count: 2000, lifetime_submitted_count: 200, submitted_ever_current_count: 200,
    original_remaining_count: 1800, rework_remaining_count: 2, history_unknown_count: 0,
    history_coverage: 'complete', status_inconsistent: false, work_available: true,
  },
}

function openPage() {
  return render(<MemoryRouter initialEntries={['/annotation/assignments/1']}>
    <Routes><Route path="/annotation/assignments/:assignmentId" element={<AssignmentDetailPage />} /></Routes>
  </MemoryRouter>)
}

describe('assignment progress from backend history', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.getAssignment).mockResolvedValue(assignment)
    vi.mocked(api.getAssignmentItems).mockResolvedValue([])
  })
  it('shows lifetime progress with no device-local or remaining item rows', async () => {
    openPage()
    expect(await screen.findByText('200 / 2000 files (10%)')).toBeInTheDocument()
    expect(screen.getByText('1800 original images remaining · 2 corrections required')).toBeInTheDocument()
  })
  it('does not silently render failed item retrieval as zero progress', async () => {
    vi.mocked(api.getAssignmentItems).mockRejectedValue(new Error('Unavailable'))
    openPage()
    expect(await screen.findByText(/Could not refresh assignment/)).toBeInTheDocument()
    expect(screen.queryByText(/0 \/ 2000 files/)).not.toBeInTheDocument()
  })
  it('surfaces incomplete history and contradictory assignment status', async () => {
    vi.mocked(api.getAssignment).mockResolvedValue({ ...assignment, progress: {
      ...assignment.progress!, history_unknown_count: 20, history_coverage: 'partial', status_inconsistent: true,
    } })
    openPage()
    expect(await screen.findByText(/Submission history is incomplete for 20 images/)).toBeInTheDocument()
    expect(screen.getByText(/Assignment status conflicts/)).toBeInTheDocument()
  })
  it('keeps displayed progress and reports staleness when refocus refresh fails', async () => {
    openPage()
    await screen.findByText('200 / 2000 files (10%)')
    vi.mocked(api.getAssignment).mockRejectedValue(new Error('Offline'))
    fireEvent.focus(window)
    expect(await screen.findByText(/Displayed data may be stale/)).toBeInTheDocument()
    expect(screen.getByText('200 / 2000 files (10%)')).toBeInTheDocument()
  })
})
