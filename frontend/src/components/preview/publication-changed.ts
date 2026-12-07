import type { ArtifactRecord } from '@/stores/preview-store';

const publicationFields = [
  'production_url', 'custom_domain', 'delivery_url',
  'release_state', 'publish_status', 'last_publish_error',
] as const;

type Publication = Pick<ArtifactRecord, (typeof publicationFields)[number]>;

/** A room snapshot can omit fields supplied by the full artifact list. */
export function publicationChanged(current: Publication, incoming: Publication): boolean {
  return publicationFields.some((field) => field in incoming && incoming[field] !== current[field]);
}
