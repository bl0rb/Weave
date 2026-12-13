import { FeedbackPage, type FeedbackInitialFilters } from '@/components/portal/review-tasks';

export default async function FeedbackRoute({
  searchParams,
}: {
  searchParams: Promise<FeedbackInitialFilters>;
}) {
  // ?bewertung=helpful|wrong|outdated and ?bereich= preset the filters. Keyed
  // like /pruefaufgaben so a navigation to new params while on the page resets the state.
  const { bewertung, bereich } = await searchParams;
  return <FeedbackPage key={[bewertung, bereich].map((value) => value ?? '').join('\n')} initial={{ bewertung, bereich }} />;
}
