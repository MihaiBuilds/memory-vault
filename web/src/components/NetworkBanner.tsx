import { useHealth } from '../health'

export function NetworkBanner() {
  const { data } = useHealth()

  // Undefined until the first check has ended.
  if (data === undefined || data?.database === 'connected') return null

  const message =
    data === null
      ? 'Cannot reach Memory Vault API. Check that the server is running.'
      : 'Memory Vault is up but the database is unreachable. Some features will not work.'

  return (
    <div className="bg-danger/10 border-b border-danger text-danger text-sm px-4 py-2 text-center">
      {message}
    </div>
  )
}
