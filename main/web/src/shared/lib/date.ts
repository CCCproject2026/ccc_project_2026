// 日付を扱う共通の関数
// 日付はすべて "YYYY-MM-DD" の文字列で受け取る

// "YYYY-MM-DD" の形で、本当にある日付かどうかを調べる
export function isRealDate(value: string): boolean {
	// まず形をチェックする（例: 2026-10-13）
	const pattern = /^\d{4}-\d{2}-\d{2}$/;
	if (!pattern.test(value)) {
		return false;
	}

	// Date に変換して、もう一度文字列に戻す。
	// 2026-02-30 のような日付は 2026-03-02 に変わってしまうので、元と違えば「ない日付」
	const date = new Date(`${value}T00:00:00.000Z`);
	if (Number.isNaN(date.getTime())) {
		return false;
	}
	const dateText = date.toISOString().slice(0, 10);
	return dateText === value;
}

// 区切り文字や年月日の並びは環境によって異なるので、各項目を個別に取り出す。
const japanFormatter = new Intl.DateTimeFormat("ja-JP", {
	timeZone: "Asia/Tokyo",
	year: "numeric",
	month: "2-digit",
	day: "2-digit",
	hour: "2-digit",
	minute: "2-digit",
	hourCycle: "h23",
});

function japanDateParts(value: Date) {
	return Object.fromEntries(
		japanFormatter.formatToParts(value).map(({ type, value }) => [type, value]),
	);
}

// 日本時間の「今日」を "YYYY-MM-DD" で返す
export function todayInJapan(now: Date = new Date()): string {
	const { year, month, day } = japanDateParts(now);
	return `${year}-${month}-${day}`;
}

// YYYY-MM-DD 形式の日付同士で、誕生日を迎えたかどうかも考慮する。
export function ageOnDate(birthday: string, today: string): number {
	const years = Number(today.slice(0, 4)) - Number(birthday.slice(0, 4));
	return years - (today.slice(5) < birthday.slice(5) ? 1 : 0);
}

// "YYYY-MM-DD" を DB に保存する Date に変換する
// UTC の 0 時にしておくと、DB の Date 型に保存しても日付がずれない
export function toDbDate(value: string): Date {
	return new Date(`${value}T00:00:00.000Z`);
}

// DB から読んだ Date を "YYYY-MM-DD" に戻す
export function fromDbDate(value: Date): string {
	return value.toISOString().slice(0, 10);
}

// DB から読んだ Date を「1990年4月1日」の形にする（画面に表示する用）
export function formatJapaneseDate(value: Date): string {
	const parts = fromDbDate(value).split("-");
	const year = Number(parts[0]);
	const month = Number(parts[1]);
	const day = Number(parts[2]);
	return `${year}年${month}月${day}日`;
}

// 2つの日時の間の長さ。例: 1分未満、3分、1時間5分（対応記録の所要時間などに使う）
export function formatDuration(start: Date, end: Date): string {
	const minutes = Math.floor((end.getTime() - start.getTime()) / 60000);
	if (minutes < 1) return "1分未満";
	if (minutes < 60) return `${minutes}分`;
	const hours = Math.floor(minutes / 60);
	const rest = minutes % 60;
	return rest === 0 ? `${hours}時間` : `${hours}時間${rest}分`;
}

// 日時を、日本時間の「2026/10/28 14:05」の形にする（表など、幅の狭い場所に表示する用）
export function formatSlashDateTime(value: Date): string {
	const { year, month, day, hour, minute } = japanDateParts(value);
	return `${year}/${month}/${day} ${hour}:${minute}`;
}

// 日時を日本時間の「2026年10月28日 14:05」の形にする
export function formatJapaneseDateTime(value: Date): string {
	const { year, month, day, hour, minute } = japanDateParts(value);
	return `${year}年${Number(month)}月${Number(day)}日 ${hour}:${minute}`;
}
