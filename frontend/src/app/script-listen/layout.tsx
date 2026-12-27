import type { Metadata } from 'next';

export const metadata: Metadata = {
  title: '台本室',
  robots: { index: false, follow: false, nocache: true },
  referrer: 'no-referrer',
};

export default function Layout({ children }: { children: React.ReactNode }) {
  return children;
}
