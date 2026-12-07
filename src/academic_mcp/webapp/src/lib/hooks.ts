import { useQuery } from '@tanstack/react-query'
import { fetchCapabilities } from '../api/research'

export function useCapabilities() {
  return useQuery({ queryKey: ['capabilities'], queryFn: fetchCapabilities, staleTime: 10 * 60_000 }).data
}
