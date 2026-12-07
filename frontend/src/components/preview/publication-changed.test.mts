import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { publicationChanged } from './publication-changed.ts';

test('a compact room snapshot preserves the selected artifact without triggering a refresh', () => {
  const selected = { release_state: 'current', delivery_url: 'https://example.com', custom_domain: null } as const;
  assert.equal(publicationChanged(selected, { custom_domain: null }), false);
});

test('new data updates once, including an explicitly cleared field', () => {
  const selected = { release_state: 'updating', custom_domain: 'example.com', last_publish_error: 'pending' } as const;
  const incoming = { release_state: 'current', last_publish_error: null } as const;
  assert.equal(publicationChanged(selected, incoming), true);
  assert.equal(publicationChanged({ ...selected, ...incoming }, incoming), false);
});
