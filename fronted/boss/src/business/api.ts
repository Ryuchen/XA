import { createApiClient } from "@xa/shared"

export type ApiClient = ReturnType<typeof createApiClient>
export const api: ApiClient = createApiClient("boss")
