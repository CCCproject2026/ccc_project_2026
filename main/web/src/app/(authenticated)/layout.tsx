import { AlarmSoundController } from "@/features/alarm/components/AlarmSoundController";
import { FallReceiverProvider } from "@/features/realtime/components/FallReceiverProvider";
import { AppShell } from "@/shared/layout/AppShell";
import { requireStaffPage } from "@/shared/lib/auth";

export default async function AuthenticatedLayout({
	children,
}: {
	children: React.ReactNode;
}) {
	// ACTIVE なスタッフ以外は、ここで案内ページへ移動する
	// （ページやデータ取得処理でも認可し、layout だけに頼らない）
	const loginUser = await requireStaffPage();

	// 受信（MQTT 接続とアラートの状態）は layout に置く。
	// layout はページを移動しても作り直されないので、どの画面にいてもアラームが届き、
	// ダッシュボードを離れても未対応のアラートが消えない。
	return (
		<FallReceiverProvider>
			<AppShell
				role={loginUser.role}
				lastName={loginUser.lastName}
				firstName={loginUser.firstName}
			>
				{/* アラームは全画面で出す。main がスクロールするので sticky で上に残る */}
				<AlarmSoundController />
				{children}
			</AppShell>
		</FallReceiverProvider>
	);
}
