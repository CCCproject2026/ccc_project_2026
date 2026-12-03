import { NextResponse } from "next/server";
import { z } from "zod";
import { getDeviceDirectory } from "@/features/realtime/server/device-directory";
import { errorResponse } from "@/shared/lib/api-error";
import { requireStaff } from "@/shared/lib/auth";

export const dynamic = "force-dynamic";

const querySchema = z.object({
	deviceCode: z.string().regex(/^[A-Za-z0-9_-]{1,64}$/),
	detectedAt: z.iso.datetime({ offset: true }),
});

export async function GET(request: Request) {
	try {
		await requireStaff();
		const params = new URL(request.url).searchParams;
		const { deviceCode, detectedAt } = querySchema.parse({
			deviceCode: params.get("deviceCode"),
			detectedAt: params.get("detectedAt"),
		});
		const directory = await getDeviceDirectory(
			deviceCode,
			new Date(detectedAt),
		);
		return NextResponse.json(directory, {
			headers: { "Cache-Control": "no-store" },
		});
	} catch (error) {
		return errorResponse(error);
	}
}
