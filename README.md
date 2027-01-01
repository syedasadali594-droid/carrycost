# CarryCost

**What is your context costing you?** A live, local dashboard for Claude Code that prices every tool result for as long as it stays in context.

![CarryCost dashboard showing a made-up session](docs/dashboard.png)

A file read is not a one-time cost. It is sent again with every later request until the context is compacted. CarryCost estimates that carry cost per result, flags the ones you could have avoided, and turns them into rules you can paste into `CLAUDE.md`.

## Run it

    python agent_monitor.py          # your own sessions, at http://127.0.0.1:8765
    python agent_monitor.py --demo   # a made-up session

On Windows you can double-click `start-monitor.cmd`. Python 3.8+, standard library only.

| Option | What it does |
|---|---|
| `--port 9000` | use another port |
| `--no-browser` | don't open the browser |
| `--claude-dir PATH` | read a different Claude config folder (default `~/.claude`, or `CLAUDE_CONFIG_DIR`) |
| `--demo` | show a made-up session |

## What's on the page

- **Totals:** session cost, carry cost of tool results, and the part flagged as avoidable.
- **Flight recorder:** a timeline of the main session and each subagent, with tool calls and errors.
- **Context carry ledger:** the costliest tool results, how often each was re-sent, and suggested `CLAUDE.md` rules.
- **Agents, models, routing, advisor and a filterable session log.**
- **Export JSON:** download the displayed snapshot as `carrycost.json`. Each agent has a generated label, cost in USD (`null` if pricing is incomplete), estimated carry cost in USD and a tool-call count. No prompts, paths, code or custom names are exported.
- **Share card:** an image with totals only. No prompts, paths or code.

## Privacy

CarryCost reads the transcripts in `~/.claude/projects/` and never writes to them. The server listens on `127.0.0.1` only and refuses requests addressed to any other host name. The page loads nothing from the internet.

## How accurate is it?

Treat every figure as an estimate.

- The ledger estimates one token per four text characters plus 1,296 tokens per image in a tool result. It assumes a 1000 × 1000 image (36 × 36 patches in [Claude's vision guide](https://platform.claude.com/docs/en/build-with-claude/vision#resolution-and-token-cost)). This can overestimate thumbnails and underestimate large screenshots. CarryCost counts image blocks without decoding or fetching them.
- A result is priced as one 5-minute cache write and then a cache read on each later request. Cache expiry, long-prompt surcharges and tool call inputs are left out.
- "Read again" means the same agent read the same range of an unchanged file again before compacting. "Unchanged" only knows about edits made through Claude's edit tools.
- The bundled prices were checked against the Claude API pricing page on 2026-12-30. Models without a matching price show no cost. On a subscription you aren't billed per token.
- The transcript format is internal to Claude Code and may change between versions.

## Updating prices

Edit [prices.json](prices.json) next to `agent_monitor.py` and restart CarryCost. Each model ID has three rates in USD per million tokens, `input`, `output` and `cache_read`. Cache writes cost 1.25 times the input rate for five minutes and twice the input rate for one hour.

For a long-prompt surcharge, set both `long_prompt` and `long_factor`. For example, the bundled Haiku 5.5 rates multiply the request cost by 5 when the prompt exceeds 100,000 tokens.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [ROADMAP.md](ROADMAP.md).

## License

[MIT](LICENSE). This is an unofficial project, not affiliated with or endorsed by Anthropic.
