# Let's learn

Each topic explains a few ideas, then shows where this repo uses them and what happened when we measured. You don't need to know the repo first. Start anywhere.

| Topic | The question it answers |
| --- | --- |
| [Queues](queues/README.md) | How do you do slow work later, without losing it or doing it twice? |
| [Observability](observability/README.md) | How do you find out that something is wrong, for whom, and why? |
| [Targets and error budgets](targets/README.md) | How much may go wrong, and when is it worth waking somebody? |
| [Kubernetes](kubernetes/README.md) | How do you lose a copy of a service without anyone noticing? |
| [Networking](networking/README.md) | What happens between `curl` and the code, and what does an error code tell you? |
| [Databases](databases/README.md) | How do you keep data correct, and keep going when the database fails? |
| [Reproducible builds](reproducible-builds/README.md) | How do you make sure that what you tested is what runs? |

## How a page works

1. An animation of the one thing that is hardest to picture.
2. The ideas, a few sentences each. **In this lab** marks what the repo does, with links to the code.
3. **Try it**, on your own machine. Most of it needs the lab running (`make up`, see [Running the lab](../running.md)).
4. **Check yourself**: a few questions, with the answers at the end.

If `kubectl` isn't found, put `mise exec --` in front of it.

## Coming later

These arrive with the parts of the lab that teach them ([roadmap](../../README.md#roadmap)):

- Load testing
- Failure experiments
- Gradual rollouts
- Backups and restores
- AI agents, and how to score them
