import { DocumentBenchmark } from '@/components/portal/document-benchmark';

export default async function Page({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  // Keyed like /reviews/[id], so another document starts from a fresh state.
  return <DocumentBenchmark key={id} id={id} />;
}
