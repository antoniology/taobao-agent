/**
 * Taobao Agent for pi
 *
 * Exposes the local Taobao CLI as native pi tools. The repo is auto-detected
 * from $TAOBAO_AGENT_DIR, ~/.taobao-agent, or ~/taobao_mcp.
 * The CLI is headless by default; only `taobao_login` / `taobao_verify` open a
 * visible browser. Every action is rate-gated to avoid Taobao risk control.
 *
 * Tools:
 *   taobao_search, taobao_get_product, taobao_add_to_cart,
 *   taobao_chat, taobao_send_file, taobao_status, taobao_login,
 *   taobao_resume, taobao_verify
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";
import { Type } from "typebox";

const execFileAsync = promisify(execFile);
const candidates = [
	process.env.TAOBAO_AGENT_DIR,
	join(homedir(), ".taobao-agent"),
	join(homedir(), "taobao_mcp"),
].filter((value): value is string => Boolean(value));
const CWD =
	candidates.find((dir) => existsSync(join(dir, "server.py"))) ||
	join(homedir(), ".taobao-agent");
const PY =
	process.env.TAOBAO_AGENT_PY ||
	(process.platform === "win32"
		? join(CWD, ".venv", "Scripts", "python.exe")
		: join(CWD, ".venv", "bin", "python"));

function parseOutput(stdout: unknown, stderr: unknown): any {
	const text = String(stdout ?? "").trim();
	try {
		return JSON.parse(text);
	} catch {
		return {
			ok: false,
			error: {
				code: "BAD_OUTPUT",
				message: "Taobao CLI did not return JSON.",
				stdout: text.slice(0, 4000),
				stderr: String(stderr ?? "").slice(0, 2000),
			},
		};
	}
}

async function runTaobao(
	args: string[],
	timeoutMs = 180_000,
	signal?: AbortSignal,
): Promise<any> {
	try {
		const { stdout, stderr } = await execFileAsync(
			PY,
			["-m", "taobao_agent", ...args, "--json"],
			{
				cwd: CWD,
				env: { ...process.env, PYTHONPATH: CWD },
				timeout: timeoutMs,
				maxBuffer: 32 * 1024 * 1024,
				signal,
			},
		);
		return parseOutput(stdout, stderr);
	} catch (error: any) {
		if (error?.stdout) return parseOutput(error.stdout, error.stderr);
		return {
			ok: false,
			error: {
				code: "CLI_ERROR",
				message: String(error?.message ?? error),
				stderr: String(error?.stderr ?? "").slice(0, 2000),
			},
		};
	}
}

function resultContent(result: any): { content: any[]; details: any } {
	return {
		content: [{ type: "text", text: JSON.stringify(result, null, 2).slice(0, 30_000) }],
		details: { ok: result?.ok !== false, result },
	};
}

export default function taobaoExtension(pi: ExtensionAPI) {
	pi.registerTool({
		name: "taobao_search",
		label: "Taobao Search",
		description:
			"Search Taobao with filters (sort, price range, Tmall only, free shipping, location, paging). " +
			"Returns JSON items with item_id, title, price, sales, shop, location, image URL, url. " +
			"Use taobao_get_product(item_id) for description/images. Requires a logged-in session.",
		parameters: Type.Object({
			query: Type.String({ minLength: 1, description: "Chinese or English search keyword." }),
			sort: Type.Optional(
				Type.String({
					enum: ["default", "sales", "price_asc", "price_desc", "rating"],
					description: "Sort order (default: relevance).",
				}),
			),
			price_min: Type.Optional(Type.Number({ minimum: 0 })),
			price_max: Type.Optional(Type.Number({ minimum: 0 })),
			tmall_only: Type.Optional(Type.Boolean({ default: false })),
			free_shipping: Type.Optional(Type.Boolean({ default: false })),
			location: Type.Optional(Type.String({ description: "Seller location, e.g. 浙江 or 杭州." })),
			page: Type.Optional(Type.Integer({ minimum: 1, default: 1 })),
			limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 60, default: 20 })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["search", params.query, "--limit", String(params.limit ?? 20)];
			if (params.sort) args.push("--sort", params.sort);
			if (params.price_min != null) args.push("--price-min", String(params.price_min));
			if (params.price_max != null) args.push("--price-max", String(params.price_max));
			if (params.tmall_only) args.push("--tmall");
			if (params.free_shipping) args.push("--free-shipping");
			if (params.location) args.push("--location", params.location);
			if (params.page) args.push("--page", String(params.page));
			return resultContent(await runTaobao(args, 150_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_find_shop",
		label: "Taobao Find Shop",
		description:
			"Resolve a shop name (e.g. 三只松鼠) to shop home URLs, shop ids and Tmall/Taobao flags. " +
			"Use the returned url with taobao_search_shop.",
		parameters: Type.Object({
			keyword: Type.String({ minLength: 1, description: "Shop name or keyword." }),
			limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 20, default: 10 })),
		}),
		async execute(_id, params: any, signal) {
			return resultContent(
				await runTaobao(
					["find-shop", params.keyword, "--limit", String(params.limit ?? 10)],
					180_000,
					signal,
				),
			);
		},
	});

	pi.registerTool({
		name: "taobao_search_shop",
		label: "Taobao Shop Search",
		description:
			"Search INSIDE one shop. shop accepts a shop URL, numeric shop id, seller nick, or shop name. " +
			"query may be empty to list the shop catalog.",
		parameters: Type.Object({
			shop: Type.String({ description: "Shop URL/id/nick/name." }),
			query: Type.Optional(Type.String({ description: "Keyword; empty lists the catalog." })),
			sort: Type.Optional(
				Type.String({
					enum: ["default", "sales", "price_asc", "price_desc", "rating"],
					description: "Sort order.",
				}),
			),
			price_min: Type.Optional(Type.Number({ minimum: 0 })),
			price_max: Type.Optional(Type.Number({ minimum: 0 })),
			page: Type.Optional(Type.Integer({ minimum: 1, default: 1 })),
			limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 60, default: 20 })),
		}),
		async execute(_id, params: any, signal) {
			const args = [
				"shop-search",
				params.shop,
				params.query ?? "",
				"--limit",
				String(params.limit ?? 20),
			];
			if (params.sort) args.push("--sort", params.sort);
			if (params.price_min != null) args.push("--price-min", String(params.price_min));
			if (params.price_max != null) args.push("--price-max", String(params.price_max));
			if (params.page) args.push("--page", String(params.page));
			return resultContent(await runTaobao(args, 180_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_get_product",
		label: "Taobao Product",
		description:
			"Get a Taobao/Tmall product's title, price, shop, parameters, SKU specs, reviews and " +
			"description text. Image URLs are returned in data.images; set download_images_to to save " +
			"the returned images locally (the pi read tool can then view them).",
		parameters: Type.Object({
			product: Type.String({ description: "Item URL, share text, or numeric item id." }),
			include_reviews: Type.Optional(Type.Boolean({ default: true })),
			image_types: Type.Optional(
				Type.String({ description: "Comma-separated: gallery,detail,sku,review (default gallery,detail)." }),
			),
			image_limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 20, default: 8 })),
			download_images_to: Type.Optional(
				Type.String({ description: "Directory to save returned image bytes into." }),
			),
		}),
		async execute(_id, params: any, signal) {
			const args = ["product", params.product];
			if (params.include_reviews === false) args.push("--no-reviews");
			if (params.image_types) args.push("--image-types", params.image_types);
			args.push("--image-limit", String(params.image_limit ?? 8));
			if (params.download_images_to) args.push("--download-to", params.download_images_to);
			else args.push("--no-images");
			return resultContent(await runTaobao(args, 240_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_add_to_cart",
		label: "Taobao Add to Cart",
		description:
			"WRITE ACTION: add one product/SKU to the logged-in Taobao cart. Never checks out or pays. " +
			"Selects the first available SKU if sku is omitted. Use dry_run=true to select the SKU " +
			"and verify the button without changing the cart. Hard limit: one add per call.",
		parameters: Type.Object({
			product: Type.String({ description: "Item URL, share text, or item id." }),
			sku: Type.Optional(Type.String({ description: "SKU value id or text, e.g. 白色无光." })),
			quantity: Type.Optional(Type.Integer({ minimum: 1, maximum: 10, default: 1 })),
			verify: Type.Optional(Type.Boolean({ default: false })),
			dry_run: Type.Optional(Type.Boolean({ default: false })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["cart-add", params.product, "--quantity", String(params.quantity ?? 1)];
			if (params.sku) args.push("--sku", params.sku);
			if (params.verify) args.push("--verify");
			if (params.dry_run) args.push("--dry-run");
			return resultContent(await runTaobao(args, 240_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_chat",
		label: "Taobao Chat",
		description:
			"Open a shop's 客服 chat and optionally send ONE message. Omit message to only open. " +
			"auto_send=false prefills the message for a human. Outward-facing; keep volume low.",
		parameters: Type.Object({
			target: Type.String({ description: "Product URL/id, shop URL/id/name, or seller nick." }),
			message: Type.Optional(Type.String({ description: "Message to send; omit to only open." })),
			auto_send: Type.Optional(Type.Boolean({ default: true })),
			chat_mode: Type.Optional(
				Type.String({ enum: ["auto", "web", "launcher", "desktop"], default: "auto" }),
			),
		}),
		async execute(_id, params: any, signal) {
			const args = ["chat", params.target, "--chat-mode", params.chat_mode ?? "auto"];
			if (params.message) args.push("-m", params.message);
			if (params.auto_send === false) args.push("--no-send");
			return resultContent(await runTaobao(args, 240_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_send_file",
		label: "Taobao Send File",
		description:
			"Upload local files (DXF/DWG/STEP/PDF/ZIP/Gerber/images) into a shop chat. Sent immediately; " +
			"the seller can download them. OUTWARD-FACING. Max 2 files per call; no executables; max 50 MB. " +
			"Use a product/shop target, not a bare nick.",
		parameters: Type.Object({
			target: Type.String({ description: "Product URL/id or shop URL/id/name." }),
			files: Type.Array(Type.String(), {
				minItems: 1,
				maxItems: 2,
				description: "Local file paths (max 2).",
			}),
			message: Type.Optional(Type.String({ description: "Optional text after the files." })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["send-file", params.target, ...params.files];
			if (params.message) args.push("-m", params.message);
			return resultContent(await runTaobao(args, 300_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_status",
		label: "Taobao Status",
		description:
			"Show Taobao browser/login state, cookie presence, profile path, and rate-limit/circuit-breaker status.",
		parameters: Type.Object({}),
		async execute(_id, _params, signal) {
			return resultContent(await runTaobao(["status"], 120_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_login",
		label: "Taobao Login",
		description:
			"Open a visible browser for the QR login and wait up to wait_seconds. Only needed when " +
			"Taobao returns NEEDS_LOGIN; the session persists afterwards (headless).",
		parameters: Type.Object({
			wait_seconds: Type.Optional(Type.Integer({ minimum: 15, maximum: 600, default: 180 })),
			force: Type.Optional(Type.Boolean({ default: false })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["login", "--wait", String(params.wait_seconds ?? 180)];
			if (params.force) args.push("--force");
			return resultContent(await runTaobao(args, 660_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_verify",
		label: "Taobao Verify",
		description:
			"Open a VISIBLE browser at a product/shop URL for a human to solve Taobao's slider/CAPTCHA. " +
			"After solving, call taobao_resume to clear the local breaker and return to headless.",
		parameters: Type.Object({
			url: Type.Optional(Type.String({ description: "Product/shop URL to open." })),
			wait_seconds: Type.Optional(Type.Integer({ minimum: 15, maximum: 300, default: 180 })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["verify", "--wait", String(params.wait_seconds ?? 180)];
			if (params.url) args.push("--url", params.url);
			return resultContent(await runTaobao(args, 360_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_resume",
		label: "Taobao Resume",
		description:
			"Clear the local RATE_LIMITED circuit breaker after a human solved verification, and " +
			"return to headless mode. Does not bypass Taobao itself.",
		parameters: Type.Object({}),
		async execute(_id, _params, signal) {
			return resultContent(await runTaobao(["resume"], 120_000, signal));
		},
	});
}
