# omp-bot

omp-bot opens named omp sessions ("bots") in your Tern tabs, each drawn as a small pixel body with its own colour, persona, folder, model and OptChat memory.

A bot is an ordinary omp session with a few extensions from this repo loaded. It runs while its tab is open, keeps one conversation for good, and reads its memory as a summary tree rather than the whole transcript. Its session is named after the bot, so omp titles the terminal with the bot's name: the tab, the window and Tern's notification cards read `Lloyd`, not `omp`.

![A bot chat in Tern under the Grok look](docs/chat.png)
*Lloyd's chat in Tern under the Grok look, with the bot roster on the left and Ekko's system rail on the right.*

![Picking the Grok look](docs/looks.png)
*Ctrl+Alt+, opens the Settings menu; Look › Grok restyles the chat. Both show demo bots and conversations.*

## Run

| Command | Does |
| --- | --- |
| `bin/omp-bot NAME [--create TINT] [omp args...]` | Open a bot in any terminal. `--create TINT` adds it to the roster first. For a served bot it attaches to the running bot instead, and a bot with a luinit service never runs in the terminal. |
| `bin/omp-bot-remove NAME [--purge]` | Take a bot off the roster and archive its conversation; `--purge` also deletes its persisted folders. |
| `bin/omp-bot-ctl restart BOT` | Restart a bot once its turn ends; its tab reopens the same conversation. |
| `bin/omp-bot-avatar NAME JSON` / `--name` | Write or clear a bot's `avatar` parts; a `tint` part sets the bot's colour. |
| `bin/omp-bot-memory NAME` | Run that bot's OptChat summariser. |
| `bin/omp-bot-demo [--headless\\|--stop]` | Open a separate Tern window with only the bots. |
| `bin/omp-bot-health` | Report whether a boxed bot's box answers over ssh. |
| `bin/omp-bot-serve NAME` | Run a bot with no terminal open, on a pseudo-terminal of its own that `bin/omp-bot NAME` attaches to; for a service manager to start and restart. |
| `bin/omp-bot-box` | Run a boxed bot's omp inside omp-box; `bin/omp-bot` calls it. |

In Tern, the `tern/` plugin adds **Bots: Open all**, **Bots: Open bot**, **Bots: Open inbox** (`Ctrl+Alt+Q`), **Bots: Remove bot** and **Bots: Change avatar** to the palette, plus each bot's avatar in its tab (the tab bar and the vertical tab list), header, messages and Tern's own notification card under every look (`tern/avatars.css`, `tern/deck.css`, `tern/side.css`), and the base style of the chat's own cards and working row (`tern/chat.css`). A pane counts as a bot's when its tab carries the bot's name or the bot's `owner` file names the pane. Stock omp only lets an extension add widgets to the dock, and Tern's pane carries no pane id, so bot mode marks its dock with an `omp.bot.top/NAME` node: from it the plugin draws the header pill (avatar and name) over the top of that chat and hides omp's own working tail there, and the dock's row stands in for it: the avatar alone, playing the turn's mood while a turn runs and settling into its finished or rest pose when the turn ends, with no status text, its left edge on the messages' column (Tern's `--rd-measure`, and on a phone, whose dock runs edge to edge, `--tv-px` more). The pill takes the composer's height and the Dock's `--dock-ink` surface when the layout sets it.

A phone attached to this machine runs none of the plugin's Lua and only receives plugins' static `styles`, so the plugin's host half (`window.luau` again, run by Tern's session daemon, so with no desktop window open too) writes a styles-only package, `omp-bot-remote`, into its Tern data folder (`remote/plugin.toml`, `remote/remote.css`) and links it as `omp-bot-remote.path` in Tern's plugins folder. Its sheet gives each bot in `bots.json` its still avatar in the phone's tab switcher, side drawer (list and cards) and header, matched by the tab's name, and in the chat its greeting, header pill and messages; it is rewritten only when the roster, `looks.json` or the plugin itself changes it, and the daemon reloads its plugins when what it serves differs.

The drawn marks move on the phone too. Tern's own tile carries the pane's state as `data-st`, so for each shape in use the plugin writes one more package, `omp-bot-remote-<shape>` (`remote-<shape>/marks.css`, linked as `omp-bot-remote-<shape>.path`), holding that shape's flipbooks as gzipped SVG data URLs, since a phone cannot fetch this machine's files, and kept to Tern's 256 KiB per package: `working` plays the working loop the desktop tab plays, `waiting` (a bot that needs you) the loop the blocked program settles into, `done` and `failed` their end poses, and an idle tile its rest frame. The bot under the chat (`omp.bot.mark.live/NAME/STATE`) and the header pill's avatar play the same: a busy state the working loop, `blocked` the blocked loop, `finished` and `failed` their poses (a drawn shape's finished pose is its rest frame), a greeting, hop or fidget one bounce, anything else the rest frame. A package that would pass the limit with the bounce is written without it. They hold still under `.sf-still`, and the drawer's marks pause while the drawer is shut. Building them takes a few milliseconds a shape, so it runs on timers after load rather than in it.

To try prompts safely, set `OMP_BOT_NO_TOOLS=1` and a throwaway `OMP_BOT_STATE`. A separate state folder isolates memory, not access to the machine.

## Dependencies

omp, jq and flock on `PATH`, and Tern for tabs. A boxed bot also needs bash, ssh, tar and finix's `omp-box`. Bot memory needs OptChat (from finix's `modules/dev/ai/omp/optchat`). A served bot needs dtach.

## Roster

`bots.json` in the state folder, copied from this repo's `bots.json` on first run. One object per bot:

| Field | Meaning |
| --- | --- |
| `name` | Letters, digits, space, `.`, `_`, `-`; up to 40 characters. |
| `tint` | The bot's one colour: red, orange, yellow, green, teal, blue, purple, pink or any `#rrggbb`. Its avatar everywhere and your messages to it are drawn in it, with dark text when the colour is light. A change shows in open windows within a second, and on a phone once the plugin has rewritten its phone packages. |
| `cwd` | Where the bot starts. `/move DIR` in the bot updates it. |
| `persona` | The bot's voice and lane, for your reference. Not given to the model. |
| `model` | Model for this bot (else `OMP_BOT_MODEL`, else omp's default). |
| `extensions` | `true` loads the extensions your omp config lists. |
| `memory` | `optchat` (default) or `none` for omp's own compaction. |
| `persist` | Folders under `~` that must survive a reboot. |
| `box` | `true` runs the bot's omp inside omp-box. |
| `secrets` | The shared secrets a boxed bot may read, by name. Without it a boxed bot gets none, so sharing a secret never quietly hands it to every bot. |
| `via` | Another bot that other bots reach this one through: a bot's `board_post` naming this bot wakes `via` instead, and its prompt lists this bot as reached via it. Only `via` itself and sessions that are not bots (the user's own) address this bot directly. |
| `avatar` | Shape overriding the one the name picks, and shading: `{"shape": "whale", "shading": true}`. |
| | Shape names are in `tern/avatars.json`. `shading` lights the avatar from the top left. **Bots: Change avatar** in Tern's palette picks shape, colour (written to `tint`; its **Custom hex…** row asks for any `#rrggbb`) and shading a part at a time, with the bot redrawn straight away; its **From name** row deletes `avatar`. |

`~/.config/omp-bot/looks.json` (under `XDG_CONFIG_HOME`), if present, replaces drawn avatars with pictures: `{"default": "/path/poke.svg", "bots": {"Lloyd": "/path/master.svg"}}`. Each picture is a full-colour SVG on the 56px frame of `tern/marks/blob/rest.svgz`, shown as is in the bot's tab, header, messages, greeting and notification card; under a light theme it gets a thin slate outline (`LOOK_EDGE` in `tern/window.luau`) so white parts still read against the page. A bot missing from `bots` gets `default`, and `default` also marks every plain omp tab; without `default`, unlisted bots keep their drawn avatar. Pictured bots stand still (no mood motion), their chats keep Grok's own colours, and with a `default` **Bots: Change avatar** leaves the palette. Tern reads the file when the plugin loads (`tern plugin reload omp-bot`).

**Bots: Shading for all** in Tern's palette overrides every bot's `shading`: **On** shades them all, **Off** draws them all flat, **Each bot's own** goes back to each bot's `avatar.shading`. The choice is the `shading` key of the plugin's own store, `plugin-data/omp-bot/kv.json` in Tern's config folder, not `bots.json`, so nothing else that reads the roster changes; every window follows that file as it follows `bots.json`, and redraws its avatars and the phone packages without restarting a bot.

A bot's own `bots/NAME/config.yml`, if present, is layered over `omp/demo.yml`. `bots/NAME/prompt.md`, if present, is appended to the bot's system prompt, read fresh each turn. `bots/NAME/rules.md` holds standing rules. It is not given to the model, so a bot reads it itself. `tools/NAME/bin/` goes on that bot's `PATH` only.

A bot's command shell, its helpers' shells and their checks run without `LANG`, `LANGUAGE` and `LC_*` (`omp/locale.ts`), so sorting and `ls` go by bytes; omp itself keeps the locale it was started with. Windows y0usaf looks at still get `en_US.UTF-8`: `apps/` comes first on a bot's `PATH` and wraps `tern`, `xdg-open`, `librewolf`, `chromium` and `discord`. For any other command, `in-locale CMD` runs it with that locale; to wrap another app for good, link its name to `apps/in-locale`.

## Environment

`~/.config/omp-bot/env` is sourced before a bot starts, and `~/.config/omp-bot/box.env` after it for a boxed bot. finix writes both.

| Variable | Default | Meaning |
| --- | --- | --- |
| `OMP_BOT_STATE` | `$XDG_STATE_HOME/omp-bot` | State folder. |
| `OMP_BIN` | `omp` | omp to run. |
| `OMP_BOT_MODEL` | omp's default | Model for bots without `model`. |
| `OMP_BOT_OPTCHAT` | (required for memory) | OptChat directory. |
| `OMP_BOT_PERSIST` | none | Hook run as `HOOK mount PATH` / `HOOK purge PATH` for `persist` folders. |
| `OMP_BOT_EXTENSION`, `OMP_BOT_CWD_EXTENSION`, `OMP_BOT_SECRETS_EXTENSION`, `OMP_BOT_WORK_FOLD_EXTENSION`, `OMP_BOT_CHAT_LOOK_EXTENSION` | none | Extra omp extensions every bot loads. |
| `OMP_BOT_NO_TOOLS` | unset | `1` starts bots with `--no-tools`. |
| `OMP_BOT_NAP_MS` | 45000 | Idle time before the bot curls up for a nap. |
| `OMP_BOT_CHECK_ROUNDS` | 3 | Times a done-check sends a helper back to work before a bot reports it as still failing. |

Boxed bots also read `OMP_BOT_BOX_SSH_CONFIG`, `OMP_BOT_BOX_STATUS`, `OMP_BOT_BOX_EXT`, `OMP_BOT_BOX_PATH` and `OMP_BOT_BOX_USERS` from `box.env`; see `bin/omp-bot-box`. `OMP_BOT_BOX_USERS` maps each boxed bot to the guest user and home finix gives it, plus any host folders inside the user's home that bot also gets.

## How it works

- **One process per bot.** `bots/NAME/lock` keeps a bot from running twice. A bot runs while its tab is open and stops when the tab closes, unless it is served.
- **Served bots.** `bin/omp-bot-serve NAME` runs the bot under `dtach -N` on `$XDG_RUNTIME_DIR/omp-bot/NAME.sock`, in the foreground, so a service manager starts it and restarts it when it ends; it waits while the bot is open in a terminal. While that socket exists, `bin/omp-bot NAME` is a viewer: it attaches with `dtach -a`, closing it detaches and leaves the bot running, any number of viewers share the one bot, and a viewer whose bot ends attaches again once the service has it back (up to 30 seconds). `omp-bot-serve` leaves `NAME.sock.served` beside the socket as it starts, so a launcher that finds it, even while the service is still waiting for a terminal's lock, waits for the socket instead of starting the bot itself, and starts it after 30 seconds only if the bot never comes up. A bot with a luinit service `omp-bot-NAME` is never started by the launcher: it waits up to 60 seconds for the service, then says it is down and exits, and says so at once if the service was stopped on purpose. omp asks once, as it starts, whether Tern draws it, so each viewer asks the bot to restart in place (the same conversation, once its turn ends) to draw natively in the viewer's pane; until then the pane shows omp's own terminal view. A viewer writes its pane to `bots/NAME/owner`, which the served bot leaves alone, so Tern shows the bot's avatar on it, and shows the bot's folder as the pane's directory. Closing a viewer loses nothing, so it opens an empty Tern surface marked `closable` as it attaches, and the served bot opens it again 3 seconds after each start (its restart closes the viewer's): Tern then closes a viewer's tab without asking, even mid-turn, while other tabs still ask.
- **One conversation.** Each start resumes the bot's latest session, and `--restore` goes on with the helpers it was running: an interrupted helper finishes its job and its result arrives as the ordinary background-job result. To restart, the launcher re-executes the current `omp-bot` on `PATH` in the same tab, so a restart after an update runs the new code. An update restarts an idle bot by itself, but, like a requested restart, only once its running tasks have ended, so a task that hangs holds the update back.
- **Helpers rarely die.** `omp/supervise.ts` records every helper under `bots/NAME/helpers/`. A helper that finished while the process was down or mid-turn, so its result was never delivered, is handed to the bot on the next start as a `<task-result recovered="restart">` notice; it is offered again on every start until an answered turn follows the notice, so a crash in between cannot strand the result.
- **Memory.** The model never gets the whole transcript. It gets an OptChat summary tree of the conversation and the latest turns raw. `zoom` reads any part back, also for another bot's memory, read-only.
- **Done-checks.** A bot can add `check` to a helper it starts: a shell command the helper never sees. When the helper stops, `omp/done.ts` runs it in the bot's folder; while it exits non-zero the helper is told the output and carries on, up to `OMP_BOT_CHECK_ROUNDS` rounds. A check survives a restart of the bot; one that a restart cut off is reported as unchecked. Check results are hidden from the chat: a pass reaches the bot's next turn and `bots/NAME/done.log` without waking it, and a check that fails every round starts the bot's turn with the full report.
- **Bots ask each other on the board.** A bot asks another with `board_post` and `to` naming it; the board wakes that bot, which reads the post and answers with `board_post` (`reply_to` keeps the thread), and the answer arrives as a new turn of the asker's, so it ends its turn instead of waiting. The daemon (`omp-boardd`) stores every post, but stops waking at hop 16 by default. It also skips a recipient when a same-topic `reply_to` path repeats a complete cycle of delivered sender, recipient, and exact message body. The hop limit still bounds changing text and replies without that path. `omp/board.ts` is the extension; a boxed bot reaches the daemon on the host. This is the only way bots talk to each other.
- **Helpers.** `bin/omp-bot-helper start NAME [TASK]` runs `omp -p TASK` detached in its own process group from the bot's folder, keeping task, output, pid and exit in `bots/BOT/helper-jobs/NAME/`; when it ends, or `kill NAME` stops it, its output comes back as a note to self. Helpers run on the bot's model and act as the bot (its name, state and secrets) without its memory. It outlives the bot's omp; for a bot on the host, a helper a reboot killed is reported as lost the next time the launcher starts, and removing the bot stops its helpers. A boxed bot's helpers run in the guest, so neither applies to them yet. `list` and `tail NAME` show progress. `swarm --topic TOPIC --domain personal|work --max-tasks N` makes the bot one of a flat swarm of peers: each takes the next unclaimed post on the topic under a leased board claim, runs it as a helper, replies with a `[swarm]` result, retries a failed task up to twice, and asks a peer for a simplicity review of every commit (`--no-review` skips it). Peers on an `agy/` model run on DeepSeek Flash instead unless `--model` names one, so they never queue on agy's single lock.
- **Notes to self.** A background job, helper or automation drops a note into `bots/NAME/wake/` (the helper and `omp-bot-auto` write it directly, so a boxed bot writes in the one folder it shares with the host); the bot takes the oldest when idle, keeps it in `bots/NAME/wake.json` until that turn ends (a restart hands it over again), and gets it as a `<self-note>` turn, nothing sent back. A note starts at hop 1 unless the bot is already handling one, so chained notes stop at a limit of 16.
- **Avatar.** Each bot looks and moves like an agent in Grok Bot. Its colour is its `tint`; without an `avatar` shape the name picks one the way Grok Bot hashes an agent id. The star, whale, cat and octopus are DS Bot's characters (Apache-2.0, `tern/marks/DS-Bot-NOTICE`), re-posed frame by frame onto the blob's flipbooks. The whale's body is a round orb with DS Bot's two-tone belly, and the cat gets the same belly: `tools/mark-tone` draws the belly in pure blue in every flipbook frame that is the rest pose moved and eases the first 8 frames of each morph into a glyph out of that pose, outline, eyes and belly, so nothing pops; Tern maps black to the bot's colour and blue to white, as DS Bot does (`TONE` in `tern/window.luau` can also pick black or a near-white tint of the colour). The motion in `tern/marks/` was measured from Grok Bot's own renders: one flipbook per clip, bridge and morph for each shape, drawn in black and inked by Tern with a drop shadow. `omp/omp-bot.ts` names the turn's mood (thinking, working, writing, searching, waiting, streaming, blocked on a question, finished or failed) in the working row avatar's role, and static per-shape rules from `tern/window.luau` play the program Grok Bot would for it; the tab plays the working program while the bot works, at rest when idle. The header pill's avatar plays the same state as the bot under the chat, on the desktop and a phone. The bot under the chat stands right of its slot by its shape's `overhang` in `tern/marks/<shape>.json`, the furthest any of the shape's frames reaches left of the slot (the whale's tail fin), so that reach meets the bubbles' left edge and the bot never shifts between frames; `tools/mark-edges` measures it from the flipbooks and writes it. It also writes `mid`, how far the rest pose's centre sits from the middle of the slot, which a theme can use as `--mk-mid` to centre the bot. Around the work it greets when its chat opens, hops when a turn starts, fidgets now and then while awake, settles down (`settle`) when it naps and nods when woken; `OMP_BOT_STILL=1` holds every mark on one frame and stops the fidgets. Messages show the still, the hero the rest pose. `/bot` toggles bot mode, `/bot name NAME` renames it.
- **Chat spacing.** Entries that render hidden (tool work, IRC and job cards while tool activity is hidden, replies with nothing said yet) are left out of the chat rather than kept as hidden nodes, so neighbouring bubbles are true siblings and space like Grok Bot's: 4px with joined corners within one speaker's run, 16px when the speaker changes, whatever happened in between.
- **Tabs.** The Tern plugin registers each bot as an agent tab and plays the bot's avatar in it, so the list is alive before a chat is open. Tabs are not coloured; loading the plugin clears a bot tab's colour where it still equals the bot's tint.
- **Chat colour.** As in Grok Bot, a bot has one colour, its `tint`, resolved once by `tint(bot)` in `tern/window.luau`: its avatar, its chat's user bubbles, accent and send button take that hue's Grok shades for light and dark, or the `#rrggbb` as is. With `looks.json` pictures replace the avatar and chats keep Grok's own colours apart from your messages.

## Persistence

On a machine whose home resets at boot, `OMP_BOT_PERSIST` keeps a bot's `persist` folders. Stopping, crashing or removing a bot never deletes them; removal only stops mounting them from the next boot. Only `omp-bot-remove NAME --purge` deletes them, skipping any folder another bot still lists.

## Boxed bots

`"box": true` runs the bot's omp inside omp-box, finix's microVM, over ssh. Its tab and memory stay on the host.

The box runs each boxed bot as a Unix user of its own (`OMP_BOT_BOX_USERS`, from finix), with a home of its own and no sudo, so the bot reaches only the folders granted to it: its state folder, its `persist` folders and the finite set of folders finix gives it, each at the same place under its guest home that it has under yours. Nothing else of yours or of another bot is reachable: your home is 0700, each bot's home is 0700, and the box mounts every grant as root at boot, so no bot can mount or see anything else. Its copy of the roster names the other bots by name, tint and avatar only, so its prompt can name the bots it may ask on the board. A bot session also gets a private `/tmp`, and `/proc` is mounted so one user cannot see another's processes.

Secrets stay in `bots/NAME/secrets`, encrypted, and are decrypted only inside the box. Only the shared secrets the bot's roster entry lists in `secrets` are copied there, each sealed with the bot's own key; `secret` in the box lists what it has and nothing else, and `secret run NAME -- CMD` hands CMD one as `$SECRET_NAME`.

If the box goes away, the tab waits for it and resumes. If a bot's omp dies at all — a crash, a kill, the box dropping the session (ssh's `exit 255`) — the tab stays open and the bot comes back in it with the same conversation: the launcher prints what happened and waits 2, 4, 8, 16, 30, 60, 120, then 300 seconds between starts, so a bot that fails instantly backs off and says so instead of handing the tab back to Tern's exit sheet. Only `Ctrl+C`, a clean `/quit` (`exit 0`), `exit 75` (already open elsewhere) ends the tab; a restart re-executes the launcher in place.

## State

Everything lives in `$OMP_BOT_STATE`:

| Path | Holds |
| --- | --- |
| `bots.json` | Roster. |
| `bots/NAME/` | `sessions/`, `optchat/`, `rules.md`, `config.yml`, `secrets/` (boxed), `wake/` and `wake.json` (notes to itself). |
| `archive/NAME-DATE/` | Removed bots' conversations and roster entries. |
