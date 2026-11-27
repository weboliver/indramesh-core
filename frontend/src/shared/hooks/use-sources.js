import { useMutation, useQueryClient } from '@tanstack/react-query'
import { createCrudHooks } from './create-crud-hooks'
import api from './use-api'
import { deleteContainerPath } from './use-container-delete'

const { useList, useGet, useCreate, useUpdate } = createCrudHooks(
  'source',
  '/sources/',
  'sources',
  { listEnabled: true }
)

export function useSources(skip = 0, limit = 1000, options) {
  return useList(undefined, skip, limit, options)
}

export function useSource(id) {
  return useGet(id)
}

export function useCreateSource() {
  return useCreate()
}

export function useUpdateSource() {
  return useUpdate()
}

export function useDeleteSource() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (id) =>
      api.delete(`${deleteContainerPath('source')}${id}`).then((response) => response.data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] })
      queryClient.invalidateQueries({ queryKey: ['container-deletes'] })
    },
  })
}
