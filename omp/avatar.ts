import { readFileSync } from "node:fs";
import { jsx } from "@oh-my-pi/pi-tui";

const TINTS = ["red", "orange", "yellow", "green", "teal", "blue", "purple", "pink"];

export function fnv(text: string): number {
	let h = 0x811c9dc5;
	for (let i = 0; i < text.length; i++) h = Math.imul(h ^ text.charCodeAt(i), 0x01000193);
	return h >>> 0;
}

function roster(name: string) {
	try {
		const bots = JSON.parse(readFileSync(`${process.env.OMP_BOT_STATE}/bots.json`, "utf8"));
		return bots.find(bot => bot.name === name) ?? {};
	} catch {
		return {};
	}
}

export function avatarOf(name: string, tint?: string): { tint: string } {
	const shade = String(tint ?? roster(name).tint ?? "").toLowerCase();
	return { tint: TINTS.includes(shade) || /^#[0-9a-f]{6}$/.test(shade) ? shade : TINTS[fnv(name) % TINTS.length] };
}

export type Kind = "live" | "still" | "hero" | "event";

export function drawAvatar(kind: Kind, name: string, poke = true, state?: string) {
	const role = state ? `omp.bot.mark.${kind}/${name}/${state}` : `omp.bot.mark.${kind}/${name}`;
	return jsx("col", { role, gap: "none", align: "center", ...(poke ? { actions: { click: "boop" } } : {}) });
}
