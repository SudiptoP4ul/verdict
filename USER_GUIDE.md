# Verdict user guide

**Live site:** https://verdict-mmnx.onrender.com

Verdict breaks a simulated online shop, works out what went wrong, and proves it before suggesting a fix.
Nothing you do here affects a real system.

## Quick start

1. Open the site. If nobody has used it recently, the first load can take about a minute.
2. Under **Break the shop**, choose a fault. Start with **Shrink the connection pool**.
3. Choose an **Investigator**:
   - **Evidence rules** follow fixed logic and usually finish in seconds.
   - **Gemini AI agent** makes its own decisions and can take a few minutes on free models.
4. Click **Break it and investigate**.
5. Read the verdict, then click **Approve and apply the fix** and watch the chart recover.

## How to read the screen

![An investigation on the live site](linkedin/2-live-demo.png)

| What you see | What it means |
|---|---|
| Latency chart | How long the slowest 5% of checkouts take. The red area is the incident. |
| Black triangles | Changes deployed before the incident. Most are innocent. |
| `get_alert`, `query_metrics` and similar | Tools the investigator called to gather evidence |
| `hypotheses` | Suspects ranked by evidence. This is still only a guess. Evidence rules only. |
| `exp-1`, `exp-2` | Experiments that test one suspect each |
| Heals without it | How far the broken shop recovers when the suspect is removed or worked around |
| Breaks a healthy system | How much of the damage the suspect causes on its own |
| Vertical mark on the bars | The 70% needed to count as proof |
| `answer key` | The fault you chose, shown only after the investigation ends |

An experiment ends in one of three rulings:

- **Proven:** both scores reach 70%. A fix can be proposed.
- **Contributes, not sufficient:** only one score reaches 70%.
- **Cleared:** neither does. The suspect is innocent.

## Check that it works

Run these five checks with **Evidence rules**, which give consistent results.

| # | Do this | You should see |
|---|---|---|
| 1 | Run **Shrink the connection pool** | "Root cause proven", with the fix `inventory.pool_size = 8` |
| 2 | Click **Approve and apply the fix** | The chart turns green and latency drops to roughly 200 to 250ms |
| 3 | Run **Slow the payment provider** | Any recent deploys it tests are cleared. The provider is proven, with the fix `payments.provider = backup`. |
| 4 | Run **Combine two harmless events** | "No single cause proven". Declining to guess is the correct result. |
| 5 | Run **Surprise me** | The verdict matches the `answer key` line, or declines if the key is "Combine two harmless events" |

Then repeat check 1 with **Gemini AI agent**. The steps and wording vary between runs because the model
decides for itself. Compare its verdict with the answer key.

## Connect your own AI agent

Verdict's tools are available to any compatible client through MCP. With Claude Code:

```bash
claude mcp add --transport http verdict https://verdict-mmnx.onrender.com/mcp
```

Then ask: *"Start a Verdict drill and prove the root cause."*

Your agent can investigate, experiment and propose a fix. It has no tool for approving one.

## If something goes wrong

| Message or problem | What to do |
|---|---|
| The site is slow to open | Wait about a minute. The free server sleeps when idle. |
| "Gemini is overloaded right now" | Google's free models are busy. Try again shortly, or use Evidence rules. |
| "Gemini's free limit is used up for now" | Wait, or use Evidence rules. Daily limits reset at midnight Pacific time. |
| "Gemini mode has reached its daily limit" | This is Verdict's own cap of 20 AI investigations a day. |
| "Gemini rejected the request" | The owner should check `GEMINI_API_KEY` in Render. |
| "The demo is busy" | Wait a minute and try again. |
| "Unknown or expired incident" | Start a new one. Incidents are kept only in memory. |

## For the owner

- **Settings:** in Render, open the `verdict` service, then **Environment**. `GEMINI_DAILY_LIMIT` changes the
  daily cap and `GEMINI_MODELS` sets which models to try, in order.
- **Logs:** open **Logs** in the same service. Search for `Gemini` to see model errors.
- **Updates:** pushing to `main` on GitHub deploys automatically.
- **Tests:** run `.venv/bin/python -m pytest`, or check the **Actions** tab on GitHub.
- **Keys:** keep them only in Render. Never put them in the code, which is public.

## Good to know

The shop, traffic and outages are simulated. The published 100% score belongs to the evidence rules on those
simulated faults. It does not cover the Gemini agent, and does not predict results on real systems.
