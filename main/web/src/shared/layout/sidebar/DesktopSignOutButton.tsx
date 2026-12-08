"use client";

import { useClerk } from "@clerk/nextjs";
import { LogOut } from "lucide-react";

export function DesktopSignOutButton({
	collapsed = false,
}: {
	// 閉じているときは「ログアウト」の文字を隠し、アイコンだけにする
	collapsed?: boolean;
}) {
	const { signOut } = useClerk();
	return (
		<button
			type="button"
			onClick={() => signOut({ redirectUrl: "/login" })}
			aria-label={collapsed ? "ログアウト" : undefined}
			title={collapsed ? "ログアウト" : undefined}
			className={`hidden md:flex items-center w-full text-sm text-slate-300 hover:bg-slate-800 rounded-xl transition-colors ${
				collapsed ? "justify-center px-2 py-3" : "gap-3 px-4 py-3"
			}`}
		>
			<LogOut className="w-5 h-5" />
			{!collapsed && "ログアウト"}
		</button>
	);
}
