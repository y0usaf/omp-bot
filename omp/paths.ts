import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
export const STATE = process.env.OMP_BOT_STATE || join(process.env.XDG_STATE_HOME || join(homedir(), ".local/state"), "omp-bot");
export const ROSTER = join(STATE, "bots.json");
export const BOARD_HALT = join(STATE, "bots", process.env.OMP_BOT_NAME ?? "-", "board-halt.json");
