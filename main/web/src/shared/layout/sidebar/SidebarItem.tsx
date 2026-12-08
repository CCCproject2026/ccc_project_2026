"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";

interface SidebarItemProps {
	icon: ReactNode;
	label: string;
	href: string;
	// 閉じているときはラベルを隠し、アイコンだけにする
	collapsed?: boolean;
}

export function SidebarItem({
	icon,
	label,
	href,
	collapsed = false,
}: SidebarItemProps) {
	const pathname = usePathname();
	// 子ページ（例: /staff/invitations）を開いているときも、親のメニューを選択中にする
	const isActive = pathname === href || pathname.startsWith(`${href}/`);
	return (
		<Link
			href={href}
			// ラベルを隠すときは、読み上げ用の名前をここに付ける
			aria-label={collapsed ? label : undefined}
			title={collapsed ? label : undefined}
			className={`flex items-center rounded-xl text-sm font-medium transition-colors ${
				collapsed ? "justify-center px-2 py-3" : "gap-3 px-4 py-3"
			} ${
				isActive
					? "bg-violet-600 text-white shadow-lg shadow-violet-600/30"
					: "text-slate-300 hover:bg-slate-800"
			}`}
		>
			{icon}
			{!collapsed && <span>{label}</span>}
		</Link>
	);
}
