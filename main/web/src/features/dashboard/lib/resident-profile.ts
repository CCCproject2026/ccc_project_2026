import { ageOnDate, fromDbDate, todayInJapan } from "@/shared/lib/date";

export function residentAge(dateOfBirth: Date, now = new Date()): number {
	return ageOnDate(fromDbDate(dateOfBirth), todayInJapan(now));
}

export function dashboardPageNumber(
	value: string | string[] | undefined,
): number {
	if (typeof value !== "string" || !/^[1-9]\d*$/.test(value)) return 1;
	const page = Number(value);
	return Number.isSafeInteger(page) ? page : 1;
}
