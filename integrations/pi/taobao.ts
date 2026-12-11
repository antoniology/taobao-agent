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
 *   taobao_cart_list, taobao_cart_group_create, taobao_cart_group_assign,
 *   taobao_cart_group_remove, taobao_cart_group_delete,
 *   taobao_cart_remove, taobao_cart_history, taobao_cart_undo,
 *   taobao_orders, taobao_refund_apply, taobao_refund_history,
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
		name: "taobao_cart_list",
		label: "Taobao Cart List",
		description:
			"List the cart from structured page data. group_by='shop' groups by seller, " +
			"'native_group' shows custom groups created in the Taobao app, and " +
			"'local_group' uses agent-side groups (the PC cart can display but not create native groups). " +
			"Returns cart_id, item_id, sku_id, title, quantity, price, subtotal, and shop.",
		parameters: Type.Object({
			group_by: Type.Optional(
				Type.String({
					enum: ["shop", "native_group", "local_group"],
					default: "shop",
				}),
			),
			include_items: Type.Optional(Type.Boolean({ default: true })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["cart-list", "--group-by", params.group_by ?? "shop"];
			if (params.include_items === false) args.push("--no-items");
			return resultContent(await runTaobao(args, 180_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_cart_group_create",
		label: "Taobao Cart Group Create",
		description:
			"Create an agent-side cart group stored locally. Does not create a native Taobao group " +
			"(PC group creation is app-only).",
		parameters: Type.Object({
			name: Type.String({ minLength: 1, description: "Group name." }),
		}),
		async execute(_id, params: any, signal) {
			return resultContent(
				await runTaobao(["cart-group-create", params.name], 60_000, signal),
			);
		},
	});

	pi.registerTool({
		name: "taobao_cart_group_assign",
		label: "Taobao Cart Group Assign",
		description:
			"Put cart items into an agent-side group. Items can be cart ids, item ids, SKU ids, " +
			"or title substrings. Each cart line is in one group at a time.",
		parameters: Type.Object({
			group: Type.String({ minLength: 1 }),
			items: Type.Array(Type.String(), { minItems: 1 }),
		}),
		async execute(_id, params: any, signal) {
			return resultContent(
				await runTaobao(
					["cart-group-assign", params.group, ...params.items],
					180_000,
					signal,
				),
			);
		},
	});

	pi.registerTool({
		name: "taobao_cart_group_remove",
		label: "Taobao Cart Group Remove",
		description:
			"Remove items from an agent-side group. Omit items to empty the whole group.",
		parameters: Type.Object({
			group: Type.String({ minLength: 1 }),
			items: Type.Optional(Type.Array(Type.String())),
		}),
		async execute(_id, params: any, signal) {
			const args = ["cart-group-remove", params.group, ...(params.items ?? [])];
			return resultContent(await runTaobao(args, 180_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_cart_group_delete",
		label: "Taobao Cart Group Delete",
		description: "Delete an agent-side cart group.",
		parameters: Type.Object({
			group: Type.String({ minLength: 1 }),
		}),
		async execute(_id, params: any, signal) {
			return resultContent(
				await runTaobao(["cart-group-delete", params.group], 60_000, signal),
			);
		},
	});

	pi.registerTool({
		name: "taobao_cart_remove",
		label: "Taobao Cart Remove",
		description:
			"WRITE ACTION: remove cart items by cart id, item id, SKU id, or title substring. " +
			"Taobao moves deleted items to 收藏, not permanent deletion. The item snapshot is logged " +
			"first; use taobao_cart_undo with the returned action id to restore. dry_run=true previews.",
		parameters: Type.Object({
			items: Type.Array(Type.String(), { minItems: 1 }),
			dry_run: Type.Optional(Type.Boolean({ default: false })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["cart-remove", ...params.items];
			if (params.dry_run) args.push("--dry-run");
			return resultContent(await runTaobao(args, 240_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_cart_history",
		label: "Taobao Cart History",
		description:
			"Show recent cart actions (add/remove/group/undo) with the item snapshots needed for undo.",
		parameters: Type.Object({
			limit: Type.Optional(
				Type.Integer({ minimum: 1, maximum: 200, default: 20 }),
			),
		}),
		async execute(_id, params: any, signal) {
			return resultContent(
				await runTaobao(
					["cart-history", "--limit", String(params.limit ?? 20)],
					60_000,
					signal,
				),
			);
		},
	});

	pi.registerTool({
		name: "taobao_cart_undo",
		label: "Taobao Cart Undo",
		description:
			"Re-add items from a logged removal by action id using their exact SKU ids. " +
			"dry_run=true reports what would be added.",
		parameters: Type.Object({
			action_id: Type.String({ minLength: 1 }),
			dry_run: Type.Optional(Type.Boolean({ default: false })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["cart-undo", params.action_id];
			if (params.dry_run) args.push("--dry-run");
			return resultContent(await runTaobao(args, 240_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_orders",
		label: "Taobao Orders",
		description:
			"List bought orders with status, shop, items, and refund/return entry URLs. " +
			"Use it to find an order_id for taobao_refund_apply.",
		parameters: Type.Object({}),
		async execute(_id, _params, signal) {
			return resultContent(await runTaobao(["orders"], 180_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_refund_apply",
		label: "Taobao Refund / Return",
		description:
			"PREPARE a 退款/退货 request. Taobao PC and mobile web refuse buyer submission; " +
			"only the Taobao mobile app can submit. Resolves the order, opens the official " +
			"applyRouter URL, and returns NEEDS_MOBILE_APP plus the order-specific QR path. " +
			"It NEVER submits or claims a refund. service_type: refund, return_refund, after_sale.",
		parameters: Type.Object({
			order_id: Type.Optional(Type.String({ description: "Bought order id (preferred)." })),
			item: Type.Optional(
				Type.String({ description: "Item id or title substring if order_id is omitted." }),
			),
			service_type: Type.Optional(
				Type.String({
					enum: ["refund", "return_refund", "after_sale"],
					default: "refund",
				}),
			),
			reason: Type.Optional(Type.String()),
			amount: Type.Optional(Type.Number({ minimum: 0 })),
			description: Type.Optional(Type.String()),
			include_qr: Type.Optional(Type.Boolean({ default: true })),
		}),
		async execute(_id, params: any, signal) {
			const args = ["refund-apply"];
			if (params.order_id) args.push("--order-id", params.order_id);
			if (params.item) args.push("--item", params.item);
			if (params.service_type) args.push("--service-type", params.service_type);
			if (params.reason) args.push("--reason", params.reason);
			if (params.amount != null) args.push("--amount", String(params.amount));
			if (params.description) args.push("--description", params.description);
			if (params.include_qr === false) args.push("--no-qr");
			return resultContent(await runTaobao(args, 240_000, signal));
		},
	});

	pi.registerTool({
		name: "taobao_refund_history",
		label: "Taobao Refund History",
		description:
			"Recent refund/return preparation actions. Preparation is not a submission.",
		parameters: Type.Object({
			limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 100, default: 20 })),
		}),
		async execute(_id, params: any, signal) {
			return resultContent(
				await runTaobao(
					["refund-history", "--limit", String(params.limit ?? 20)],
					60_000,
					signal,
				),
			);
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
