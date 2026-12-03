"use client";

// 受信の状態を画面に配る Provider（詳細設計 web/03 の2章）
import { createContext, type ReactNode, useContext } from "react";
import { type FallReceiver, useFallReceiver } from "../client/useFallReceiver";
import type { UnhandledAlert } from "../types";

const FallReceiverContext = createContext<FallReceiver | null>(null);

export function FallReceiverProvider({
	onNewAlert,
	children,
}: {
	/** 新しいアラートの合図。アラーム音・対応記録（#246）はここにつなぐ */
	onNewAlert?: (alert: UnhandledAlert) => void;
	children: ReactNode;
}) {
	const receiver = useFallReceiver(onNewAlert);
	return (
		<FallReceiverContext.Provider value={receiver}>
			{children}
		</FallReceiverContext.Provider>
	);
}

export function useFallReceiverContext(): FallReceiver {
	const value = useContext(FallReceiverContext);
	if (value === null) {
		throw new Error(
			"useFallReceiverContext は FallReceiverProvider の中で使ってください",
		);
	}
	return value;
}
