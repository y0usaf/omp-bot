import { existsSync, rmSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { STATE } from "./paths";

export default function core(pi) {
	const name = process.env.OMP_BOT_NAME;
	if (!name) {
		const dir = process.argv[process.argv.indexOf("--session-dir") + 1] ?? "";
		if (process.env.TERN_PANE && basename(dir) === "sessions" && dirname(dirname(dir)) === join(STATE, "bots")) pi.on("session_start", () => process.exit(76));
		return;
	}
	const restart = join(STATE, "bots", name, "restart");
	let ctx;

	pi.setLabel("Bot core");

	pi.on("session_start", async (_event, c) => {
		if (c.agent?.kind === "sub") return;
		ctx = c;
		c.setInterval(() => {
			if (!existsSync(restart) || !ctx?.isIdle()) return;
			rmSync(restart, { force: true });
			if (process.env.OMP_BOT_RELAUNCH) writeFileSync(process.env.OMP_BOT_RELAUNCH, "");
			ctx.shutdown();
		}, 1000);
	});
}
