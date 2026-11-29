import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { createCrudHooks } from './create-crud-hooks'
import api from './use-api'
import { deleteContainerPath } from './use-container-delete'

const { useList, useGet, useCreate, useUpdate } = createCrudHooks(
  'object-type',
  '/object-types/',
  'object-types',
  { filterKey: 'schemaId', filterParam: 'schema_id', updateRefetchType: 'all' }
)

export function useObjectTypes(schemaId, skip = 0, limit = 50, options = {}) {
  const { lang, ...rest } = options
  const extraParams = lang ? { lang } : {}
  return useList(schemaId, skip, limit, { staleTime: 60_000, extraParams, ...rest })
}

export function useObjectType(id, lang) {
  const fallback = useGet(!lang ? id : undefined)
  const withLang = useQuery({
    queryKey: ['object-types', { id, lang }],
    queryFn: () => api.get(`/object-types/${id}`, { params: lang ? { lang } : {} }).then(r => r.data),
    enabled: !!id && !!lang,
  })
  return lang ? withLang : fallback
}

export function useCreateObjectType() {
  return useCreate()
}

export function useUpdateObjectType() {
  return useUpdate()
}

// 331.2-13: the route admits the delete (202 + task id); the worker removes the
// type. The hook returns that task so the caller can show "started" and follow
// it; the container lists refresh when the task ends, not when the 202 arrives.
export function useDeleteObjectType() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (id) =>
      api.delete(`${deleteContainerPath('object_type')}${id}`).then((response) => response.data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] })
      queryClient.invalidateQueries({ queryKey: ['container-deletes'] })
    },
  })
}
