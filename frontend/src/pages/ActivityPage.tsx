import { useState, useEffect, useMemo } from 'react'
import { Link } from 'react-router-dom'
import { Topbar } from '@/components/layout/Topbar'
import { Card, CardContent } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Input } from '@/components/ui/input'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { listAuditEvents, AuditEventRecord } from '@/api/annotation'
import { ArrowUpRightIcon, RefreshCwIcon, SearchIcon } from 'lucide-react'

const ACTION_LABELS: Record<string, string> = {
  LOGIN_SUCCESS: 'Logged In',
  LOGOUT: 'Logged Out',
  LOGIN_FAILED: 'Login Failed',
  PASSWORD_CHANGED: 'Password Changed',
  USER_CREATED: 'User Created',
  USER_DELETED: 'User Deleted',
  USER_UPDATED: 'User Updated',
  PROJECT_CREATED: 'Project Created',
  PROJECT_DELETED: 'Project Deleted',
  VERSION_CREATED: 'Version Created',
  JOB_CREATED: 'Task Created',
  HANDOFF_COMPLETED: 'Auto-Annotation Handoff',
  ASSIGNMENT_CREATED: 'Assignment Created',
  ASSIGNMENT_SUBMITTED_FOR_COMPLETION: 'Assignment Submitted',
  ASSIGNMENT_RESUBMITTED: 'Assignment Resubmitted',
  ASSIGNMENT_COMPLETION_APPROVED: 'Assignment Approved',
  ASSIGNMENT_COMPLETION_DENIED: 'Assignment Denied',
  ASSIGNMENT_PAUSED: 'Assignment Paused',
  ASSIGNMENT_RESUMED: 'Assignment Resumed',
  ASSIGNMENT_CANCELLED: 'Assignment Cancelled',
  ANNOTATION_ACCEPTED: 'Annotation Accepted',
  ANNOTATION_REJECTED: 'Annotation Rejected',
  ANNOTATION_BULK_ACCEPTED: 'Annotations Accepted',
}

type ActivityCategory = 'all' | 'auth' | 'projects' | 'jobs' | 'assignments' | 'reviews'

function getEventCategory(ev: AuditEventRecord): ActivityCategory {
  const action = (ev.action || '').toUpperCase()
  const rtype = (ev.resource_type || '').toLowerCase()
  if (
    rtype === 'auth' ||
    rtype === 'user' ||
    action.startsWith('LOGIN') ||
    action === 'LOGOUT' ||
    action.startsWith('USER_') ||
    action === 'PASSWORD_CHANGED'
  ) {
    return 'auth'
  }
  if (rtype === 'project' || action.startsWith('PROJECT_') || action === 'VERSION_CREATED') {
    return 'projects'
  }
  if (rtype === 'job' || action.startsWith('JOB_') || action.includes('HANDOFF')) {
    return 'jobs'
  }
  if (
    action.includes('APPROVED') ||
    action.includes('DENIED') ||
    action.includes('ACCEPTED') ||
    action.includes('REJECTED')
  ) {
    return 'reviews'
  }
  if (rtype === 'assignment' || rtype === 'assignment_item' || action.startsWith('ASSIGNMENT_')) {
    return 'assignments'
  }
  return 'all'
}

function getActionBadgeVariant(action: string): 'default' | 'secondary' | 'destructive' | 'outline' {
  const a = action.toUpperCase()
  if (a.includes('FAILED') || a.includes('DELETED') || a.includes('DENIED') || a.includes('REJECTED') || a.includes('CANCELLED')) {
    return 'destructive'
  }
  if (a.includes('APPROVED') || a.includes('ACCEPTED') || a.includes('CREATED') || a === 'LOGIN_SUCCESS') {
    return 'default'
  }
  if (a.includes('SUBMITTED') || a.includes('RESUBMITTED')) {
    return 'secondary'
  }
  return 'outline'
}

function formatEventTarget(ev: AuditEventRecord): string {
  const d = (ev.details || {}) as Record<string, unknown>
  const parts: string[] = []
  if (d.assignment_name) parts.push(String(d.assignment_name))
  else if (d.assignment_id) parts.push(`Assignment #${String(d.assignment_id)}`)
  if (d.job_name) parts.push(String(d.job_name))
  else if (d.job_id) parts.push(`Task ${String(d.job_id).slice(0, 8)}`)
  if (d.project_name) parts.push(String(d.project_name))
  if (d.version_tag) parts.push(`v${String(d.version_tag)}`)
  if (d.reason) parts.push(String(d.reason))
  if (parts.length > 0) return parts.join(' · ')
  if (d.role && ev.action === 'LOGIN_SUCCESS') return `Role: ${String(d.role)}`
  if (d.message) return String(d.message)
  if (ev.resource_type && ev.resource_id) return `${ev.resource_type} #${ev.resource_id}`
  return '—'
}

export function ActivityPage() {
  const [events, setEvents] = useState<AuditEventRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [searchTerm, setSearchTerm] = useState('')
  const [category, setCategory] = useState<ActivityCategory>('all')

  const loadEvents = async () => {
    try {
      setLoading(true)
      const ev = await listAuditEvents().catch(() => [] as AuditEventRecord[])
      setEvents(ev)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void loadEvents()
  }, [])

  const q = searchTerm.trim().toLowerCase()
  const filteredEvents = useMemo(
    () =>
      events.filter((ev) => {
        if (category !== 'all' && getEventCategory(ev) !== category) return false
        if (!q) return true
        const label = (ACTION_LABELS[ev.action] || ev.action).toLowerCase()
        return (
          ev.action.toLowerCase().includes(q) ||
          label.includes(q) ||
          (ev.username || '').toLowerCase().includes(q) ||
          formatEventTarget(ev).toLowerCase().includes(q)
        )
      }),
    [events, q, category]
  )

  return (
    <>
      <Topbar
        title="Activity"
        right={
          <Button variant="outline" size="sm" onClick={() => void loadEvents()} disabled={loading}>
            <RefreshCwIcon className={`mr-1.5 size-3.5 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </Button>
        }
      />

      <div className="flex flex-col gap-4 page-gutter">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="relative flex-1 min-w-[240px] max-w-md">
            <SearchIcon className="absolute left-3 top-1/2 -translate-y-1/2 size-4 text-muted-foreground" />
            <Input
              placeholder="Search user, project, task, assignment, or action..."
              value={searchTerm}
              onChange={(e) => setSearchTerm(e.target.value)}
              className="pl-9"
            />
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                ['all', 'All'],
                ['auth', 'Logins / Logouts'],
                ['projects', 'Projects'],
                ['jobs', 'Tasks'],
                ['assignments', 'Assignments'],
                ['reviews', 'Reviews'],
              ] as const
            ).map(([key, label]) => (
              <Button
                key={key}
                size="sm"
                variant={category === key ? 'default' : 'outline'}
                className="h-8 text-xs"
                onClick={() => setCategory(key)}
              >
                {label}
              </Button>
            ))}
          </div>
        </div>

        <Card>
          <CardContent className="pt-4">
            {loading ? (
              <div className="py-10 text-center text-muted-foreground text-sm">Loading activity...</div>
            ) : filteredEvents.length === 0 ? (
              <div className="py-10 text-center text-muted-foreground text-sm">No matching activity found.</div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Date &amp; Time</TableHead>
                    <TableHead>User</TableHead>
                    <TableHead>Activity</TableHead>
                    <TableHead>Target / Details</TableHead>
                    <TableHead className="text-right">Link</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filteredEvents.map((ev) => {
                    const actionLabel = ACTION_LABELS[ev.action] || ev.action
                    const summary = formatEventTarget(ev)
                    return (
                      <TableRow key={ev.id}>
                        <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
                          {ev.created_at ? new Date(ev.created_at).toLocaleString() : '—'}
                        </TableCell>
                        <TableCell className="text-xs font-semibold whitespace-nowrap">
                          {ev.username || (ev.user_id ? `User #${ev.user_id}` : 'System')}
                        </TableCell>
                        <TableCell className="whitespace-nowrap">
                          <Badge variant={getActionBadgeVariant(ev.action)} className="text-[11px]">
                            {actionLabel}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-xs max-w-lg truncate">
                          {ev.target_url ? (
                            <Link to={ev.target_url} className="text-primary hover:underline font-medium">
                              {summary}
                            </Link>
                          ) : (
                            <span className="text-muted-foreground">{summary}</span>
                          )}
                        </TableCell>
                        <TableCell className="text-right whitespace-nowrap">
                          {ev.target_url ? (
                            <Link
                              to={ev.target_url}
                              className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
                            >
                              Open <ArrowUpRightIcon className="size-3.5" />
                            </Link>
                          ) : (
                            <span className="text-xs text-muted-foreground">—</span>
                          )}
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
    </>
  )
}
