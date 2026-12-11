import { useCallback, useMemo } from "react"
import { useSession, type SessionUser } from "@xa/shared"

export type AdminProfile = SessionUser

export function useAdminAuth() {
  const session = useSession("admin")
  const profile: AdminProfile | null = session.user
  const hasPerm = useCallback(
    (permission?: string | string[]) =>
      !permission ||
      !!profile?.is_superuser ||
      (Array.isArray(permission) ? permission : [permission]).some((code) =>
        profile?.permissions?.includes(code)
      ),
    [profile]
  )
  return useMemo(
    () => ({ ...session, profile, hasPerm }),
    [session, profile, hasPerm]
  )
}
