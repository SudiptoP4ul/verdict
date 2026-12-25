# Verdict user guide

**Live site:** https://verdict-mmnx.onrender.com

Verdict has two parts:

- **Your repositories** watches real GitHub projects and works out which commit broke a workflow.
- **Practice lab** breaks a simulated online shop so you can see the method safely.

If nobody has used the site recently, the first load can take about a minute.

## Watch your repositories

### Add one

1. Open **Your repositories**.
2. Type a repository such as `octocat/hello-world`, or paste its GitHub link, and select **Add**.
3. For a person or company, type only the name, such as `pallets`. Then choose from the list.

You can watch up to 25 repositories. Your list is saved in your browser, so it is there next time.
Verdict watches **GitHub Actions** workflows on the repository's default branch.

### Private or company repositories

Public repositories need no token. Private ones need a GitHub access token that can only read:

1. Open [GitHub's token page](https://github.com/settings/personal-access-tokens/new).
2. Under **Resource owner**, choose yourself or your company. A company may need to approve the token.
3. Choose **Only select repositories** and pick the ones to watch.
4. Under repository permissions, set **Actions** and **Contents** to **Read-only**.
5. Create the token, then paste it in Verdict under **Private repositories and access token**.

The token stays in that browser tab and is forgotten when you close it. Verdict's server passes it to GitHub
with each check and never saves it. For company code, check your company's rules first, or run your own copy
(see [For the owner](#for-the-owner)).

### Keep watch

| Button | What it does |
|---|---|
| **Check now** | Checks every repository immediately |
| **Alert me** | Sends a browser notification when a repository starts failing or recovers |
| **Copy team link** | Copies a link that adds the same repositories for a colleague. It includes repository names, but never your token. |

Verdict checks about every minute when a token is available, and every five minutes or more without one.
The page shows the current pace. **Verdict only watches while its page is open.** With alerts on, it can be in
a background tab. It cannot alert you after you close it.

### Read the result

![A failing repository on Verdict](docs/repositories.png)

| Ruling | Meaning | What to do |
|---|---|---|
| **Cause proven** | The failure repeats, and the version before this commit was re-run and still passes | Fix or revert the commit |
| **Likely cause** | It passed before this commit and failed on it, but nobody has re-tested | Follow the step shown to confirm |
| **Suspects narrowed down** | Several commits arrived between the last pass and the first failure | Test a commit in the middle of the list |
| **Not caused by code** | The same commit both passed and failed | Look for a flaky test, expired secret or outside service |
| **Cause unknown** | There is no earlier pass to compare with | Open the failing run |

**To turn "likely" into "proven":** open the failed run on GitHub and select **Re-run jobs**. If it fails again,
do the same for the last good run. If that still passes, Verdict changes the ruling at its next check.
You need write access to the repository to re-run jobs. GitHub allows re-runs for 30 days.

Verdict only reads from GitHub. It never re-runs jobs, reverts commits or changes settings.

## Try the practice lab

1. Open **Practice lab** and choose a fault. Start with **Shrink the connection pool**.
2. Choose who investigates. **Fixed rules** finish in seconds. **Gemini AI** can take a few minutes.
3. Select **Break it and investigate**.
4. Read the verdict, then select **Approve and apply the fix** and watch the shop recover.

![An investigation in the practice lab](linkedin/2-live-demo.png)

| What you see | What it means |
|---|---|
| Chart | How long the slowest 5% of checkouts take. Red is the outage, green is after the fix. |
| Black triangles | Changes released before the outage. Most are innocent. |
| Shop recovers without it | How far the broken shop heals when the suspect is removed |
| Breaks a healthy shop | How much of the damage the suspect causes on its own |
| Mark on the bars | The 70% that both tests must reach to count as proof |
| Answer | The fault you chose, shown only at the end |

## Check that it works

| # | Do this | You should see |
|---|---|---|
| 1 | Add `SudiptoP4ul/verdict` | A card with the `test` workflow and its recent results |
| 2 | Type `pallets` and select **Add** | A list of repositories to choose from |
| 3 | Add `octocat/does-not-exist` | A clear "Not found" message |
| 4 | In the lab, run **Shrink the connection pool** | "Cause proven", with the fix `inventory.pool_size = 8` |
| 5 | Approve that fix | The chart turns green and checkout drops to roughly 200 to 250ms |
| 6 | Run **Combine two harmless events** | "No single cause proven". Declining to guess is correct. |

To test a real failure, use a small repository of your own. Commit a deliberate mistake that fails its
workflow, watch Verdict name that commit, then undo it.

## Use it from your AI assistant

Any compatible assistant can use Verdict through MCP. With Claude Code:

```bash
claude mcp add --transport http verdict https://verdict-mmnx.onrender.com/mcp
```

Then ask *"Use Verdict to check pallets/flask"* or *"Start a Verdict drill and prove the cause"*.
Assistants can check public repositories only. They can suggest a fix in a drill, but cannot approve one.

## If something goes wrong

| Message or problem | What to do |
|---|---|
| The site is slow to open | Wait about a minute. The free server sleeps when idle. |
| "GitHub's hourly request limit is used up" | Add an access token, or wait up to an hour. The owner can fix this for everyone with `GITHUB_TOKEN`. |
| "Not found" for a repository that exists | It is private, or your token does not include it |
| "GitHub did not accept this access token" | It is mistyped or expired. Remove it and paste a new one. |
| "No GitHub Actions runs" | The repository has no workflow, or it has not run on the default branch |
| No alerts | Allow notifications for the site in your browser, and keep the page open |
| "Gemini is overloaded" or "limit is used up" | Use Fixed rules, or try again later |
| "Unknown or expired incident" | Start a new one. Practice incidents are kept only in memory. |

## For the owner

- **Raise the GitHub limit (recommended):** create a fine-grained token with **Public repositories** access and
  no extra permissions. In Render, open `verdict`, then **Environment**, and add it as `GITHUB_TOKEN`. This raises
  the limit from 60 to 5,000 requests an hour, shared by all visitors. Never use a token that can read private code.
- **Gemini:** `GEMINI_DAILY_LIMIT` changes the daily cap and `GEMINI_MODELS` sets which models to try.
- **Run a private copy for a company:** follow [Run it](README.md#run-it) on your own network.
- **Updates:** pushing to `main` deploys automatically. **Logs** are in Render.
- **Keys:** keep them only in Render. Never put them in the code, which is public.

## Good to know

Verdict compares workflow results. It does not read your source code, and it sends nothing from your
repositories to Gemini or any other AI model. If you check a repository through your own AI assistant, that
assistant sees the result. A "proven" ruling can still be wrong if a test fails at random, so read the commit
before you revert it.

The published 100% score belongs to the fixed rules in the simulated lab. It does not cover real repositories.
