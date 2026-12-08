import type { UserRole } from "@prisma/client";
import Link from "next/link";
import { DesktopSignOutButton } from "./DesktopSignOutButton";
import { SidebarAvatar } from "./SidebarAvatar";

// 名前とロールは DB の User から受け取る
// （ロールの正は DB。Clerk の publicMetadata は使わない）
interface SidebarFooterProps {
	role: UserRole;
	lastName: string;
	firstName: string;
	// 閉じているときは名前・ロールの文字を隠し、アイコンだけにする
	collapsed?: boolean;
}

export function SidebarFooter({
	role,
	lastName,
	firstName,
	collapsed = false,
}: SidebarFooterProps) {
	const displayName = `${lastName} ${firstName}`;
	const initial = lastName.charAt(0) || firstName.charAt(0) || "?";

	// ロールを日本語の表示にする
	let roleLabel = "介護士";
	if (role === "NURSE") {
		roleLabel = "看護師（管理者）";
	}

	return (
		<div className="mt-auto md:w-full">
			{/* クリックするとマイページ（自分のスタッフ情報）を開く */}
			<Link
				href="/profile"
				title="マイページ"
				aria-label={collapsed ? `マイページ（${displayName}）` : undefined}
				className={`hidden md:flex items-center border-t border-slate-800 hover:bg-slate-800/50 rounded-xl transition-colors cursor-pointer group ${
					collapsed ? "justify-center px-2 py-3" : "gap-3 px-2 py-3"
				}`}
			>
				<SidebarAvatar initial={initial} name={displayName} size="md" />
				{!collapsed && (
					<div>
						<p className="text-white text-sm leading-tight group-hover:text-primary transition-colors">
							{displayName}
						</p>
						<p className="text-slate-400 text-xs">{roleLabel}</p>
					</div>
				)}
			</Link>

			<DesktopSignOutButton collapsed={collapsed} />
		</div>
	);
}
