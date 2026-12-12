import { PageHeader } from "@/components/business"

export function SupportHeader(props: Parameters<typeof PageHeader>[0]) {
  return <PageHeader {...props} tone="feature" />
}
