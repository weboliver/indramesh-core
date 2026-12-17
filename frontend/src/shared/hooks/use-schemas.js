import { useMutation, useQueryClient } from '@tanstack/react-query'
import { createCrudHooks } from './create-crud-hooks'
import api from './use-api'
import { deleteContainerPath } from './use-container-delete'

const { useList, useGet, useCreate, useUpdate } = createCrudHooks(
  'schema',
  '/schemas/',
  'schemas',
  { filterKey: 'sourceId', filterParam: 'source_id', updateRefetchType: 'all' }
)

export function useSchemas(sourceId, skip = 0, limit = 50, options) {
  return useList(sourceId, skip, limit, options)
}

export function useSchema(id) {
  return useGet(id)
}

export function useCreateSchema() {
  return useCreate()
}

export function useUpdateSchema() {
  return useUpdate()
}

export function useDeleteSchema() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (id) =>
      api.delete(`${deleteContainerPath('schema')}${id}`).then((response) => response.data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] })
      queryClient.invalidateQueries({ queryKey: ['container-deletes'] })
    },
  })
}
