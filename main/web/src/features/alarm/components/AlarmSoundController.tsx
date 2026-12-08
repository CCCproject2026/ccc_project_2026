"use client";

// 新しいアラートの合図でアラーム音を鳴らし、止めるボタンを出す
// 「対応開始」で未対応のアラートが無くなったら止める（Web基本設計「アラートと対応操作」）
// 音を止めてもアラートは消さない。
// 音が鳴らせない状態を隠さず、画面に文字で出す（届かない・鳴らないを「異常なし」に見せない）
// (authenticated) の layout に置くので、どの画面にいても表示される。
// 「対応開始」はダッシュボードの一覧で行うため、他の画面では一覧へのリンクを出す。
import { AlertTriangle, BellOff, BellRing, Volume2 } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useFallReceiverContext } from "@/features/realtime/components/FallReceiverProvider";
import { type AlarmSound, createAlarmSound } from "../client/alarm-sound";

export function AlarmSoundController() {
	const { newAlertCount, state } = useFallReceiverContext();
	const unhandledCount = state.alerts.filter(
		(alert) => alert.status === "unhandled",
	).length;
	const hasUnhandled = unhandledCount > 0;
	// ダッシュボード（一覧がある画面）にいるか。入所者詳細 /dashboard/[id] は一覧が無いので含めない
	const isOnDashboard = usePathname() === "/dashboard";
	const alarmRef = useRef<AlarmSound | null>(null);
	// 音を鳴らせる状態か（ブラウザの自動再生の制限・OS の音声中断で変わる）
	const [unlocked, setUnlocked] = useState(false);
	// アラームを鳴らすべき状態か（鳴らせない間も true のまま。鳴らせるようになったら音が出る）
	const [ringing, setRinging] = useState(false);

	// 未対応のアラートが無くなったら、鳴らすべき状態を戻す
	// （effect ではなく描画中に前回の値と比べる、React 推奨の書き方）
	const [prevHasUnhandled, setPrevHasUnhandled] = useState(hasUnhandled);
	if (prevHasUnhandled !== hasUnhandled) {
		setPrevHasUnhandled(hasUnhandled);
		if (!hasUnhandled) {
			setRinging(false);
		}
	}

	// アラーム音の準備と、画面を閉じたときの後片付け
	useEffect(() => {
		const alarm = createAlarmSound((isUnlocked) => setUnlocked(isUnlocked));
		alarmRef.current = alarm;

		// 画面のどこかをクリック・キー入力したら、音を鳴らせる状態にする
		// 一度有効にした後も止まることがあるので、listener は外さない
		async function handleUserAction() {
			if (alarm.isUnlocked()) return;
			const ok = await alarm.unlock();
			setUnlocked(ok);
		}
		document.addEventListener("pointerdown", handleUserAction);
		document.addEventListener("keydown", handleUserAction);

		return () => {
			document.removeEventListener("pointerdown", handleUserAction);
			document.removeEventListener("keydown", handleUserAction);
			alarm.dispose();
			alarmRef.current = null;
		};
	}, []);

	// 新しいアラートの合図が来たら（回数が増えたら）、鳴らすべき状態にする
	const [prevNewAlertCount, setPrevNewAlertCount] = useState(newAlertCount);
	if (prevNewAlertCount !== newAlertCount) {
		setPrevNewAlertCount(newAlertCount);
		if (newAlertCount > prevNewAlertCount) {
			setRinging(true);
		}
	}

	// 鳴らすべき状態で、鳴らせるなら音を出す。どちらかが外れたら止める
	useEffect(() => {
		const alarm = alarmRef.current;
		if (alarm === null) return;
		if (ringing && hasUnhandled && unlocked) {
			alarm.start();
		} else if (!ringing || !hasUnhandled) {
			alarm.stop();
		}
	}, [ringing, hasUnhandled, unlocked]);

	function stopAlarm() {
		alarmRef.current?.stop();
		setRinging(false);
	}

	const shouldRing = ringing && hasUnhandled;

	// 鳴らすべきなのに鳴らせない: 赤い警告
	if (shouldRing && !unlocked) {
		return (
			<div
				role="alert"
				className="sticky top-0 z-[60] flex flex-col gap-3 rounded-xl border border-red-300 bg-red-50 p-4 text-sm text-red-800 sm:flex-row sm:items-center sm:justify-between"
			>
				<p className="font-semibold">
					新しいアラートがありますが、アラーム音を鳴らせません。ボタンを押してください
				</p>
				<div className="flex flex-col gap-2 sm:flex-row">
					<EnableSoundButton />
					{!isOnDashboard && <AlertListLink variant="onLight" />}
				</div>
			</div>
		);
	}

	// 鳴動中: 記録の入力画面（z-50）より手前に出して、いつでも止められるようにする
	if (shouldRing) {
		return (
			<div
				role="alert"
				className="sticky top-0 z-[60] flex flex-col gap-3 rounded-xl border border-red-300 bg-red-600 p-4 text-white sm:flex-row sm:items-center sm:justify-between"
			>
				<p className="flex items-center gap-2 font-bold">
					<BellRing aria-hidden="true" className="h-5 w-5 animate-pulse" />
					アラーム鳴動中：転倒の可能性があります。現場を確認してください
				</p>
				<div className="flex flex-col gap-2 sm:flex-row">
					<button
						type="button"
						onClick={stopAlarm}
						className="flex items-center justify-center gap-2 rounded-lg bg-white px-4 py-2 text-sm font-bold text-red-700 hover:bg-red-50"
					>
						<BellOff aria-hidden="true" className="h-4 w-4" />
						アラームを止める
					</button>
					{!isOnDashboard && <AlertListLink variant="onRed" />}
				</div>
			</div>
		);
	}

	// 鳴っていない時に出すもの（両方出ることもある）
	// - 音が無効のお知らせ
	// - 音を止めた後も未対応が残っている時の案内（ダッシュボード以外。一覧は画面に出ているため）
	const showSoundDisabled = !unlocked;
	const showUnhandledReminder = hasUnhandled && !isOnDashboard;
	if (!showSoundDisabled && !showUnhandledReminder) {
		return null;
	}

	return (
		<>
			{showSoundDisabled && (
				<div className="flex flex-col gap-3 rounded-xl border border-yellow-300 bg-yellow-50 p-4 text-sm text-yellow-900 sm:flex-row sm:items-center sm:justify-between">
					<p className="font-semibold">
						アラーム音が無効です。ブラウザの制限のため、一度ボタンを押してください
					</p>
					<EnableSoundButton />
				</div>
			)}
			{/*
			  案内帯は z-30（モーダル z-50 より下）。閉じられない帯がモーダルの上に重なると、
			  入力欄が隠れて押せなくなり、リンクで入力途中のフォームを捨ててしまうため。
			  モーダルより手前に出すのは、すぐ止める必要がある「鳴動中」の帯（z-[60]）だけ。
			*/}
			{showUnhandledReminder && (
				<div
					role="status"
					className="sticky top-0 z-30 flex flex-col gap-3 rounded-xl border border-red-300 bg-red-50 p-4 text-sm text-red-800 sm:flex-row sm:items-center sm:justify-between"
				>
					<p className="flex items-center gap-2 font-semibold">
						<AlertTriangle aria-hidden="true" className="h-5 w-5" />
						未対応の転倒の可能性が {unhandledCount}件 あります
					</p>
					<AlertListLink variant="onLight" />
				</div>
			)}
		</>
	);
}

// ダッシュボードの一覧（「対応開始」ボタンがある所）へ移動するリンク
function AlertListLink({ variant }: { variant: "onRed" | "onLight" }) {
	let className =
		"flex items-center justify-center rounded-lg px-4 py-2 text-sm font-bold";
	if (variant === "onRed") {
		// 赤い帯の上: 白い枠線で目立たせる
		className += " border border-white text-white hover:bg-red-700";
	} else {
		className += " bg-red-600 text-white hover:bg-red-700";
	}
	return (
		<Link href="/dashboard" className={className}>
			一覧で対応する
		</Link>
	);
}

// クリック自体で document の listener が音を有効にする
function EnableSoundButton() {
	return (
		<button
			type="button"
			className="flex items-center justify-center gap-2 rounded-lg bg-gray-900 px-4 py-2 font-bold text-white hover:bg-gray-700"
		>
			<Volume2 aria-hidden="true" className="h-4 w-4" />
			アラーム音を有効にする
		</button>
	);
}
