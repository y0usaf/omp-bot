import { homedir } from "node:os";
import { join } from "node:path";

export const ROOT = join(import.meta.dir, "..");
export const STATE = process.env.OMP_BOT_STATE || join(process.env.XDG_STATE_HOME || join(homedir(), ".local/state"), "omp-bot");
export const ROSTER = join(STATE, "bots.json");
export const BOARD_HALT = join(STATE, "bots", process.env.OMP_BOT_NAME ?? "-", "board-halt.json");
