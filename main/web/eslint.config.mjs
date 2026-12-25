import { FlatCompat } from "@eslint/eslintrc";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

// eslint-config-next 15 は eslintrc 形式なので FlatCompat で読み込む
const compat = new FlatCompat({ baseDirectory: __dirname });

export default [
	{
		ignores: [
			"node_modules/**",
			".next/**",
			".open-next/**",
			"build/**",
			"dist/**",
			".wrangler/**",
		],
	},
	...compat.extends("next/core-web-vitals", "next/typescript"),
];
