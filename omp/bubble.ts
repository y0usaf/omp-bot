import { jsx, signal, type UiNode } from "@oh-my-pi/pi-tui";
import { drawAvatar } from "./avatar.ts";

export function foldBubble(kind: string, name: string, label: string, text: string, open = false): UiNode {
	const shown = signal(open);
	return jsx("col", {
		role: `omp.bot.${kind}/${name}`,
		children: [
			jsx("card", {
				role: "omp.bot.bubble",
				variant: "bare",
				collapsible: true,
				collapsed: () => !shown(),
				preview: "none",
				onToggle: (collapsed: boolean) => shown.set(!collapsed),
				children: [
					jsx(
						"row",
						{
							role: "omp.bot.bubble.head",
							align: "center",
							children: [drawAvatar("event", name, false), jsx("text", { role: "omp.bot.bubble.name", text: name }), jsx("text", { text: "·" }), jsx("text", { role: "omp.bot.bubble.label", text: label })],
						},
						"head",
					),
					jsx("md", { text }),
				],
			}),
		],
	}) as UiNode;
}
