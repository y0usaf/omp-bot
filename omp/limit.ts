const TAIL = 2048;

export function limited(body: string, maxBytes: number, path: string): string {
	const bytes = Buffer.from(body, "utf8");
	if (bytes.length <= maxBytes) return body;
	const room = Math.max(0, maxBytes - Buffer.byteLength(path) - 112);
	const tail = Math.min(TAIL, room >> 2);
	let end = room - tail;
	let start = bytes.length - tail;
	while (end > 0 && (bytes[end] & 0xc0) === 0x80) end--;
	while (start < bytes.length && (bytes[start] & 0xc0) === 0x80) start++;
	const lastLine = bytes.lastIndexOf(10, end - 1) + 1;
	if (lastLine > end / 2) end = lastLine;
	const firstLine = bytes.indexOf(10, start - 1) + 1;
	if (firstLine > 0 && firstLine < bytes.length) start = firstLine;
	const head = bytes.subarray(0, end).toString("utf8").replace(/\n$/, "");
	return `${head}\n[cut after line ${head.split("\n").length}: ${start - end} of ${bytes.length} bytes not shown; full output: ${path}]\n${bytes.subarray(start).toString("utf8")}`;
}
