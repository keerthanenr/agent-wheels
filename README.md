# Agent wheels

**Every Claude Code session on your Mac, drawn as a spinning wheel. When one stops, you pedal.**

![Four sessions drawn as wheels around a red pedal. Two are red because they need an answer.](docs/wheels.jpg)

A wheel spins while Claude works. It turns red when Claude is stuck on you. Press the pedal and it takes you to the next session that needs something, so you can answer and move on.

## Try it

The demo uses made-up sessions and doesn't touch Claude Code:

```sh
curl -O https://raw.githubusercontent.com/keerthanenr/agent-wheels/main/wheels.py
python3 wheels.py demo
```

Open http://localhost:8799. For your real sessions:

```sh
python3 wheels.py setup   # plan usage, and answering from the page
python3 wheels.py
```

It's one Python file with nothing to install. It needs Python 3.9+ and [Claude Code](https://claude.com/claude-code). Keep the file where it is after `setup`, because Claude Code runs it from there. `python3 wheels.py unsetup` takes it out again.

## What you see

- **Spinning:** working. **Red:** needs you. **Grey:** finished, your turn.
- **Small wheels:** that session's subagents.
- **Yellow line on the tyre:** how full its context window is.
- **Small cog:** it finished, but left a command running in the background.

## Answering from the page

![A card showing the command a session wants to run, with Allow once and Don't allow.](docs/answer.jpg)

Claude's own choices become the buttons, and you can type your own answer to a question. You can also allow or refuse a permission request. The Terminal prompt still works, and whichever you answer first wins.

On a Mac, **Open chat** brings that session's Terminal tab to the front.

## Up next

Add jobs to a list and pick a folder for each. When nothing is stuck, the pedal starts the next one as a normal Claude Code session in a new Terminal window. It uses your plan like any other session.

A job waits while another session is busy in its folder, so two agents don't edit the same files. Start skips the wait. Jobs are saved in `~/.wheels/jobs.json`. Starting them needs a Mac.

## How it works

- `claude agents --json` lists the sessions. Token counts come from the transcripts.
- A [`PermissionRequest` hook](https://code.claude.com/docs/en/hooks#permissionrequest) passes each question to the page and your answer back. If the page isn't running, Claude Code carries on as normal.
- A status line command collects plan usage. If you already have a status line, `setup` leaves it alone.

## Privacy and safety

- The server only listens on your own computer. The page loads one font from Google Fonts and sends nothing else out.
- The page shows session titles, folder names, subagent names, status and token counts. It also shows the jobs you add to Up next. The only chat content it shows is the question or permission request that a session is stuck on. That stays in memory and isn't saved.
- Other websites can't read the page or send answers. **Other programs running as you on the same computer can**, including an agent, so treat it like an unlocked terminal.
- A request too long to show in full can't be allowed from the page.

## Limits

- Tested on macOS with Claude Code 2.1.358. An earlier, view-only version ran on Linux.
- Open chat only works with Apple's Terminal app.
- It only sees Claude Code sessions on this computer, not claude.ai chats or cloud sessions.
- Session status and transcripts aren't a stable format, so a Claude Code update could break parts of it.

## Licence

MIT
