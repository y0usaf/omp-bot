export function limited(body: string, maxBytes: number, path: string): string {
	const bytes = Buffer.from(body, "utf8");
	if (bytes.length <= maxBytes) return body;
	let end = Math.max(0, maxBytes - Buffer.byteLength(path) - 96);
	while (end > 0 && (bytes[end] & 0xc0) === 0x80) end--;
	const line = bytes.lastIndexOf(10, end - 1) + 1;
	if (line > end / 2) end = line;
	const shown = bytes.subarray(0, end).toString("utf8").replace(/\n$/, "");
	return `${shown}\n[cut here at line ${shown.split("\n").length}, ${bytes.length - end} of ${bytes.length} bytes left; full output: ${path}]`;
}
