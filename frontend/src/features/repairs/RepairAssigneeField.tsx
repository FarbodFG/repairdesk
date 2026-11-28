import { useQuery } from '@tanstack/react-query'
import type { UseFormRegisterReturn } from 'react-hook-form'
import { Field } from '../../components/ui/Field'
import { request } from '../../lib/api/client'
import { keys } from '../../lib/api/queries'
import type { Staff } from '../../types/api'
import { useAuth } from '../auth/AuthProvider'

type Assignee = Pick<Staff, 'id' | 'username'>

export function RepairAssigneeField({ registration, current, error, optional }: {
  registration: UseFormRegisterReturn<'assigned_technician_id'>
  current?: Staff | null
  error?: string
  optional?: boolean
}) {
  const { user } = useAuth()
  const assignees = useQuery({
    queryKey: keys.repairAssignees,
    queryFn: ({ signal }) => request<Assignee[]>('repairs/assignees/', { signal }),
  })
  const self = assignees.data?.find((person) => person.id === user?.id)
  const others = assignees.data?.filter((person) => person.id !== user?.id)
  const currentUnavailable = current && !assignees.data?.some((person) => person.id === current.id)

  return (
    <>
      <Field
        label={optional ? 'تعمیرکار مسئول (اختیاری)' : 'تعمیرکار مسئول'}
        error={error}
        hint={assignees.isPending ? 'در حال دریافت کارکنان…' : undefined}
      >
        <select {...registration}>
          <option value="">بدون تخصیص</option>
          {self && <option value={self.id}>خودم ({self.username})</option>}
          {currentUnavailable && (
            <option value={current.id} disabled>{current.username} (مسئول فعلی)</option>
          )}
          {others?.map((person) => <option key={person.id} value={person.id}>{person.username}</option>)}
        </select>
      </Field>
      {assignees.isError && (
        <button type="button" className="text-link" onClick={() => void assignees.refetch()}>
          تلاش دوباره برای دریافت کارکنان
        </button>
      )}
    </>
  )
}
