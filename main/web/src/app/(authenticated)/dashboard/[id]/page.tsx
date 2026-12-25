import { ResidentDetailPage } from "@/features/dashboard/[id]/pages/ResidentDetailPage";
import { dashboardPageNumber } from "@/features/dashboard/lib/resident-profile";

export default async function DashboardDetailPage({
	params,
	searchParams,
}: {
	params: Promise<{ id: string }>;
	searchParams: Promise<{ page?: string | string[] }>;
}) {
	const [{ id }, { page }] = await Promise.all([params, searchParams]);

	return <ResidentDetailPage id={id} page={dashboardPageNumber(page)} />;
}
