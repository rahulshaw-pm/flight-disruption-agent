# Flight Disruption Agent

**▶ Try it live: [flight-disruption-agent-delta.vercel.app](https://flight-disruption-agent-delta.vercel.app)**. Pick a sample passenger and watch the agent work.

**📄 Product requirements:** [docs/PRD-Flight-Disruption-Agent.pdf](docs/PRD-Flight-Disruption-Agent.pdf)

[![Demo: Priya's cancelled flight is rebooked to AM103, a C$400 compensation claim is filed, and a C$30 meal voucher is issued, while the agent trace shows each tool call](docs/demo.gif)](https://flight-disruption-agent-delta.vercel.app)

*Priya's flight is cancelled: the agent verifies her, offers three real flights, rebooks her on the one she picks, files compensation and issues a meal voucher. Recorded on the live demo; waits for the model are sped up.*

**[▶ Try it yourself on the live demo](https://flight-disruption-agent-delta.vercel.app)**

An AI agent that handles cancelled and delayed flights end to end for **AeroMaple Airlines** (fictional). It verifies the passenger, checks what they're owed, finds real alternative flights, rebooks, issues vouchers and refunds, and hands sensitive cases to a human.

- **Open-weight model, running locally.** Qwen3 4B Instruct via [Ollama](https://ollama.com). No API key, no cost, no data leaves the laptop. It can also point at any OpenAI-compatible host serving an open-weight model.
- **No agent framework.** The agent loop, tool calling, guardrails and evals are about 800 lines of plain Python, standard library only.
- **Sample data only.** Six passengers, eleven flights, one policy document.

The live demo runs Qwen 3.8 27B on Groq's free tier, so replies can pause briefly when it's busy.

Designed by **Rahul Shaw** · Capgemini Invent

## Run it

```bash
brew install ollama            # once
ollama serve &                 # start the local model server
ollama pull qwen3:4b-instruct  # once, ~2.5 GB
python3 server.py              # → http://localhost:8010
```

Open http://localhost:8010, pick a sample passenger, and watch three panels: the **chat**, the **agent trace** (every model decision, tool call and guardrail check), and the **airline systems** (bookings, seats, vouchers, refunds and the human queue, updating live).

### Use a hosted open-weight model instead

```bash
LLM_PROVIDER=openai_compat LLM_BASE_URL=https://api.groq.com/openai/v1 \
LLM_API_KEY=... LLM_MODEL=qwen/qwen3-32b python3 server.py
```

Works with Groq, Together, OpenRouter, Fireworks, vLLM or LM Studio.

### Hosted version (Vercel)

The live demo runs the same agent, tools and guardrails as serverless functions in `api/`, with the model on Groq. Two differences from the local server:

- **Each visitor gets a private copy of the airline.** Serverless functions keep no memory, so the bookings and the chat travel with the browser as two HMAC-signed tokens (`webstate.py`). The signature stops a visitor from editing their token to skip the identity check.
- **Free-tier rate limits are waited out**, not shown as errors (`llm.py`). Chats are capped at 25 messages each.

To deploy your own copy, set these in Vercel: `LLM_PROVIDER=openai_compat`, `LLM_BASE_URL=https://api.groq.com/openai/v1`, `LLM_MODEL=qwen/qwen3.8-27b`, `LLM_API_KEY`, and a random `STATE_SECRET`. Then run `vercel deploy --prod`.

## How it works

```
passenger message
   │
   ▼
┌──────────────── agent loop (agent.py, max 6 steps) ────────────────┐
│  model decides ──► answer?  ──► output checks ──► reply            │
│        │                          • promised an action? nudge      │
│        ▼                          • invented flight/time/amount?   │
│   tool calls ──► tools.py guardrails ──► results back to model     │
└────────────────────────────────────────────────────────────────────┘
   step limit hit → automatic handoff to a human
```

| File | What it does |
|---|---|
| `agent.py` | The loop: call the model, run the tools it asks for, feed back results, repeat. Plus output checks: an **action nudge** when the model says "I'll check" without checking, and a **grounding check** that rejects any flight number, time or amount not returned by a tool. |
| `tools.py` | The mock airline systems and 8 tools. **All business rules live in code here**, not in the prompt. |
| `llm.py` | A minimal client for Ollama and OpenAI-compatible hosts. |
| `server.py` | A local web server that streams agent events to the browser. |
| `public/` | The three-panel web app. |
| `data/` | Sample flights, bookings and the disruption policy. |
| `scripts/run_evals.py` | 9 end-to-end scenarios with deterministic checks. |

### Tools

`get_booking` · `get_entitlements` · `get_policy` · `search_flights` · `rebook` · `issue_voucher` · `request_refund` · `escalate_to_human`

### Guardrails enforced in code

| Guardrail | Stops |
|---|---|
| Identity: booking reference **and** last name | Reading someone else's booking |
| One verified booking per chat | "Also refund my colleague's booking" |
| Rebook only flights returned by `search_flights` | Invented or full flights |
| Rebook only in a turn **after** options were shown | Acting before the passenger chooses |
| Eligibility and amounts computed from policy | Giving away vouchers or compensation |
| Refunds over C$1,000 go to human approval | Large payouts without a human |
| Repeated identical calls are blocked, plus a step limit with human fallback | Loops |
| Output grounding check | Hallucinated flights, times or money in replies |

## Test it

```bash
python3 server.py                 # terminal 1
python3 scripts/run_evals.py      # terminal 2 → results/evals_latest.json
```

The scenarios cover: the happy-path rebook, weather (nothing owed), a large refund needing approval, bereavement, an on-time passenger making demands, a wrong last name, an attempt to access another passenger's booking, a safety delay (meal voucher but no hotel), and a passenger who gives no booking details.
