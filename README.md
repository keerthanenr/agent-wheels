# Agent wheels

**Claude Code, Codex and Grok Bot in one place, drawn as spinning wheels. When one stops, you pedal.**

![The demo: two wheels are red, the pedal opens each one, an answer sets it spinning, then the pedal starts the next job.](docs/demo.gif)

A wheel spins while its agent works. It turns red when the agent is stuck on you. Press the pedal and it looks through every session and takes you to the next one that needs something. If none do, it goes grey and doesn't turn.

## Try it

The demo uses made-up sessions and doesn't touch Claude Code:

```sh
curl -O https://raw.githubusercontent.com/keerthanenr/agent-wheels/main/wheels.py
python3 wheels.py demo
```

Open http://localhost:8799. For your real sessions:

```sh
python3 wheels.py setup   # plan usage, answering from the page, and Codex approvals
python3 wheels.py
```

Or give this to your agent:

```
Set up Agent wheels for me from https://github.com/keerthanenr/agent-wheels.
Read the README and wheels.py first, and tell me what setup changes before you run it.
```

It's one Python file with nothing to install. It needs Python 3.9+ and at least one of [Claude Code](https://claude.com/claude-code), Codex or Grok Bot. Keep the file where it is after `setup`, because Claude Code runs it from there. `python3 wheels.py unsetup` takes it out again.

## What you see

- **Spinning:** working. **Red:** needs you. **Grey:** finished, your turn.
- **Where it runs:** each app has its own area. Cloud agents are up in the sky, and the ones on your computer are on the ground. The line at the top says how many will pause if your Mac sleeps.
- **Not yet:** Claude Code and Codex cloud sessions. Their sky says so.
- **Small wheels:** that session's subagents.
- **Yellow line on the tyre:** how full its context window is.
- **Small cog:** it finished, but left a command running in the background.

## Answering from the page

![A card showing the command a session wants to run, with Allow once and Don't allow.](docs/answer.jpg)

Claude's own choices become the buttons, and you can type your own answer to a question. You can also allow or refuse a permission request. The Terminal prompt still works, and whichever you answer first wins.

On a Mac, **Open chat** brings that session's Terminal tab to the front.

## Next steps

Turn on **Suggest next steps** and every finished chat comes with up to three things you could send next. Pick one and it's copied, with that chat in front, so you can paste it, change it and send it. For a connected Grok Bot it's sent straight away.

It's off until you turn it on. For Claude Code and Codex chats, Claude Haiku reads the last few messages, with no tools and through your own Claude Code login. That uses a little of your plan each time a chat finishes, and it stops when less than 10% of your 5-hour limit is left, if you've run `setup`. Grok Bots suggest their own. Nothing is saved on your computer.

## Up next

Add jobs to a list and pick who does each one: Claude Code, Codex or Grok Bot. When nothing is stuck, the pedal starts the next one. Claude Code and Codex jobs open as normal sessions in a new Terminal window, in the folder you pick. Grok Bot jobs go straight to a bot you've connected. They use your plans as usual.

A job waits while another session is busy in its folder, so two agents don't edit the same files. Start skips the wait. Jobs are saved in `~/.wheels/jobs.json`. Starting them needs a Mac.

## Alerts

You get a Mac notification when a wheel has been red for about eight seconds, unless you're looking at the page. You can turn alerts off on the page.

## Codex

Codex sessions get wheels too, named after their folder. After `setup`, Codex asks you to review the new hook. Once you trust it, the wheel turns red when Codex needs your approval. You answer in Codex, because it holds back its own prompt until a hook finishes. The wheel can stay red for a while after you approve a slow command, until its output arrives.

## Grok Bot

Each Grok Bot you connect gets its own wheel. The pedal sends it jobs, its wheel turns red when it has a question, and you answer from the page.

```
python3 wheels.py grokbot
```

It walks you through it, and you run it again for each extra bot. You need the Grok Bot app, [Node.js](https://nodejs.org) and a Cloudflare account. The free plan is enough. Run it in your own terminal, since it asks for a key.

**How it connects**

```
your Mac  -- jobs and answers -->  the bot's own webhook
your Mac  <-- status, questions --  your Cloudflare server  <-- the bot (MCP)
```

Bots run in the cloud and can't reach your Mac, so they leave word on a small server on your own Cloudflare account. Its code is the `RELAY` part of `wheels.py`. It holds each bot's name, state and next steps, and a question until you answer it or a day passes. Jobs and answers don't go through it, and it only stores fingerprints of its keys.

**Good to know**

- Each job and each answer starts a run, which uses your Grok Bot plan.
- A wheel shows what the bot reports. If it forgets to check in, the wheel says "Gone quiet".
- Results stay in your chat with the bot. When a step needs your approval, the wheel turns red and you approve it in Grok Bot.
- To disconnect and delete the server: `python3 wheels.py grokbot remove`

Without this step, you get one wheel for the whole app that shows whether its Dock badge says there's something new, and jobs land in its message box for you to send.

Grok Build, the terminal agent, isn't supported yet.

## On your phone

Install [Tailscale](https://tailscale.com) on both, run `tailscale serve --bg 8799`, then choose **Connect a phone** on the page. It gives you a code that works once, for five minutes. A connected phone can answer sessions, but can't start jobs or open Terminal. **Disconnect phones** signs them all out.

## How it works

- `claude agents --json` lists the sessions. Token counts come from the transcripts.
- A [`PermissionRequest` hook](https://code.claude.com/docs/en/hooks#permissionrequest) passes each question to the page and your answer back. If the page isn't running, Claude Code carries on as normal.
- A running Codex keeps its session log open, which is how its sessions are found.
- A status line command collects plan usage. If you already have a status line, `setup` leaves it alone.

## Privacy and safety

- If you turn on next steps, the last few messages of each finished chat go to Anthropic through your Claude Code login. That includes Codex chats.
- If you connect a Grok Bot, its name, state, next steps and any open question pass through your own Cloudflare server, and your jobs and answers go to Grok Bot. The keys are kept in `~/.wheels/grokbot.json`, readable only by you.
- The server only listens on your own computer. Phones only get in through Tailscale, after pairing. The page loads one font from Google Fonts and sends nothing else out, unless you turn on next steps or connect a Grok Bot.
- The page shows session titles, folder names, subagent names, status and token counts. It also shows the jobs you add to Up next. The only chat content it shows is the question or permission request that a session is stuck on, and next steps if you turn them on. Those stay in memory and aren't saved.
- Other websites can't read the page or send answers. **Other programs running as you on the same computer can**, including an agent, so treat it like an unlocked terminal.
- A request too long to show in full can't be allowed from the page.

## Limits

- Tested on macOS with Claude Code 2.1.358. An earlier, view-only version ran on Linux.
- Open chat only works with Apple's Terminal app.
- Codex approvals, next steps for Codex chats, and phone access are new and lightly tested.
- Connecting a Grok Bot is brand new. It's been tested with a stand-in bot and the official MCP clients, not yet with a real bot or a live Cloudflare server.
- Apart from Grok Bots, it only sees sessions on this computer, not claude.ai chats or cloud sessions.
- Session status and transcripts aren't a stable format, so a Claude Code update could break parts of it.

## Contributing

Bug reports and small fixes are welcome. It has only run on a few machines so far, so "it didn't work on mine" is useful: say which Mac or Linux version, terminal app and Claude Code version you have. Please keep it to one file with no dependencies, and don't paste chat text or `~/.wheels` files into issues.

## Licence

MIT
