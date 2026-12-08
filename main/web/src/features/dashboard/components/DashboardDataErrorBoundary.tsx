"use client";

// 入居者一覧・統計（DB から取得する部分）だけのエラー表示
// dashboard/error.tsx はページ全体を置き換えるため、転倒の可能性の一覧（FallAlertList）まで消えてしまう。
// DB の取得に失敗しても、未対応のアラートと「対応開始」ボタンは画面に残すために、範囲を分ける。
import { unstable_rethrow, useRouter } from "next/navigation";
import { Component, type ReactNode, startTransition } from "react";

type Props = { children: ReactNode };
type State = { error: unknown };

// React のエラー境界は、今のところ class でしか書けない
export class DashboardDataErrorBoundary extends Component<Props, State> {
	state: State = { error: null };

	static getDerivedStateFromError(error: unknown): State {
		return { error };
	}

	reset = () => {
		this.setState({ error: null });
	};

	render() {
		if (this.state.error !== null) {
			// redirect()（ログイン切れ・無効なスタッフ）などの Next.js の特別なエラーは、
			// ここで止めずに Next.js に渡す。渡さないと案内ページへ移動しなくなる
			unstable_rethrow(this.state.error);
			return <DashboardDataError reset={this.reset} />;
		}
		return this.props.children;
	}
}

function DashboardDataError({ reset }: { reset: () => void }) {
	const router = useRouter();

	// サーバーで描画する部分なので、データを取り直してから表示をやり直す
	function retry() {
		startTransition(() => {
			router.refresh();
			reset();
		});
	}

	return (
		<div role="alert" className="rounded-xl border border-red-200 bg-white p-6">
			<p>入居者情報を取得できませんでした。時間をおいて再度お試しください。</p>
			<button
				type="button"
				onClick={retry}
				className="mt-4 rounded-lg bg-primary px-4 py-2 text-white"
			>
				再試行
			</button>
		</div>
	);
}
