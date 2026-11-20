# Add jobhunt to Codex

Use the Codex workspace in the desktop app, or the Codex CLI on the same computer. You only need to register jobhunt once.

## 1. Install jobhunt

Unzip the jobhunt source archive you received. Open the folder containing `AGENTS.md` and `pyproject.toml`. On Mac, open Terminal, type `cd ` with a space, drag that folder into Terminal, and press Enter. On Windows, open the folder in File Explorer, type `powershell` in the address bar, and press Enter.

Install uv once using the command for your computer. Reopen your terminal in the same folder after installation. uv can download Python and install jobhunt's dependencies for you. [Official uv installer instructions](https://docs.astral.sh/uv/getting-started/installation/)

**Mac Terminal**

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**Windows PowerShell**

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Run these commands from the folder you unzipped.

| Mac Terminal | Windows PowerShell |
| --- | --- |
| `uv tool install .` | `uv tool install .` |
| `jobhunt_bin="$(uv tool dir --bin)/jobhunt"` | `$jobhunt_bin = Join-Path (uv tool dir --bin) jobhunt.exe` |
| `printf '"%s" --home ~/jobhunt mcp\n' "$jobhunt_bin"` | `'"{0}" --home ~/jobhunt mcp' -f $jobhunt_bin` |

## 2. Register in the app or CLI

**Desktop app.** Open **Settings → MCP servers → Add server**. Name it `jobhunt`, choose **STDIO**, and paste the command printed above. If your app shows separate fields, put the executable path (without quotes) in **Command** and enter `--home`, `~/jobhunt`, and `mcp` as the three arguments. Save and select **Restart**. Then open the unzipped folder as a local Codex project and start a new chat. [Official app MCP steps](https://learn.chatgpt.com/docs/extend/mcp?surface=app#configure-in-the-chatgpt-desktop-app)

**CLI.** If you prefer the terminal, install the CLI and sign in yourself. In the same terminal where you set `jobhunt_bin`, run the commands below. Skip `mcp add` if you registered in the app. [Official CLI install instructions](https://learn.chatgpt.com/docs/cli)

| Mac Terminal | Windows PowerShell |
| --- | --- |
| `codex mcp add jobhunt -- "$jobhunt_bin" --home '~/jobhunt' mcp` | `codex mcp add jobhunt -- $jobhunt_bin --home '~/jobhunt' mcp` |
| `codex mcp get jobhunt` | `codex mcp get jobhunt` |
| `codex` | `codex` |

## 3. Check your setup

Starting the chat in the unzipped folder loads `AGENTS.md` and its links to the jobhunt skills. Type `/mcp` to check that jobhunt is connected. [How Codex reads AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md)

> Call jobhunt doctor and show me the result

Doctor confirms that Jobhunt is connected in this app and tells you what to set up next. It also prints the Terminal command for a full foreground search with your installed Python and home folder. For existing Chrome sign-ins, click **Add to Chrome** on the extension listing and sign in to the extension yourself. [ChatGPT for Chrome](https://chromewebstore.google.com/detail/chatgpt/hehggadaopoacecdllhhajmbjkdcmajg)

Select **@Chrome** in a Codex chat to use the `chrome` extension backend. **@Browser** opens the separate in-app browser. The standard Chrome evaluator is read-only. Jobhunt uses its Chromium fallback when the extension session has no approved way to install the page guard. [OpenAI browser extension guide](https://learn.chatgpt.com/docs/chrome-extension)

Continue with [the tester walkthrough](TESTERS.md).
