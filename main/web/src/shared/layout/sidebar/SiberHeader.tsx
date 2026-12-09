import { Activity } from "lucide-react";

// 上のヘッダー左にあるロゴ（サイドバーと同じ濃い背景なので文字は白）
export function SiberHeader() {
	return (
		<div className="flex items-center gap-3">
			<div className="w-10 h-10 rounded-xl bg-violet-600 flex items-center justify-center shrink-0">
				<Activity className="w-6 h-6 text-white" />
			</div>
			<div>
				<p className="text-white font-bold text-base leading-tight">転倒予防</p>
				<p className="text-slate-400 text-xs">支援システム</p>
			</div>
		</div>
	);
}
