# Claude usage dashboard

See your Claude tokens, sessions, estimated cost and limits on your laptop and phone. The dashboard is one HTML file with no build step, no libraries and no server.

**[Open the dashboard](https://kartbala07.github.io/claude-token-dashboard/)**. It starts with made-up sample data.

This is an unofficial project and is not affiliated with Anthropic.

## Pick a setup

| | What you need | Updates by itself |
|---|---|---|
| **1. Log by hand or paste** | A browser | No |
| **2. Connect Claude Code** | Claude Code, Python 3.8 or later, a free GitHub account | Yes, about every 5 minutes |

### 1. Log by hand or paste

Open the dashboard and choose **Log usage**. Type in a session, or paste the output of any of these ([ccusage](https://ccusage.com) needs Node.js):

```sh
npx ccusage@latest daily --json
npx ccusage@latest session --json
npx ccusage@latest blocks --json
```

### 2. Connect Claude Code

Do this on the computer where you use Claude Code.

1. Install the [GitHub CLI](https://cli.github.com) and sign in:

   ```sh
   gh auth login
   ```

2. Download this project. Use the green **Code** button and **Download ZIP**, or run:

   ```sh
   git clone https://github.com/KartBala07/claude-token-dashboard.git
   ```

3. Open a terminal in the project folder. See what the installer would do, without changing anything:

   ```sh
   python3 connector/sync.py install --dry-run
   ```

4. Install it:

   ```sh
   python3 connector/sync.py install
   ```

   On Windows, use `py` instead of `python3`.

5. It prints an ID. Open the dashboard, choose **Connect**, and paste it. Do this once on each device.

The installer:

- creates a secret gist in **your** GitHub account to hold your usage numbers
- adds a status line to Claude Code's `settings.json` if you have none, after backing the file up. This is how the dashboard gets your real 5-hour and weekly percentages, which Claude Code provides on Pro, Max and Ultra plans
- schedules an update every 5 minutes (a LaunchAgent on macOS, cron on Linux, Task Scheduler on Windows)

The connector is tested on macOS. Linux and Windows support is new and has only been tested with simulated schedulers, so please open an issue if something does not work.

**Check it:** `python3 connector/sync.py status`

**Remove it all:** `python3 connector/sync.py uninstall --delete-gist`. This also deletes the gist and the connector's own files. Backups of `settings.json` stay.

## Host your own copy

You do not need to. The dashboard above works for everyone, and your data never goes to its owner. If you want your own:

1. Fork this repository.
2. In your fork, open **Settings**, then **Pages**.
3. Under **Build and deployment**, choose **Deploy from a branch**, then `main` and `/ (root)`, and save.

After a minute or so it is at `https://YOUR-USERNAME.github.io/claude-token-dashboard/`. You can also just open `index.html` from your computer.

## Add it to a phone

Open the dashboard in Safari or Chrome and choose **Add to Home Screen**. Connect inside the installed app, because it can keep separate storage from the browser. It needs an internet connection to open.

## Privacy

- The gist holds token counts, model names, session times and limit percentages. It holds no prompts, project names, file paths or account details.
- A secret gist is unlisted, not locked. **Anyone who has the ID can read it**, so do not post it.
- GitHub keeps earlier versions of a gist. Anyone with the ID can also see your past numbers and when you were active. `uninstall --delete-gist` deletes the gist with its history.
- Your browser reads the gist straight from GitHub. Nothing goes to any other server.
- Sessions you log by hand stay in that browser. To move them, export JSON on one device and import it on the other.

## Good to know

- Token counts cover Claude Code on the connected computer, not chats on claude.ai.
- Costs are what the same tokens would cost on the API. Subscribers do not pay these amounts.
- "Tokens" means input, output and cache writes. Cached reads are shown separately.
- Without the connector, the dashboard shows no limit percentage until you enter one under **Limits**, because Anthropic does not publish token caps.

## If something goes wrong

| Problem | Fix |
|---|---|
| `gh` is not found | Install the [GitHub CLI](https://cli.github.com), then open a new terminal |
| GitHub refuses to create the gist | `gh auth refresh -h github.com -s gist` |
| No limit percentages | Use Claude Code for a moment so it reports them. They need a Pro, Max or Ultra plan |
| The dashboard says the data is old | The connector only runs while that computer is awake. If it is on, run `python3 connector/sync.py status`, or install again |
| Install worked, but nothing updates | Sign in with `gh auth login`. A `GH_TOKEN` set only in your terminal is not visible to scheduled jobs |
| You already had a status line | The installer leaves it alone and prints how to combine the two |
| "That gist was not found" | Check the ID with `python3 connector/sync.py status` |

## Tests

```sh
cd connector
python3 -m unittest test_sync
```

## License

[MIT](LICENSE)
