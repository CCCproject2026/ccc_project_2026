"use client";

import type { UserRole } from "@prisma/client";
import { Menu } from "lucide-react";
import { useState } from "react";
import { SiberHeader } from "./sidebar/SiberHeader";
import { Sidebar } from "./sidebar/Sidebar";
import { TopBarClient } from "./TopBarClient";

interface AppShellProps {
	role: UserRole;
	lastName: string;
	firstName: string;
	children: React.ReactNode;
}

// 画面の枠（上のヘッダー・左のサイドバー・中身）
// ハンバーガーボタン（ヘッダー）とサイドバーが同じ「開閉」の状態を使うので、ここで持つ
export function AppShell({
	role,
	lastName,
	firstName,
	children,
}: AppShellProps) {
	// 最初はアイコンだけの細いサイドバーにする（ハンバーガーで名前付きに広げる）
	const [collapsed, setCollapsed] = useState(true);

	return (
		<div className="flex flex-col h-screen w-screen overflow-hidden bg-gray-50/60 pb-16 md:pb-0">
			{/* 上のヘッダー：左にメニューボタンとロゴ（サイドバーと同じ濃い背景）、右にページ名 */}
			<div className="flex shrink-0 bg-white">
				{/* デスクトップでは下のサイドバーと同じ幅（閉: w-20 / 開: w-64）にして、左の列をそろえる */}
				<div
					className={`flex items-center gap-3 h-16 px-3 bg-sidebar-bg shrink-0 transition-all duration-200 ${
						collapsed ? "md:w-20 md:justify-center" : "md:w-64"
					}`}
				>
					{/* モバイルは下部タブを使うので、ボタンはデスクトップだけ */}
					<button
						type="button"
						onClick={() => setCollapsed((prev) => !prev)}
						aria-expanded={!collapsed}
						aria-controls="app-sidebar"
						aria-label={collapsed ? "サイドバーを開く" : "サイドバーを閉じる"}
						className="hidden md:flex w-14 h-12 shrink-0 items-center justify-center rounded-xl text-slate-300 hover:bg-slate-800 transition-colors"
					>
						<Menu className="w-6 h-6" />
					</button>
					{/* 閉じているとき（デスクトップ）はロゴを隠す。w-20 にはボタンしか入らないため */}
					<div className={collapsed ? "md:hidden" : undefined}>
						<SiberHeader />
					</div>
				</div>
				<div className="flex-1 min-w-0">
					{/* 通知の実データ連携までは、架空の通知バッジを表示しない。 */}
					<TopBarClient count={0} />
				</div>
			</div>

			<div className="flex flex-1 min-h-0">
				<Sidebar
					role={role}
					lastName={lastName}
					firstName={firstName}
					collapsed={collapsed}
				/>

				<main className="flex-1 p-4 md:p-6 overflow-y-auto min-w-0 bg-transparent flex flex-col gap-4 md:gap-5">
					{children}
				</main>
			</div>
		</div>
	);
}
