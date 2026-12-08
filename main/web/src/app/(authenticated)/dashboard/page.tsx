import { Suspense } from "react";
import { DashboardDataErrorBoundary } from "@/features/dashboard/components/DashboardDataErrorBoundary";
import { dashboardPageNumber } from "@/features/dashboard/lib/resident-profile";
import { DashboardPage } from "@/features/dashboard/pages/DashboardPage";
import { FallAlertList } from "@/features/realtime/components/FallAlertList";
import { ReceiverStatus } from "@/features/realtime/components/ReceiverStatus";

// 受信の Provider とアラーム（音・帯）は (authenticated) の layout にある。
// 全画面でアラームを出すため。この画面では受信状態と一覧だけを出す。
export default async function DashboardRoute({
	searchParams,
}: {
	searchParams: Promise<{ page?: string | string[] }>;
}) {
	const { page } = await searchParams;
	return (
		<>
			<div className="flex flex-col gap-4 max-w-[1600px] mx-auto w-full">
				{/* AI の判定結果の受信状態と、転倒の可能性（未対応）の一覧 */}
				<ReceiverStatus />
				<FallAlertList />
			</div>
			{/*
			  統計カードや入居者一覧カードが入ったメインコンテンツ。
			  読み込み中・取得失敗の表示はこの部分だけにする。
			  （loading.tsx / error.tsx はページ全体を置き換え、上の一覧まで消してしまうため）
			*/}
			<DashboardDataErrorBoundary>
				<Suspense
					fallback={
						<p role="status" className="p-6 text-gray-500">
							入居者情報を読み込んでいます…
						</p>
					}
				>
					<DashboardPage page={dashboardPageNumber(page)} />
				</Suspense>
			</DashboardDataErrorBoundary>
		</>
	);
}
