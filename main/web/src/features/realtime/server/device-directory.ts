import "server-only";
import { prisma } from "@/shared/lib/prisma";
import type { DeviceAssignmentEntry } from "../types";

// 検知時刻に有効な割当だけを返す。呼び出し元でスタッフ認証を行う。
export async function getDeviceDirectory(
	deviceCode: string,
	detectedAt: Date,
): Promise<DeviceAssignmentEntry[]> {
	const rows = await prisma.deviceAssignment.findMany({
		where: {
			device: { deviceCode },
			assignedAt: { lte: detectedAt },
			OR: [{ unassignedAt: null }, { unassignedAt: { gt: detectedAt } }],
		},
		take: 1,
		select: {
			assignedAt: true,
			unassignedAt: true,
			device: { select: { deviceCode: true } },
			elder: {
				select: { id: true, firstName: true, lastName: true, roomNumber: true },
			},
		},
		// 新しい割当を先にして、同じ時刻に有効な割当が重なっても新しい方を使う
		orderBy: { assignedAt: "desc" },
	});

	return rows.map((row) => ({
		deviceCode: row.device.deviceCode,
		elderId: row.elder.id,
		elderName:
			`${row.elder.lastName} ${row.elder.firstName}`.trim() || "氏名未登録",
		roomNumber: row.elder.roomNumber || "居室未登録",
		assignedAt: row.assignedAt.toISOString(),
		unassignedAt:
			row.unassignedAt === null ? null : row.unassignedAt.toISOString(),
	}));
}
