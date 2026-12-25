# Claude usage dashboard

A single-page dashboard for Claude tokens, sessions, estimated cost and limits. It is one HTML file with no build step and no libraries.

It opens with made-up sample data. Log sessions by hand, paste a `ccusage` export, or connect it to Claude Code on your Mac.

## Connect it to your Claude usage

You need a Mac with Claude Code and the [GitHub CLI](https://cli.github.com), signed in with `gh auth login`.

```sh
git clone https://github.com/KartBala07/claude-token-dashboard.git
cd claude-token-dashboard
python3 connector/sync.py install
```

The command prints an ID. Open the dashboard, choose **Connect**, and paste it. Do this once per device.

What `install` does:

- creates a secret gist in your GitHub account that holds the usage numbers
- adds a status line to `~/.claude/settings.json` if you have none, after backing the file up. Claude Code passes your real 5-hour and weekly percentages to it (Pro, Max and Ultra plans)
- adds a background job that updates the gist every 5 minutes when something changed

Check it with `python3 connector/sync.py status`. Remove it with `python3 connector/sync.py uninstall --delete-gist`.

## Privacy

- The gist holds token counts, model names, session times and limit percentages. It holds no prompts, project names, file paths or account details.
- A secret gist is unlisted, not locked. Anyone who has the ID can read it, so do not post it.
- Everything you log in the page stays in that browser. It does not move between devices unless you export and import it.

## Good to know

- Token counts cover Claude Code on the connected Mac, not chats on claude.ai.
- Costs are what the same tokens would cost on the API. Subscribers do not pay these amounts.
- Cached reads are shown separately and are not part of the token totals.

## Add it to a phone

Open the page in Safari or Chrome and choose Add to Home Screen. Connect inside the installed app, because it can keep separate storage from the browser.

## Tests

```sh
cd connector && python3 -m unittest test_sync
```
