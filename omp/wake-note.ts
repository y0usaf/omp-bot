import { randomBytes } from "node:crypto";
import { mkdirSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export function note(dir: string, text: string, hop = 1, user = false) {
	const id = `${String(Date.now()).padStart(13, "0")}-${randomBytes(4).toString("hex")}`;
	const queue = join(dir, "wake");
	mkdirSync(queue, { recursive: true });
	const payload = user ? { id, text, hop, user: true } : { id, text, hop };
	writeFileSync(join(queue, `.${id}`), JSON.stringify(payload));
	renameSync(join(queue, `.${id}`), join(queue, `${id}.json`));
}
