import type { AssignmentProgress } from '@/api/annotation'
import { Progress } from '@/components/ui/progress'

export function AssignmentProgressSummary({ progress, completed, allocated, percent }: {
  progress?: AssignmentProgress; completed: number; allocated: number; percent: number
}) {
  const total = progress?.assigned_current_count ?? allocated
  const submitted = progress?.submitted_ever_current_count ?? completed
  const value = progress ? (total > 0 ? Math.min(100, Math.round(submitted / total * 100)) : 0) : percent
  return <div className="space-y-1">
    <div className="flex items-center gap-2">
      <Progress value={value} className="h-1.5 flex-1" />
      <span className="text-[11px] font-medium whitespace-nowrap">{submitted}/{total} ({value}%)</span>
    </div>
    {progress && <div className="text-xs text-muted-foreground">{progress.original_remaining_count} remaining · {progress.rework_remaining_count} corrections</div>}
    {progress?.history_coverage === 'partial' && <div className="text-xs">Incomplete submission history</div>}
    {progress?.status_inconsistent && <div role="alert" className="text-xs">Assignment status needs review</div>}
  </div>
}
